# License OPL-1. See the module manifest license key.
import hashlib
import json
import logging
import math

from markupsafe import escape

from odoo import _, fields, models
from odoo.exceptions import UserError
from odoo.tools.float_utils import float_compare

_logger = logging.getLogger(__name__)

from odoo.addons.dt_edi_orderful.services.client import OrderfulClient
from odoo.addons.dt_edi_orderful.tools.errors import EdiMappingError
from odoo.addons.dt_edi_orderful.tools.x12json import (
    date_map,
    describe_document,
    description_from_pid,
    first_dict,
    parse_x12_date,
    product_id_pairs,
    read_parties,
    reference_map,
    transaction_sets,
)

_KNOWN_DOCUMENT_TYPES = {'850', '855', '856', '810', '997', '864'}
# A JSON-RPC client can pass True. Only this object, set by the server, is trusted.
_INGEST_INLINE = object()

class DtEdiMessageInbound(models.Model):
    _inherit = 'dt.edi.message'

    def _ingest_on_this_cursor(self, transaction, client):
        """Store and map on this cursor, then confirm retrieval.

        ``_publish_ingest_cursor`` commits this cursor only when it is a real
        cursor. The test cursor is left uncommitted.
        """
        try:
            with self.env.cr.savepoint():
                message = self._store_and_map(transaction)
        except Exception:
            _logger.exception("Orderful inbound transaction could not be stored")
            message = self.browse()
        if not message:
            return message
        # The row is durable before Orderful is asked to drop the delivery.
        # On a cursor that is allowed to commit (a registry cursor owned by
        # this ingest), commit only that cursor. The caller's transaction is
        # not this cursor when the public fetch action delegated here.
        self._publish_ingest_cursor()
        try:
            message._confirm_retrieval(transaction, client)
        except Exception as err:
            _logger.exception("Orderful retrieval confirmation failed for %s", message.id)
            message.delivery_state = 'failed'
            message.message_post(body=escape(str(err)))
        self._publish_ingest_cursor()
        return message

    def _ingest_inbound_transaction(self, transaction, client):
        """Store one polled item without committing the caller's transaction.

        A test cursor keeps the row in the caller's transaction so the test can
        roll it back. A real cursor does the work on a registry cursor and
        commits only that cursor, before Orderful is told the item was retrieved.
        """
        inline = self.env.context.get('dt_edi_ingest_inline')
        if inline is _INGEST_INLINE or self._caller_commit_is_forbidden():
            return self._ingest_on_this_cursor(transaction, client)
        return self._ingest_via_registry_cursor(transaction, client)

    def _ingest_via_registry_cursor(self, transaction, client):
        from odoo.api import Environment
        registry = self.env.registry
        cr = registry.cursor()
        try:
            cr.execute("SET lock_timeout = '5s'")
            env = Environment(cr, self.env.uid, {**self.env.context, 'dt_edi_ingest_inline': _INGEST_INLINE})
            message = env['dt.edi.message']._ingest_on_this_cursor(transaction, client)
            message_id = message.id if message else False
        except Exception:
            cr.rollback()
            raise
        finally:
            cr.close()
        return self.browse(message_id) if message_id else self.browse()

    def _store_and_map(self, transaction):
        """Store one item, including a sanitized placeholder when the raw value will not fit."""
        storage_id = _storage_id(transaction)
        if storage_id:
            existing = self.search([('orderful_transaction_id', '=', storage_id)], limit=1)
            if existing:
                return existing
        try:
            with self.env.cr.savepoint():
                message = self._store_inbound_transaction(transaction, storage_id)
        except Exception as err:
            _logger.exception("Orderful inbound item did not fit a normal row")
            with self.env.cr.savepoint():
                message = self._store_placeholder(transaction, storage_id, err)
        if message.state != 'error':
            try:
                with self.env.cr.savepoint():
                    message._route_stored_inbound()
            except Exception as err:
                _logger.exception("Orderful inbound transaction %s could not be mapped", message.id)
                message._set_error(_("Inbound mapping failed: %s") % err)
        return message

    def _trading_partners_for_sender(self, isa_id):
        """Trading partners for this ISA id in the user's allowed companies."""
        if not isa_id:
            return self.env['dt.edi.partner']
        companies = self.env.user.company_ids
        if not companies:
            companies = self.env.company
        return self.env['dt.edi.partner'].search([
            ('orderful_isa_id', '=', isa_id),
            ('company_id', 'in', companies.ids),
        ])

    def _store_inbound_transaction(self, transaction, storage_id):
        safe = _sanitize_json(transaction) if isinstance(transaction, dict) else None
        if not isinstance(safe, dict):
            return self._store_placeholder(transaction, storage_id, None)
        code, source_type = describe_document(safe)
        sender = ''
        if isinstance(safe.get('sender'), dict):
            sender = str(safe['sender'].get('isaId') or '').strip()
        partners = self._trading_partners_for_sender(sender)
        trading = partners[:1]
        delivery = safe.get('delivery') if isinstance(safe.get('delivery'), dict) else {}
        delivery_href = str(delivery.get('href') or '')
        delivery_id = ''
        if '/deliver' in delivery_href and '\x00' not in delivery_href:
            delivery_id = delivery_href.rstrip('/').split('/')[-1]
        company = trading.company_id if len(partners) == 1 and trading.company_id else self.env.company
        message = self.sudo().create({
            'direction': 'in',
            'document_type': code if code in _KNOWN_DOCUMENT_TYPES else 'other',
            'source_document_type': source_type or code or False,
            'state': 'received',
            'partner_id': trading.partner_id.id if len(partners) == 1 else False,
            'trading_partner_id': trading.id if len(partners) == 1 else False,
            'company_id': company.id,
            'payload': json.dumps(safe, indent=2),
            'orderful_transaction_id': storage_id or False,
            'orderful_delivery_id': _plain_token(delivery_id),
            'delivery_state': 'pending',
        })
        if _contains_nul(transaction):
            message.message_post(body=escape(_(
                "The Orderful item contained NUL bytes. They were escaped and the item was stored."
            )))
        return message

    def _store_placeholder(self, transaction, storage_id, err):
        """Keep an unreadable poll item visible so the same item is not fetched forever."""
        preview = _sanitize_text(_raw_preview(transaction))
        kind = type(transaction).__name__
        if err:
            detail = _sanitize_text(str(err))
            text = _(
                "Orderful returned an item that could not be stored (%(kind)s). %(detail)s",
                kind=kind,
                detail=detail,
            )
        else:
            text = _(
                "Orderful returned an item that is not a transaction (%(kind)s). Nothing was imported.",
                kind=kind,
            )
        return self.sudo().create({
            'direction': 'in',
            'document_type': 'other',
            'source_document_type': 'unreadable',
            'state': 'error',
            'error_text': text,
            'company_id': self.env.company.id,
            'payload': preview,
            'orderful_transaction_id': storage_id or False,
            'delivery_state': 'pending',
        })

    def _route_stored_inbound(self):
        self.ensure_one()
        code, source_type = describe_document(json.loads(self.payload or '{}'))
        if code == '997':
            self._process_997()
            return
        if code == '864':
            self._process_864()
            return
        if code != '850':
            if source_type or code:
                self._set_error(_(
                    "Unsupported type %(label)s. Only inbound 850 purchase orders are imported.",
                    label=source_type or code,
                ))
            else:
                self._set_error(_(
                    "Unsupported document. The payload is not an Orderful X12 transaction. "
                    "Only inbound 850 purchase orders are imported."
                ))
            return
        sender = ''
        try:
            payload = json.loads(self.payload or '{}')
        except json.JSONDecodeError:
            payload = {}
        if isinstance(payload.get('sender'), dict):
            sender = str(payload['sender'].get('isaId') or '').strip()
        partners = self._trading_partners_for_sender(sender)
        if len(partners) > 1:
            self._set_error(_(
                "Orderful sender %(sender)s matches more than one trading partner. No sales order was created.",
                sender=sender or _("(missing)"),
            ))
            return
        if not partners:
            self._set_error(_(
                "No trading partner is configured for Orderful sender %(sender)s.",
                sender=sender or _("(missing)"),
            ))
            return
        trading = partners
        self.write({
            'trading_partner_id': trading.id,
            'partner_id': trading.partner_id.id,
            'company_id': trading.company_id.id or self.company_id.id,
        })
        self._process_850()

    def _confirm_retrieval(self, transaction, client=None):
        """Tell Orderful the transaction was stored. Skipped entirely while Test mode is on."""
        self.ensure_one()
        client = client or OrderfulClient(self.env)
        if client.test_mode():
            if self.delivery_state != 'skipped_test_mode':
                self.delivery_state = 'skipped_test_mode'
                self.message_post(body=escape(_(
                    "Retrieval was not confirmed to Orderful because Test mode is on."
                )))
            return
        safe = _sanitize_json(transaction) if isinstance(transaction, dict) else {}
        try:
            result = client.approve_delivery(safe if isinstance(safe, dict) else {})
        except UserError as err:
            self.delivery_state = 'failed'
            self.message_post(body=escape(str(err)))
            return
        if result == 'confirmed':
            self.delivery_state = 'confirmed'
        elif result == 'missing' and self.delivery_state != 'failed':
            self.delivery_state = 'failed'
            self.message_post(body=escape(_(
                "No Orderful retrieval link was available. The item stays stored and will not be imported again."
            )))

    def _process_997(self):
        """Link each AK2 to the outbound ST02, and use AK1 only as a group cross-check."""
        self.ensure_one()
        try:
            payload = json.loads(self.payload or '{}')
        except json.JSONDecodeError:
            payload = {}
        gs06, ak9, loops = _ack_responses(payload)
        notes = []
        linked = self.browse()
        ambiguous = False
        for item in loops:
            match, status, mismatch = self._link_ack_loop(item['st02'], item.get('set_id'), gs06)
            code = (item.get('code') or ak9 or '').upper()
            if status == 'ambiguous':
                ambiguous = True
                notes.append(_(
                    "AK2 %(st)s matches more than one outbound document. It was not linked.",
                    st=item['st02'],
                ))
                continue
            if status != 'one':
                ambiguous = True
                notes.append(_(
                    "AK2 %(st)s did not match an outbound document. It was not linked.",
                    st=item['st02'],
                ))
                continue
            if not linked:
                linked = match
            if mismatch:
                notes.append(_(
                    "AK1 group control %(got)s does not match GS06 %(expected)s on %(document)s. Linked on AK2 anyway.",
                    got=gs06,
                    expected=match.group_control_number,
                    document=match.display_name,
                ))
            self._apply_ack_code(match, code, item['st02'])
            notes.append(_(
                "AK2 %(st)s %(code)s linked to %(document)s.",
                st=item['st02'],
                code=code or _("(no code)"),
                document=match.display_name,
            ))
        self.write({
            'state': 'done',
            'document_type': '997',
            'related_message_id': linked.id if linked else False,
            'ack_flag': 'ambiguous' if ambiguous else False,
            'error_text': '\n'.join(notes) if ambiguous else False,
            'control_number': loops[0]['st02'] if len(loops) == 1 else self.control_number,
            'group_control_number': gs06 or False,
        })
        self.message_post(body=escape('\n'.join(str(note) for note in notes) or _(
            "997 was stored with no AK2 transaction-set response."
        )))

    def _link_ack_loop(self, st02, set_id, gs06):
        """Return ``(message, status, ak1_mismatch)``.

        A match is one outbound document with this transaction-set id and ST02.
        AK1 is not required for the link. Zero or several matches are not linked.
        """
        if not st02:
            return self.browse(), 'none', False
        matches = self.search([
            ('id', '!=', self.id),
            ('direction', '=', 'out'),
            ('trading_partner_id', '=', self.trading_partner_id.id),
            ('control_number', '=', st02),
        ])
        if set_id:
            typed = matches.filtered(lambda message: message.document_type == set_id)
            matches = typed
        if len(matches) != 1:
            return self.browse(), 'ambiguous' if len(matches) > 1 else 'none', False
        match = matches
        mismatch = bool(
            gs06 and match.group_control_number and match.group_control_number != gs06
        )
        return match, 'one', mismatch

    def _apply_ack_code(self, message, code, st02):
        """R rejects the outbound document. E and P warn. A is recorded on the chatter."""
        code = (code or '').upper()
        if code == 'R' and message.state in ('draft', 'ready'):
            message._write_unlocked({'ack_flag': 'rejected'})
            message.message_post(body=escape(_(
                "997 code R for ST02 %(st)s was not applied. %(document)s was never sent, so it stays %(state)s.",
                st=st02,
                document=message.display_name,
                state=message.state,
            )))
            return
        if code == 'R':
            message._write_unlocked({'state': 'rejected', 'ack_flag': 'rejected'})
            summary = _("EDI 997 rejected %s") % message.display_name
        elif code in ('E', 'P'):
            message._write_unlocked({'ack_flag': 'accepted_errors'})
            summary = _("EDI 997 accepted %s with errors") % message.display_name
        else:
            summary = _("EDI 997 accepted %s") % message.display_name
        message.message_post(body=escape(_(
            "997 code %(code)s for ST02 %(st)s.",
            code=code or _("(none)"),
            st=st02,
        )))
        if code in ('R', 'E', 'P'):
            try:
                message.activity_schedule(
                    'mail.mail_activity_data_todo',
                    summary=summary,
                    note=summary,
                )
            except Exception:
                _logger.exception("Could not schedule a 997 activity for %s", message.id)

    def _process_864(self):
        """Store a text message and link it when one outbound document matches a reference."""
        self.ensure_one()
        try:
            payload = json.loads(self.payload or '{}')
        except json.JSONDecodeError:
            payload = {}
        linked = self._link_864(payload)
        self.write({
            'state': 'done',
            'document_type': '864',
            'related_message_id': linked.id if linked else False,
            'error_text': False,
        })
        if linked:
            self.message_post(body=escape(_(
                "864 text message stored and linked to %s.",
                linked.display_name,
            )))
        else:
            self.message_post(body=escape(_(
                "864 text message stored. No reference matched an outbound document, so it was left unlinked."
            )))

    def _link_864(self, payload):
        refs = _reference_values(payload)
        if not refs or not self.trading_partner_id:
            return self.browse()
        matches = self.search([
            ('id', '!=', self.id),
            ('direction', '=', 'out'),
            ('trading_partner_id', '=', self.trading_partner_id.id),
            '|', '|',
            ('po_number', 'in', refs),
            ('control_number', 'in', refs),
            ('group_control_number', 'in', refs),
        ])
        if len(matches) == 1:
            return matches
        return self.browse()

    def _process_850(self):
        """Create one draft sales order, or record every mapping error and create nothing."""
        self.ensure_one()
        if self.payload and '\x00' in self.payload:
            self._set_error(_("The payload contains NUL bytes and was not imported."))
            return False
        try:
            parsed = json.loads(self.payload or '{}')
        except json.JSONDecodeError:
            parsed = {}
        if _json_has_nul(parsed):
            self._set_error(_("The payload contains NUL bytes and was not imported."))
            return False
        po_number = self._peek_po_number()
        if po_number:
            self.po_number = po_number
        try:
            with self.env.cr.savepoint():
                order = self._create_sale_order_from_850()
        except EdiMappingError as err:
            self._set_error(err.errors)
            return False
        self.write({
            'state': 'done',
            'sale_order_id': order.id,
            'partner_id': order.partner_id.id,
            'error_text': False,
            'po_number': order.client_order_ref,
        })
        order.message_post(body=escape(_("Draft sales order created from EDI 850 %s.") % (order.client_order_ref or '')))
        return order

    def _create_sale_order_from_850(self):
        self.ensure_one()
        trading = self.trading_partner_id
        if not trading:
            raise EdiMappingError(_("No trading partner is configured for this Orderful sender."))
        if not trading.document_enabled('850'):
            raise EdiMappingError(_(
                "850 is not enabled for %s.",
                trading.partner_id.display_name,
            ))
        try:
            payload = json.loads(self.payload or '{}')
        except json.JSONDecodeError as err:
            raise EdiMappingError(_("The payload is not valid JSON: %s") % err) from err
        sets = transaction_sets(payload)
        if not sets:
            raise EdiMappingError(_(
                "The payload is not Orderful standard X12 JSON. Expected message.transactionSets."
            ))
        if len(sets) != 1:
            raise EdiMappingError(_(
                "This connector imports one transaction set per message. This 850 has %(count)s.",
                count=len(sets),
            ))
        transaction_set = sets[0]
        beginning = first_dict(transaction_set.get('beginningSegmentForPurchaseOrder'))
        if not beginning:
            raise EdiMappingError(_("The 850 has no beginning segment (BEG)."))
        purpose = str(beginning.get('transactionSetPurposeCode') or '')
        if purpose and purpose != '00':
            raise EdiMappingError(_(
                "Purchase order purpose %(code)s is not imported. Only original orders (00) create a sales order. "
                "TODO: the implementation guide must define changes and cancellations.",
                code=purpose,
            ))
        po_number = str(beginning.get('purchaseOrderNumber') or '').strip()
        if not po_number:
            raise EdiMappingError(_("The 850 has no purchase order number."))
        self.po_number = po_number
        duplicate = self._duplicate_purchase_order(trading, po_number)
        if duplicate:
            raise EdiMappingError(duplicate)

        self._require_segment_lists(transaction_set)
        errors = []
        parties = read_parties(transaction_set)
        ship_parties = [party for party in parties if party['entity'] == 'ST']
        ship_to = self.env['res.partner']
        if not ship_parties:
            errors.append(_("The 850 has no ship-to party (N1 ST)."))
        else:
            ship_to, ambiguous = trading._match_ship_to(ship_parties[0])
            shown = ship_parties[0]['code'] or ship_parties[0]['name'] or _("(no identifier)")
            method_label = dict(trading._fields['ship_to_match'].selection).get(trading.ship_to_match)
            if ambiguous:
                errors.append(_(
                    "More than one ship-to matches %(method)s %(code)s. No sales order was created.",
                    method=method_label,
                    code=shown,
                ))
            elif not ship_to:
                errors.append(_(
                    "Ship-to was not matched using %(method)s for %(code)s (qualifier %(qualifier)s).",
                    method=method_label,
                    code=shown,
                    qualifier=ship_parties[0]['qualifier'] or _("(none)"),
                ))

        references, raw_references = reference_map(transaction_set)
        dates = date_map(transaction_set)
        po_date = parse_x12_date(beginning.get('date'))
        delivery_date = parse_x12_date(dates.get('002'))
        ship_date = parse_x12_date(dates.get('010'))
        currency = trading.partner_id.property_product_pricelist.currency_id or trading.company_id.currency_id
        specs = []
        loops = transaction_set.get('PO1_loop') or []
        if not isinstance(loops, list) or not loops:
            errors.append(_("The 850 has no purchase order lines."))
            loops = []
        for index, loop in enumerate(loops, start=1):
            if not isinstance(loop, dict):
                errors.append(_("Line %s: the item segment is not valid.", index))
                continue
            baseline = loop.get('baselineItemData')
            if isinstance(baseline, list):
                baseline = first_dict(baseline)
            if not isinstance(baseline, dict) or not baseline:
                errors.append(_("Line %s: the baseline item segment is missing or not valid.", index))
                continue
            line_errors = []
            uom_code = str(baseline.get('unitOrBasisForMeasurementCode') or '')
            if uom_code.upper() != (trading.case_uom_x12 or '').upper():
                line_errors.append(_(
                    "Line %(line)s: the quantity unit is %(got)s. This customer is configured for cases (%(expected)s).",
                    line=index,
                    got=uom_code or _("(blank)"),
                    expected=trading.case_uom_x12,
                ))
            quantity, quantity_error = _finite_number(baseline.get('quantity'))
            if quantity_error:
                line_errors.append(_("Line %(line)s: the quantity %(detail)s", line=index, detail={
                    'missing': _("is missing."),
                    'invalid': _("is not a number."),
                    'infinite': _("is not a finite number."),
                }[quantity_error]))
                quantity = 0.0
            elif quantity <= 0:
                line_errors.append(_("Line %s: the quantity must be greater than zero.") % index)
            elif not trading.allow_fractional_cases and float_compare(quantity, round(quantity), precision_digits=4):
                line_errors.append(_(
                    "Line %(line)s: quantity %(qty)s is not a whole number of cases.",
                    line=index,
                    qty=quantity,
                ))
            price, price_error = _finite_number(baseline.get('unitPrice'))
            if price_error:
                line_errors.append(_("Line %(line)s: the unit price %(detail)s", line=index, detail={
                    'missing': _("is missing."),
                    'invalid': _("is not a number."),
                    'infinite': _("is not a finite number."),
                }[price_error]))
                price = 0.0
            pairs = product_id_pairs(baseline)
            product, case_uom, match_errors = trading._find_product(pairs)
            for match_error in match_errors:
                line_errors.append(_("Line %(line)s: %(error)s", line=index, error=match_error))
            if product and not case_uom:
                line_errors.append(_(
                    "Line %(line)s: %(product)s has no case unit. Add a packaging unit on the product, or set the case on the buyer article.",
                    line=index,
                    product=product.display_name,
                ))
            if product and case_uom and not any('unit price' in err for err in line_errors):
                expected = trading._expected_case_price(
                    product, quantity, po_date or fields.Date.context_today(self), case_uom,
                )
                if not trading._prices_match(expected, price, currency):
                    line_errors.append(_(
                        "Line %(line)s: PO case price %(po_price)s does not match the Odoo price %(odoo_price)s "
                        "for %(product)s (tolerance %(tolerance)s).",
                        line=index,
                        po_price='%.2f' % price,
                        odoo_price='%.2f' % expected,
                        product=product.display_name,
                        tolerance=trading.price_tolerance,
                    ))
            if line_errors:
                errors.extend(line_errors)
                continue
            specs.append({
                'product': product,
                'uom': case_uom,
                'qty': quantity,
                'price': price,
                'line_number': str(baseline.get('assignedIdentification') or index),
                'description': description_from_pid(loop),
            })
        if errors:
            raise EdiMappingError(errors)

        date_order = fields.Datetime.to_datetime(po_date) if po_date else fields.Datetime.now()
        commitment = delivery_date or ship_date
        order = self.env['sale.order'].with_company(trading.company_id).create({
            'partner_id': trading.partner_id.id,
            'partner_shipping_id': ship_to.id,
            'client_order_ref': po_number,
            'origin': _("EDI 850 %s") % po_number,
            'date_order': date_order,
            'commitment_date': fields.Datetime.to_datetime(commitment) if commitment else False,
            'dt_edi_requested_ship_date': ship_date or False,
            'dt_edi_requested_delivery_date': delivery_date or False,
            'dt_edi_department': references.get(trading.department_ref_qualifier) or False,
            'dt_edi_po_type_code': str(beginning.get('purchaseOrderTypeCode') or '') or False,
            'dt_edi_reference_notes': '\n'.join(f'{qualifier}={value}' for qualifier, value in raw_references),
            'company_id': trading.company_id.id,
            'order_line': [
                (0, 0, {
                    'product_id': spec['product'].id,
                    'product_uom_qty': spec['qty'],
                    'product_uom_id': spec['uom'].id,
                    'dt_edi_line_number': spec['line_number'],
                })
                for spec in specs
            ],
        })
        self._align_case_lines(order, specs, trading, currency)
        return order

    def _require_segment_lists(self, transaction_set):
        """Reject a string or other non-segment where a loop of segments is required."""
        n1 = transaction_set.get('N1_loop')
        if n1:
            if not isinstance(n1, list):
                raise EdiMappingError(_("The ship-to loop (N1) is not a list of parties."))
            for index, item in enumerate(n1, start=1):
                if not isinstance(item, dict):
                    raise EdiMappingError(_(
                        "Party %(number)s in the ship-to loop (N1) is not a valid segment.",
                        number=index,
                    ))
        refs = transaction_set.get('referenceInformation')
        if refs:
            if not isinstance(refs, list):
                raise EdiMappingError(_("The reference segment (REF) is not a list."))
            for index, item in enumerate(refs, start=1):
                if not isinstance(item, dict):
                    raise EdiMappingError(_(
                        "Reference %(number)s is not a valid segment.",
                        number=index,
                    ))
        dates = transaction_set.get('dateTimeReference')
        if dates:
            if not isinstance(dates, list):
                raise EdiMappingError(_("The date segment (DTM) is not a list."))
            for index, item in enumerate(dates, start=1):
                if not isinstance(item, dict):
                    raise EdiMappingError(_(
                        "Date %(number)s is not a valid segment.",
                        number=index,
                    ))

    def _peek_po_number(self):
        try:
            payload = json.loads(self.payload or '{}')
        except json.JSONDecodeError:
            return ''
        sets = transaction_sets(payload)
        if not sets:
            return ''
        beginning = first_dict(sets[0].get('beginningSegmentForPurchaseOrder'))
        return str(beginning.get('purchaseOrderNumber') or '').strip()

    def _duplicate_purchase_order(self, trading, po_number):
        existing_order = self.env['sale.order'].search([
            ('client_order_ref', '=', po_number),
            ('partner_id', 'child_of', trading.partner_id.id),
            ('state', '!=', 'cancel'),
        ], limit=1)
        existing_message = self.search([
            ('id', '!=', self.id),
            ('direction', '=', 'in'),
            ('document_type', '=', '850'),
            ('po_number', '=', po_number),
            ('trading_partner_id', '=', trading.id),
            ('state', '=', 'done'),
        ], limit=1)
        if not existing_order and not existing_message:
            return False
        name = existing_order.display_name if existing_order else existing_message.display_name
        return _(
            "Duplicate purchase order %(po)s. %(document)s already exists for this customer. No second sales order was created.",
            po=po_number,
            document=name,
        )

    def _align_case_lines(self, order, specs, trading, currency):
        for line, spec in zip(order.order_line, specs):
            case = spec['uom']
            if line.product_uom_id != case:
                line.product_uom_id = case
            if float_compare(line.product_uom_qty, spec['qty'], precision_rounding=case.rounding):
                line.product_uom_qty = spec['qty']
            line.dt_edi_line_number = spec['line_number']
            if not trading._prices_match(line.price_unit, spec['price'], currency):
                line.price_unit = spec['price']
            if not trading._prices_match(line.price_unit, spec['price'], currency):
                raise EdiMappingError(_(
                    "Line %(line)s: the sales order price could not be kept at the purchase order price.",
                    line=spec['line_number'],
                ))


