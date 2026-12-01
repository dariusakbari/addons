# License OPL-1. See the module manifest license key.
from odoo.tests import TransactionCase, tagged

from odoo.addons.dt_edi_orderful.tools.gtin import gs1_check_digit, upc_a_to_gtin14
from odoo.addons.dt_edi_orderful.tools.x12json import count_segments


@tagged('post_install', '-at_install')
class TestGtin(TransactionCase):
    def test_known_gs1_examples(self):
        self.assertEqual(upc_a_to_gtin14('990497300014', '1'), '10990497300011')
        self.assertEqual(upc_a_to_gtin14('036000291452', '1'), '10036000291459')
        self.assertEqual(upc_a_to_gtin14('990497300014', '0'), '00990497300014')

    def test_check_digit_rejects_bad_upc(self):
        with self.assertRaises(ValueError):
            upc_a_to_gtin14('990497300015')
        with self.assertRaises(ValueError):
            upc_a_to_gtin14('99049730001')
        with self.assertRaises(ValueError):
            upc_a_to_gtin14('990497300014', '12')

    def test_gs1_mod10_matches_the_case_example(self):
        body = '1' + '0' + '990497300014'[:11]
        self.assertEqual(body + gs1_check_digit(body), '10990497300011')

    def test_separators_are_ignored(self):
        self.assertEqual(upc_a_to_gtin14('990497-300014'), '10990497300011')

    def test_segment_counter_matches_a_small_transaction_set(self):
        transaction_set = {
            'transactionSetHeader': [{'transactionSetIdentifierCode': '850', 'transactionSetControlNumber': '0001'}],
            'beginningSegmentForPurchaseOrder': [{'purchaseOrderNumber': 'PO1'}],
            'N1_loop': [{
                'partyIdentification': [{'entityIdentifierCode': 'ST', 'name': 'Store'}],
                'partyLocation': [{'addressInformation': '1 Road'}],
            }],
            'transactionSetTrailer': [{'numberOfIncludedSegments': '0', 'transactionSetControlNumber': '0001'}],
        }
        self.assertEqual(count_segments(transaction_set), 5)
