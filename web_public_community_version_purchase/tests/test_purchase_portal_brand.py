# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0.html).

from odoo import Command
from odoo.tests import HttpCase, tagged


@tagged('post_install', '-at_install', 'public_community')
class TestPurchasePortalBrand(HttpCase):

    def test_purchase_portal_modal_keeps_link_and_drops_promo(self):
        arch = self.env.ref('purchase.portal_my_purchase_order').get_combined_arch()
        self.assertNotIn('Not using Odoo', arch)
        self.assertNotIn('odoo.com', arch)
        self.assertNotIn('Start on Odoo', arch)
        self.assertIn('portal_connect_software_modal', arch)
        self.assertIn('copy-button', arch)
        self.assertIn('Document link', arch)

        partner = self.env['res.partner'].create({'name': 'Public community vendor'})
        product = self.env['product.product'].create({
            'name': 'Public community supply',
            'list_price': 8.0,
            'taxes_id': [Command.clear()],
            'supplier_taxes_id': [Command.clear()],
        })
        order = self.env['purchase.order'].create({
            'partner_id': partner.id,
            'order_line': [Command.create({
                'product_id': product.id,
                'product_qty': 1.0,
                'price_unit': 8.0,
            })],
        })
        page = self.url_open(order.get_portal_url())
        self.assertEqual(page.status_code, 200, page.text[:500])
        self.assertNotIn('Not using Odoo', page.text)
        self.assertNotIn('odoo.com', page.text)
        self.assertNotIn('Start on Odoo', page.text)
        self.assertIn('portal_connect_software_modal', page.text)
        self.assertIn('Copy', page.text)
        self.assertIn('Document link', page.text)