def _ack_responses(payload):
    """Return ``(gs06, ak9, ak2_loops)``.

    Each AK2 loop is ``{'st02', 'code'}``. AK1 (GS06) is only the group
    cross-check. The link itself is the AK2 transaction-set control number.
    """
    loops = []
    gs06 = ''
    ak9 = ''
    if not isinstance(payload, dict):
        return gs06, ak9, loops
    for transaction_set in transaction_sets(payload) or [payload]:
        if not isinstance(transaction_set, dict):
            continue
        header = _first_dict(transaction_set.get('functionalGroupResponseHeader'))
        trailer = _first_dict(transaction_set.get('functionalGroupResponseTrailer'))
        gs06 = gs06 or str(header.get('groupControlNumber') or '').strip()
        ak9 = ak9 or str(trailer.get('functionalGroupAcknowledgeCode') or '').strip()
        ak2_values = transaction_set.get('AK2_loop') or []
        if isinstance(ak2_values, dict):
            ak2_values = [ak2_values]
        if not isinstance(ak2_values, list):
            ak2_values = []
        for loop in ak2_values:
            if not isinstance(loop, dict):
                continue
            response = _first_dict(loop.get('transactionSetResponseHeader'))
            ack = _first_dict(loop.get('transactionSetResponseTrailer'))
            st02 = str(response.get('transactionSetControlNumber') or '').strip()
            set_id = str(response.get('transactionSetIdentifierCode') or '').strip()
            code = str(ack.get('transactionSetAcknowledgmentCode') or '').strip()
            if st02:
                loops.append({'st02': st02, 'set_id': set_id, 'code': code})
    return gs06, ak9, loops


