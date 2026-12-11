# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0.html).

from odoo import models

from odoo.addons.web_public_community_version.version_mask import is_internal_session


class IrHttp(models.AbstractModel):
    _inherit = 'ir.http'

    @classmethod
    def _get_exception_code_values(cls, exception):
        """HTML error pages (http_routing) embed ``traceback`` when debug is on.

        ``?debug=1`` is not restricted to internal users, so an anonymous
        caller could read absolute paths from the rendered page. The JSON
        ``debug`` field is handled separately in ``error_mask``.
        """
        code, values = super()._get_exception_code_values(exception)
        if isinstance(values, dict) and not is_internal_session():
            values['traceback'] = ''
        return code, values
