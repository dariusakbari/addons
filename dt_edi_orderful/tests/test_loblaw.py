# License OPL-1. See the module manifest license key.
import json
from datetime import datetime

from odoo.addons.dt_edi_orderful.services.client import OrderfulClient
from odoo.addons.dt_edi_orderful.tests.common import OrderfulCase
from odoo.addons.dt_edi_orderful.tools.gtin import gs1_check_digit
from odoo.addons.dt_edi_orderful.tools.sscc import build_sscc18, sscc_mark


class TestLoblawDsd(OrderfulCase):
    def test_sscc18_uses_the_prefix_extension_and_check_digit(self):
        first = build_sscc18('0', '0614141', '1')
        second = build_sscc18('0', '0614141', '2')
        self.assertEqual(len(first), 18)
        self.assertEqual(len(second), 18)
        self.assertNotEqual(first, second)
        self.assertTrue(first.startswith('00614141'))
        self.assertEqual(first[-1], gs1_check_digit(first[:-1]))
        mark = sscc_mark(first)
        self.assertEqual(mark, '00' + first)
        self.assertEqual(len(mark), 20)
        self.env.company.dt_edi_gs1_prefix = '0614141'
        self.env.company.dt_edi_sscc_extension = '0'
        company_mark = self.env.company._dt_edi_next_sscc_mark()
        self.assertEqual(len(company_mark), 20)
        self.assertTrue(company_mark.startswith('0000614141'))

    def test_loblaw_preset_is_editable(self):
        self.trading.action_apply_loblaw_dsd()
        self.assertFalse(self.trading.enable_855)
        self.assertTrue(self.trading.enable_856)
        self.assertTrue(self.trading.enable_810)
        self.assertEqual(self.trading.qualifier_gtin14, 'UK')
        self.assertEqual(self.trading.product_id_1, 'gtin14')
        self.assertEqual(self.trading.ship_to_id_qualifier, '92')
        self.assertEqual(self.trading.ship_to_match, 'store_number')
        self.assertTrue(self.trading.send_store_number_ref)
        self.assertEqual(self.trading.asn_structure, 'tare')
        self.assertEqual(self.trading.asn_purpose_code, 'ZZ')
        self.assertEqual(self.trading.asn_item_date, 'expiration')
        self.assertTrue(self.trading.include_tax)
        self.assertEqual(self.trading.gst_hst_number or False, False)
        self.trading.enable_855 = True
        self.trading.department_number = '14'
        self.assertTrue(self.trading.enable_855)
        self.assertEqual(self.trading.department_number, '14')

    def test_dsd_856_and_810_follow_the_public_map(self):
        order = self._draft_order('NW-PO-DSD')
        order.action_confirm()
        picking = order.picking_ids
        for move in picking.move_ids:
            move.quantity = move.product_uom_qty
            move.picked = True
        picking.with_context(skip_backorder=True).button_validate()
        self.trading.action_apply_loblaw_dsd()
        self.trading.gst_hst_number = '105411199RT0001'
        self.trading.vendor_number = 'V-100'
        self.env.company.dt_edi_gs1_prefix = '0614141'
        message_856 = self.env['dt.edi.message'].search([
            ('picking_id', '=', picking.id),
            ('document_type', '=', '856'),
        ])
        message_856.action_rebuild()
        asn = json.loads(message_856.payload)['message']['transactionSets'][0]
        self.assertEqual(message_856.state, 'ready', message_856.error_text)
        bsn = asn['beginningSegmentForShipNotice'][0]
        self.assertEqual(bsn['transactionSetPurposeCode'], 'ZZ')
        self.assertEqual(bsn['hierarchicalStructureCode'], '0001')
        self.assertLessEqual(len(bsn['shipmentIdentification']), 12)
        codes = [level['hierarchicalLevel'][0]['hierarchicalLevelCode'] for level in asn['HL_loop']]
        self.assertEqual(codes[:3], ['S', 'O', 'T'])
        self.assertEqual(codes[-1], 'I')
        self.assertEqual(codes.count('T'), 1)
        mark = asn['HL_loop'][2]['marksAndNumbersInformation'][0]['marksAndNumbers']
        self.assertEqual(len(mark), 20)
        self.assertTrue(mark.startswith('00'))
        self.assertFalse(asn['HL_loop'][0]['hierarchicalLevel'][0].get('hierarchicalParentIDNumber'))
        self.assertEqual(asn['transactionTotals'][0]['numberOfLineItems'], str(len(asn['HL_loop'])))
        self.assertEqual(asn['HL_loop'][0]['referenceInformation'][0]['referenceIdentificationQualifier'], 'BM')
        qualifiers = [item['dateTimeQualifier'] for item in asn['HL_loop'][0]['dateTimeReference']]
        self.assertIn('011', qualifiers)
        self.assertIn('017', qualifiers)
        self.assertEqual(
            asn['HL_loop'][1]['referenceInformation'][0]['referenceIdentification'],
            '00142',
        )
        item = asn['HL_loop'][-1]['itemIdentification'][0]
        self.assertEqual(item['productServiceIDQualifier'], 'UK')
        self.assertEqual(item['productServiceID'], '10990497300011')

        invoice = order._create_invoices()
        invoice.action_post()
        message_810 = self.env['dt.edi.message'].search([
            ('invoice_id', '=', invoice.id),
            ('document_type', '=', '810'),
        ])
        message_810.action_rebuild()
        invoice_set = json.loads(message_810.payload)['message']['transactionSets'][0]
        refs = {
            ref['referenceIdentificationQualifier']: ref['referenceIdentification']
            for ref in invoice_set['referenceInformation']
        }
        self.assertEqual(refs['IT'], '00142')
        self.assertEqual(refs['DP'], '14')
        self.assertEqual(refs['VR'], 'V-100')
        self.assertIn('date1', invoice_set['beginningSegmentForInvoice'][0])
        self.assertEqual(invoice_set['dateTimeReference'][0]['dateTimeQualifier'], '002')
        self.assertNotIn('taxInformation', invoice_set)

    def test_lot_dates_follow_the_partner_choice(self):
        self.granola.product_tmpl_id.tracking = 'lot'
        lot = self.env['stock.lot'].create({
            'name': 'LOT-DSD',
            'product_id': self.granola.id,
        })
        if 'expiration_date' in lot._fields:
            lot.expiration_date = datetime(2026, 6, 1, 12, 0, 0)
        if 'production_date' in lot._fields:
            lot.production_date = datetime(2026, 1, 2, 8, 0, 0)
        self.trading.include_lot_expiry = True
        self.trading.asn_item_date = 'both'
        dates = self.env['dt.edi.message']._item_dates(
            lot, self.env['stock.move.line'], self.trading,
        )
        qualifiers = [qualifier for qualifier, _value in dates]
        if 'expiration_date' in lot._fields:
            self.assertIn('036', qualifiers)
        if 'production_date' in lot._fields:
            self.assertIn('405', qualifiers)
        self.trading.asn_item_date = 'production'
        production_only = self.env['dt.edi.message']._item_dates(
            lot, self.env['stock.move.line'], self.trading,
        )
        self.assertFalse(any(qualifier == '036' for qualifier, _value in production_only))
        level = self.env['dt.edi.message']._item_level(self.trading, {
            'product': self.granola,
            'case_uom': self.case,
            'qty': 1,
            'line_number': '1',
            'lot': 'LOT-DSD',
            'dates': [('036', datetime(2026, 6, 1).date())],
        }, '3', '4', [])
        self.assertEqual(level['referenceInformation'][0]['referenceIdentification'], 'LOT-DSD')
        self.assertEqual(level['dateTimeReference'][0]['dateTimeQualifier'], '036')

    def test_997_links_to_the_outbound_and_864_is_not_an_order(self):
        outbound = self.env['dt.edi.message'].create({
            'direction': 'out',
            'document_type': '855',
            'state': 'sent',
            'control_number': '1688',
            'trading_partner_id': self.trading.id,
            'partner_id': self.customer.id,
            'payload': '{}',
            'orderful_transaction_id': 'out-1688',
        })
        ack = {
            'id': 'ack-1688',
            'sender': {'isaId': 'NORTHWIND'},
            'type': {'name': '997_FUNCTIONAL_ACKNOWLEDGMENT'},
            'message': {'transactionSets': [{
                'transactionSetHeader': [{'transactionSetIdentifierCode': '997'}],
                'AK2_loop': [{
                    'transactionSetResponseHeader': [{
                        'transactionSetIdentifierCode': '855',
                        'transactionSetControlNumber': '1688',
                    }],
                    'transactionSetResponseTrailer': [{
                        'transactionSetAcknowledgmentCode': 'A',
                    }],
                }],
            }]},
        }
        message = self.env['dt.edi.message']._ingest_inbound_transaction(ack, OrderfulClient(self.env))
        self.assertEqual(message.document_type, '997')
        self.assertEqual(message.state, 'done')
        self.assertEqual(message.related_message_id, outbound)
        self.assertFalse(message.sale_order_id)

        text = {
            'id': 'text-1',
            'sender': {'isaId': 'NORTHWIND'},
            'type': {'name': '864_TEXT_MESSAGE'},
            'message': {'transactionSets': [{
                'transactionSetHeader': [{'transactionSetIdentifierCode': '864'}],
            }]},
        }
        stored = self.env['dt.edi.message']._ingest_inbound_transaction(text, OrderfulClient(self.env))
        self.assertEqual(stored.document_type, '864')
        self.assertEqual(stored.state, 'done')
        self.assertFalse(stored.sale_order_id)
