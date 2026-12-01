# License OPL-1. See the module manifest license key.
from odoo import _, fields, models
from odoo.exceptions import UserError

from odoo.addons.dt_edi_orderful.tools.sscc import build_sscc18, sscc_mark


class ResCompany(models.Model):
    _inherit = 'res.company'

    dt_edi_gs1_prefix = fields.Char(
        string="GS1 company prefix",
        help="Digits assigned by GS1. Used with the extension digit and a serial to build an SSCC-18.",
    )
    dt_edi_sscc_extension = fields.Char(
        string="SSCC extension digit",
        default='0',
        help="One digit in front of the GS1 company prefix on an SSCC-18.",
    )

    def _dt_edi_next_sscc_mark(self):
        """Return the 20-digit MAN value for the next SSCC, or raise when the prefix is missing."""
        self.ensure_one()
        prefix = (self.dt_edi_gs1_prefix or '').strip()
        if not prefix:
            raise UserError(_(
                "Set the GS1 company prefix on %(company)s before building an SSCC.",
                company=self.display_name,
            ))
        serial = self.env['ir.sequence'].next_by_code('dt.edi.sscc') or '1'
        try:
            sscc = build_sscc18(self.dt_edi_sscc_extension or '0', prefix, serial)
        except ValueError as err:
            raise UserError(str(err)) from err
        return sscc_mark(sscc)
