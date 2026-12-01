# License OPL-1. See the module manifest license key.
from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError
from odoo.tools.misc import str2bool

from odoo.addons.dt_edi_orderful.services.client import (
    base_url_error_message,
    orderful_base_url_is_rejected,
)


class ResConfigSettings(models.TransientModel):
    _inherit = 'res.config.settings'

    # Stored as the text "True" or "False". A Boolean config parameter cannot
    # do this: Odoo deletes the parameter when the value is false, and a
    # missing Test mode parameter must mean "on".
    orderful_test_mode = fields.Boolean(
        string="Test mode",
        default=True,
        help="When Test mode is on, Odoo never sends anything to Orderful. "
             "Outbound documents are built and stored only. Test mode is on until an administrator turns it off.",
    )
    orderful_auto_send = fields.Boolean(
        string="Send outbound documents automatically",
        default=False,
        help="Off by default. When on, confirming a sales order, validating a delivery "
             "or posting an invoice also tries to send the EDI document. Test mode still blocks the send.",
    )
    orderful_base_url = fields.Char(
        string="Orderful base URL",
        config_parameter='dt_edi_orderful.base_url',
        default='https://api.orderful.com',
    )
    orderful_api_key = fields.Char(
        string="Orderful API key",
        config_parameter='dt_edi_orderful.api_key',
        help="Stored as a system parameter. Only administrators can read it. It is masked on this form.",
    )
    orderful_sender_id = fields.Char(
        string="Sender ID",
        config_parameter='dt_edi_orderful.sender_id',
        help="Our ISA ID on Orderful. This is the sender of outbound 855, 856 and 810 documents.",
    )
    orderful_sender_qualifier = fields.Char(
        string="Sender ID qualifier",
        config_parameter='dt_edi_orderful.sender_qualifier',
        default='ZZ',
        help="ISA qualifier for our sender ID. The Orderful JSON API sends the ISA ID itself. "
             "The qualifier is kept for the implementation guide and is not hard-coded into the JSON.",
    )
    orderful_stream = fields.Selection(
        [('test', 'Test'), ('live', 'Live')],
        string="Orderful stream",
        config_parameter='dt_edi_orderful.stream',
        default='test',
        help="Stream used when a send is allowed. Leave this on Test until the partnership is ready to go live. "
             "Turning Test mode off does not by itself switch the stream to Live.",
    )
    orderful_poller_bucket_id = fields.Char(
        string="Inbound poller bucket ID",
        config_parameter='dt_edi_orderful.poller_bucket_id',
        help="Orderful communication-channel bucket that receives inbound 850s.",
    )
    orderful_fetch_limit = fields.Integer(
        string="Fetch limit",
        config_parameter='dt_edi_orderful.fetch_limit',
        default=30,
    )

    @api.model
    def get_values(self):
        res = super().get_values()
        icp = self.env['ir.config_parameter'].sudo()
        test_raw = icp.get_param('dt_edi_orderful.test_mode')
        auto_raw = icp.get_param('dt_edi_orderful.auto_send')
        res['orderful_test_mode'] = str2bool(test_raw if test_raw not in (False, None, '') else 'True')
        res['orderful_auto_send'] = str2bool(auto_raw) if auto_raw else False
        return res

    def set_values(self):
        if not self.env.user.has_group('base.group_system'):
            raise AccessError(_("Only administrators can change Orderful settings."))
        allow_raw = self.env['ir.config_parameter'].sudo().get_param('dt_edi_orderful.allow_custom_base_url')
        allow_custom = str2bool(allow_raw) if allow_raw not in (False, None, '') else False
        for settings in self:
            if settings.orderful_base_url and orderful_base_url_is_rejected(
                settings.orderful_base_url, allow_custom=allow_custom,
            ):
                raise UserError(base_url_error_message(self.env))
        super().set_values()
        icp = self.env['ir.config_parameter'].sudo()
        icp.set_param('dt_edi_orderful.test_mode', 'True' if self.orderful_test_mode else 'False')
        icp.set_param('dt_edi_orderful.auto_send', 'True' if self.orderful_auto_send else 'False')
