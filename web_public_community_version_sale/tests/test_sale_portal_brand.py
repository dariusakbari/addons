# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0.html).

from odoo import Command
from odoo.tests import HttpCase, tagged


@tagged('post_install', '-at_install', 'public_community')
class TestSalePortalBrand(HttpCase):

    def test_sale_portal_modal_keeps_link_and_drops_promo(self):
        arch = self.env.ref('sale.sale_order_portal_template').get_combined_arch()
        self.assertNotIn('Not using Odoo', arch)
        self.assertNotIn('odoo.com', arch)
        self.assertNotIn('Start on Odoo', arch)
        self.assertIn('sale_portal_connect_software_modal', arch)
        self.assertIn('copy-button', arch)
        self.assertIn('Document link', arch)

        partner = self.env['res.partner'].create({'name': 'Public community buyer'})
        product = self.env['product.product'].create({
            'name': 'Public community widget',
            'list_price': 10.0,
            'taxes_id': [Command.clear()],
        })
        order = self.env['sale.order'].create({
            'partner_id': partner.id,
            'order_line': [Command.create({
                'product_id': product.id,
                'product_uom_qty': 1.0,
            })],
        })
        page = self.url_open(order.get_portal_url())
        self.assertEqual(page.status_code, 200, page.text[:500])
        self.assertNotIn('Not using Odoo', page.text)
        self.assertNotIn('odoo.com', page.text)
        self.assertNotIn('Start on Odoo', page.text)
        self.assertIn('sale_portal_connect_software_modal', page.text)
        self.assertIn('Copy', page.text)
        self.assertIn('Document link', page.text)
