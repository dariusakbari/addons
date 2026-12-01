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
        serial = self._dt_edi_next_sscc_serial()
        try:
            sscc = build_sscc18(self.dt_edi_sscc_extension or '0', prefix, serial)
        except ValueError as err:
            raise UserError(str(err)) from err
        return sscc_mark(sscc)

    def _dt_edi_next_sscc_serial(self):
        """Next serial from the sequence, recreating it above any SSCC already stored.

        A missing sequence must not start again at 1 while marks are already in use.
        """
        self.ensure_one()
        sequence = self.env['ir.sequence'].sudo().search([('code', '=', 'dt.edi.sscc')], limit=1)
        highest = self._dt_edi_max_sscc_serial()
        if not sequence:
            sequence = self.env['ir.sequence'].sudo().create({
                'name': 'EDI SSCC serial',
                'code': 'dt.edi.sscc',
                'padding': 1,
                'number_next': highest + 1,
                'company_id': False,
            })
        elif sequence.number_next_actual <= highest:
            sequence.number_next_actual = highest + 1
        return sequence.next_by_id()

    def _dt_edi_max_sscc_serial(self):
        prefix = (self.dt_edi_gs1_prefix or '').strip()
        extension = (self.dt_edi_sscc_extension or '0').strip() or '0'
        highest = 0
        marks = self.env['dt.edi.message'].sudo().search([('sscc_mark', '!=', False)]).mapped('sscc_mark')
        for mark in marks:
            digits = ''.join(character for character in (mark or '') if character.isdigit())
            if digits.startswith('00') and len(digits) >= 20:
                digits = digits[2:20]
            if len(digits) != 18 or not digits.startswith(extension + prefix):
                continue
            serial_text = digits[1 + len(prefix):-1]
            if serial_text.isdigit():
                highest = max(highest, int(serial_text))
        return highest
