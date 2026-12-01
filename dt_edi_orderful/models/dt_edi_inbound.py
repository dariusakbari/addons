# License OPL-1. See the module manifest license key.
import json

from markupsafe import escape

from odoo import _, fields, models
from odoo.exceptions import UserError
from odoo.tools.float_utils import float_compare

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

_KNOWN_DOCUMENT_TYPES = {'850', '855', '856', '810'}

class DtEdiMessageInbound(models.Model):
    _inherit = 'dt.edi.message'

    def _ingest_inbound_transaction(self, transaction, client):
        orderful_id = str(transaction.get('id') or '').strip()
        if orderful_id:
            existing = self.search([('orderful_transaction_id', '=', orderful_id)], limit=1)
            if existing:
                existing._confirm_retrieval(transaction, client)
                return existing
        code, source_type = describe_document(transaction)
        sender = ''
        if isinstance(transaction.get('sender'), dict):
            sender = str(transaction['sender'].get('isaId') or '').strip()
        trading = self.env['dt.edi.partner']
        if sender:
            trading = trading.search([
                ('orderful_isa_id', '=', sender),
                ('company_id', 'in', [self.env.company.id, False]),
            ], limit=1)
        delivery = transaction.get('delivery') if isinstance(transaction.get('delivery'), dict) else {}
        delivery_href = str(delivery.get('href') or '')
        delivery_id = delivery_href.rstrip('/').split('/')[-1] if '/deliver' in delivery_href else ''
        message = self.sudo().create({
            'direction': 'in',
            'document_type': code if code in _KNOWN_DOCUMENT_TYPES else 'other',
            'source_document_type': source_type or code or False,
            'state': 'received',
            'partner_id': trading.partner_id.id if trading else False,
            'trading_partner_id': trading.id if trading else False,
            'company_id': trading.company_id.id if trading and trading.company_id else self.env.company.id,
            'payload': json.dumps(transaction, indent=2),
            'orderful_transaction_id': orderful_id or False,
            'orderful_delivery_id': delivery_id or False,
            'delivery_state': 'pending',
        })
        if code != '850':
            if source_type or code:
                label = source_type or code
            else:
                label = _("the payload is not an Orderful X12 transaction")
            message._set_error(_(
                "Unsupported type %(label)s. Only inbound 850 purchase orders are imported.",
                label=label,
            ))
        elif not trading:
            message._set_error(_(
                "No trading partner is configured for Orderful sender %(sender)s.",
                sender=sender or _("(missing)"),
            ))
        else:
            message._process_850()
        message._confirm_retrieval(transaction, client)
        return message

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
        try:
            result = client.approve_delivery(transaction)
        except UserError as err:
            self.delivery_state = 'failed'
            self.message_post(body=escape(str(err)))
            return
        if result == 'confirmed':
            self.delivery_state = 'confirmed'
        elif result == 'missing':
            self.delivery_state = 'pending'

    def _process_850(self):
        """Create one draft sales order, or record every mapping error and create nothing."""
        self.ensure_one()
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

        errors = []
        parties = read_parties(transaction_set)
        ship_parties = [party for party in parties if party['entity'] == 'ST']
        ship_to = self.env['res.partner']
        if not ship_parties:
            errors.append(_("The 850 has no ship-to party (N1 ST)."))
        else:
            ship_to = trading._match_ship_to(ship_parties[0])
            if not ship_to:
                shown = ship_parties[0]['code'] or ship_parties[0]['name'] or _("(no identifier)")
                errors.append(_(
                    "Ship-to was not matched using %(method)s for %(code)s (qualifier %(qualifier)s).",
                    method=dict(trading._fields['ship_to_match'].selection).get(trading.ship_to_match),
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
        for index, loop in enumerate(loops if isinstance(loops, list) else [], start=1):
            baseline = first_dict(loop.get('baselineItemData'))
            line_errors = []
            uom_code = str(baseline.get('unitOrBasisForMeasurementCode') or '')
            if uom_code.upper() != (trading.case_uom_x12 or '').upper():
                line_errors.append(_(
                    "Line %(line)s: the quantity unit is %(got)s. This customer is configured for cases (%(expected)s).",
                    line=index,
                    got=uom_code or _("(blank)"),
                    expected=trading.case_uom_x12,
                ))
            try:
                quantity = float(baseline.get('quantity'))
            except (TypeError, ValueError):
                quantity = 0.0
                line_errors.append(_("Line %s: the quantity is not a number.") % index)
            if quantity <= 0:
                line_errors.append(_("Line %s: the quantity must be greater than zero.") % index)
            elif not trading.allow_fractional_cases and float_compare(quantity, round(quantity), precision_digits=4):
                line_errors.append(_(
                    "Line %(line)s: quantity %(qty)s is not a whole number of cases.",
                    line=index,
                    qty=quantity,
                ))
            try:
                price = float(baseline.get('unitPrice'))
            except (TypeError, ValueError):
                price = 0.0
                line_errors.append(_("Line %s: the unit price is not a number.") % index)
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
        order = self.env['sale.order'].create({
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
