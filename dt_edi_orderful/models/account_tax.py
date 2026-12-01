# License OPL-1. See the module manifest license key.
from odoo import fields, models


class AccountTax(models.Model):
    _inherit = 'account.tax'

    dt_edi_x12_code = fields.Selection(
        [
            ('BE', 'HST (BE)'),
            ('GS', 'GST (GS)'),
            ('PG', 'QST (PG)'),
            ('AX', 'Tobacco (AX)'),
            ('omit', 'Exempt, omit from the 810'),
        ],
        string="EDI tax type",
        help="Loblaw 810 map, pages 4 and 6. HST is BE and must not be sent as GS. "
             "A 0% exempt tax is omitted: the map's TXI segment is only required when a tax applies.",
    )

    def _dt_edi_x12_code(self):
        """Return the X12 tax type, or False when the line must not produce a TXI."""
        self.ensure_one()
        if self.dt_edi_x12_code == 'omit':
            return False
        if self.dt_edi_x12_code:
            return self.dt_edi_x12_code
        name = (self.name or '').upper()
        group = (self.tax_group_id.name or '').upper() if self.tax_group_id else ''
        blob = '%s %s' % (name, group)
        if 'EXEMPT' in blob or (self.amount == 0 and 'HST' not in blob and 'GST' not in blob and 'QST' not in blob):
            return False
        if 'HST' in blob:
            return 'BE'
        if 'QST' in blob:
            return 'PG'
        if 'GST' in blob:
            return 'GS'
        return False
