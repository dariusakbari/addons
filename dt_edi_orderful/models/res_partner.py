# License OPL-1. See the module manifest license key.
from odoo import fields, models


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

    def _compute_dt_edi_trading_partner_id(self):
        Trading = self.env['dt.edi.partner']
        for partner in self:
            commercial = partner.commercial_partner_id
            partner.dt_edi_trading_partner_id = Trading.search(
                [('partner_id', '=', commercial.id)],
                limit=1,
            )
