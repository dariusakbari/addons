# License OPL-1. See the module manifest license key.
import json
from datetime import datetime, timedelta

from odoo import api, fields
from odoo.exceptions import UserError

from odoo.addons.dt_edi_orderful.services.client import OrderfulClient
from odoo.addons.dt_edi_orderful.tests.common import OrderfulCase
from odoo.addons.dt_edi_orderful.tests.test_rt4 import TestLiveRoundFour


class TestLiveRoundFive(OrderfulCase):
    def _live_params(self):
        return TestLiveRoundFour._live_params(self)

    def _partial_856(self):
        return TestLiveRoundFour._partial_856(self)

    def _ack_reject(self, message):
        return {
            'id': 'ack-rebuild-%s' % message.id,
            'sender': {'isaId': 'NORTHWIND'},
            'type': {'name': '997_FUNCTIONAL_ACKNOWLEDGMENT'},
            'message': {'transactionSets': [{
                'transactionSetHeader': [{'transactionSetIdentifierCode': '997'}],
                'functionalGroupResponseHeader': [{
                    'groupControlNumber': message.group_control_number,
                }],
                'AK2_loop': [{
                    'transactionSetResponseHeader': [{
                        'transactionSetIdentifierCode': '855',
                        'transactionSetControlNumber': message.control_number,
                    }],
                    'transactionSetResponseTrailer': [{'transactionSetAcknowledgmentCode': 'R'}],
                }],
            }]},
        }

    def test_rebuild_moves_a_stored_orderful_id_onto_the_prior_attempt(self):
        order = self._draft_order('NW-PO-REJ-ID', qty=1)
        order.action_confirm()
        message = self.env['dt.edi.message'].search([
            ('sale_order_id', '=', order.id),
            ('document_type', '=', '855'),
        ])
        old_st = message.control_number
        old_gs = message.group_control_number
        old_payload = message.payload
        message._write_unlocked({
            'state': 'sent',
            'orderful_transaction_id': 'txn-stored-855',
        })
        self.env.flush_all()
        message._write_unlocked({'state': 'rejected', 'ack_flag': 'rejected'})
        self.env.flush_all()
        message.action_rebuild()
        self.assertFalse(message.orderful_transaction_id)
        self.assertNotEqual(message.control_number, old_st)
        self.assertNotEqual(message.group_control_number, old_gs)
        self.assertNotEqual(message.payload, old_payload)
        prior = message.prior_message_id
        self.assertTrue(prior)
        self.assertEqual(prior.orderful_transaction_id, 'txn-stored-855')
        self.assertEqual(prior.control_number, old_st)
        self.assertEqual(prior.group_control_number, old_gs)
        self.assertEqual(prior.payload, old_payload)
        self.assertEqual(prior.state, 'rejected')

    def test_rebuild_after_a_997_as_the_edi_manager(self):
        order = self._draft_order('NW-PO-REJ-RPC', qty=1)
        order.action_confirm()
        message = self.env['dt.edi.message'].search([
            ('sale_order_id', '=', order.id),
            ('document_type', '=', '855'),
        ])
        old_st = message.control_number
        old_payload = message.payload
        message._write_unlocked({
            'state': 'sent',
            'orderful_transaction_id': 'txn-rpc-855',
        })
        self.env.flush_all()
        self.env['dt.edi.message']._ingest_inbound_transaction(
            self._ack_reject(message), OrderfulClient(self.env),
        )
        message.invalidate_recordset()
        self.assertEqual(message.state, 'rejected')
        message.with_user(self.edi_user).action_rebuild()
        message.invalidate_recordset()
        self.assertFalse(message.orderful_transaction_id)
        self.assertNotEqual(message.control_number, old_st)
        self.assertNotEqual(message.payload, old_payload)
        self.assertEqual(message.prior_message_id.orderful_transaction_id, 'txn-rpc-855')
        self.assertEqual(message.prior_message_id.payload, old_payload)
        self.assertEqual(message.prior_message_id.control_number, old_st)
        self.assertFalse(message.ack_flag)

    def test_a_refused_force_resend_does_not_drop_the_sent_guard(self):
        message = self._partial_856()
        message._write_unlocked({
            'state': 'sent',
            'orderful_transaction_id': 'txn-partial-sent',
            'error_kind': False,
            'error_text': False,
        })
        unknown = message.copy({
            'state': 'unknown',
            'orderful_transaction_id': False,
            'error_kind': 'transport',
            'error_text': False,
            'picking_id': message.picking_id.id,
            'sale_order_id': message.sale_order_id.id,
            'payload': message.payload,
        })
        posts = []
        serial = {'n': 0}

        def http(client, method, url, headers, body):
            serial['n'] += 1
            posts.append(method)
            return 201, json.dumps({'id': 'txn-fix-%s' % serial['n']})

        with self._live_params(), self._http(http):
            with self.assertRaises(UserError) as refused:
                message.action_force_resend()
            self.assertIn('build errors', str(refused.exception).lower())
            self.assertEqual(message.state, 'sent')
            with self.assertRaises(UserError):
                message.action_retry()
            self.assertEqual(message.state, 'sent')
            self.assertFalse(posts)
            self.trading.allow_fractional_cases = True
            with self.assertRaises(UserError):
                message.action_retry()
            self.assertFalse(posts)
            self.assertEqual(message.state, 'sent')
            message.with_context(dt_edi_allow_http=True).action_force_resend()
        self.assertEqual(posts, ['POST'])
        message.invalidate_recordset()
        self.assertEqual(message.state, 'sent')

        self.trading.allow_fractional_cases = False
        posts.clear()
        with self._live_params(), self._http(http):
            with self.assertRaises(UserError):
                unknown.action_force_resend()
            self.assertEqual(unknown.state, 'unknown')
            with self.assertRaises(UserError) as retry:
                unknown.action_retry()
            self.assertIn('Force resend', str(retry.exception))
            self.assertFalse(posts)
            self.trading.allow_fractional_cases = True
            with self.assertRaises(UserError):
                unknown.action_retry()
            self.assertFalse(posts)
            unknown.with_context(dt_edi_allow_http=True).action_force_resend()
        self.assertEqual(posts, ['POST'])
        unknown.invalidate_recordset()
        self.assertEqual(unknown.state, 'sent')

    def test_mark_unknown_is_refused_while_the_send_is_in_flight(self):
        registry = self.env.registry
        self._delete_flight(registry)
        cr = registry.cursor()
        try:
            env = api.Environment(cr, api.SUPERUSER_ID, {})
            partner = env['res.partner'].create({'name': 'Flight Buyer', 'is_company': True})
            trading = env['dt.edi.partner'].create({
                'partner_id': partner.id,
                'orderful_isa_id': 'FLIGHT-BUYER',
                'enable_855': True,
            })
            message = env['dt.edi.message'].create({
                'name': 'EDI/FLIGHT',
                'direction': 'out',
                'document_type': '855',
                'state': 'ready',
                'partner_id': partner.id,
                'trading_partner_id': trading.id,
                'payload': json.dumps({'marker': 'FLIGHT'}),
            })
            message_id = message.id
            cr.commit()
        finally:
            cr.close()

        posts = []
        marks = []

        def http(client, method, url, headers, body):
            other = registry.cursor()
            try:
                other_env = api.Environment(other, api.SUPERUSER_ID, {'dt_edi_allow_http': True})
                try:
                    other_env['dt.edi.message'].browse(message_id).action_mark_unknown()
                    marks.append('marked')
                except UserError as err:
                    marks.append(str(err))
            finally:
                other.rollback()
                other.close()
            posts.append(method)
            return 201, json.dumps({'id': 'txn-flight'})

        try:
            with self._live_params(), self._http(http):
                cursor = registry.cursor()
                try:
                    env = api.Environment(cursor, api.SUPERUSER_ID, {'dt_edi_allow_http': True})
                    env['dt.edi.message'].browse(message_id).action_send()
                finally:
                    cursor.rollback()
                    cursor.close()
            self.assertEqual(posts, ['POST'])
            self.assertTrue(marks)
            self.assertIn('in progress', marks[0].lower())
            self.assertNotEqual(marks[0], 'marked')
            check = registry.cursor()
            try:
                check.execute(
                    "SELECT state, orderful_transaction_id FROM dt_edi_message WHERE id = %s",
                    [message_id],
                )
                self.assertEqual(check.fetchone(), ('sent', 'txn-flight'))
            finally:
                check.close()
        finally:
            self._delete_flight(registry)

    def test_a_bad_sending_timeout_falls_back_and_the_fetch_still_runs(self):
        stuck = self.env['dt.edi.message'].create({
            'direction': 'out',
            'document_type': '855',
            'state': 'ready',
            'partner_id': self.customer.id,
            'trading_partner_id': self.trading.id,
            'payload': '{}',
        })
        stuck._write_unlocked({
            'state': 'sending',
            'sending_since': fields.Datetime.now() - timedelta(minutes=30),
        })
        calls = []

        def http(client, method, url, headers, body):
            calls.append(method)
            return 200, '[]'

        param = self.env['ir.config_parameter'].sudo()
        with self.assertLogs('odoo.addons.dt_edi_orderful.models.dt_edi_message', level='WARNING') as logs:
            param.set_param('dt_edi_orderful.sending_timeout_minutes', '999999999999')
            self.assertEqual(self.env['dt.edi.message']._sending_timeout_minutes(), 10)
            param.set_param('dt_edi_orderful.sending_timeout_minutes', 'nope')
            self.assertEqual(self.env['dt.edi.message']._sending_timeout_minutes(), 10)
            param.set_param('dt_edi_orderful.sending_timeout_minutes', '0')
            self.assertEqual(self.env['dt.edi.message']._sending_timeout_minutes(), 10)
        self.assertTrue(any('1440' in line for line in logs.output))
        with self._http(http):
            self.env['dt.edi.message'].with_context(dt_edi_allow_http=True).cron_fetch_inbound_850()
        stuck.invalidate_recordset()
        self.assertEqual(stuck.state, 'unknown')
        self.assertEqual(calls, ['GET'])

    def test_validation_does_not_take_an_sscc_serial(self):
        self.env.company.dt_edi_gs1_prefix = '0012345'
        self.env.company.dt_edi_sscc_extension = '0'
        self.trading.asn_structure = 'tare'
        order = self._draft_order('NW-PO-SSCC-VAL', qty=1)
        order.action_confirm()
        picking = order.picking_ids
        for move in picking.move_ids:
            move.write({'quantity': move.product_uom_qty, 'picked': True})
        picking.with_context(skip_backorder=True, skip_expired=True).button_validate()
        message = self.env['dt.edi.message'].search([
            ('picking_id', '=', picking.id),
            ('document_type', '=', '856'),
        ])
        self.assertEqual(message.state, 'ready', message.error_text)
        sequence = self.env['ir.sequence'].sudo().search([('code', '=', 'dt.edi.sscc')], limit=1)
        self.env.cr.execute('SELECT last_value, is_called FROM ir_sequence_%03d' % sequence.id)
        before = self.env.cr.fetchone()
        stored = message.sscc_mark
        self.assertFalse(message._collect_build_errors())
        self.env.cr.execute('SELECT last_value, is_called FROM ir_sequence_%03d' % sequence.id)
        self.assertEqual(self.env.cr.fetchone(), before)
        posts = []

        def http(client, method, url, headers, body):
            posts.append(json.loads(body))
            return 201, json.dumps({'id': 'txn-sscc'})

        with self._live_params(), self._http(http):
            message.with_context(dt_edi_allow_http=True).action_send()
        self.env.cr.execute('SELECT last_value, is_called FROM ir_sequence_%03d' % sequence.id)
        self.assertEqual(self.env.cr.fetchone(), before)
        self.assertEqual(len(posts), 1)
        self.assertIn(stored, json.dumps(posts[0]))

    def test_rebuild_uses_the_lot_on_the_delivery_now(self):
        self.granola.product_tmpl_id.tracking = 'lot'
        lot_a = self.env['stock.lot'].create({'name': 'LOT-WAS', 'product_id': self.granola.id})
        lot_b = self.env['stock.lot'].create({'name': 'LOT-NOW', 'product_id': self.granola.id})
        if 'expiration_date' in lot_a._fields:
            future = datetime.now() + timedelta(days=60)
            lot_a.expiration_date = future
            lot_b.expiration_date = future
        self.trading.include_lot_expiry = True
        self.trading.stale_expiry_policy = 'omit'
        order = self._draft_order('NW-PO-SWAP', qty=1)
        order.action_confirm()
        picking = order.picking_ids
        picking.move_ids.write({'quantity': 1, 'picked': True})
        picking.move_line_ids.write({'lot_id': lot_a.id, 'quantity': 1})
        picking.with_context(skip_backorder=True, skip_expired=True).button_validate()
        message = self.env['dt.edi.message'].search([
            ('picking_id', '=', picking.id),
            ('document_type', '=', '856'),
        ])
        message.action_rebuild()
        self.assertIn('LOT-WAS', message.payload)
        self.assertNotIn('LOT-NOW', message.payload)
        line = picking.move_line_ids[:1]
        self.env.cr.execute(
            "UPDATE stock_move_line SET lot_id = %s WHERE id = %s",
            [lot_b.id, line.id],
        )
        line.invalidate_recordset()
        message.action_rebuild()
        self.assertIn('LOT-NOW', message.payload)
        self.assertNotIn('LOT-WAS', message.payload)

    def test_a_sending_document_without_a_claim_timestamp_can_be_recovered(self):
        legacy = self.env['dt.edi.message'].create({
            'direction': 'out',
            'document_type': '855',
            'state': 'ready',
            'partner_id': self.customer.id,
            'trading_partner_id': self.trading.id,
            'payload': '{}',
        })
        legacy._write_unlocked({'state': 'sending', 'sending_since': False})
        self.env.flush_all()
        past = fields.Datetime.to_string(fields.Datetime.now() - timedelta(minutes=30))
        self.env.cr.execute(
            "UPDATE dt_edi_message SET sending_since = NULL, write_date = %s WHERE id = %s",
            [past, legacy.id],
        )
        legacy.invalidate_recordset()
        self.env['dt.edi.message']._recover_stuck_sending()
        legacy.invalidate_recordset()
        self.assertEqual(legacy.state, 'unknown')

        recent = legacy.copy({
            'state': 'sending',
            'sending_since': False,
            'payload': '{}',
            'orderful_transaction_id': False,
        })
        self.env.flush_all()
        self.env.cr.execute(
            "UPDATE dt_edi_message SET sending_since = NULL WHERE id = %s",
            [recent.id],
        )
        recent.invalidate_recordset()
        self.env['dt.edi.message']._recover_stuck_sending()
        recent.invalidate_recordset()
        self.assertEqual(recent.state, 'sending')
        recent.action_mark_unknown()
        recent.invalidate_recordset()
        self.assertEqual(recent.state, 'unknown')

    def _delete_flight(self, registry):
        cr = registry.cursor()
        try:
            env = api.Environment(cr, api.SUPERUSER_ID, {})
            env['dt.edi.message'].search([('name', '=', 'EDI/FLIGHT')]).unlink()
            trading = env['dt.edi.partner'].search([('orderful_isa_id', '=', 'FLIGHT-BUYER')])
            partners = trading.partner_id
            trading.unlink()
            if partners:
                partners.unlink()
            cr.commit()
        finally:
            cr.close()
