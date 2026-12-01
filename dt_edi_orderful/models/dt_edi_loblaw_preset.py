# License OPL-1. See the module manifest license key.
from odoo import fields, models


class DtEdiLoblawPreset(models.TransientModel):
    _name = 'dt.edi.loblaw.preset'
    _description = 'Apply the Loblaw DSD preset'

    partner_id = fields.Many2one('dt.edi.partner', required=True)

    def action_apply(self):
        self.ensure_one()
        self.partner_id.action_apply_loblaw_dsd()
        return {'type': 'ir.actions.act_window_close'}
