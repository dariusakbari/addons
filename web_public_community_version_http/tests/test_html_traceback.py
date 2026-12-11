# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0.html).

from odoo.tests import HttpCase, tagged


@tagged('post_install', '-at_install', 'public_community')
class TestPublicHtmlTraceback(HttpCase):

    def test_public_html_error_values_have_no_traceback(self):
        code, values = self.env['ir.http']._get_exception_code_values(RuntimeError('boom'))
        self.assertEqual(code, 500)
        self.assertEqual(values['traceback'], '')

    def test_anonymous_debug_404_has_no_traceback(self):
        response = self.url_open('/no-such-public-community-page?debug=1')
        self.assertNotIn('Traceback (most recent call last)', response.text)
        self.assertNotIn('id="exception_traceback"', response.text)
