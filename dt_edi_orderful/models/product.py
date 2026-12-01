# License OPL-1. See the module manifest license key.
from odoo import _, fields, models
from odoo.exceptions import UserError

from odoo.addons.dt_edi_orderful.tools.gtin import upc_a_to_gtin14


class ProductTemplate(models.Model):
    _inherit = 'product.template'

    dt_edi_gtin_indicator = fields.Char(
        string="Case GTIN indicator",
        size=1,
        default='1',
        help="GS1 indicator digit used when a case GTIN-14 is computed from the UPC-A. "
             "1 is the usual first packaging level. The implementation guide may require a different digit.",
    )
    dt_edi_buyer_code_ids = fields.One2many(
        'dt.edi.buyer.code',
        'product_tmpl_id',
        string="Buyer article numbers",
    )

    def action_set_case_gtin_from_upc(self):
        """Write the case GTIN-14 onto the product's single packaging unit.

        In Odoo 19 the case barcode lives on ``product.uom``, the link between
        a variant and a unit of measure. ``product.packaging`` no longer exists.
        """
        self.ensure_one()
        if self.product_variant_count != 1:
            raise UserError(_("Set the case GTIN on each variant. This product has more than one."))
        product = self.product_variant_id
        if not product.barcode:
            raise UserError(_("Set the UPC-A on the product barcode before computing a case GTIN-14."))
        case_uoms = self.uom_ids
        if len(case_uoms) != 1:
            raise UserError(_(
                "Add exactly one packaging unit (the case) on the product, then compute the GTIN-14."
            ))
        indicator = (self.dt_edi_gtin_indicator or '1').strip()
        gtin = upc_a_to_gtin14(product.barcode, indicator)
        existing = self.env['product.uom'].search([
            ('product_id', '=', product.id),
            ('uom_id', '=', case_uoms.id),
        ], limit=1)
        if existing:
            if existing.barcode == gtin:
                return True
            raise UserError(_(
                "The case unit already has barcode %(barcode)s. Clear it before replacing it with %(gtin)s.",
                barcode=existing.barcode,
                gtin=gtin,
            ))
        self.env['product.uom'].create({
            'product_id': product.id,
            'uom_id': case_uoms.id,
            'barcode': gtin,
        })
        return True


class ProductProduct(models.Model):
    _inherit = 'product.product'

    dt_edi_buyer_code_ids = fields.One2many(
        'dt.edi.buyer.code',
        'product_id',
        string="Buyer article numbers",
    )