def _first_dict(value):
    if isinstance(value, list):
        for item in value:
            if isinstance(item, dict):
                return item
        return {}
    return value if isinstance(value, dict) else {}


def _reference_values(payload):
    found = []

    def walk(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if key == 'transactionSetControlNumber':
                    continue
                if key in ('referenceIdentification', 'purchaseOrderNumber', 'shipmentIdentification', 'invoiceNumber') and value:
                    text = str(value).strip()
                    if text and text not in found:
                        found.append(text)
                else:
                    walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(payload)
    return found


def _storage_id(transaction):
    """A stable id that can be stored. Unsafe ids are replaced with a hash."""
    if isinstance(transaction, dict):
        raw = transaction.get('id')
        if raw is not None and not isinstance(raw, (dict, list)):
            text = str(raw).strip()
            if text and '\x00' not in text and len(text) <= 256:
                return text
            if text:
                return 'id-' + hashlib.sha256(text.encode()).hexdigest()
    digest = hashlib.sha256(_sanitize_text(_raw_preview(transaction)).encode()).hexdigest()[:24]
    return 'unreadable-' + digest


def _raw_preview(transaction):
    try:
        if isinstance(transaction, dict):
            return json.dumps(_sanitize_json(transaction))
        return str(transaction)
    except Exception:
        return repr(transaction)


def _sanitize_text(value):
    return str(value).replace('\x00', '\\u0000')


def _sanitize_json(value):
    if isinstance(value, str):
        return value.replace('\x00', '\\u0000')
    if isinstance(value, dict):
        return {_sanitize_text(key): _sanitize_json(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize_json(item) for item in value]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return _sanitize_text(value)


def _contains_nul(value):
    if isinstance(value, str):
        return '\x00' in value
    if isinstance(value, dict):
        return any(_contains_nul(key) or _contains_nul(item) for key, item in value.items())
    if isinstance(value, (list, tuple)):
        return any(_contains_nul(item) for item in value)
    return False


def _plain_token(value):
    text = (value or '').strip()
    if not text or '\x00' in text or '\\u0000' in text:
        return False
    return text[:128]


def _json_has_nul(value):
    if isinstance(value, str):
        return '\x00' in value
    if isinstance(value, dict):
        return any(_json_has_nul(key) or _json_has_nul(item) for key, item in value.items())
    if isinstance(value, (list, tuple)):
        return any(_json_has_nul(item) for item in value)
    return False


def _finite_number(value):
    """Return ``(number, error_code)``. ``error_code`` is missing, invalid, or infinite."""
    if value is None or value == '':
        return 0.0, 'missing'
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0, 'invalid'
    if not math.isfinite(number):
        return 0.0, 'infinite'
    return number, None
