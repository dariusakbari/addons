# License OPL-1. See the module manifest license key.
import json
from datetime import datetime, timedelta
from unittest.mock import patch

from odoo import fields
from odoo.exceptions import AccessError, UserError

from odoo.addons.dt_edi_orderful.services.client import OrderfulClient
from odoo.addons.dt_edi_orderful.tests.common import OrderfulCase


class TestLiveRoundFour(OrderfulCase):
    def _live_params(self):
        original = OrderfulClient.params

        def params(client):
            values = dict(original(client))
            values['test_mode'] = False
            values['sender_id'] = 'MAPLECASE'
            values['api_key'] = 'test-key'
            return values

        return patch.object(OrderfulClient, 'params', params)

    def _partial_856(self):
        self.granola.product_tmpl_id.tracking = 'lot'
        lot_a = self.env['stock.lot'].create({'name': 'PART-A', 'product_id': self.granola.id})
        lot_b = self.env['stock.lot'].create({'name': 'PART-B', 'product_id': self.granola.id})
        order = self._draft_order('NW-PO-PART', qty=2)
        order.action_confirm()
        picking = order.picking_ids
        picking.move_ids.quantity = 2
        picking.move_ids.picked = True
        line = picking.move_line_ids[:1]
        extra = line.copy({'quantity': 0.63, 'lot_id': lot_a.id})
        line.write({'quantity': 1.0, 'lot_id': lot_b.id})
        extra.quantity = 0.63
        picking.with_context(skip_backorder=True, skip_expired=True).button_validate()
        self.trading.include_lot_expiry = True
        message = self.env['dt.edi.message'].search([
            ('picking_id', '=', picking.id),
            ('document_type', '=', '856'),
        ])
        message.action_rebuild()
        self.assertEqual(message.state, 'error')
        self.assertEqual(message.error_kind, 'build')
        return message

    def _expired_856(self):
        self.granola.product_tmpl_id.tracking = 'lot'
        lot = self.env['stock.lot'].create({'name': 'OLD-SEND', 'product_id': self.granola.id})
        if 'expiration_date' not in lot._fields:
            self.skipTest('product expiry dates are not installed')
        lot.expiration_date = datetime.now() - timedelta(days=10)
        order = self._draft_order('NW-PO-OLD-SEND', qty=1)
        order.action_confirm()
        picking = order.picking_ids
        picking.move_ids.write({'quantity': 1, 'picked': True})
        picking.move_line_ids.write({'lot_id': lot.id, 'quantity': 1})
        picking.date_done = datetime.now()
        picking.with_context(skip_backorder=True, skip_expired=True).button_validate()
        self.trading.include_lot_expiry = True
        self.trading.expired_lot_policy = 'block'
        message = self.env['dt.edi.message'].search([
            ('picking_id', '=', picking.id),
            ('document_type', '=', '856'),
        ])
        message.action_rebuild()
        self.assertEqual(message.state, 'error')
        self.assertEqual(message.error_kind, 'build')
        self.assertIn('before the ship date', message.error_text)
        return message

    def test_a_stuck_send_becomes_unknown_and_is_not_resent(self):
        message = self.env['dt.edi.message'].create({
            'direction': 'out',
            'document_type': '855',
            'state': 'ready',
            'partner_id': self.customer.id,
            'trading_partner_id': self.trading.id,
            'payload': '{}',
        })
        message._write_unlocked({
            'state': 'sending',
            'sending_since': fields.Datetime.now() - timedelta(minutes=30),
        })
        fresh = message.copy({
            'state': 'sending',
            'sending_since': fields.Datetime.now(),
            'payload': '{}',
        })
        posts = []

        def http(client, method, url, headers, body):
            posts.append(method)
            return 200, '[]'

        with self._http(http):
            self.env['dt.edi.message']._recover_stuck_sending()
        message.invalidate_recordset()
        fresh.invalidate_recordset()
        self.assertEqual(message.state, 'unknown')
        self.assertEqual(fresh.state, 'sending')
        self.assertFalse(posts)
        with self.assertRaises(UserError) as refused:
            message.action_send()
        self.assertIn('Force resend', str(refused.exception))
        self.assertEqual(message.state, 'unknown')

        with self.assertRaises(UserError) as inflight:
            fresh.with_user(self.edi_user).action_mark_unknown()
        self.assertIn('stuck', str(inflight.exception).lower())
        self.assertEqual(fresh.state, 'sending')
        stuck = fresh.copy({
            'state': 'sending',
            'sending_since': fields.Datetime.now() - timedelta(minutes=30),
            'payload': '{}',
        })
        stuck.with_user(self.edi_user).action_mark_unknown()
        stuck.invalidate_recordset()
        self.assertEqual(stuck.state, 'unknown')
        self.assertFalse(posts)

    def test_build_errors_are_not_posted(self):
        partial = self._partial_856()
        posts = []

        def http(client, method, url, headers, body):
            posts.append(method)
            return 201, json.dumps({'id': 'should-not-post'})

        with self._live_params(), self._http(http):
            with self.assertRaises(UserError) as sent:
                partial.action_send()
            self.assertIn('build errors', str(sent.exception).lower())
            with self.assertRaises(UserError):
                partial.action_retry()
            partial._write_unlocked({'state': 'sent', 'orderful_transaction_id': 'already-1'})
            with self.assertRaises(UserError) as forced:
                partial.action_force_resend()
            self.assertIn('build errors', str(forced.exception).lower())
        self.assertFalse(posts)
        partial.invalidate_recordset()
        self.assertEqual(partial.error_kind, 'build')

    def test_an_expired_lot_is_not_posted(self):
        message = self._expired_856()
        posts = []

        def http(client, method, url, headers, body):
            posts.append(method)
            return 201, json.dumps({'id': 'should-not-post'})

        with self._live_params(), self._http(http):
            with self.assertRaises(UserError):
                message.action_send()
            with self.assertRaises(UserError):
                message.action_retry()
        self.assertFalse(posts)
        self.assertEqual(message.error_kind, 'build')

    def test_rebuild_of_a_rejected_document_uses_a_new_control_number(self):
        order = self._draft_order('NW-PO-REJ', qty=1)
        order.action_confirm()
        message = self.env['dt.edi.message'].search([
            ('sale_order_id', '=', order.id),
            ('document_type', '=', '855'),
        ])
        old_st = message.control_number
        old_gs = message.group_control_number
        message._write_unlocked({
            'state': 'rejected',
            'ack_flag': 'rejected',
            'orderful_transaction_id': 'rej-855',
        })
        form = self.env.ref('dt_edi_orderful.dt_edi_message_view_form')
        self.assertIn('rejected', form.arch)
        self.assertIn('action_rebuild', form.arch)
        message.action_rebuild()
        self.assertNotEqual(message.control_number, old_st)
        self.assertNotEqual(message.group_control_number, old_gs)
        self.assertFalse(message.ack_flag)
        self.assertFalse(message.orderful_transaction_id)
        self.assertTrue(message.prior_message_id)
        self.assertEqual(message.prior_message_id.control_number, old_st)
        self.assertEqual(message.prior_message_id.group_control_number, old_gs)
        self.assertEqual(message.prior_message_id.orderful_transaction_id, 'rej-855')
        self.assertEqual(message.prior_message_id.state, 'rejected')
        self.assertTrue(any(old_st in (note.body or '') for note in message.message_ids))
        posts = []

        def http(client, method, url, headers, body):
            posts.append(method)
            return 201, json.dumps({'id': 'same-st'})

        stuck = message.copy({
            'state': 'rejected',
            'ack_flag': 'rejected',
            'control_number': old_st,
            'group_control_number': old_gs,
            'payload': message.prior_message_id.payload,
            'orderful_transaction_id': False,
            'prior_message_id': False,
        })
        with self._live_params(), self._http(http):
            with self.assertRaises(UserError) as forced:
                stuck.action_force_resend()
        self.assertIn('rebuilt', str(forced.exception).lower())
        self.assertFalse(posts)
        self.assertEqual(stuck.control_number, old_st)

    def test_an_864_without_references_stays_unlinked(self):
        outbound = self.env['dt.edi.message'].create({
            'direction': 'out',
            'document_type': '810',
            'state': 'sent',
            'po_number': 'NW-PO-OTHER',
            'control_number': '8101',
            'trading_partner_id': self.trading.id,
            'partner_id': self.customer.id,
            'payload': '{}',
            'orderful_transaction_id': 'out-8101',
        })
        payload = {
            'id': 'text-empty',
            'sender': {'isaId': 'NORTHWIND'},
            'type': {'name': '864_TEXT_MESSAGE'},
            'message': {'transactionSets': [{
                'transactionSetHeader': [{
                    'transactionSetIdentifierCode': '864',
                    'transactionSetControlNumber': '7777',
                }],
            }]},
        }
        stored = self.env['dt.edi.message']._ingest_inbound_transaction(payload, OrderfulClient(self.env))
        self.assertFalse(stored.related_message_id)
        self.assertNotEqual(stored.related_message_id, outbound)
        self.assertTrue(any('unlinked' in (note.body or '') for note in stored.message_ids))

    def test_an_864_does_not_link_on_its_own_st02(self):
        outbound = self.env['dt.edi.message'].create({
            'direction': 'out',
            'document_type': '856',
            'state': 'sent',
            'control_number': '8641',
            'trading_partner_id': self.trading.id,
            'partner_id': self.customer.id,
            'payload': '{}',
            'orderful_transaction_id': 'out-8641',
        })
        payload = {
            'id': 'text-collision',
            'sender': {'isaId': 'NORTHWIND'},
            'type': {'name': '864_TEXT_MESSAGE'},
            'message': {'transactionSets': [{
                'transactionSetHeader': [{
                    'transactionSetIdentifierCode': '864',
                    'transactionSetControlNumber': '8641',
                }],
            }]},
        }
        stored = self.env['dt.edi.message']._ingest_inbound_transaction(payload, OrderfulClient(self.env))
        self.assertFalse(stored.related_message_id)
        self.assertNotEqual(stored.related_message_id, outbound)
        self.assertTrue(any('unlinked' in (note.body or '') for note in stored.message_ids))

    def test_a_single_ak2_links_when_ak1_does_not_match(self):
        outbound = self.env['dt.edi.message'].create({
            'direction': 'out',
            'document_type': '855',
            'state': 'sent',
            'control_number': '5001',
            'group_control_number': '5002',
            'trading_partner_id': self.trading.id,
            'partner_id': self.customer.id,
            'payload': '{}',
            'orderful_transaction_id': 'out-5001',
        })
        payload = {
            'id': 'ack-mismatch',
            'sender': {'isaId': 'NORTHWIND'},
            'type': {'name': '997_FUNCTIONAL_ACKNOWLEDGMENT'},
            'message': {'transactionSets': [{
                'transactionSetHeader': [{'transactionSetIdentifierCode': '997'}],
                'functionalGroupResponseHeader': [{'groupControlNumber': '9999'}],
                'AK2_loop': [{
                    'transactionSetResponseHeader': [{
                        'transactionSetIdentifierCode': '855',
                        'transactionSetControlNumber': '5001',
                    }],
                    'transactionSetResponseTrailer': [{'transactionSetAcknowledgmentCode': 'A'}],
                }],
            }]},
        }
        ack = self.env['dt.edi.message']._ingest_inbound_transaction(payload, OrderfulClient(self.env))
        self.assertEqual(ack.related_message_id, outbound)
        self.assertTrue(any('does not match' in (note.body or '') for note in ack.message_ids))
        none = {
            'id': 'ack-none',
            'sender': {'isaId': 'NORTHWIND'},
            'type': {'name': '997_FUNCTIONAL_ACKNOWLEDGMENT'},
            'message': {'transactionSets': [{
                'transactionSetHeader': [{'transactionSetIdentifierCode': '997'}],
                'AK2_loop': [{
                    'transactionSetResponseHeader': [{
                        'transactionSetIdentifierCode': '810',
                        'transactionSetControlNumber': '0000',
                    }],
                    'transactionSetResponseTrailer': [{'transactionSetAcknowledgmentCode': 'A'}],
                }],
            }]},
        }
        missing = self.env['dt.edi.message']._ingest_inbound_transaction(none, OrderfulClient(self.env))
        self.assertFalse(missing.related_message_id)
        self.assertEqual(missing.ack_flag, 'ambiguous')

    def test_a_997_reject_does_not_reject_a_document_that_was_never_sent(self):
        ready = self.env['dt.edi.message'].create({
            'direction': 'out',
            'document_type': '855',
            'state': 'ready',
            'control_number': '6001',
            'group_control_number': '6002',
            'trading_partner_id': self.trading.id,
            'partner_id': self.customer.id,
            'payload': '{}',
        })
        payload = {
            'id': 'ack-ready',
            'sender': {'isaId': 'NORTHWIND'},
            'type': {'name': '997_FUNCTIONAL_ACKNOWLEDGMENT'},
            'message': {'transactionSets': [{
                'transactionSetHeader': [{'transactionSetIdentifierCode': '997'}],
                'AK2_loop': [{
                    'transactionSetResponseHeader': [{
                        'transactionSetIdentifierCode': '855',
                        'transactionSetControlNumber': '6001',
                    }],
                    'transactionSetResponseTrailer': [{'transactionSetAcknowledgmentCode': 'R'}],
                }],
            }]},
        }
        self.env['dt.edi.message']._ingest_inbound_transaction(payload, OrderfulClient(self.env))
        self.assertEqual(ready.state, 'ready')
        self.assertEqual(ready.ack_flag, 'rejected')
        self.assertTrue(any('never sent' in (note.body or '') for note in ready.message_ids))

    def test_rebuild_without_sales_access_is_a_clear_error(self):
        order = self._draft_order('NW-PO-ACL', qty=1)
        order.action_confirm()
        message = self.env['dt.edi.message'].search([
            ('sale_order_id', '=', order.id),
            ('document_type', '=', '855'),
        ])

        def blocked(*args, **kwargs):
            raise AccessError('raw sale.order')

        with patch.object(type(message), '_compose_855', blocked):
            with self.assertRaises(UserError) as caught:
                message.with_user(self.edi_user).action_rebuild()
        self.assertIn('not readable', str(caught.exception))
        self.assertNotIn('Traceback', str(caught.exception))

    def test_a_lowered_sscc_sequence_stays_above_stored_marks(self):
        company = self.env.company
        company.dt_edi_gs1_prefix = '0012345'
        company.dt_edi_sscc_extension = '0'
        first = company._dt_edi_next_sscc_mark()
        self.env['dt.edi.message'].create({
            'direction': 'out',
            'document_type': '856',
            'state': 'ready',
            'partner_id': self.customer.id,
            'trading_partner_id': self.trading.id,
            'sscc_mark': first,
            'payload': '{}',
        })
        sequence = self.env['ir.sequence'].sudo().search([('code', '=', 'dt.edi.sscc')], limit=1)
        sequence.number_next_actual = 1
        second = company._dt_edi_next_sscc_mark()
        self.assertNotEqual(first, second)
        self.assertGreater(int(second[2:-1]), int(first[2:-1]))
