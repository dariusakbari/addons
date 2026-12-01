# License OPL-1. See the module manifest license key.
import re

from odoo import _, api, fields, models
from odoo.exceptions import ValidationError


class ResPartner(models.Model):
    _inherit = 'res.partner'

    dt_edi_gln = fields.Char(
        string="EDI GLN",
        index=True,
        help="Global Location Number used to match a ship-to when the trading partner is set to match on GLN. "
             "Odoo's own GLN is also accepted when that field is installed.",
    )
    dt_edi_store_number = fields.Char(
        string="EDI store number",
        index=True,
        help="Store number sent by the buyer. Used when the trading partner matches ship-to locations by store number.",
    )
    dt_edi_trading_partner_id = fields.Many2one(
        'dt.edi.partner',
        string="EDI trading partner",
        compute='_compute_dt_edi_trading_partner_id',
    )

    @api.model
    def _normalize_edi_store_number(self, value):
        """Compare store numbers without spaces or leading zeros.

        ``0758``, ``758`` and ``00758`` are the same store. The saved value is
        left as entered.
        """
        if not value:
            return False
        text = re.sub(r'\s+', '', str(value).strip()).casefold()
        if not text:
            return False
        if text.isdigit():
            text = text.lstrip('0') or '0'
        return text

    @api.constrains('dt_edi_store_number', 'parent_id')
    def _check_dt_edi_store_number(self):
        for partner in self.filtered(lambda item: item._normalize_edi_store_number(item.dt_edi_store_number)):
            commercial = partner.commercial_partner_id
            if not self.env['dt.edi.partner'].search_count([('partner_id', '=', commercial.id)], limit=1):
                continue
            number = partner._normalize_edi_store_number(partner.dt_edi_store_number)
            siblings = self.search([('id', 'child_of', commercial.id)])
            siblings = siblings.filtered(
                lambda item: item._normalize_edi_store_number(item.dt_edi_store_number) == number
            )
            if len(siblings) > 1:
                raise ValidationError(_(
                    "Store number %(number)s is already used by another contact of %(customer)s.",
                    number=number,
                    customer=commercial.display_name,
                ))

    def _compute_dt_edi_trading_partner_id(self):
        Trading = self.env['dt.edi.partner']
        for partner in self:
            commercial = partner.commercial_partner_id
            partner.dt_edi_trading_partner_id = Trading.search(
                [('partner_id', '=', commercial.id)],
                limit=1,
            )
