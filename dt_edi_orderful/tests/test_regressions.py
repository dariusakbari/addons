# License OPL-1. See the module manifest license key.
import json
from datetime import datetime

from odoo.exceptions import UserError
from odoo.fields import Command

from odoo.addons.dt_edi_orderful.services.client import OrderfulClient
from odoo.addons.dt_edi_orderful.tests.common import OrderfulCase
from odoo.addons.dt_edi_orderful.tools.gtin import gs1_check_digit, upc_a_to_gtin14
from odoo.addons.dt_edi_orderful.tools.x12json import apply_product_identifiers


def _upc(body):
    return body + gs1_check_digit(body)


def _identifier(segment, qualifier):
    if segment.get('productServiceIDQualifier') == qualifier:
        return segment.get('productServiceID')
    index = 1
    while index <= 8:
        if segment.get(f'productServiceIDQualifier{index}') == qualifier:
            return segment.get(f'productServiceID{index}')
        if not segment.get(f'productServiceIDQualifier{index}') and not segment.get(f'productServiceID{index}'):
            break
        index += 1
    return None


class TestRegressions(OrderfulCase):
    def _make_case_product(self, name, upc_body, each_price, case_uom, buyer_code, buyer_case=None):
        upc = _upc(upc_body)
        gtin = upc_a_to_gtin14(upc, '1')
        product = self.env['product.product'].create({
            'name': name,
            'type': 'consu',
            'is_storable': True,
            'list_price': each_price,
            'barcode': upc,
            'invoice_policy': 'order',
            'uom_ids': [Command.link(case_uom.id)],
            'taxes_id': [Command.clear()],
        })
        self.env['product.uom'].create({
            'product_id': product.id,
            'uom_id': case_uom.id,
            'barcode': gtin,
        })
        self.env['dt.edi.buyer.code'].create({
            'partner_id': self.customer.id,
            'product_id': product.id,
            'code': buyer_code,
            'case_uom_id': buyer_case.id if buyer_case else False,
        })
        self.env['stock.quant']._update_available_quantity(product, self.warehouse.lot_stock_id, 500)
        return product, gtin

    def _import_850(self, po_number, lines, orderful_id):
        payload = {
            'id': orderful_id,
            'type': {'name': '850_PURCHASE_ORDER'},
            'message': {
                'transactionSets': [{
                    'transactionSetHeader': [{
                        'transactionSetIdentifierCode': '850',
                        'transactionSetControlNumber': '0001',
                    }],
                    'beginningSegmentForPurchaseOrder': [{
                        'transactionSetPurposeCode': '00',
                        'purchaseOrderTypeCode': 'SA',
                        'purchaseOrderNumber': po_number,
                        'date': '20260302',
                    }],
                    'N1_loop': [{
                        'partyIdentification': [{
                            'entityIdentifierCode': 'ST',
                            'name': 'Northwind Store 0142',
                            'identificationCodeQualifier': '92',
                            'identificationCode': '0142',
                        }],
                    }],
                    'PO1_loop': lines,
                }],
            },
        }
        message = self.env['dt.edi.message'].create({
            'direction': 'in',
            'document_type': '850',
            'state': 'received',
            'trading_partner_id': self.trading.id,
            'partner_id': self.customer.id,
            'payload': json.dumps(payload),
            'orderful_transaction_id': orderful_id,
        })
        message._process_850()
        return message

    def _po_line(self, number, quantity, price, pairs):
        baseline = {
            'assignedIdentification': str(number),
            'quantity': str(quantity),
            'unitOrBasisForMeasurementCode': 'CA',
            'unitPrice': f'{price:.2f}',
        }
        apply_product_identifiers(baseline, pairs)
        return {'baselineItemData': [baseline]}

    def test_case_unit_follows_the_product_and_the_buyer_code(self):
        """B-1: several case sizes. The partner case unit is only a fallback."""
        unit = self.env.ref('uom.product_uom_unit')
        case8 = self.env['uom.uom'].create({
            'name': 'Case of 8',
            'relative_uom_id': unit.id,
            'relative_factor': 8.0,
        })
        case15 = self.env['uom.uom'].create({
            'name': 'Case of 15',
            'relative_uom_id': unit.id,
            'relative_factor': 15.0,
        })
        plain = self.env['product.product'].create({'name': 'Unpackaged', 'list_price': 1.0})
        self.assertEqual(self.trading._resolve_case_uom(plain), self.case)

        salsa, gtin8 = self._make_case_product('Fire Salsa', '11111111111', 4.0, case8, 'ART-SALSA')
        self.env['product.uom'].create({
            'product_id': salsa.id,
            'uom_id': case15.id,
            'barcode': upc_a_to_gtin14(_upc('22222222222'), '1'),
        })
        salsa.uom_ids = [Command.link(case15.id)]
        gtin15 = self.env['product.uom'].search([
            ('product_id', '=', salsa.id),
            ('uom_id', '=', case15.id),
        ]).barcode
        self.env['dt.edi.buyer.code'].search([
            ('partner_id', '=', self.customer.id),
            ('product_id', '=', salsa.id),
        ]).case_uom_id = case15

        message = self._import_850('NW-PO-CASES', [
            self._po_line(1, 2, 32.0, [('UK', gtin8)]),
            self._po_line(2, 4, 60.0, [('BP', 'ART-SALSA')]),
        ], 'cases-1')
        self.assertEqual(message.state, 'done', message.error_text)
        order = message.sale_order_id
        by_number = {line.dt_edi_line_number: line for line in order.order_line}
        self.assertEqual(by_number['1'].product_uom_id, case8)
        self.assertEqual(by_number['1'].product_uom_qty, 2)
        self.assertAlmostEqual(by_number['1'].price_unit, 32.0, places=2)
        self.assertEqual(by_number['2'].product_uom_id, case15)
        self.assertEqual(by_number['2'].product_uom_qty, 4)
        self.assertAlmostEqual(by_number['2'].price_unit, 60.0, places=2)
        self.assertNotEqual(by_number['1'].product_uom_id, self.case)
        self.assertNotEqual(by_number['2'].product_uom_id, self.case)

        order.action_confirm()
        ack = json.loads(self.env['dt.edi.message'].search([
            ('sale_order_id', '=', order.id),
            ('document_type', '=', '855'),
        ]).payload)
        lines = ack['message']['transactionSets'][0]['PO1_loop']
        by_id = {item['baselineItemData'][0]['assignedIdentification']: item['baselineItemData'][0] for item in lines}
        self.assertEqual(by_id['1']['quantity'], '2')
        self.assertEqual(by_id['1']['unitPrice'], '32.00')
        self.assertEqual(_identifier(by_id['1'], 'UK'), gtin8)
        self.assertEqual(by_id['2']['quantity'], '4')
        self.assertEqual(by_id['2']['unitPrice'], '60.00')
        self.assertEqual(_identifier(by_id['2'], 'UK'), gtin15)

        picking = order.picking_ids
        for move in picking.move_ids:
            move.quantity = move.product_uom_qty
            move.picked = True
        picking.with_context(skip_backorder=True).button_validate()
        asn = json.loads(self.env['dt.edi.message'].search([
            ('picking_id', '=', picking.id),
            ('document_type', '=', '856'),
        ]).payload)
        shipped = {}
        for level in asn['message']['transactionSets'][0]['HL_loop']:
            if level['hierarchicalLevel'][0]['hierarchicalLevelCode'] != 'I':
                continue
            detail = level['itemDetailShipment'][0]
            shipped[_identifier(level['itemIdentification'][0], 'UK')] = detail['numberOfUnitsShipped']
        self.assertEqual(shipped[gtin8], '2')
        self.assertEqual(shipped[gtin15], '4')

        invoice = order._create_invoices()
        invoice.action_post()
        bill = json.loads(self.env['dt.edi.message'].search([
            ('invoice_id', '=', invoice.id),
            ('document_type', '=', '810'),
        ]).payload)
        billed = {}
        for loop in bill['message']['transactionSets'][0]['IT1_loop']:
            item = loop['baselineItemDataInvoice'][0]
            billed[_identifier(item, 'UK')] = (item['quantityInvoiced'], item['unitPrice'])
        self.assertEqual(billed[gtin8], ('2', '32.00'))
        self.assertEqual(billed[gtin15], ('4', '60.00'))

    def test_invalid_upc_is_a_user_error_and_batch_skips_it(self):
        """B-2: a short barcode names the product; a batch keeps the good rows."""
        short = self.env['product.product'].create({
            'name': 'Short Bar Salsa',
            'barcode': '12345678',
            'uom_ids': [Command.link(self.case.id)],
        })
        with self.assertRaises(UserError) as caught:
            short.product_tmpl_id.action_set_case_gtin_from_upc()
        self.assertIn('Short Bar Salsa', str(caught.exception))
        self.assertFalse(self.env['product.uom'].search([('product_id', '=', short.id)]))

        valid_upc = _upc('33333333333')
        good = self.env['product.product'].create({
            'name': 'Good Bar Salsa',
            'barcode': valid_upc,
            'uom_ids': [Command.link(self.case.id)],
        })
        result = (good.product_tmpl_id | short.product_tmpl_id).action_set_case_gtin_from_upc()
        barcode = self.env['product.uom'].search([
            ('product_id', '=', good.id),
            ('uom_id', '=', self.case.id),
        ])
        self.assertEqual(barcode.barcode, upc_a_to_gtin14(valid_upc, '1'))
        self.assertFalse(self.env['product.uom'].search([('product_id', '=', short.id)]))
        self.assertIn('Short Bar Salsa', result['params']['message'])

    def test_edi_dates_use_the_partner_timezone(self):
        """B-3: 00:30 UTC is still the previous evening in Toronto."""
        self.trading.edi_timezone = 'America/Toronto'
        order = self._draft_order('NW-PO-TZ')
        order.action_confirm()
        # Confirmation stamps date_order with "now". Put a UTC instant that is
        # still the previous evening in Toronto, then rebuild.
        order.date_order = datetime(2026, 3, 2, 0, 30, 0)
        acknowledgement = self.env['dt.edi.message'].search([
            ('sale_order_id', '=', order.id),
            ('document_type', '=', '855'),
        ])
        acknowledgement.action_rebuild()
        ack = json.loads(acknowledgement.payload)
        bak = ack['message']['transactionSets'][0]['beginningSegmentForPurchaseOrderAcknowledgment'][0]
        self.assertEqual(bak['date'], '20260301')

        picking = order.picking_ids
        for move in picking.move_ids:
            move.quantity = move.product_uom_qty
            move.picked = True
        picking.with_context(skip_backorder=True).button_validate()
        picking.date_done = datetime(2026, 3, 2, 0, 30, 0)
        notice = self.env['dt.edi.message'].search([
            ('picking_id', '=', picking.id),
            ('document_type', '=', '856'),
        ])
        notice.action_rebuild()
        bsn = json.loads(notice.payload)['message']['transactionSets'][0]['beginningSegmentForShipNotice'][0]
        self.assertEqual(bsn['date'], '20260301')
        self.assertEqual(bsn['time'], '1930')

        self.trading.edi_timezone = False
        self.env.company.partner_id.tz = 'America/Toronto'
        notice.action_rebuild()
        bsn = json.loads(notice.payload)['message']['transactionSets'][0]['beginningSegmentForShipNotice'][0]
        self.assertEqual(bsn['date'], '20260301')
        self.assertEqual(bsn['time'], '1930')

    def test_edi_gln_label_does_not_match_accounting_gln(self):
        """B-4: the module label must not be the same string as Odoo's GLN."""
        edi_gln = self.env['res.partner']._fields['dt_edi_gln']
        self.assertEqual(edi_gln.string, 'EDI GLN')
        accounting = self.env['res.partner']._fields.get('global_location_number')
        if accounting:
            self.assertNotEqual(edi_gln.string, accounting.string)
            self.store.global_location_number = '1098765432108'
            self.trading.ship_to_match = 'gln'
            self.trading.ship_to_id_qualifier = 'UL'
            matched, ambiguous = self.trading._match_ship_to({
                'entity': 'ST',
                'qualifier': 'UL',
                'code': '1098765432108',
                'name': 'Store',
            })
            self.assertFalse(ambiguous)
            self.assertEqual(matched, self.store)

    def test_fractional_case_quantity_is_a_line_error(self):
        """B-5: 2.5 cases is rejected unless the partner allows fractions."""
        message = self._import_850('NW-PO-HALF', [
            self._po_line(1, 2.5, 24.0, [('BP', 'NW-GRAN-12')]),
        ], 'half-1')
        self.assertEqual(message.state, 'error')
        self.assertIn('not a whole number of cases', message.error_text)
        self.assertFalse(message.sale_order_id)

        self.trading.allow_fractional_cases = True
        allowed = self._import_850('NW-PO-HALF-OK', [
            self._po_line(1, 2.5, 24.0, [('BP', 'NW-GRAN-12')]),
        ], 'half-2')
        self.assertEqual(allowed.state, 'done', allowed.error_text)
        self.assertEqual(allowed.sale_order_id.order_line.product_uom_qty, 2.5)

    def test_non_850_is_stored_as_its_own_type(self):
        """B-6: a 997 and a non-X12 payload are not recorded as an 850."""
        client = OrderfulClient(self.env)
        functional = {
            'id': '997-1',
            'sender': {'isaId': 'NORTHWIND'},
            'type': {'name': '997_FUNCTIONAL_ACKNOWLEDGMENT'},
            'message': {'transactionSets': [{
                'transactionSetHeader': [{
                    'transactionSetIdentifierCode': '997',
                    'transactionSetControlNumber': '0001',
                }],
            }]},
        }
        message = self.env['dt.edi.message']._ingest_inbound_transaction(functional, client)
        self.assertEqual(message.document_type, 'other')
        self.assertEqual(message.source_document_type, '997_FUNCTIONAL_ACKNOWLEDGMENT')
        self.assertIn('Unsupported type', message.error_text)
        self.assertIn('997_FUNCTIONAL_ACKNOWLEDGMENT', message.error_text)
        self.assertFalse(message.sale_order_id)

        other = {
            'id': 'not-x12',
            'sender': {'isaId': 'NORTHWIND'},
            'message': {'hello': 'world'},
        }
        plain = self.env['dt.edi.message']._ingest_inbound_transaction(other, client)
        self.assertEqual(plain.document_type, 'other')
        self.assertIn('Unsupported document', plain.error_text)
        self.assertIn('not an Orderful X12 transaction', plain.error_text)
        self.assertNotIn('Unsupported type the payload', plain.error_text)
        self.assertFalse(self.env['sale.order'].search([('origin', 'ilike', 'not-x12')]))

    def test_unit_prices_keep_a_fixed_number_of_decimals(self):
        """B-7: 16.8 and 34 are both written with the partner's price decimals."""
        order = self._draft_order('NW-PO-MONEY', qty=1)
        order.order_line.price_unit = 16.8
        self.env['sale.order.line'].create({
            'order_id': order.id,
            'product_id': self.oats.id,
            'product_uom_qty': 1,
            'product_uom_id': self.case.id,
            'price_unit': 34,
            'dt_edi_line_number': '2',
        })
        order.action_confirm()
        message = self.env['dt.edi.message'].search([
            ('sale_order_id', '=', order.id),
            ('document_type', '=', '855'),
        ])

        def prices(payload):
            found = {}
            for line in json.loads(payload)['message']['transactionSets'][0]['PO1_loop']:
                item = line['baselineItemData'][0]
                found[item['assignedIdentification']] = item['unitPrice']
            return found

        self.assertEqual(prices(message.payload), {'1': '16.80', '2': '34.00'})
        self.trading.price_decimal_places = 3
        message.action_rebuild()
        self.assertEqual(prices(message.payload), {'1': '16.800', '2': '34.000'})
