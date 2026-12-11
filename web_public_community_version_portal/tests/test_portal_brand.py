# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0.html).

from odoo.tests import HttpCase, tagged


@tagged('post_install', '-at_install', 'public_community')
class TestPortalBrand(HttpCase):

    def test_portal_sidebar_has_no_brand(self):
        html = str(self.env['ir.qweb']._render('portal.portal_record_sidebar', {
            'title': 'Record',
        }))
        self.assertNotIn('Powered by', html)
        self.assertNotIn('odoo.com', html)
        self.assertNotIn('utm_medium=portal', html)
