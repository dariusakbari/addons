# License OPL-1. See the module manifest license key.
import http.client
import json
import socket
import ssl
from copy import deepcopy
from urllib.error import URLError
from unittest.mock import patch

from odoo import api
from odoo.exceptions import AccessError, UserError, ValidationError

from odoo.addons.dt_edi_orderful.services.client import OrderfulClient
from odoo.addons.dt_edi_orderful.tests.common import OrderfulCase, load_fixture


class ChunkedEncodingError(OSError):
    """Stand-in for requests.exceptions.ChunkedEncodingError. requests is not installed."""


class TestLiveSendReview(OrderfulCase):
    def test_post_failures_are_unknown_unless_the_request_never_left(self):
        self.env['ir.config_parameter'].sudo().set_param('dt_edi_orderful.test_mode', 'False')
        uncertain = [
            ('reset', ConnectionResetError('connection reset')),
            ('reset-wrapped', URLError(ConnectionResetError('connection reset'))),
            ('remote', http.client.RemoteDisconnected('remote closed')),
            ('pipe', BrokenPipeError('broken pipe')),
            ('ssl-eof', ssl.SSLEOFError('eof')),
            ('incomplete', http.client.IncompleteRead(b'partial', 10)),
            ('chunked', ChunkedEncodingError('chunked')),
            ('read-timeout', socket.timeout('timed out')),
        ]
        for name, exc in uncertain:
            message = self._ready_855('NW-PO-U-%s' % name)
            with self._http(self._raise(exc)):
                message.with_context(dt_edi_allow_http=True).action_send()
            self.assertEqual(message.state, 'unknown', name)
            self.assertTrue(message.error_text, name)
            calls = []
            with self._http(self._record(calls)):
                with self.assertRaises(UserError):
                    message.action_send()
                with self.assertRaises(UserError):
                    message.action_retry()
            self.assertFalse(calls, name)

        message = self._ready_855('NW-PO-U-500')
        with self._http(lambda self, method, url, headers, body: (500, 'unavailable')):
            message.with_context(dt_edi_allow_http=True).action_send()
        self.assertEqual(message.state, 'unknown')
        with self._http(self._record([])):
            with self.assertRaises(UserError):
                message.action_retry()

        message = self._ready_855('NW-PO-U-NOID')
        with self._http(lambda self, method, url, headers, body: (201, '{}')):
            message.with_context(dt_edi_allow_http=True).action_send()
        self.assertEqual(message.state, 'unknown')
        self.assertIn('transaction id', message.error_text)

        retryable = [
            ('dns', socket.gaierror(8, 'dns')),
            ('dns-wrapped', URLError(socket.gaierror(8, 'dns'))),
            ('refused', ConnectionRefusedError('connection refused')),
            ('connect-timeout', socket.timeout('connect timed out')),
        ]
        for name, exc in retryable:
            message = self._ready_855('NW-PO-E-%s' % name)
            with self._http(self._raise(exc)):
                message.with_context(dt_edi_allow_http=True).action_send()
            self.assertEqual(message.state, 'error', name)
            calls = []
            with self._http(self._record(calls, status=201, response='{"id": "txn-%s"}' % name)):
                message.with_context(dt_edi_allow_http=True).action_retry()
            self.assertEqual(calls, ['POST'], name)
            self.assertEqual(message.state, 'sent', name)

        message = self._ready_855('NW-PO-E-422')
        with self._http(lambda self, method, url, headers, body: (422, 'invalid')):
            message.with_context(dt_edi_allow_http=True).action_send()
        self.assertEqual(message.state, 'error')
        calls = []
        with self._http(self._record(calls, status=201, response='{"id": "txn-422"}')):
            message.with_context(dt_edi_allow_http=True).action_send()
        self.assertEqual(calls, ['POST'])
        self.assertEqual(message.state, 'sent')

    def test_bad_poll_item_does_not_drop_the_rest_of_the_batch(self):
        first = self._clone_850('batch-good-1', 'NW-PO-BATCH-1')
        bad = self._clone_850('bad\x00id', 'NW-PO-BATCH-BAD')
        second = self._clone_850('batch-good-2', 'NW-PO-BATCH-2')

        def http(self, method, url, headers, body):
            return 200, json.dumps([first, bad, second])

        with self._http(http):
            self._allow()['dt.edi.message'].cron_fetch_inbound_850()
        self.assertTrue(self.env['sale.order'].search([('client_order_ref', '=', 'NW-PO-BATCH-1')]))
        self.assertTrue(self.env['sale.order'].search([('client_order_ref', '=', 'NW-PO-BATCH-2')]))
        stored = self.env['dt.edi.message'].search([('po_number', '=', 'NW-PO-BATCH-BAD')])
        self.assertTrue(stored)
        self.assertNotIn('\x00', stored.payload or '')
        self.assertTrue(stored.orderful_transaction_id.startswith('id-'))

    def test_stored_row_is_visible_before_approve_and_survives_rollback(self):
        registry = self.env.registry
        tx_id = 'durable-rollback-1'
        seen = {}
        cr = registry.cursor()
        try:
            cr.execute("SET lock_timeout = '3s'")
            env = api.Environment(cr, api.SUPERUSER_ID, {'dt_edi_allow_http': True})
            model = env['dt.edi.message']
            original = model.__class__._confirm_retrieval

            def checking(self, transaction, client=None):
                with registry.cursor() as other:
                    other.execute(
                        "SELECT count(*) FROM dt_edi_message WHERE orderful_transaction_id = %s",
                        [tx_id],
                    )
                    seen['at_approve'] = other.fetchone()[0]
                return original(self, transaction, client)

            payload = {
                'id': tx_id,
                'sender': {'isaId': 'NOBODY'},
                'type': {'name': '850_PURCHASE_ORDER'},
                'message': {'transactionSets': []},
            }
            with patch.object(model.__class__, '_confirm_retrieval', checking), patch.object(
                type(env['ir.sequence']), 'next_by_code', lambda self, code, *args, **kwargs: 'EDI/SIDE',
            ):
                model._ingest_inbound_transaction(payload, OrderfulClient(env))
            self.assertEqual(seen.get('at_approve'), 1)
            cr.rollback()
            with registry.cursor() as other:
                other.execute(
                    "SELECT count(*) FROM dt_edi_message WHERE orderful_transaction_id = %s",
                    [tx_id],
                )
                self.assertEqual(other.fetchone()[0], 1)
        finally:
            self._delete_committed_messages(registry, [tx_id])
            cr.close()

    def test_unreadable_poll_items_are_stored_once(self):
        broken = {
            'id': 'nul-sender',
            'sender': {'isaId': 'AB\x00C'},
            'delivery': {'href': 'https://api.orderful.com/v3/deliveries/abc\x00/approve'},
            'type': {'name': '850_PURCHASE_ORDER'},
            'message': {'transactionSets': []},
        }
        items = ['not-a-transaction\x00', broken]

        def http(self, method, url, headers, body):
            return 200, json.dumps(items)

        with self._http(http):
            self._allow()['dt.edi.message'].cron_fetch_inbound_850()
            self._allow()['dt.edi.message'].cron_fetch_inbound_850()
        placeholder = self.env['dt.edi.message'].search([
            ('source_document_type', '=', 'unreadable'),
        ])
        self.assertEqual(len(placeholder), 1)
        self.assertEqual(placeholder.state, 'error')
        self.assertIn('not a transaction', placeholder.error_text)
        self.assertNotIn('\x00', placeholder.payload)
        nul_sender = self.env['dt.edi.message'].search([
            ('orderful_transaction_id', '=', 'nul-sender'),
        ])
        self.assertEqual(len(nul_sender), 1)
        self.assertEqual(nul_sender.state, 'error')
        self.assertNotIn('\x00', nul_sender.payload or '')
        self.assertIn('u0000', nul_sender.payload)

    def test_batch_send_keeps_an_earlier_post_after_rollback(self):
        registry = self.env.registry
        names = ['EDI/BATCH-A', 'EDI/BATCH-B']
        cr = registry.cursor()
        try:
            cr.execute("SET lock_timeout = '3s'")
            env = api.Environment(cr, api.SUPERUSER_ID, {'dt_edi_allow_http': True})
            partner = env['res.partner'].create({'name': 'Batch Buyer', 'is_company': True})
            trading = env['dt.edi.partner'].create({
                'partner_id': partner.id,
                'orderful_isa_id': 'BATCH-BUYER',
                'enable_855': True,
            })
            first = env['dt.edi.message'].create({
                'name': names[0],
                'direction': 'out',
                'document_type': '855',
                'state': 'ready',
                'partner_id': partner.id,
                'trading_partner_id': trading.id,
                'payload': json.dumps({'marker': 'FIRST'}),
            })
            second = env['dt.edi.message'].create({
                'name': names[1],
                'direction': 'out',
                'document_type': '855',
                'state': 'ready',
                'partner_id': partner.id,
                'trading_partner_id': trading.id,
                'payload': json.dumps({'marker': 'SECOND'}),
            })
            cr.commit()
            calls = []

            def http(self, method, url, headers, body):
                calls.append(body or '')
                if 'FIRST' in (body or ''):
                    return 201, json.dumps({'id': 'txn-batch-a'})
                raise RuntimeError('second post exploded')

            original_params = OrderfulClient.params

            def params(self):
                values = dict(original_params(self))
                values['test_mode'] = False
                values['sender_id'] = 'MAPLECASE'
                values['api_key'] = 'test-key'
                return values

            with self._http(http), patch.object(OrderfulClient, 'params', params):
                (first + second).action_send()
            self.assertEqual(len(calls), 2)
            cr.rollback()
            with registry.cursor() as other:
                other.execute(
                    "SELECT name, state, COALESCE(orderful_transaction_id, '') "
                    "FROM dt_edi_message WHERE name IN %s ORDER BY name",
                    [tuple(names)],
                )
                rows = other.fetchall()
            self.assertEqual(rows, [
                ('EDI/BATCH-A', 'sent', 'txn-batch-a'),
                ('EDI/BATCH-B', 'unknown', ''),
            ])
        finally:
            self._delete_committed_batch(registry)
            cr.close()

    def test_unknown_can_be_resolved_without_another_post(self):
        message = self._ready_855('NW-PO-RESOLVE')
        message._write_unlocked({'state': 'unknown', 'error_text': 'timed out'})
        message.orderful_transaction_id = 'manual-42'
        calls = []
        with self._http(self._record(calls)):
            message.action_resolve_sent()
        self.assertFalse(calls)
        self.assertEqual(message.state, 'sent')
        self.assertEqual(message.orderful_transaction_id, 'manual-42')
        self.assertTrue(any('marked as sent' in (note.body or '') for note in message.message_ids))

        other = self._ready_855('NW-PO-RESOLVE-2')
        other.orderful_transaction_id = 'manual-43'
        other._write_unlocked({'state': 'unknown'})
        with self._http(self._record(calls)):
            other.action_resolve_not_sent()
        self.assertFalse(calls)
        self.assertEqual(other.state, 'ready')
        self.assertFalse(other.orderful_transaction_id)
        self.assertTrue(any('not sent' in (note.body or '') for note in other.message_ids))
        with self.assertRaises(AccessError):
            other.with_user(self.sales_user).action_resolve_sent()

        view = self.env.ref('dt_edi_orderful.dt_edi_message_view_list')
        self.assertIn("decoration-warning=\"state == 'unknown'\"", view.arch)
        self.assertIn("decoration-danger=\"state == 'error'\"", view.arch)
        search = self.env.ref('dt_edi_orderful.dt_edi_message_view_search')
        self.assertIn("('state', '=', 'unknown')", search.arch)
        self.assertIn("('state', '=', 'error')", search.arch)

    def test_force_resend_context_does_not_unlock_a_write(self):
        message = self._ready_855('NW-PO-LOCK')
        message._write_unlocked({'state': 'sent', 'orderful_transaction_id': 'txn-lock'})
        with self.assertRaises(UserError):
            message.with_user(self.edi_user).with_context(dt_edi_force_resend=True).write({
                'state': 'ready',
            })
        self.assertEqual(message.state, 'sent')
        calls = []

        def http(self, method, url, headers, body):
            calls.append(method)
            return 201, json.dumps({'id': 'txn-forced'})

        self.env['ir.config_parameter'].sudo().set_param('dt_edi_orderful.test_mode', 'False')
        with self._http(http):
            message.with_user(self.edi_user).with_context(dt_edi_allow_http=True).action_force_resend()
        self.assertEqual(calls, ['POST'])
        self.assertEqual(message.state, 'sent')
        self.assertTrue(any('Force resend confirmed' in (note.body or '') for note in message.message_ids))

    def test_segment_shape_and_store_numbers_are_validated(self):
        payload = self._clone_850('seg-1', 'NW-PO-SEG-N1')
        payload['message']['transactionSets'][0]['N1_loop'] = 'ST*NORTHWIND*92*0142'
        message = self._received(payload, 'seg-1')
        message._process_850()
        self.assertEqual(message.state, 'error')
        self.assertIn('ship-to loop', message.error_text)
        self.assertNotIn("'str'", message.error_text)

        payload = self._clone_850('seg-2', 'NW-PO-SEG-REF')
        payload['message']['transactionSets'][0]['referenceInformation'] = 'DP*14'
        message = self._received(payload, 'seg-2')
        message._process_850()
        self.assertEqual(message.state, 'error')
        self.assertIn('reference', message.error_text.lower())
        self.assertNotIn("'str'", message.error_text)

        with self.assertRaises(ValidationError):
            self.env['res.partner'].create({
                'name': 'Spaced store',
                'parent_id': self.customer.id,
                'type': 'delivery',
                'dt_edi_store_number': ' 0142 ',
            })
        self.env['res.partner'].create({
            'name': 'Folded store',
            'parent_id': self.customer.id,
            'type': 'delivery',
            'dt_edi_store_number': 'Ab 12',
        })
        with self.assertRaises(ValidationError):
            self.env['res.partner'].create({
                'name': 'Folded store again',
                'parent_id': self.customer.id,
                'type': 'delivery',
                'dt_edi_store_number': 'AB  12',
            })
        stored = self.env['res.partner'].search([
            ('parent_id', '=', self.customer.id),
            ('name', '=', 'Folded store'),
        ])
        self.assertEqual(stored.dt_edi_store_number, 'Ab 12')
        matched, ambiguous = self.trading._match_ship_to({
            'entity': 'ST',
            'qualifier': '92',
            'code': '  0142',
            'name': 'Northwind',
        })
        self.assertEqual(matched, self.store)
        self.assertFalse(ambiguous)

    def test_settings_save_rejects_a_hostile_base_url(self):
        bad_urls = [
            'https://evil.com@api.orderful.com',
            'https://api.orderful.com@evil.com',
            'https://evil.com\\@api.orderful.com',
            'https://api.orderful.com.evil.com',
            'http://api.orderful.com',
            'https://user:pass@api.orderful.com',
        ]
        for url in bad_urls:
            with self.assertRaises(UserError):
                self.env['res.config.settings'].create({'orderful_base_url': url}).set_values()
            self.assertNotEqual(
                self.env['ir.config_parameter'].sudo().get_param('dt_edi_orderful.base_url'),
                url,
            )
        self.env['res.config.settings'].create({
            'orderful_base_url': 'https://api.orderful.com',
        }).set_values()
        self.assertEqual(
            self.env['ir.config_parameter'].sudo().get_param('dt_edi_orderful.base_url'),
            'https://api.orderful.com',
        )

    def test_auto_send_in_test_mode_leaves_the_document_ready(self):
        self.env['ir.config_parameter'].sudo().set_param('dt_edi_orderful.auto_send', 'True')
        self.env['ir.config_parameter'].sudo().set_param('dt_edi_orderful.test_mode', 'True')
        order = self._draft_order('NW-PO-STAY-READY')
        order.action_confirm()
        message = self.env['dt.edi.message'].search([
            ('sale_order_id', '=', order.id),
            ('document_type', '=', '855'),
        ])
        self.assertEqual(message.state, 'ready')
        self.assertFalse(message.error_text)
        self.assertTrue(any('stays Ready' in (note.body or '') for note in message.message_ids))

    def test_force_resend_does_not_unlock_when_the_post_is_refused(self):
        message = self._ready_855('NW-PO-FORCE-TEST')
        message._write_unlocked({'state': 'sent', 'orderful_transaction_id': 'txn-keep'})
        self.env['ir.config_parameter'].sudo().set_param('dt_edi_orderful.test_mode', 'True')
        with self.assertRaises(UserError) as caught:
            message.with_user(self.edi_user).action_force_resend()
        self.assertIn('Test mode', str(caught.exception))
        self.assertEqual(message.state, 'sent')
        self.assertEqual(message.orderful_transaction_id, 'txn-keep')

        self.env['ir.config_parameter'].sudo().set_param('dt_edi_orderful.test_mode', 'False')
        self.trading.enable_855 = False
        with self.assertRaises(UserError):
            message.action_force_resend()
        self.assertEqual(message.state, 'sent')
        self.trading.enable_855 = True

        message._write_unlocked({'payload': False})
        with self.assertRaises(UserError):
            message.action_force_resend()
        self.assertEqual(message.state, 'sent')
        self.assertEqual(message.orderful_transaction_id, 'txn-keep')

        message._write_unlocked({'payload': '{}'})
        self.env['ir.config_parameter'].sudo().set_param('dt_edi_orderful.sender_id', '')
        with self.assertRaises(UserError) as caught:
            message.action_force_resend()
        self.assertIn('sender', str(caught.exception).lower())
        self.assertEqual(message.state, 'sent')
        self.assertEqual(message.orderful_transaction_id, 'txn-keep')

    def test_exception_after_the_post_starts_is_unknown(self):
        self.env['ir.config_parameter'].sudo().set_param('dt_edi_orderful.test_mode', 'False')
        for name, exc in (
            ('decode', UnicodeDecodeError('utf-8', b'\xff', 0, 1, 'bad')),
            ('runtime', RuntimeError('boom')),
            ('value', ValueError('bad value')),
        ):
            message = self._ready_855('NW-PO-AFTER-%s' % name)
            with self._http(self._raise(exc)):
                message.with_context(dt_edi_allow_http=True).action_send()
            self.assertEqual(message.state, 'unknown', name)
            calls = []
            with self._http(self._record(calls)):
                with self.assertRaises(UserError):
                    message.action_retry()
            self.assertFalse(calls, name)
        self.assertEqual(OrderfulClient._decode_body(b'\xff\xfe'), '\ufffd\ufffd')

    def test_send_does_not_commit_the_caller_transaction(self):
        registry = self.env.registry
        cr = registry.cursor()
        try:
            cr.execute("SET lock_timeout = '5s'")
            env = api.Environment(cr, api.SUPERUSER_ID, {'dt_edi_allow_http': True})
            partner = env['res.partner'].create({'name': 'Durable Buyer', 'is_company': True})
            trading = env['dt.edi.partner'].create({
                'partner_id': partner.id,
                'orderful_isa_id': 'DURABLE-BUYER',
                'enable_855': True,
            })
            message = env['dt.edi.message'].create({
                'name': 'EDI/DURABLE-SEND',
                'direction': 'out',
                'document_type': '855',
                'state': 'ready',
                'partner_id': partner.id,
                'trading_partner_id': trading.id,
                'payload': json.dumps({'marker': 'DURABLE'}),
            })
            message_id = message.id
            cr.commit()
        finally:
            cr.close()

        extra_id = False
        cr = registry.cursor()
        try:
            cr.execute("SET lock_timeout = '5s'")
            env = api.Environment(cr, api.SUPERUSER_ID, {'dt_edi_allow_http': True})
            extra = env['res.partner'].create({'name': 'Must Not Be Committed'})
            extra_id = extra.id
            original_params = OrderfulClient.params

            def params(self):
                values = dict(original_params(self))
                values['test_mode'] = False
                values['sender_id'] = 'MAPLECASE'
                values['api_key'] = 'test-key'
                return values

            def http(self, method, url, headers, body):
                return 201, json.dumps({'id': 'txn-durable-send'})

            with self._http(http), patch.object(OrderfulClient, 'params', params):
                env['dt.edi.message'].browse(message_id).action_send()
            cr.rollback()
            with registry.cursor() as other:
                other.execute(
                    "SELECT state, COALESCE(orderful_transaction_id, '') FROM dt_edi_message WHERE id = %s",
                    [message_id],
                )
                self.assertEqual(other.fetchone(), ('sent', 'txn-durable-send'))
                other.execute("SELECT id FROM res_partner WHERE id = %s", [extra_id])
                self.assertFalse(other.fetchone())
        finally:
            cr.close()
            self._delete_committed_messages_by_name(registry, ['EDI/DURABLE-SEND'])

    def test_orderful_ids_are_checked_and_state_cannot_be_bypassed(self):
        message = self._ready_855('NW-PO-ID')
        message._write_unlocked({'state': 'unknown'})
        for bad in ('', '   ', '<b>x</b>', 'has space', 'x' * 65, 'bad/id'):
            with self.assertRaises(UserError):
                message.write({'orderful_transaction_id': bad})
            self.assertEqual(message.state, 'unknown')
        message.orderful_transaction_id = 'manual-ok'
        message.action_resolve_sent()
        self.assertEqual(message.state, 'sent')
        with self.assertRaises(UserError):
            message.write({'state': 'unknown'})
        with self.assertRaises(UserError):
            message.write({'orderful_transaction_id': 'manual-other'})
        self.assertEqual(message.state, 'sent')
        self.assertEqual(message.orderful_transaction_id, 'manual-ok')

        other = self._ready_855('NW-PO-ID-2')
        other._write_unlocked({'state': 'unknown'})
        with self.assertRaises(UserError) as caught:
            other.write({'orderful_transaction_id': 'manual-ok'})
        self.assertIn('already stored', str(caught.exception))
        self.assertEqual(other.state, 'unknown')
        self.assertFalse(other.orderful_transaction_id)

        third = self._ready_855('NW-PO-ID-3')
        third._write_unlocked({'state': 'unknown', 'orderful_transaction_id': 'manual-old'})
        third.action_resolve_not_sent()
        self.assertTrue(any('manual-old' in (note.body or '') for note in third.message_ids))
        sent = self._ready_855('NW-PO-ID-4')
        sent._write_unlocked({'state': 'sent', 'orderful_transaction_id': 'manual-force'})
        self.env['ir.config_parameter'].sudo().set_param('dt_edi_orderful.test_mode', 'False')

        def http(self, method, url, headers, body):
            return 201, json.dumps({'id': 'txn-after-force'})

        with self._http(http):
            sent.with_context(dt_edi_allow_http=True).action_force_resend()
        self.assertTrue(any('manual-force' in (note.body or '') for note in sent.message_ids))
        self.assertEqual(sent.orderful_transaction_id, 'txn-after-force')

    def test_long_storage_ids_keep_the_whole_value(self):
        from odoo.addons.dt_edi_orderful.models.dt_edi_inbound import _storage_id
        shared = 'A' * 256
        first = _storage_id({'id': shared + '1'})
        second = _storage_id({'id': shared + '2'})
        self.assertNotEqual(first, second)
        self.assertNotEqual(first, shared)
        self.assertTrue(first.startswith('id-'))
        self.assertEqual(_storage_id({'id': 'short-id'}), 'short-id')

    def test_a_date_segment_must_be_a_list_of_segments(self):
        payload = self._clone_850('dtm-1', 'NW-PO-DTM')
        payload['message']['transactionSets'][0]['dateTimeReference'] = '002*20260312'
        message = self._received(payload, 'dtm-1')
        message._process_850()
        self.assertEqual(message.state, 'error')
        self.assertIn('date segment', message.error_text.lower())
        self.assertNotIn("'str'", message.error_text)

    def _ready_855(self, po_number):
        order = self._draft_order(po_number)
        order.action_confirm()
        return self.env['dt.edi.message'].search([
            ('sale_order_id', '=', order.id),
            ('document_type', '=', '855'),
        ])

    def _clone_850(self, orderful_id, po_number):
        payload = deepcopy(load_fixture())
        payload['id'] = orderful_id
        payload['message']['transactionSets'][0]['beginningSegmentForPurchaseOrder'][0]['purchaseOrderNumber'] = po_number
        return payload

    def _received(self, payload, orderful_id):
        return self.env['dt.edi.message'].create({
            'direction': 'in',
            'document_type': '850',
            'state': 'received',
            'trading_partner_id': self.trading.id,
            'partner_id': self.customer.id,
            'payload': json.dumps(payload),
            'orderful_transaction_id': orderful_id,
        })

    def _raise(self, exc):
        def http(self, method, url, headers, body):
            raise exc
        return http

    def _record(self, calls, status=201, response='{"id": "txn-x"}'):
        def http(self, method, url, headers, body):
            calls.append(method)
            return status, response
        return http

    def _delete_committed_messages_by_name(self, registry, names):
        cr = registry.cursor()
        try:
            cr.execute("SET lock_timeout = '5s'")
            env = api.Environment(cr, api.SUPERUSER_ID, {})
            messages = env['dt.edi.message'].search([('name', 'in', names)])
            partners = messages.partner_id
            tradings = messages.trading_partner_id
            messages.unlink()
            tradings.unlink()
            partners.unlink()
            cr.commit()
        finally:
            cr.close()

    def _delete_committed_messages(self, registry, orderful_ids):
        cr = registry.cursor()
        try:
            cr.execute("SET lock_timeout = '3s'")
            env = api.Environment(cr, api.SUPERUSER_ID, {})
            env['dt.edi.message'].search([('orderful_transaction_id', 'in', orderful_ids)]).unlink()
            cr.commit()
        finally:
            cr.close()

    def _delete_committed_batch(self, registry):
        cr = registry.cursor()
        try:
            cr.execute("SET lock_timeout = '3s'")
            env = api.Environment(cr, api.SUPERUSER_ID, {})
            messages = env['dt.edi.message'].search([('name', 'in', ['EDI/BATCH-A', 'EDI/BATCH-B'])])
            partners = messages.partner_id
            tradings = messages.trading_partner_id
            messages.unlink()
            tradings.unlink()
            partners.unlink()
            cr.commit()
        finally:
            cr.close()
