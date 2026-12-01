# License OPL-1. See the module manifest license key.
from odoo.exceptions import AccessError, UserError

from odoo.addons.dt_edi_orderful.tests.common import OrderfulCase


class TestSecurity(OrderfulCase):
    def test_sales_user_can_read_but_not_send(self):
        order = self._draft_order('NW-PO-5005')
        order.action_confirm()
        message = self.env['dt.edi.message'].search([
            ('sale_order_id', '=', order.id),
            ('document_type', '=', '855'),
        ])
        as_sales = message.with_user(self.sales_user)
        self.assertEqual(as_sales.document_type, '855')
        with self.assertRaises(AccessError):
            as_sales.write({'error_text': 'no'})
        with self.assertRaises(AccessError):
            as_sales.action_send()
        self.assertEqual(message.state, 'ready')

    def test_api_key_is_not_readable_by_sales_or_edi_manager(self):
        self.assertFalse(self.env['ir.config_parameter'].sudo().get_param('dt_edi_orderful.api_key'))
        with self.assertRaises(AccessError):
            self.env['ir.config_parameter'].with_user(self.sales_user).get_param('dt_edi_orderful.api_key')
        with self.assertRaises(AccessError):
            self.env['ir.config_parameter'].with_user(self.edi_user).get_param('dt_edi_orderful.api_key')
        view = self.env.ref('dt_edi_orderful.res_config_settings_view_form')
        self.assertIn('password="True"', view.arch)

    def test_fetch_cron_is_installed_inactive(self):
        cron = self.env.ref('dt_edi_orderful.ir_cron_fetch_850')
        self.assertFalse(cron.active)
        self.assertIn('cron_fetch_inbound_850', cron.code)

    def test_send_without_the_document_enabled_is_blocked(self):
        order = self._draft_order('NW-PO-5006')
        order.action_confirm()
        message = self.env['dt.edi.message'].search([
            ('sale_order_id', '=', order.id),
            ('document_type', '=', '855'),
        ])
        self.trading.enable_855 = False
        self.env['ir.config_parameter'].sudo().set_param('dt_edi_orderful.test_mode', 'False')
        with self.assertRaises(UserError):
            message.with_user(self.edi_user).action_send()
        self.assertEqual(message.state, 'ready')
        self.env['ir.config_parameter'].sudo().set_param('dt_edi_orderful.test_mode', 'True')
        self.trading.enable_855 = True
