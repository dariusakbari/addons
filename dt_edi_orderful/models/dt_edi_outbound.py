# License OPL-1. See the module manifest license key.
import json
import re
from datetime import datetime, timedelta

from markupsafe import escape

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError
from odoo.tools.float_utils import float_compare

from odoo.addons.dt_edi_orderful.services.client import OrderfulClient
from odoo.addons.dt_edi_orderful.tools.x12json import (
    TYPE_BY_CODE,
    apply_product_identifiers,
    finalize_trailer,
    format_implied_decimals,
    format_price,
    format_qty,
    party_loop,
    x12_date,
    x12_time,
)


class DtEdiMessageOutbound(models.Model):
    _inherit = 'dt.edi.message'

    def _queue_855(self, order):
        trading = order._dt_edi_trading_partner()
        return self._queue_outbound(
            '855',
            trading,
            order.company_id,
            {'sale_order_id': order},
            lambda: self._compose_855(order, trading),
        )

    def _queue_856(self, picking):
        order = picking.sale_id
        trading = order._dt_edi_trading_partner() if order else self.env['dt.edi.partner']
        return self._queue_outbound(
            '856',
            trading,
            picking.company_id,
            {'picking_id': picking, 'sale_order_id': order},
            lambda: self._compose_856(picking, order, trading),
        )

    def _queue_810(self, invoice):
        orders = invoice.invoice_line_ids.sale_line_ids.order_id
        trading = orders[:1]._dt_edi_trading_partner() if orders else self.env['dt.edi.partner']
        if not trading and invoice.partner_id:
            trading = invoice.partner_id.commercial_partner_id.dt_edi_trading_partner_id
        return self._queue_outbound(
            '810',
            trading,
            invoice.company_id,
            {'invoice_id': invoice, 'sale_order_id': orders[:1]},
            lambda: self._compose_810(invoice, orders, trading),
        )

    def _queue_outbound(self, document_type, trading, company, links, composer):
        if not trading or not trading.document_enabled(document_type):
            return self.browse()
        domain = [
            ('direction', '=', 'out'),
            ('document_type', '=', document_type),
            ('trading_partner_id', '=', trading.id),
        ]
        for field_name, record in links.items():
            if record:
                domain.append((field_name, '=', record.id))
        existing = self.sudo().search(domain, limit=1, order='id desc')
        if existing:
            return existing
        transaction_set, errors, po_number = composer()
        body, seal_errors, control, group_control = self._seal(trading, document_type, transaction_set)
        errors = list(errors) + list(seal_errors)
        fatal = [error for error in errors if not str(error).startswith('Warning:')]
        warnings = [str(error).split(':', 1)[1].strip() for error in errors if str(error).startswith('Warning:')]
        values = {
            'direction': 'out',
            'document_type': document_type,
            'state': 'error' if fatal else 'ready',
            'partner_id': trading.partner_id.id,
            'trading_partner_id': trading.id,
            'company_id': company.id if company else trading.company_id.id,
            'po_number': po_number or False,
            'control_number': control,
            'group_control_number': group_control,
            'sscc_mark': _sscc_from_transaction_set(transaction_set),
            'payload': json.dumps(body, indent=2),
            'error_text': '\n'.join(str(error) for error in fatal) if fatal else False,
            'error_kind': 'build' if fatal else False,
            'delivery_state': 'none',
        }
        for field_name, record in links.items():
            values[field_name] = record.id if record else False
        message = self.sudo().create(values)
        if warnings:
            message.message_post(body='\n'.join(warnings))
        if fatal:
            message._set_error(fatal)
            if document_type == '855' and trading.require_855 and links.get('sale_order_id'):
                links['sale_order_id'].message_post(body=_(
                    "The 855 is required for this customer and could not be built. The sales order was still confirmed."
                ))
        else:
            message._dt_edi_auto_send()
        return message

    def action_rebuild(self):
        self._check_edi_manager()
        for message in self:
            if message.direction != 'out':
                raise UserError(_("Only an outbound document can be rebuilt."))
            if message.state in ('sent', 'unknown', 'sending', 'done') or (
                message.orderful_transaction_id and message.state != 'rejected'
            ):
                raise UserError(_(
                    "A document that was already sent, or whose send is uncertain, is not rebuilt."
                ))
            try:
                message._rebuild_payload()
            except AccessError as err:
                raise UserError(_(
                    "This EDI document could not be rebuilt because the linked sales order, delivery, or invoice is not readable. %s",
                    err,
                )) from err
        return True

    def _rebuild_payload(self):
        self.ensure_one()
        safe = self.sudo()
        trading = safe.trading_partner_id
        old_control = safe.control_number
        old_group = safe.group_control_number
        old_tx = safe.orderful_transaction_id
        prior = self.browse()
        if self.state == 'rejected':
            prior = self._keep_rejected_attempt()
        if self.document_type == '855' and safe.sale_order_id:
            transaction_set, errors, po_number = self._compose_855(safe.sale_order_id, trading)
        elif self.document_type == '856' and safe.picking_id:
            transaction_set, errors, po_number = self._compose_856(
                safe.picking_id, safe.sale_order_id, trading,
            )
        elif self.document_type == '810' and safe.invoice_id:
            orders = safe.invoice_id.invoice_line_ids.sale_line_ids.order_id
            transaction_set, errors, po_number = self._compose_810(safe.invoice_id, orders, trading)
        else:
            raise UserError(_("This document is not linked to a record that can be rebuilt."))
        body, seal_errors, control, group_control = self._seal(trading, self.document_type, transaction_set)
        errors = list(errors) + list(seal_errors)
        fatal = [error for error in errors if not str(error).startswith('Warning:')]
        warnings = [str(error).split(':', 1)[1].strip() for error in errors if str(error).startswith('Warning:')]
        self._write_unlocked({
            'payload': json.dumps(body, indent=2),
            'control_number': control,
            'group_control_number': group_control,
            'sscc_mark': _sscc_from_transaction_set(transaction_set),
            'po_number': po_number or False,
            'state': 'error' if fatal else 'ready',
            'error_kind': 'build' if fatal else False,
            'error_text': '\n'.join(str(error) for error in fatal) if fatal else False,
            'ack_flag': False,
            'orderful_transaction_id': False,
            'sending_since': False,
            'prior_message_id': prior.id if prior else self.prior_message_id.id,
        })
        if prior:
            self.message_post(body=escape(_(
                "Rebuilt after rejection. Previous ST02 %(st)s and GS06 %(gs)s are kept on %(prior)s. This attempt uses ST02 %(new_st)s and GS06 %(new_gs)s.",
                st=old_control or _('(none)'),
                gs=old_group or _('(none)'),
                prior=prior.display_name,
                new_st=control,
                new_gs=group_control,
            )))
            if old_tx:
                prior.message_post(body=escape(_("Orderful transaction %s from the rejected attempt.") % old_tx))
        if warnings:
            self.message_post(body='\n'.join(warnings))
        if fatal:
            self.message_post(body='\n'.join(str(error) for error in fatal))

    def _keep_rejected_attempt(self):
        """Copy the rejected payload and control numbers, then free the live document.

        The Orderful id is cleared and flushed before the prior row is inserted.
        Otherwise the unique check still sees the id on this document and the
        insert fails with no prior attempt saved.
        """
        self.ensure_one()
        safe = self.sudo()
        old_tx = safe.orderful_transaction_id or False
        old_payload = safe.payload
        old_control = safe.control_number
        old_group = safe.group_control_number
        old_sscc = safe.sscc_mark
        if old_tx:
            self._write_unlocked({'orderful_transaction_id': False})
            self.env.flush_all()
            self.env.cr.execute(
                "UPDATE dt_edi_message SET orderful_transaction_id = NULL WHERE id = %s",
                [self.id],
            )
            self.invalidate_recordset(['orderful_transaction_id'])
        prior = self.sudo().create({
            'name': _("%s prior attempt") % (safe.name or _('EDI')),
            'direction': 'out',
            'document_type': safe.document_type,
            'state': 'rejected',
            'ack_flag': safe.ack_flag or 'rejected',
            'partner_id': safe.partner_id.id,
            'trading_partner_id': safe.trading_partner_id.id,
            'company_id': safe.company_id.id,
            'sale_order_id': safe.sale_order_id.id,
            'picking_id': safe.picking_id.id,
            'invoice_id': safe.invoice_id.id,
            'po_number': safe.po_number,
            'control_number': old_control,
            'group_control_number': old_group,
            'sscc_mark': old_sscc,
            'payload': old_payload,
            'error_kind': safe.error_kind,
            'error_text': safe.error_text,
            'orderful_transaction_id': old_tx or False,
            'related_message_id': self.id,
            'delivery_state': 'none',
        })
        return prior

    @api.model
    def _seal(self, trading, code, transaction_set):
        client = OrderfulClient(self.env)
        settings = client.params()
        control = self._next_control_number(trading, 'control_number')
        group_control = self._next_control_number(trading, 'group_control_number')
        ordered = {
            'transactionSetHeader': [{
                'transactionSetIdentifierCode': code,
                'transactionSetControlNumber': control,
            }],
        }
        for key, value in transaction_set.items():
            if key not in ('transactionSetHeader', 'transactionSetTrailer'):
                ordered[key] = value
        finalize_trailer(ordered, control)
        errors = []
        if not settings['sender_id']:
            errors.append(_("The Orderful sender ID is not set."))
        if not trading or not trading.orderful_isa_id:
            errors.append(_("The trading partner has no Orderful partner ID."))
        body = {
            'type': {'name': TYPE_BY_CODE[code]},
            'stream': trading._stream() if trading else settings['stream'],
            'sender': {'isaId': settings['sender_id']},
            'receiver': {'isaId': trading.orderful_isa_id if trading else ''},
            'groupControlNumber': group_control,
            'message': {'transactionSets': [ordered]},
        }
        return body, errors, control, group_control

    def _next_control_number(self, trading, field_name):
        """Allocate an ST02 or GS06 that this trading partner has not used."""
        for _attempt in range(8):
            number = self._next_control_value()
            if not trading or not self.search_count([
                ('direction', '=', 'out'),
                ('trading_partner_id', '=', trading.id),
                (field_name, '=', number),
            ]):
                return number
        raise UserError(_("Could not allocate a unique EDI control number for this trading partner."))

    def _next_control_value(self):
        sequence = self.env['ir.sequence'].sudo().search([
            ('code', '=', 'dt.edi.orderful.control'),
        ], limit=1)
        if not sequence:
            self.env.cr.execute("""
                SELECT COALESCE(MAX(value), 0) FROM (
                    SELECT NULLIF(regexp_replace(control_number, '\\D', '', 'g'), '')::bigint AS value
                      FROM dt_edi_message
                     WHERE control_number IS NOT NULL
                    UNION ALL
                    SELECT NULLIF(regexp_replace(group_control_number, '\\D', '', 'g'), '')::bigint
                      FROM dt_edi_message
                     WHERE group_control_number IS NOT NULL
                ) numbers
            """)
            nxt = int(self.env.cr.fetchone()[0] or 0) + 1
            sequence = self.env['ir.sequence'].sudo().create({
                'name': 'EDI transaction control number',
                'code': 'dt.edi.orderful.control',
                'padding': 4,
                'number_next': nxt,
                'company_id': False,
            })
        return str(sequence.next_by_id()).zfill(4)[-9:]

    def _compose_855(self, order, trading):
        errors = []
        po_number = (order.client_order_ref or '').strip()
        if not po_number:
            errors.append(_("The sales order has no customer PO number."))
        elif len(po_number) > 22:
            errors.append(_("The PO number is longer than 22 characters."))
        transaction_set = {
            'beginningSegmentForPurchaseOrderAcknowledgment': [{
                'transactionSetPurposeCode': '00',
                'acknowledgmentTypeCode': trading.ack_type_code or 'AC',
                'purchaseOrderNumber': po_number[:22],
                'date': x12_date(trading.localize(order.date_order)),
                'date1': x12_date(trading.edi_today()),
            }],
        }
        if order.dt_edi_department:
            transaction_set['referenceInformation'] = [{
                'referenceIdentificationQualifier': trading.department_ref_qualifier or 'DP',
                'referenceIdentification': order.dt_edi_department,
            }]
        ship = order.partner_shipping_id or order.partner_id
        transaction_set['N1_loop'] = [
            party_loop('BT', order.partner_id.commercial_partner_id),
            party_loop('ST', ship, trading._ship_to_identification(ship)),
        ]
        lines = order.order_line.filtered(lambda line: not line.display_type and line.product_id)
        if not lines:
            errors.append(_("The sales order has no product lines."))
        loops = []
        for index, line in enumerate(lines, start=1):
            loops.append(self._ack_line(trading, order, line, index, errors))
        transaction_set['PO1_loop'] = loops
        transaction_set['CTT_loop'] = [{
            'transactionTotals': [{'numberOfLineItems': str(len(loops))}],
        }]
        return transaction_set, errors, po_number

    def _ack_line(self, trading, order, line, index, errors):
        case_uom = trading._case_uom_for_sale_line(line)
        pairs = trading._product_id_pairs(line.product_id, case_uom)
        if not pairs:
            errors.append(_(
                "%(product)s has no product identifier for this customer.",
                product=line.product_id.display_name,
            ))
        if not case_uom:
            errors.append(_(
                "%(product)s has no case unit.",
                product=line.product_id.display_name,
            ))
        quantity, price = self._case_qty_price(
            line.product_uom_qty, line.price_unit, line.product_uom_id, case_uom,
        )
        self._note_partial_case(trading, quantity, _("Line %s") % index, errors)
        baseline = {
            'assignedIdentification': line.dt_edi_line_number or str(index),
            'quantity': format_qty(quantity),
            'unitOrBasisForMeasurementCode': trading.case_uom_x12,
            'unitPrice': format_price(price, trading._price_places()),
        }
        apply_product_identifiers(baseline, pairs)
        ack_date = order.dt_edi_requested_ship_date or trading.edi_date(order.commitment_date) or trading.edi_today()
        return {
            'baselineItemData': [baseline],
            'PID_loop': [{
                'productItemDescription': [{
                    'itemDescriptionTypeCode': 'F',
                    'description': (line.name or line.product_id.display_name or '')[:80],
                }],
            }],
            'ACK_loop': [{
                'lineItemAcknowledgment': [{
                    'lineItemStatusCode': trading._line_ack_status(line),
                    'quantity': format_qty(quantity),
                    'unitOrBasisForMeasurementCode': trading.case_uom_x12,
                    'dateTimeQualifier': trading.ack_date_qualifier,
                    'date': x12_date(ack_date),
                }],
            }],
        }

    def _compose_856(self, picking, order, trading, allocate_sscc=True):
        errors = []
        po_number = (order.client_order_ref or '').strip() if order else ''
        if not order:
            errors.append(_("The delivery is not linked to a sales order."))
        elif not po_number:
            errors.append(_("The sales order has no customer PO number."))
        shipment_limit = 12 if trading.asn_structure == 'tare' else 30
        shipment_id = (picking.name or '')[:shipment_limit]
        if not shipment_id:
            errors.append(_("The delivery has no name to use as the shipment id."))
        done = trading.localize(picking.date_done or picking.scheduled_date or fields.Datetime.now())
        transaction_set = {
            'beginningSegmentForShipNotice': [{
                'transactionSetPurposeCode': trading.asn_purpose_code or '00',
                'shipmentIdentification': shipment_id,
                'date': x12_date(done),
                'time': x12_time(done if isinstance(done, datetime) else None),
                'hierarchicalStructureCode': trading._hierarchy_code(),
            }],
        }
        levels = []
        next_id = 1
        shipment = {
            'hierarchicalLevel': [self._hl(next_id, trading.asn_root_parent, 'S')],
        }
        carrier = self._carrier_segment(picking, trading)
        if carrier:
            shipment['carrierDetailsRoutingSequenceTransitTime'] = [carrier]
        shipment['dateTimeReference'] = [{
            'dateTimeQualifier': '011',
            'date': x12_date(done),
        }]
        if trading.send_shipment_dates:
            estimated = trading.localize(picking.scheduled_date or picking.date_done or fields.Datetime.now())
            shipment['dateTimeReference'].append({
                'dateTimeQualifier': '017',
                'date': x12_date(estimated),
            })
        if trading.send_bol_ref:
            bol = re.sub(r'\s+', '', (picking.name or ''))[:20]
            if bol:
                shipment['referenceInformation'] = [{
                    'referenceIdentificationQualifier': 'BM',
                    'referenceIdentification': bol,
                }]
        parties = [party_loop('SF', picking.company_id.partner_id)]
        if order and order.partner_shipping_id:
            parties.append(party_loop(
                'ST',
                order.partner_shipping_id,
                trading._ship_to_identification(order.partner_shipping_id),
            ))
        shipment['N1_loop'] = parties
        levels.append(shipment)
        shipment_hl = next_id
        next_id += 1
        order_level = {
            'hierarchicalLevel': [self._hl(next_id, shipment_hl, 'O')],
            'purchaseOrderReference': [{'purchaseOrderNumber': po_number[:22]}],
        }
        store_ref = self._store_number_ref(order, trading) if order else None
        if store_ref:
            order_level['referenceInformation'] = [store_ref]
        levels.append(order_level)
        order_hl = next_id
        next_id += 1
        items = self._shipment_items(picking, trading, errors)
        if not items:
            errors.append(_("The delivery has no done quantities."))
        if trading.asn_structure == 'tare':
            mark = ''
            if allocate_sscc:
                try:
                    mark = picking.company_id._dt_edi_next_sscc_mark()
                except UserError as err:
                    errors.append(str(err))
            else:
                prefix = (picking.company_id.dt_edi_gs1_prefix or '').strip()
                if not prefix:
                    errors.append(_(
                        "Set the GS1 company prefix on %(company)s before building an SSCC.",
                        company=picking.company_id.display_name,
                    ))
            tare = {
                'hierarchicalLevel': [self._hl(next_id, order_hl, 'T')],
            }
            if mark:
                tare['marksAndNumbersInformation'] = [{
                    'marksAndNumbersQualifier': trading.asn_pack_mark_qualifier or 'GM',
                    'marksAndNumbers': mark,
                }]
            levels.append(tare)
            tare_hl = next_id
            next_id += 1
            for item in items:
                levels.append(self._item_level(trading, item, tare_hl, next_id, errors))
                next_id += 1
        elif trading.asn_structure == 'pack':
            packs = {}
            for item in items:
                packs.setdefault(item['pack_key'], []).append(item)
            for pack_key, pack_items in packs.items():
                levels.append({
                    'hierarchicalLevel': [self._hl(next_id, order_hl, 'P')],
                    'marksAndNumbersInformation': [{
                        'marksAndNumbersQualifier': trading.asn_pack_mark_qualifier or 'GM',
                        'marksAndNumbers': pack_key[:48],
                    }],
                })
                pack_hl = next_id
                next_id += 1
                for item in pack_items:
                    levels.append(self._item_level(trading, item, pack_hl, next_id, errors))
                    next_id += 1
        else:
            for item in items:
                levels.append(self._item_level(trading, item, order_hl, next_id, errors))
                next_id += 1
        transaction_set['HL_loop'] = levels
        transaction_set['transactionTotals'] = [{'numberOfLineItems': str(len(levels))}]
        return transaction_set, errors, po_number

    def _hl(self, identifier, parent, code):
        level = {
            'hierarchicalIDNumber': str(identifier),
            'hierarchicalLevelCode': code,
        }
        if parent not in (False, None, ''):
            level['hierarchicalParentIDNumber'] = str(parent)
        return level

    def _carrier_segment(self, picking, trading):
        scac = (trading.asn_carrier_scac or '').strip()
        if not scac and 'carrier_id' in picking._fields and picking.carrier_id:
            carrier = picking.carrier_id
            scac = (carrier.ref if 'ref' in carrier._fields else '') or ''
        method = (trading.asn_transport_method or '').strip()
        if not scac and not method:
            return None
        segment = {}
        if scac:
            segment['identificationCodeQualifier'] = '2'
            segment['identificationCode'] = scac
        if method:
            segment['transportationMethodTypeCode'] = method
        return segment

    def _shipment_items(self, picking, trading, errors):
        items = []
        moves = picking.move_ids.filtered(lambda move: move.state == 'done' and move.product_id)
        for move in moves:
            case = self._move_case_uom(trading, move)
            lines = move.move_line_ids.filtered(lambda line: line.quantity)
            if trading.include_lot_expiry and lines:
                for move_line in lines:
                    items.append(self._item_from_move_line(move, move_line, case, trading, errors))
            else:
                quantity, _price = self._case_qty_price(move.quantity, 0.0, move.product_uom, case)
                self._note_partial_case(trading, quantity, move.product_id.display_name, errors)
                items.append({
                    'product': move.product_id,
                    'case_uom': case,
                    'qty': quantity,
                    'line_number': self._sale_line_number(move),
                    'lot': False,
                    'dates': [],
                    'pack_key': picking.name or 'SHIPMENT',
                })
        return items

    def _move_case_uom(self, trading, move):
        line = move.sale_line_id[:1] if 'sale_line_id' in move._fields else self.env['sale.order.line']
        if line:
            return trading._case_uom_for_sale_line(line)
        return trading._resolve_case_uom(move.product_id)

    def _item_from_move_line(self, move, move_line, case, trading, errors):
        uom = move_line.product_uom_id or move.product_uom
        quantity, _price = self._case_qty_price(move_line.quantity, 0.0, uom, case)
        label = move.product_id.display_name
        if move_line.lot_id:
            label = "%s lot %s" % (label, move_line.lot_id.name)
        self._note_partial_case(trading, quantity, label, errors)
        self._check_lot_dates(move, move_line, trading, errors)
        pack = move_line.result_package_id
        pack_key = pack.name if pack else (move.picking_id.name or 'SHIPMENT')
        lot = move_line.lot_id
        return {
            'product': move.product_id,
            'case_uom': case,
            'qty': quantity,
            'line_number': self._sale_line_number(move),
            'lot': lot.name if lot else False,
            'dates': self._item_dates(lot, move_line, trading) if trading.include_lot_expiry else [],
            'pack_key': pack_key,
        }

    def _sale_line_number(self, move):
        line = move.sale_line_id[:1] if 'sale_line_id' in move._fields else self.env['sale.order.line']
        if line and line.dt_edi_line_number:
            return line.dt_edi_line_number
        return False

    def _lot_date(self, record, field_name, trading):
        """Read one date field when the installed modules provide it."""
        if not record or field_name not in record._fields:
            return False
        value = record[field_name]
        if not value:
            return False
        return trading.edi_date(value)

    def _item_dates(self, lot, move_line, trading):
        """Return ``(qualifier, date)`` pairs for the partner's 856 date choice.

        ``expiration_date`` and ``use_date`` come from product_expiry when that
        module is installed. ``production_date`` is used only when a module has
        added it. A delivery without those fields still sends the lot name.
        """
        expiration = (
            self._lot_date(lot, 'expiration_date', trading)
            or self._lot_date(move_line, 'expiration_date', trading)
            or self._lot_date(lot, 'use_date', trading)
        )
        production = self._lot_date(lot, 'production_date', trading) or self._lot_date(
            move_line, 'production_date', trading,
        )
        choice = trading.asn_item_date or 'expiration'
        dates = []
        if choice in ('expiration', 'both') and expiration and not self._expiry_is_untrusted(lot, expiration, trading):
            dates.append((trading.expiry_date_qualifier or '511', expiration))
        if choice in ('production', 'both') and production:
            dates.append(('405', production))
        return dates

    def _expiry_is_untrusted(self, lot, expiration, trading):
        """True when the date is within a day of the lot's creation and the policy omits it."""
        if trading.stale_expiry_policy != 'omit' or not lot or not lot.create_date or not expiration:
            return False
        created = fields.Datetime.to_datetime(lot.create_date)
        moment = expiration if isinstance(expiration, datetime) else datetime.combine(expiration, datetime.min.time())
        if moment.tzinfo:
            moment = moment.replace(tzinfo=None)
        return abs(moment - created) <= timedelta(days=1)

    def _check_lot_dates(self, move, move_line, trading, errors):
        lot = move_line.lot_id
        if not lot:
            return
        expiration = self._lot_date(lot, 'expiration_date', trading) or self._lot_date(lot, 'use_date', trading)
        ship = trading.localize(move.picking_id.date_done or move.picking_id.scheduled_date or fields.Datetime.now())
        ship_day = ship.date() if isinstance(ship, datetime) else ship
        if expiration and ship_day and expiration < ship_day:
            text = _(
                "%(product)s lot %(lot)s expires %(expiry)s, before the ship date %(ship)s.",
                product=move.product_id.display_name,
                lot=lot.name,
                expiry=expiration,
                ship=ship_day,
            )
            if trading.expired_lot_policy == 'warn':
                errors.append('Warning: ' + str(text))
            else:
                errors.append(text)
        raw_expiration = False
        if lot and 'expiration_date' in lot._fields:
            raw_expiration = lot.expiration_date
        if raw_expiration and lot.create_date:
            created = fields.Datetime.to_datetime(lot.create_date)
            moment = fields.Datetime.to_datetime(raw_expiration)
            if abs(moment - created) <= timedelta(days=1):
                text = _(
                    "%(product)s lot %(lot)s has an expiration within a day of when the lot was created, so the date is not trusted.",
                    product=move.product_id.display_name,
                    lot=lot.name,
                )
                if trading.stale_expiry_policy == 'omit':
                    errors.append('Warning: ' + str(text))
                else:
                    errors.append(text)

    def _store_number_ref(self, order, trading):
        if not trading.send_store_number_ref or not order or not order.partner_shipping_id:
            return None
        number = trading._outbound_store_number(order.partner_shipping_id)
        if not number:
            return None
        return {
            'referenceIdentificationQualifier': 'IT',
            'referenceIdentification': number,
        }

    def _item_level(self, trading, item, parent, identifier, errors):
        pairs = trading._product_id_pairs(item['product'], item.get('case_uom'))
        if trading.send_primary_product_id_only:
            pairs = pairs[:1]
        if not pairs:
            errors.append(_(
                "%(product)s has no product identifier for this customer.",
                product=item['product'].display_name,
            ))
        identification = {}
        if item['line_number']:
            identification['assignedIdentification'] = item['line_number']
        apply_product_identifiers(identification, pairs)
        level = {
            'hierarchicalLevel': [self._hl(identifier, parent, 'I')],
            'itemIdentification': [identification] if identification else [],
            'itemDetailShipment': [{
                'numberOfUnitsShipped': format_qty(item['qty']),
                'unitOrBasisForMeasurementCode': trading.case_uom_x12,
            }],
        }
        if not level['itemIdentification']:
            del level['itemIdentification']
        # TODO: Loblaw may require lot and best-before in a different segment.
        if trading.include_lot_expiry and item.get('lot'):
            level['referenceInformation'] = [{
                'referenceIdentificationQualifier': trading.lot_ref_qualifier or 'LT',
                'referenceIdentification': item['lot'],
            }]
        item_dates = item.get('dates') or []
        if trading.include_lot_expiry and item_dates:
            level['dateTimeReference'] = [
                {'dateTimeQualifier': qualifier, 'date': x12_date(value)}
                for qualifier, value in item_dates
            ]
        if trading.send_item_detail:
            case = item.get('case_uom')
            pack = '1'
            if case and case.relative_factor:
                pack = str(int(case.relative_factor)) if float(case.relative_factor).is_integer() else format_qty(case.relative_factor)
            level['itemPhysicalDetails'] = [{'pack': pack}]
            level['PID_loop'] = [{
                'productItemDescription': [{
                    'itemDescriptionTypeCode': 'F',
                    'productProcessCharacteristicCode': '08',
                    'description': (item['product'].display_name or '')[:80],
                }],
            }]
        return level

    def _compose_810(self, invoice, orders, trading):
        errors = []
        po_numbers = sorted({(order.client_order_ref or '').strip() for order in orders if order.client_order_ref})
        if len(orders) > 1 and len(po_numbers) > 1:
            errors.append(_(
                "The invoice covers more than one purchase order (%s). TODO: the guide must define a consolidated invoice.",
                ', '.join(po_numbers),
            ))
        po_number = po_numbers[0] if len(po_numbers) == 1 else ''
        if not po_number:
            errors.append(_("The invoice is not linked to a sales order with a customer PO number."))
        invoice_number = invoice.name if invoice.name and invoice.name != '/' else ''
        if not invoice_number:
            errors.append(_("The invoice has no number yet. Post it before building the 810."))
        elif len(invoice_number) > 16:
            errors.append(_("The invoice number is longer than 16 characters. Loblaw's 810 map, page 2, allows 16."))
        big = {
            'date': x12_date(invoice.invoice_date or fields.Date.context_today(invoice)),
            'invoiceNumber': (invoice_number or '')[:16],
            'purchaseOrderNumber': po_number[:22],
            'transactionSetPurposeCode': '00',
        }
        order_for_date = orders[:1]
        if trading.send_po_date and order_for_date and order_for_date.date_order:
            big['date1'] = x12_date(order_for_date.date_order)
        transaction_set = {'beginningSegmentForInvoice': [big]}
        if trading.send_delivery_dtm:
            delivery = self._delivery_date(invoice, order_for_date, trading)
            if delivery:
                transaction_set['dateTimeReference'] = [{
                    'dateTimeQualifier': '002',
                    'date': x12_date(delivery),
                }]
        order = orders[:1]
        references = []
        department = (order.dt_edi_department if order else '') or trading.department_number
        if department:
            references.append({
                'referenceIdentificationQualifier': trading.department_ref_qualifier or 'DP',
                'referenceIdentification': department,
            })
        store_ref = self._store_number_ref(order, trading) if order else None
        if store_ref:
            references.append(store_ref)
        if trading.vendor_number:
            references.append({
                'referenceIdentificationQualifier': trading.vendor_number_qualifier or 'VR',
                'referenceIdentification': trading.vendor_number,
            })
        if references:
            transaction_set['referenceInformation'] = references
        parties = [party_loop('RI', invoice.company_id.partner_id)]
        if invoice.partner_id:
            parties.append(party_loop('BT', invoice.partner_id.commercial_partner_id))
        ship = order.partner_shipping_id if order else self.env['res.partner']
        if ship:
            parties.append(party_loop('ST', ship, trading._ship_to_identification(ship)))
        transaction_set['N1_loop'] = parties
        terms = self._terms_segment(invoice, trading)
        if terms:
            transaction_set['termsOfSaleDeferredTermsOfSale'] = [terms]
        loops = []
        lines = invoice.invoice_line_ids.filtered(
            lambda line: line.product_id and line.display_type not in ('line_section', 'line_note', 'line_subsection')
        )
        if not lines:
            errors.append(_("The invoice has no product lines."))
        for index, line in enumerate(lines, start=1):
            sale_line = line.sale_line_ids[:1]
            case_uom = (
                trading._case_uom_for_sale_line(sale_line)
                if sale_line else trading._resolve_case_uom(line.product_id)
            )
            pairs = trading._product_id_pairs(line.product_id, case_uom)
            if trading.send_primary_product_id_only:
                pairs = pairs[:1]
            if not pairs:
                errors.append(_(
                    "%(product)s has no product identifier for this customer.",
                    product=line.product_id.display_name,
                ))
            quantity, price = self._case_qty_price(line.quantity, line.price_unit, line.product_uom_id, case_uom)
            self._note_partial_case(trading, quantity, line.product_id.display_name, errors)
            places = trading._price_places()
            baseline = {
                'assignedIdentification': (sale_line.dt_edi_line_number if sale_line else '') or str(index),
                'quantityInvoiced': format_qty(quantity),
                'unitOrBasisForMeasurementCode': trading.case_uom_x12,
                'unitPrice': format_price(price, places),
            }
            apply_product_identifiers(baseline, pairs)
            item_loop = {
                'baselineItemDataInvoice': [baseline],
                'PID_loop': [{
                    'productItemDescription': [{
                        'itemDescriptionTypeCode': 'F',
                        'description': (line.name or line.product_id.display_name or '')[:80],
                    }],
                }],
            }
            if trading.send_line_tax:
                line_taxes = self._line_tax_totals(line)
                if line_taxes:
                    item_loop['taxInformation'] = [
                        self._txi(code, amount, trading, summary=False)
                        for code, amount in line_taxes.items()
                    ]
            loops.append(item_loop)
        transaction_set['IT1_loop'] = loops
        amount = invoice.amount_total if trading.invoice_total_source == 'amount_total' else invoice.amount_untaxed
        if trading.tds_amount_mode == 'decimal':
            amount_text = format_price(amount, trading._price_places())
        else:
            rounded = invoice.currency_id.round(amount) if invoice.currency_id else amount
            places = invoice.currency_id.decimal_places if invoice.currency_id else 2
            amount_text = format_implied_decimals(rounded, places)
        transaction_set['totalMonetaryValueSummary'] = [{'amount': amount_text}]
        if trading.include_tax:
            summary = self._invoice_tax_totals(invoice)
            if summary:
                transaction_set['taxInformation'] = [
                    self._txi(code, amount, trading, summary=True)
                    for code, amount in summary.items()
                ]
        transaction_set['transactionTotals'] = [{'numberOfLineItems': str(len(loops))}]
        return transaction_set, errors, po_number

    def _delivery_date(self, invoice, order, trading):
        picking = order.picking_ids.filtered(lambda item: item.state == 'done')[:1] if order else self.env['stock.picking']
        value = False
        if picking:
            value = picking.date_done or picking.scheduled_date
        elif invoice.invoice_date:
            value = invoice.invoice_date
        if not value:
            return False
        return trading.edi_date(value) if trading else value

    def _line_tax_totals(self, line):
        groups = {}
        if not line.tax_ids:
            return groups
        computed = line.tax_ids.compute_all(
            line.price_unit,
            currency=line.currency_id,
            quantity=line.quantity,
            product=line.product_id,
            partner=line.partner_id,
        )
        for detail in computed['taxes']:
            tax = line.tax_ids.browse(detail['id'])
            code = tax._dt_edi_x12_code()
            if not code:
                continue
            groups[code] = groups.get(code, 0.0) + detail['amount']
        return groups

    def _invoice_tax_totals(self, invoice):
        groups = {}
        lines = invoice.invoice_line_ids.filtered(
            lambda line: line.product_id and line.display_type not in ('line_section', 'line_note', 'line_subsection')
        )
        for line in lines:
            for code, amount in self._line_tax_totals(line).items():
                groups[code] = groups.get(code, 0.0) + amount
        return groups

    def _txi(self, code, amount, trading, summary):
        tax = {
            'taxTypeCode': code,
            'monetaryAmount': format_price(amount, trading._price_places()),
            'relationshipCode': 'O' if summary else (trading.tax_line_relationship or 'A'),
        }
        if summary and code in ('BE', 'GS') and trading.gst_hst_number:
            tax['taxIdentificationNumber'] = trading.gst_hst_number.replace(' ', '')
        return tax

    def _terms_segment(self, invoice, trading):
        term = invoice.invoice_payment_term_id
        if not term or not term.line_ids:
            return None
        days = term.line_ids[0].nb_days or 0
        if not days:
            return None
        return {
            'termsTypeCode': trading.terms_type_code or '01',
            'termsBasisDateCode': trading.terms_basis_date_code or '3',
            'termsNetDays': str(days),
            'description': term.name or '',
        }

    def _note_partial_case(self, trading, quantity, label, errors):
        if trading.allow_fractional_cases:
            return
        try:
            number = float(quantity)
        except (TypeError, ValueError):
            return
        if number != number:  # NaN
            return
        if float_compare(number, round(number), precision_digits=4):
            errors.append(_(
                "%(label)s quantity %(qty)s is not a whole number of cases.",
                label=label,
                qty=number,
            ))

    def _case_qty_price(self, quantity, price, uom, case_uom):
        if not case_uom or not uom or uom == case_uom:
            return quantity, price
        case_qty = uom._compute_quantity(quantity, case_uom)
        if not uom.factor:
            return case_qty, price
        case_price = price * (case_uom.factor / uom.factor)
        return case_qty, case_price


def _sscc_from_transaction_set(transaction_set):
    for level in transaction_set.get('HL_loop') or []:
        if not isinstance(level, dict):
            continue
        marks = level.get('marksAndNumbersInformation') or []
        if isinstance(marks, dict):
            marks = [marks]
        for mark in marks:
            if isinstance(mark, dict) and mark.get('marksAndNumbers'):
                return str(mark['marksAndNumbers'])
    return False
