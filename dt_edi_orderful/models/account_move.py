# License OPL-1. See the module manifest license key.
import logging

from odoo import _, fields, models

_logger = logging.getLogger(__name__)


class AccountMove(models.Model):
    _inherit = 'account.move'

    dt_edi_message_ids = fields.One2many('dt.edi.message', 'invoice_id', string="EDI messages")
    dt_edi_message_count = fields.Integer(compute='_compute_dt_edi_message_count')

    def _compute_dt_edi_message_count(self):
        for move in self:
            move.dt_edi_message_count = len(move.dt_edi_message_ids)

    def action_post(self):
        res = super().action_post()
        invoices = self.filtered(lambda move: move.state == 'posted' and move.move_type == 'out_invoice')
        for invoice in invoices:
            try:
                with self.env.cr.savepoint():
                    self.env['dt.edi.message']._queue_810(invoice)
            except Exception:
                _logger.exception("EDI 810 was not built for invoice %s", invoice.display_name)
                invoice.message_post(body=_(
                    "The 810 could not be built. The invoice was still posted."
                ))
        return res

    def action_view_edi_messages(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _('EDI messages'),
            'res_model': 'dt.edi.message',
            'view_mode': 'list,form',
            'domain': [('invoice_id', '=', self.id)],
        }
