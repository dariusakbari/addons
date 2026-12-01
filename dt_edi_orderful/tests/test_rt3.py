# License OPL-1. See the module manifest license key.
import json
from datetime import datetime, timedelta
from unittest.mock import patch

from odoo import api
from odoo.exceptions import UserError

from odoo.addons.dt_edi_orderful.models.dt_edi_inbound import _INGEST_INLINE
from odoo.addons.dt_edi_orderful.services.client import OrderfulClient
from odoo.addons.dt_edi_orderful.tests.common import OrderfulCase


class TestLiveRoundThree(OrderfulCase):
    def test_only_one_of_two_sends_posts(self):
        registry = self.env.registry
        self._delete_race(registry, False)
        cr = registry.cursor()
        try:
            cr.execute("SET lock_timeout = '5s'")
            env = api.Environment(cr, api.SUPERUSER_ID, {'dt_edi_allow_http': True})
            partner = env['res.partner'].create({'name': 'Race Buyer', 'is_company': True})
            trading = env['dt.edi.partner'].create({
                'partner_id': partner.id,
                'orderful_isa_id': 'RACE-BUYER',
                'enable_855': True,
            })
            message = env['dt.edi.message'].create({
                'name': 'EDI/RACE',
                'direction': 'out',
                'document_type': '855',
                'state': 'ready',
                'partner_id': partner.id,
                'trading_partner_id': trading.id,
                'payload': json.dumps({'marker': 'RACE'}),
            })
            message_id = message.id
            cr.commit()
        finally:
            cr.close()

        posts = []
        errors = []
        original = OrderfulClient.params

        def params(self):
            values = dict(original(self))
            values['test_mode'] = False
            values['sender_id'] = 'MAPLECASE'
            values['api_key'] = 'test-key'
            return values

        def http(self, method, url, headers, body):
            posts.append(method)
            return 201, json.dumps({'id': 'txn-race-1'})

        holder = registry.cursor()
        try:
            holder.execute("SELECT id FROM dt_edi_message WHERE id = %s FOR UPDATE", [message_id])
            with patch('odoo.addons.dt_edi_orderful.models.dt_edi_message._SEND_LOCK_TIMEOUT', '200ms'):
                cursor = registry.cursor()
                try:
                    env = api.Environment(cursor, api.SUPERUSER_ID, {'dt_edi_allow_http': True})
                    with self.assertRaises(UserError) as locked:
                        env['dt.edi.message'].browse(message_id)._claim_for_send(('ready', 'error'))
                    self.assertIn('locked', str(locked.exception).lower())
                finally:
                    cursor.rollback()
                    cursor.close()
        finally:
            holder.rollback()
            holder.close()

        with self._http(http), patch.object(OrderfulClient, 'params', params):
            first = registry.cursor()
            second = registry.cursor()
            try:
                env_a = api.Environment(first, api.SUPERUSER_ID, {'dt_edi_allow_http': True})
                env_b = api.Environment(second, api.SUPERUSER_ID, {'dt_edi_allow_http': True})
                body = env_a['dt.edi.message'].browse(message_id)._prepare_send()
                self.assertTrue(env_a['dt.edi.message'].browse(message_id)._claim_for_send(('ready', 'error')))
                with self.assertRaises(UserError) as lost:
                    env_b['dt.edi.message'].browse(message_id).action_send()
                self.assertIn('already being sent', str(lost.exception))
                self.assertFalse(posts)
                env_a['dt.edi.message'].browse(message_id)._post_prepared(body)
                self.assertEqual(posts, ['POST'])
            finally:
                first.rollback()
                second.rollback()
                first.close()
                second.close()
        with registry.cursor() as other:
            other.execute("SELECT state, orderful_transaction_id FROM dt_edi_message WHERE id = %s", [message_id])
            self.assertEqual(other.fetchone(), ('sent', 'txn-race-1'))
        self._delete_race(registry, message_id)

    def test_ack_uses_ak2_and_flags_a_duplicate_control_number(self):
        first = self._outbound('1001', '2001', 'a')
        second = self._outbound('1001', '2001', 'b')
        payload = {
            'id': 'ack-multi',
            'sender': {'isaId': 'NORTHWIND'},
            'type': {'name': '997_FUNCTIONAL_ACKNOWLEDGMENT'},
            'message': {'transactionSets': [{
                'transactionSetHeader': [{'transactionSetIdentifierCode': '997'}],
                'functionalGroupResponseHeader': [{'groupControlNumber': '2001'}],
                'functionalGroupResponseTrailer': [{'functionalGroupAcknowledgeCode': 'E'}],
                'AK2_loop': [
                    {
                        'transactionSetResponseHeader': [{
                            'transactionSetIdentifierCode': '855',
                            'transactionSetControlNumber': '1001',
                        }],
                        'transactionSetResponseTrailer': [{'transactionSetAcknowledgmentCode': 'R'}],
                    },
                    {
                        'transactionSetResponseHeader': [{
                            'transactionSetIdentifierCode': '810',
                            'transactionSetControlNumber': '9999',
                        }],
                        'transactionSetResponseTrailer': [{'transactionSetAcknowledgmentCode': 'A'}],
                    },
                ],
            }]},
        }
        message = self.env['dt.edi.message'].with_context(dt_edi_ingest_inline=True)._ingest_inbound_transaction(
            payload, OrderfulClient(self.env),
        )
        self.assertEqual(message.document_type, '997')
        self.assertEqual(message.ack_flag, 'ambiguous')
        self.assertFalse(message.related_message_id)
        self.assertEqual(first.state, 'sent')
        self.assertEqual(second.state, 'sent')
        self.assertIn('more than one', message.error_text)

        unique = {
            'id': 'ack-unique',
            'sender': {'isaId': 'NORTHWIND'},
            'type': {'name': '997_FUNCTIONAL_ACKNOWLEDGMENT'},
            'message': {'transactionSets': [{
                'transactionSetHeader': [{'transactionSetIdentifierCode': '997'}],
                'functionalGroupResponseHeader': [{'groupControlNumber': '3002'}],
                'AK2_loop': [{
                    'transactionSetResponseHeader': [{
                        'transactionSetIdentifierCode': '855',
                        'transactionSetControlNumber': '3001',
                    }],
                    'transactionSetResponseTrailer': [{'transactionSetAcknowledgmentCode': 'E'}],
                }],
            }]},
        }
        outbound = self._outbound('3001', '3002')
        ack = self.env['dt.edi.message']._ingest_inbound_transaction(unique, OrderfulClient(self.env))
        self.assertEqual(ack.related_message_id, outbound)
        self.assertEqual(outbound.state, 'sent')
        self.assertEqual(outbound.ack_flag, 'accepted_errors')
        rejected = {
            'id': 'ack-reject',
            'sender': {'isaId': 'NORTHWIND'},
            'type': {'name': '997_FUNCTIONAL_ACKNOWLEDGMENT'},
            'message': {'transactionSets': [{
                'transactionSetHeader': [{'transactionSetIdentifierCode': '997'}],
                'AK2_loop': [{
                    'transactionSetResponseHeader': [{'transactionSetControlNumber': '4001'}],
                    'transactionSetResponseTrailer': [{'transactionSetAcknowledgmentCode': 'R'}],
                }],
            }]},
        }
        target = self._outbound('4001', '4002')
        self.env['dt.edi.message']._ingest_inbound_transaction(rejected, OrderfulClient(self.env))
        self.assertEqual(target.state, 'rejected')
        self.assertEqual(target.ack_flag, 'rejected')
        search = self.env.ref('dt_edi_orderful.dt_edi_message_view_search')
        self.assertIn("('state', '=', 'rejected')", search.arch)
        self.assertIn("accepted_errors", search.arch)

    def test_fractional_lot_lines_follow_the_case_rule(self):
        self.granola.product_tmpl_id.tracking = 'lot'
        lot_a = self.env['stock.lot'].create({'name': 'A', 'product_id': self.granola.id})
        lot_b = self.env['stock.lot'].create({'name': 'B', 'product_id': self.granola.id})
        order = self._draft_order('NW-PO-LOTS', qty=2)
        order.action_confirm()
        picking = order.picking_ids
        picking.move_ids.quantity = 2
        picking.move_ids.picked = True
        line = picking.move_line_ids[:1]
        extra = line.copy({'quantity': 0.63, 'lot_id': lot_a.id})
        line.write({'quantity': 1.0, 'lot_id': lot_b.id})
        extra.quantity = 0.63
        picking.with_context(skip_backorder=True).button_validate()
        self.trading.include_lot_expiry = True
        message = self.env['dt.edi.message'].search([
            ('picking_id', '=', picking.id),
            ('document_type', '=', '856'),
        ])
        message.action_rebuild()
        self.assertEqual(message.state, 'error')
        self.assertIn('not a whole number of cases', message.error_text)
        self.trading.allow_fractional_cases = True
        message.action_rebuild()
        self.assertEqual(message.state, 'ready', message.error_text)

    def test_mixed_hst_and_exempt_invoice(self):
        hst = self.env['account.tax'].create({
            'name': 'HST 13%',
            'amount': 13.0,
            'amount_type': 'percent',
            'type_tax_use': 'sale',
        })
        exempt = self.env['account.tax'].create({
            'name': '0% Exempt',
            'amount': 0.0,
            'amount_type': 'percent',
            'type_tax_use': 'sale',
        })
        self.assertEqual(hst._dt_edi_x12_code(), 'BE')
        self.assertFalse(exempt._dt_edi_x12_code())
        order = self._draft_order('NW-PO-TAX', qty=1)
        self.env['sale.order.line'].create({
            'order_id': order.id,
            'product_id': self.oats.id,
            'product_uom_qty': 1,
            'product_uom_id': self.case.id,
            'price_unit': 50.0,
            'dt_edi_line_number': '2',
            'tax_ids': [(6, 0, [exempt.id])],
        })
        order.order_line[0].write({'price_unit': 100.0, 'tax_ids': [(6, 0, [hst.id])]})
        order.action_confirm()
        self.trading.include_tax = True
        self.trading.send_line_tax = True
        self.trading.gst_hst_number = '105411199RT0001'
        invoice = order._create_invoices()
        invoice.action_post()
        message = self.env['dt.edi.message'].search([
            ('invoice_id', '=', invoice.id),
            ('document_type', '=', '810'),
        ])
        message.action_rebuild()
        body = json.loads(message.payload)['message']['transactionSets'][0]
        summary = body['taxInformation']
        self.assertEqual(len(summary), 1)
        self.assertEqual(summary[0]['taxTypeCode'], 'BE')
        self.assertNotEqual(summary[0]['taxTypeCode'], 'GS')
        self.assertEqual(summary[0]['monetaryAmount'], '%.2f' % invoice.amount_tax)
        self.assertGreater(invoice.amount_tax, 0)
        self.assertEqual(summary[0]['taxIdentificationNumber'], '105411199RT0001')
        line_codes = []
        for loop in body['IT1_loop']:
            for tax in loop.get('taxInformation') or []:
                line_codes.append(tax['taxTypeCode'])
        self.assertEqual(line_codes, ['BE'])

    def test_store_numbers_pad_on_output_and_match_without_leading_zeros(self):
        self.trading.store_number_pad = 5
        self.assertEqual(self.trading._outbound_store_number(self.store), '00142')
        other = self.env['res.partner'].create({
            'name': 'Store 758',
            'parent_id': self.customer.id,
            'type': 'delivery',
            'dt_edi_store_number': '758',
        })
        from odoo.exceptions import ValidationError
        with self.assertRaises(ValidationError):
            self.env['res.partner'].create({
                'name': 'Store 00758',
                'parent_id': self.customer.id,
                'type': 'delivery',
                'dt_edi_store_number': '00758',
            })
        matched, ambiguous = self.trading._match_ship_to({
            'entity': 'ST', 'qualifier': '92', 'code': '0758', 'name': 'Store',
        })
        self.assertEqual(matched, other)
        self.assertFalse(ambiguous)

    def test_orderful_id_may_start_with_a_dash_or_underscore(self):
        message = self.env['dt.edi.message'].create({
            'direction': 'out',
            'document_type': '855',
            'state': 'ready',
            'trading_partner_id': self.trading.id,
            'payload': '{}',
        })
        message.write({'orderful_transaction_id': '-abc'})
        self.assertEqual(message.orderful_transaction_id, '-abc')
        message.write({'orderful_transaction_id': '_abc'})
        self.assertEqual(message.orderful_transaction_id, '_abc')

    def test_a_client_cannot_force_inline_ingest(self):
        self.assertIsNot(True, _INGEST_INLINE)
        message = self.env['dt.edi.message'].with_context(dt_edi_ingest_inline=True)
        self.assertIsNot(message.env.context.get('dt_edi_ingest_inline'), _INGEST_INLINE)

    def test_a_missing_sscc_sequence_continues_after_the_highest_mark(self):
        self.env.company.dt_edi_gs1_prefix = '0614141'
        self.env.company.dt_edi_sscc_extension = '0'
        first = self.env.company._dt_edi_next_sscc_mark()
        self.env['dt.edi.message'].create({
            'direction': 'out',
            'document_type': '856',
            'state': 'ready',
            'sscc_mark': first,
            'trading_partner_id': self.trading.id,
            'payload': '{}',
        })
        self.env['ir.sequence'].search([('code', '=', 'dt.edi.sscc')]).unlink()
        second = self.env.company._dt_edi_next_sscc_mark()
        self.assertNotEqual(first, second)
        self.assertGreater(int(second[2:-1]), int(first[2:-1]))

    def test_the_preset_wizard_records_the_old_value(self):
        self.trading.enable_855 = True
        wizard = self.env['dt.edi.loblaw.preset'].create({'partner_id': self.trading.id})
        wizard.action_apply()
        self.assertFalse(self.trading.enable_855)
        self.assertEqual(self.trading.asn_item_date, 'expiration')
        self.assertTrue(any('855 acknowledgement' in (note.body or '') for note in self.trading.message_ids))

    def test_production_date_is_omitted_when_the_lot_has_none(self):
        self.trading.asn_item_date = 'both'
        self.trading.include_lot_expiry = True
        dates = self.env['dt.edi.message']._item_dates(
            self.env['stock.lot'], self.env['stock.move.line'], self.trading,
        )
        self.assertFalse(any(qualifier == '405' for qualifier, _value in dates))

    def test_an_expired_lot_blocks_the_856(self):
        self.granola.product_tmpl_id.tracking = 'lot'
        lot = self.env['stock.lot'].create({'name': 'OLD', 'product_id': self.granola.id})
        if 'expiration_date' not in lot._fields:
            self.skipTest('product expiry dates are not installed')
        lot.expiration_date = datetime.now() - timedelta(days=10)
        order = self._draft_order('NW-PO-EXPIRED', qty=1)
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
        self.assertIn('before the ship date', message.error_text)

    def test_an_864_links_when_one_outbound_matches(self):
        outbound = self.env['dt.edi.message'].create({
            'direction': 'out',
            'document_type': '810',
            'state': 'sent',
            'po_number': 'NW-PO-864',
            'trading_partner_id': self.trading.id,
            'partner_id': self.customer.id,
            'payload': '{}',
            'orderful_transaction_id': 'out-864',
        })
        payload = {
            'id': 'text-864',
            'sender': {'isaId': 'NORTHWIND'},
            'type': {'name': '864_TEXT_MESSAGE'},
            'message': {'transactionSets': [{
                'transactionSetHeader': [{'transactionSetIdentifierCode': '864'}],
                'referenceInformation': [{
                    'referenceIdentificationQualifier': 'PO',
                    'referenceIdentification': 'NW-PO-864',
                }],
            }]},
        }
        stored = self.env['dt.edi.message']._ingest_inbound_transaction(payload, OrderfulClient(self.env))
        self.assertEqual(stored.document_type, '864')
        self.assertEqual(stored.state, 'done')
        self.assertEqual(stored.related_message_id, outbound)

    def _outbound(self, st02, gs06, suffix=''):
        return self.env['dt.edi.message'].create({
            'direction': 'out',
            'document_type': '855',
            'state': 'sent',
            'control_number': st02,
            'group_control_number': gs06,
            'trading_partner_id': self.trading.id,
            'partner_id': self.customer.id,
            'payload': '{}',
            'orderful_transaction_id': 'out-%s-%s-%s' % (st02, gs06, suffix or 'x'),
        })

    def _delete_race(self, registry, message_id):
        cr = registry.cursor()
        try:
            env = api.Environment(cr, api.SUPERUSER_ID, {})
            messages = env['dt.edi.message'].search([('name', '=', 'EDI/RACE')])
            if message_id:
                messages |= env['dt.edi.message'].browse(message_id).exists()
            partners = messages.partner_id
            tradings = messages.trading_partner_id
            tradings |= env['dt.edi.partner'].search([('orderful_isa_id', '=', 'RACE-BUYER')])
            partners |= tradings.partner_id
            messages.unlink()
            tradings.unlink()
            partners.unlink()
            cr.commit()
        finally:
            cr.close()
