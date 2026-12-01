# License OPL-1. See the module manifest license key.
import logging

from odoo import _, fields, models

_logger = logging.getLogger(__name__)


class SaleOrder(models.Model):
    _inherit = 'sale.order'

    dt_edi_requested_ship_date = fields.Date(string="EDI requested ship date", copy=False)
    dt_edi_requested_delivery_date = fields.Date(string="EDI requested delivery date", copy=False)
    dt_edi_department = fields.Char(string="EDI department", copy=False)
    dt_edi_po_type_code = fields.Char(string="EDI PO type", copy=False)
    dt_edi_reference_notes = fields.Text(string="EDI references", copy=False)
    dt_edi_message_ids = fields.One2many('dt.edi.message', 'sale_order_id', string="EDI messages")
    dt_edi_message_count = fields.Integer(compute='_compute_dt_edi_message_count')

    def _compute_dt_edi_message_count(self):
        for order in self:
            order.dt_edi_message_count = len(order.dt_edi_message_ids)

    def _dt_edi_trading_partner(self):
        self.ensure_one()
        commercial = self.partner_id.commercial_partner_id
        return self.env['dt.edi.partner'].search([
            ('partner_id', '=', commercial.id),
            ('company_id', 'in', [self.company_id.id, False]),
        ], limit=1)

    def action_confirm(self):
        res = super().action_confirm()
        for order in self:
            try:
                with self.env.cr.savepoint():
                    self.env['dt.edi.message']._queue_855(order)
            except Exception:
                _logger.exception("EDI 855 was not built for sales order %s", order.display_name)
                order.message_post(body=_(
                    "The 855 could not be built. The sales order was still confirmed."
                ))
        return res

    def action_view_edi_messages(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _('EDI messages'),
            'res_model': 'dt.edi.message',
            'view_mode': 'list,form',
            'domain': [('sale_order_id', '=', self.id)],
            'context': {'default_sale_order_id': self.id},
        }


class SaleOrderLine(models.Model):
    _inherit = 'sale.order.line'

    dt_edi_line_number = fields.Char(string="EDI line number", copy=False)
