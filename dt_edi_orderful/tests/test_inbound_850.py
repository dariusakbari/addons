# License OPL-1. See the module manifest license key.
import json
from copy import deepcopy

from odoo.fields import Command

from odoo.addons.dt_edi_orderful.tests.common import OrderfulCase, load_fixture


class TestInbound850(OrderfulCase):
    def test_fetch_creates_a_draft_sales_order(self):
        calls = []

        def http(self, method, url, headers, body):
            calls.append(method)
            self_fixture = load_fixture()
            return 200, json.dumps([self_fixture])

        with self._http(http):
            self._allow()['dt.edi.message'].cron_fetch_inbound_850()

        self.assertEqual(calls, ['GET'])
        message = self.env['dt.edi.message'].search([('po_number', '=', 'NW-PO-1001')])
        self.assertEqual(len(message), 1)
        self.assertEqual(message.state, 'done')
        self.assertEqual(message.direction, 'in')
        self.assertEqual(message.delivery_state, 'skipped_test_mode')
        order = message.sale_order_id
        self.assertEqual(order.state, 'draft')
        self.assertEqual(order.partner_id, self.customer)
        self.assertEqual(order.partner_shipping_id, self.store)
        self.assertEqual(order.client_order_ref, 'NW-PO-1001')
        self.assertEqual(str(order.dt_edi_requested_delivery_date), '2026-03-12')
        self.assertEqual(str(order.dt_edi_requested_ship_date), '2026-03-08')
        self.assertEqual(order.dt_edi_department, '14')
        self.assertEqual(len(order.order_line), 2)
        by_product = {line.product_id: line for line in order.order_line}
        self.assertEqual(by_product[self.granola].product_uom_id, self.case)
        self.assertEqual(by_product[self.granola].product_uom_qty, 10)
        self.assertEqual(by_product[self.granola].dt_edi_line_number, '1')
        self.assertEqual(by_product[self.oats].product_uom_qty, 6)
        self.assertAlmostEqual(by_product[self.granola].price_unit, 24.0, places=2)
        self.assertAlmostEqual(by_product[self.oats].price_unit, 18.0, places=2)

    def test_unmatched_product_does_not_create_an_order(self):
        payload = deepcopy(load_fixture())
        payload['id'] = '9000002'
        payload['message']['transactionSets'][0]['beginningSegmentForPurchaseOrder'][0]['purchaseOrderNumber'] = 'NW-PO-404'
        payload['message']['transactionSets'][0]['PO1_loop'][0]['baselineItemData'][0]['productServiceID'] = 'MISSING'
        payload['message']['transactionSets'][0]['PO1_loop'][0]['baselineItemData'][0]['productServiceID1'] = '000000000000'
        payload['message']['transactionSets'][0]['PO1_loop'][0]['baselineItemData'][0]['productServiceID2'] = '00000000000000'
        message = self.env['dt.edi.message'].create({
            'direction': 'in',
            'document_type': '850',
            'state': 'received',
            'trading_partner_id': self.trading.id,
            'partner_id': self.customer.id,
            'payload': json.dumps(payload),
            'orderful_transaction_id': '9000002',
        })
        message._process_850()
        self.assertEqual(message.state, 'error')
        self.assertFalse(message.sale_order_id)
        self.assertIn('MISSING', message.error_text)
        self.assertFalse(self.env['sale.order'].search([('client_order_ref', '=', 'NW-PO-404')]))

    def test_duplicate_po_is_not_imported_twice(self):
        def http(self, method, url, headers, body):
            return 200, json.dumps([load_fixture()])

        with self._http(http):
            self._allow()['dt.edi.message'].cron_fetch_inbound_850()
            self._allow()['dt.edi.message'].cron_fetch_inbound_850()
        self.assertEqual(self.env['sale.order'].search_count([('client_order_ref', '=', 'NW-PO-1001')]), 1)

        duplicate = deepcopy(load_fixture())
        duplicate['id'] = '9000003'
        message = self.env['dt.edi.message'].create({
            'direction': 'in',
            'document_type': '850',
            'state': 'received',
            'trading_partner_id': self.trading.id,
            'partner_id': self.customer.id,
            'payload': json.dumps(duplicate),
            'orderful_transaction_id': '9000003',
        })
        message._process_850()
        self.assertEqual(message.state, 'error')
        self.assertIn('Duplicate purchase order', message.error_text)
        self.assertEqual(self.env['sale.order'].search_count([('client_order_ref', '=', 'NW-PO-1001')]), 1)

    def test_price_mismatch_is_reported(self):
        payload = deepcopy(load_fixture())
        payload['id'] = '9000004'
        payload['message']['transactionSets'][0]['beginningSegmentForPurchaseOrder'][0]['purchaseOrderNumber'] = 'NW-PO-PRICE'
        payload['message']['transactionSets'][0]['PO1_loop'][0]['baselineItemData'][0]['unitPrice'] = '99.00'
        message = self.env['dt.edi.message'].create({
            'direction': 'in',
            'document_type': '850',
            'state': 'received',
            'trading_partner_id': self.trading.id,
            'partner_id': self.customer.id,
            'payload': json.dumps(payload),
            'orderful_transaction_id': '9000004',
        })
        message._process_850()
        self.assertEqual(message.state, 'error')
        self.assertIn('does not match', message.error_text)
        self.assertFalse(message.sale_order_id)

    def test_case_gtin_button_uses_the_packaging_unit(self):
        product = self.env['product.product'].create({
            'name': 'Button Granola',
            'barcode': '123456789012',
            'uom_ids': [Command.link(self.case.id)],
        })
        product.product_tmpl_id.action_set_case_gtin_from_upc()
        barcode = self.env['product.uom'].search([
            ('product_id', '=', product.id),
            ('uom_id', '=', self.case.id),
        ])
        self.assertEqual(barcode.barcode, '10123456789019')
