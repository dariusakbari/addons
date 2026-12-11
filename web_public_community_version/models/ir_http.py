# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0.html).

from odoo import api, models

from odoo.addons.web_public_community_version.version_mask import mask_session_version


class IrHttp(models.AbstractModel):
    _inherit = 'ir.http'

    def session_info(self):
        return mask_session_version(self.env, super().session_info())

    @api.model
    def get_frontend_session_info(self):
        return mask_session_version(self.env, super().get_frontend_session_info())
