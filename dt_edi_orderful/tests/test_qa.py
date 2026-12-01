# License OPL-1. See the module manifest license key.
import json
import socket
from unittest.mock import patch
from urllib import error as urlerror

from odoo.exceptions import AccessError, UserError, ValidationError

from odoo.addons.dt_edi_orderful.hooks import uninstall_hook
from odoo.addons.dt_edi_orderful.services.client import OrderfulClient
from odoo.addons.dt_edi_orderful.tests.common import OrderfulCase


class TestQaReview(OrderfulCase):
    def test_cron_fetch_is_not_callable_by_a_sales_user(self):
        with self.assertRaises(AccessError):
            self.env['dt.edi.message'].with_user(self.sales_user).cron_fetch_inbound_850()

        def http(self, method, url, headers, body):
            return 200, '[]'

        with self._http(http):
            self.env['dt.edi.message'].with_user(self.edi_user).with_context(
                dt_edi_allow_http=True,
            ).cron_fetch_inbound_850()

    def test_timeout_keeps_the_message_and_blocks_a_blind_resend(self):
        self.env['ir.config_parameter'].sudo().set_param('dt_edi_orderful.auto_send', 'True')
        self.env['ir.config_parameter'].sudo().set_param('dt_edi_orderful.test_mode', 'False')

        def timeout(self, method, url, headers, body):
            raise socket.timeout('timed out')

        order = self._draft_order('NW-PO-TIMEOUT').with_context(dt_edi_allow_http=True)
        order.action_confirm()
        message = self.env['dt.edi.message'].search([
            ('sale_order_id', '=', order.id),
            ('document_type', '=', '855'),
        ])
        with self._http(timeout):
            message.with_context(dt_edi_allow_http=True).action_send()
        message = self.env['dt.edi.message'].search([
            ('sale_order_id', '=', order.id),
            ('document_type', '=', '855'),
        ])
        self.assertTrue(message.exists())
        self.assertEqual(order.state, 'sale')
        self.assertEqual(message.state, 'unknown')
        self.assertIn('timed out', message.error_text)

        calls = []

        def again(self, method, url, headers, body):
            calls.append(method)
            return 201, json.dumps({'id': 'txn-force'})

        with self._http(again):
            with self.assertRaises(UserError):
                message.with_context(dt_edi_allow_http=True).action_send()
            self.assertFalse(calls)
            message.with_context(dt_edi_allow_http=True).action_force_resend()
        self.assertEqual(calls, ['POST'])
        self.assertEqual(message.state, 'sent')
        self.assertEqual(message.orderful_transaction_id, 'txn-force')
        self.assertTrue(any('Force resend confirmed' in (note.body or '') for note in message.message_ids))
        with self.assertRaises(UserError):
            message.write({'state': 'ready'})

    def test_connection_refused_is_a_retryable_error(self):
        self.env['ir.config_parameter'].sudo().set_param('dt_edi_orderful.test_mode', 'False')
        order = self._draft_order('NW-PO-REFUSED')
        order.action_confirm()
        message = self.env['dt.edi.message'].search([
            ('sale_order_id', '=', order.id),
            ('document_type', '=', '855'),
        ])

        def refused(self, method, url, headers, body):
            raise urlerror.URLError(ConnectionRefusedError('connection refused'))

        with self._http(refused):
            result = message.with_context(dt_edi_allow_http=True).action_send()
        self.assertEqual(result['params']['type'], 'danger')
        self.assertIn('Could not reach Orderful', result['params']['message'])
        message.invalidate_recordset()
        self.assertTrue(message.exists())
        self.assertEqual(message.state, 'error')
        self.assertIn('Could not reach Orderful', message.error_text)

        self.env['ir.config_parameter'].sudo().set_param('dt_edi_orderful.auto_send', 'True')
        calls = []

        def refused_again(self, method, url, headers, body):
            calls.append(method)
            raise urlerror.URLError(ConnectionRefusedError('connection refused'))

        with self._http(refused_again):
            auto = self._draft_order('NW-PO-REFUSED-AUTO').with_context(dt_edi_allow_http=True)
            auto.action_confirm()
        auto_message = self.env['dt.edi.message'].search([
            ('sale_order_id', '=', auto.id),
            ('document_type', '=', '855'),
        ])
        self.assertEqual(auto.state, 'sale')
        self.assertTrue(auto_message.exists())
        self.assertEqual(auto_message.state, 'ready')
        self.assertFalse(calls)
        self.assertTrue(self.env.cr.postcommit)

    def test_mapping_exception_keeps_the_raw_transaction(self):
        def explode(self):
            raise RuntimeError('map exploded')

        payload = {
            'id': 'boom-1',
            'sender': {'isaId': 'NORTHWIND'},
            'type': {'name': '850_PURCHASE_ORDER'},
            'message': {'transactionSets': [{
                'transactionSetHeader': [{
                    'transactionSetIdentifierCode': '850',
                    'transactionSetControlNumber': '0009',
                }],
            }]},
            'delivery': {'approve': {'href': 'https://api.orderful.com/v3/deliveries/boom-1/approve'}},
        }
        with patch(
            'odoo.addons.dt_edi_orderful.models.dt_edi_inbound.DtEdiMessageInbound._process_850',
            explode,
        ):
            message = self.env['dt.edi.message']._ingest_inbound_transaction(
                payload, OrderfulClient(self.env),
            )
        self.assertTrue(message.exists())
        self.assertEqual(message.state, 'error')
        self.assertIn('map exploded', message.error_text)
        self.assertIn('850', message.payload)
        # Stored, so retrieval is confirmed. Test mode skips the POST itself.
        self.assertEqual(message.delivery_state, 'skipped_test_mode')
        self.assertFalse(message.sale_order_id)

    def test_malformed_numbers_and_nul_are_message_errors(self):
        nan = self._import_bad_line('NW-PO-NAN', 'nan-1', 'NaN', '24.00')
        self.assertEqual(nan.state, 'error')
        self.assertIn('not a finite number', nan.error_text)
        self.assertFalse(nan.sale_order_id)

        broken = self._import_bad_line('NW-PO-SEG', 'seg-1', '2', '10.00', loop='not-a-segment')
        self.assertEqual(broken.state, 'error')
        self.assertIn('not valid', broken.error_text)

        payload = self._payload('NW-PO-NUL', 'nul-1', [{
            'baselineItemData': [{
                'assignedIdentification': '1',
                'quantity': '2',
                'unitOrBasisForMeasurementCode': 'CA',
                'unitPrice': '24.00',
                'productServiceIDQualifier': 'BP',
                'productServiceID': 'NW-GRAN-12',
            }],
        }])
        payload['message']['transactionSets'][0]['beginningSegmentForPurchaseOrder'][0]['purchaseOrderNumber'] = 'BAD\x00PO'
        message = self.env['dt.edi.message'].create({
            'direction': 'in',
            'document_type': '850',
            'state': 'received',
            'trading_partner_id': self.trading.id,
            'partner_id': self.customer.id,
            'payload': json.dumps(payload),
            'orderful_transaction_id': 'nul-1',
        })
        message._process_850()
        self.assertEqual(message.state, 'error')
        self.assertIn('NUL', message.error_text)

    def test_outbound_partial_case_follows_the_allow_flag(self):
        order = self._draft_order('NW-PO-PART', qty=1.5)
        order.action_confirm()
        message = self.env['dt.edi.message'].search([
            ('sale_order_id', '=', order.id),
            ('document_type', '=', '855'),
        ])
        self.assertEqual(message.state, 'error')
        self.assertIn('not a whole number of cases', message.error_text)
        self.trading.allow_fractional_cases = True
        message.action_rebuild()
        self.assertEqual(message.state, 'ready')

    def test_duplicate_store_number_is_ambiguous(self):
        with self.assertRaises(ValidationError):
            self.env['res.partner'].create({
                'name': 'Second store 0142',
                'parent_id': self.customer.id,
                'type': 'delivery',
                'dt_edi_store_number': '0142',
            })
        customer = self.env['res.partner'].create({'name': 'Twin Stores', 'is_company': True})
        for name in ('Twin A', 'Twin B'):
            self.env['res.partner'].create({
                'name': name,
                'parent_id': customer.id,
                'type': 'delivery',
                'dt_edi_store_number': '77',
            })
        trading = self.env['dt.edi.partner'].create({
            'partner_id': customer.id,
            'orderful_isa_id': 'TWINS',
            'case_uom_id': self.case.id,
            'ship_to_match': 'store_number',
            'ship_to_id_qualifier': '92',
        })
        _partner, ambiguous = trading._match_ship_to({
            'entity': 'ST',
            'qualifier': '92',
            'code': '77',
            'name': 'Twin',
        })
        self.assertTrue(ambiguous)

    def test_zero_price_decimals_are_honored(self):
        self.trading.price_decimal_places = 0
        order = self._draft_order('NW-PO-ZERO', qty=1)
        order.order_line.price_unit = 16.8
        order.action_confirm()
        message = self.env['dt.edi.message'].search([
            ('sale_order_id', '=', order.id),
            ('document_type', '=', '855'),
        ])
        price = json.loads(message.payload)['message']['transactionSets'][0]['PO1_loop'][0]['baselineItemData'][0]['unitPrice']
        self.assertEqual(price, '17')
        with self.assertRaises(ValidationError):
            self.trading.price_decimal_places = 7

    def test_invalid_timezone_is_a_validation_error(self):
        with self.assertRaises(ValidationError):
            self.trading.edi_timezone = '../etc/passwd'
        with self.assertRaises(ValidationError):
            self.trading.edi_timezone = 'Not/AZone'

    def test_sender_is_found_in_another_allowed_company(self):
        company_b = self.env['res.company'].create({'name': 'Other Foods Co'})
        self.env.user.company_ids |= company_b
        buyer = self.env['res.partner'].with_company(company_b).create({
            'name': 'Other Buyer',
            'is_company': True,
        })
        trading = self.env['dt.edi.partner'].with_company(company_b).create({
            'partner_id': buyer.id,
            'company_id': company_b.id,
            'orderful_isa_id': 'OTHERISA',
            'case_uom_id': self.case.id,
        })
        found = self.env['dt.edi.message']._trading_partners_for_sender('OTHERISA')
        self.assertEqual(found, trading)
        payload = {
            'id': 'other-co',
            'sender': {'isaId': 'OTHERISA'},
            'type': {'name': '850_PURCHASE_ORDER'},
            'message': {'transactionSets': [{
                'transactionSetHeader': [{'transactionSetIdentifierCode': '850', 'transactionSetControlNumber': '0001'}],
                'beginningSegmentForPurchaseOrder': [{
                    'transactionSetPurposeCode': '00',
                    'purchaseOrderTypeCode': 'SA',
                    'purchaseOrderNumber': 'OTHER-1',
                    'date': '20260302',
                }],
            }]},
        }
        message = self.env['dt.edi.message']._ingest_inbound_transaction(payload, OrderfulClient(self.env))
        self.assertEqual(message.company_id, company_b)
        self.assertEqual(message.trading_partner_id, trading)

    def test_uninstall_hook_removes_module_parameters(self):
        params = self.env['ir.config_parameter'].sudo()
        params.set_param('dt_edi_orderful.sender_id', 'MAPLECASE')
        params.set_param('dt_edi_orderful.api_key', 'secret-value')
        params.set_param('unrelated.keep', 'yes')
        uninstall_hook(self.env)
        self.assertFalse(params.get_param('dt_edi_orderful.sender_id'))
        self.assertFalse(params.get_param('dt_edi_orderful.api_key'))
        self.assertFalse(params.get_param('dt_edi_orderful.test_mode'))
        self.assertEqual(params.get_param('unrelated.keep'), 'yes')

    def test_base_url_must_be_https_on_orderful(self):
        self.env['ir.config_parameter'].sudo().set_param('dt_edi_orderful.base_url', 'http://example.com')
        client = OrderfulClient(self.env(context={**self.env.context, 'dt_edi_allow_http': True}))
        with self.assertRaises(UserError) as caught:
            client.fetch_inbound()
        self.assertIn('orderful.com', str(caught.exception))
        self.env['ir.config_parameter'].sudo().set_param('dt_edi_orderful.allow_custom_base_url', 'True')
        called = []

        def http(self, method, url, headers, body):
            called.append(url)
            return 200, '[]'

        client = OrderfulClient(self.env(context={**self.env.context, 'dt_edi_allow_http': True}))
        with self._http(http):
            self.assertEqual(client.fetch_inbound(), [])
        self.assertTrue(called)

    def _import_bad_line(self, po_number, orderful_id, quantity, price, loop=None):
        if loop is None:
            loop = {
                'baselineItemData': [{
                    'assignedIdentification': '1',
                    'quantity': quantity,
                    'unitOrBasisForMeasurementCode': 'CA',
                    'unitPrice': price,
                    'productServiceIDQualifier': 'BP',
                    'productServiceID': 'NW-GRAN-12',
                }],
            }
        message = self.env['dt.edi.message'].create({
            'direction': 'in',
            'document_type': '850',
            'state': 'received',
            'trading_partner_id': self.trading.id,
            'partner_id': self.customer.id,
            'payload': json.dumps(self._payload(po_number, orderful_id, [loop])),
            'orderful_transaction_id': orderful_id,
        })
        message._process_850()
        return message

    def _payload(self, po_number, orderful_id, lines):
        return {
            'id': orderful_id,
            'sender': {'isaId': 'NORTHWIND'},
            'type': {'name': '850_PURCHASE_ORDER'},
            'message': {'transactionSets': [{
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
            }]},
        }
