# License OPL-1. See the module manifest license key.
from odoo import api, fields, models


class DtEdiBuyerCode(models.Model):
    _name = 'dt.edi.buyer.code'
    _description = 'EDI buyer article number'
    _order = 'partner_id, code'

    partner_id = fields.Many2one(
        'res.partner',
        string="Customer",
        required=True,
        ondelete='cascade',
        index=True,
        help="The customer company this article number belongs to.",
    )
    product_id = fields.Many2one(
        'product.product',
        string="Product",
        required=True,
        ondelete='cascade',
        index=True,
    )
    product_tmpl_id = fields.Many2one(
        'product.template',
        string="Product template",
        related='product_id.product_tmpl_id',
        store=True,
        index=True,
    )
    code = fields.Char(string="Buyer article number", required=True, index=True)
    case_uom_id = fields.Many2one(
        'uom.uom',
        string="Case unit",
        help="Case size for this buyer article. Leave empty to use the product's packaging unit.",
    )
    company_id = fields.Many2one(
        'res.company',
        string="Company",
        default=lambda self: self.env.company,
        index=True,
    )

    _partner_product_uniq = models.Constraint(
        'unique(partner_id, product_id)',
        'This product already has a buyer article number for that customer.',
    )
    _partner_code_uniq = models.Constraint(
        'unique(partner_id, code)',
        'This buyer article number is already used for that customer.',
    )

    @api.model_create_multi
    def create(self, vals_list):
        cleaned = []
        for vals in vals_list:
            vals = dict(vals)
            if vals.get('code'):
                vals['code'] = vals['code'].strip()
            cleaned.append(vals)
        return super().create(cleaned)

    def write(self, vals):
        vals = dict(vals)
        if vals.get('code'):
            vals['code'] = vals['code'].strip()
        return super().write(vals)
