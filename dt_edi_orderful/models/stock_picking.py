# License OPL-1. See the module manifest license key.
import logging

from odoo import _, fields, models

_logger = logging.getLogger(__name__)


class StockPicking(models.Model):
    _inherit = 'stock.picking'

    dt_edi_message_ids = fields.One2many('dt.edi.message', 'picking_id', string="EDI messages")
    dt_edi_message_count = fields.Integer(compute='_compute_dt_edi_message_count')

    def _compute_dt_edi_message_count(self):
        for picking in self:
            picking.dt_edi_message_count = len(picking.dt_edi_message_ids)

    def button_validate(self):
        res = super().button_validate()
        done = self.filtered(lambda picking: picking.state == 'done' and picking.picking_type_id.code == 'outgoing')
        for picking in done:
            try:
                with self.env.cr.savepoint():
                    self.env['dt.edi.message']._queue_856(picking)
            except Exception:
                _logger.exception("EDI 856 was not built for delivery %s", picking.display_name)
                picking.message_post(body=_(
                    "The 856 could not be built. The delivery was still validated."
                ))
        return res

    def action_view_edi_messages(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _('EDI messages'),
            'res_model': 'dt.edi.message',
            'view_mode': 'list,form',
            'domain': [('picking_id', '=', self.id)],
        }
