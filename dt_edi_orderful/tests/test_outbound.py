# License OPL-1. See the module manifest license key.
import json

from odoo.exceptions import UserError

from odoo.addons.dt_edi_orderful.tests.common import OrderfulCase


class TestOutbound(OrderfulCase):
    def _payload(self, message):
        return json.loads(message.payload)

    def _transaction_set(self, message):
        return self._payload(message)['message']['transactionSets'][0]

    def test_855_856_and_810_payloads(self):
        order = self._draft_order()
        order.action_confirm()
        message_855 = self.env['dt.edi.message'].search([
            ('sale_order_id', '=', order.id),
            ('document_type', '=', '855'),
        ])
        self.assertEqual(len(message_855), 1)
        self.assertEqual(message_855.state, 'ready')
        body = self._payload(message_855)
        self.assertEqual(body['type']['name'], '855_PURCHASE_ORDER_ACKNOWLEDGMENT')
        self.assertEqual(body['stream'], 'test')
        self.assertEqual(body['sender']['isaId'], 'MAPLECASE')
        self.assertEqual(body['receiver']['isaId'], 'NORTHWIND')
        transaction_set = body['message']['transactionSets'][0]
        bak = transaction_set['beginningSegmentForPurchaseOrderAcknowledgment'][0]
        self.assertEqual(bak['purchaseOrderNumber'], 'NW-PO-2002')
        self.assertEqual(bak['acknowledgmentTypeCode'], 'AC')
        baseline = transaction_set['PO1_loop'][0]['baselineItemData'][0]
        self.assertEqual(baseline['quantity'], '10')
        self.assertEqual(baseline['unitOrBasisForMeasurementCode'], 'CA')
        self.assertEqual(baseline['productServiceIDQualifier'], 'BP')
        self.assertEqual(baseline['productServiceID'], 'NW-GRAN-12')
        ack = transaction_set['PO1_loop'][0]['ACK_loop'][0]['lineItemAcknowledgment'][0]
        self.assertEqual(ack['lineItemStatusCode'], 'IA')
        self.assertEqual(
            transaction_set['transactionSetHeader'][0]['transactionSetControlNumber'],
            transaction_set['transactionSetTrailer'][0]['transactionSetControlNumber'],
        )
        self.env['dt.edi.message']._queue_855(order)
        self.assertEqual(self.env['dt.edi.message'].search_count([
            ('sale_order_id', '=', order.id),
            ('document_type', '=', '855'),
        ]), 1)

        picking = order.picking_ids
        self.assertTrue(picking)
        for move in picking.move_ids:
            move.quantity = move.product_uom_qty
            move.picked = True
        picking.with_context(skip_backorder=True).button_validate()
        self.assertEqual(picking.state, 'done')
        message_856 = self.env['dt.edi.message'].search([
            ('picking_id', '=', picking.id),
            ('document_type', '=', '856'),
        ])
        self.assertEqual(message_856.state, 'ready')
        asn = self._transaction_set(message_856)
        self.assertEqual(asn['beginningSegmentForShipNotice'][0]['hierarchicalStructureCode'], '0004')
        codes = [level['hierarchicalLevel'][0]['hierarchicalLevelCode'] for level in asn['HL_loop']]
        self.assertEqual(codes, ['S', 'O', 'I'])
        self.assertNotIn('referenceInformation', asn['HL_loop'][-1])
        item = asn['HL_loop'][-1]['itemDetailShipment'][0]
        self.assertEqual(item['unitOrBasisForMeasurementCode'], 'CA')
        self.assertEqual(
            asn['HL_loop'][1]['purchaseOrderReference'][0]['purchaseOrderNumber'],
            'NW-PO-2002',
        )

        self.trading.asn_structure = 'pack'
        self.trading.include_lot_expiry = True
        message_856.action_rebuild()
        asn = self._transaction_set(message_856)
        codes = [level['hierarchicalLevel'][0]['hierarchicalLevelCode'] for level in asn['HL_loop']]
        self.assertEqual(codes[0:3], ['S', 'O', 'P'])
        self.assertIn('I', codes)
        self.assertEqual(asn['beginningSegmentForShipNotice'][0]['hierarchicalStructureCode'], '0001')
        self.assertNotIn('referenceInformation', asn['HL_loop'][-1])

        invoice = order._create_invoices()
        invoice.action_post()
        message_810 = self.env['dt.edi.message'].search([
            ('invoice_id', '=', invoice.id),
            ('document_type', '=', '810'),
        ])
        self.assertEqual(message_810.state, 'ready', message_810.error_text)
        invoice_set = self._transaction_set(message_810)
        big = invoice_set['beginningSegmentForInvoice'][0]
        self.assertEqual(big['purchaseOrderNumber'], 'NW-PO-2002')
        self.assertEqual(big['invoiceNumber'], invoice.name)
        line = invoice_set['IT1_loop'][0]['baselineItemDataInvoice'][0]
        self.assertEqual(line['unitOrBasisForMeasurementCode'], 'CA')
        self.assertEqual(line['productServiceID'], 'NW-GRAN-12')
        self.assertNotIn('.', invoice_set['totalMonetaryValueSummary'][0]['amount'])

    def test_mode_blocks_send_and_resend_is_idempotent(self):
        order = self._draft_order('NW-PO-3003')
        order.action_confirm()
        message = self.env['dt.edi.message'].search([
            ('sale_order_id', '=', order.id),
            ('document_type', '=', '855'),
        ])
        calls = []

        def http(self, method, url, headers, body):
            calls.append((method, url))
            return 201, json.dumps({'id': 'txn-100'})

        with self.assertRaises(UserError) as caught:
            message.with_user(self.edi_user).action_send()
        self.assertIn('Test mode', str(caught.exception))
        self.assertEqual(message.state, 'ready')
        self.assertFalse(calls)

        self.env['ir.config_parameter'].sudo().set_param('dt_edi_orderful.test_mode', 'False')
        with self._http(http):
            self._allow(message.with_user(self.edi_user)).action_send()
            self._allow(message.with_user(self.edi_user)).action_send()
        self.assertEqual(message.state, 'sent')
        self.assertEqual(message.orderful_transaction_id, 'txn-100')
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0][1].endswith('/v3/transactions'))
        self.env['ir.config_parameter'].sudo().set_param('dt_edi_orderful.test_mode', 'True')

    def test_disabled_document_is_not_built(self):
        self.trading.enable_855 = False
        order = self._draft_order('NW-PO-4004')
        order.action_confirm()
        self.assertFalse(self.env['dt.edi.message'].search([
            ('sale_order_id', '=', order.id),
            ('document_type', '=', '855'),
        ]))
        self.trading.enable_855 = True
