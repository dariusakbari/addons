# License OPL-1. See the module manifest license key.
from odoo import _, api, fields, models
from odoo.exceptions import ValidationError

from odoo.addons.dt_edi_orderful.services.client import OrderfulClient

PRODUCT_ID_METHODS = [
    ('buyer_article', 'Buyer article number'),
    ('gtin14', 'Case GTIN-14'),
    ('upc', 'UPC'),
]


class DtEdiPartner(models.Model):
    _name = 'dt.edi.partner'
    _description = 'EDI trading partner'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _rec_name = 'partner_id'
    _order = 'partner_id'

    partner_id = fields.Many2one(
        'res.partner',
        string="Customer",
        required=True,
        ondelete='restrict',
        index=True,
        tracking=True,
        help="The customer company. Store locations are child contacts of this company.",
    )
    company_id = fields.Many2one(
        'res.company',
        string="Company",
        required=True,
        default=lambda self: self.env.company,
        index=True,
    )
    active = fields.Boolean(default=True)
    orderful_isa_id = fields.Char(
        string="Orderful partner ID",
        required=True,
        tracking=True,
        help="The trading partner's ISA ID on Orderful. Inbound 850s are matched on this value.",
    )
    orderful_stream = fields.Selection(
        [('test', 'Test'), ('live', 'Live')],
        string="Orderful stream",
        help="Leave empty to use the stream from Settings. The implementation guide decides when this partnership goes live.",
    )
    guide_notes = fields.Text(
        string="Implementation guide notes",
        help="Open questions and decisions from the partner implementation guide.",
    )

    enable_850 = fields.Boolean(string="850 purchase order", default=True, tracking=True)
    enable_855 = fields.Boolean(string="855 acknowledgement", default=False, tracking=True)
    enable_856 = fields.Boolean(string="856 advance ship notice", default=False, tracking=True)
    enable_810 = fields.Boolean(string="810 invoice", default=False, tracking=True)

    product_id_1 = fields.Selection(
        PRODUCT_ID_METHODS,
        string="First product identifier",
        required=True,
        default='buyer_article',
    )
    product_id_2 = fields.Selection(PRODUCT_ID_METHODS, string="Second product identifier", default='gtin14')
    product_id_3 = fields.Selection(PRODUCT_ID_METHODS, string="Third product identifier", default='upc')
    qualifier_buyer_article = fields.Char(string="Buyer article qualifier", default='BP', required=True)
    qualifier_gtin14 = fields.Char(string="GTIN-14 qualifier", default='UK', required=True)
    qualifier_upc = fields.Char(string="UPC qualifier", default='UP', required=True)

    ship_to_match = fields.Selection(
        [
            ('gln', 'GLN'),
            ('store_number', 'Store number'),
            ('partner_ref', 'Child contact reference'),
        ],
        string="Ship-to match",
        required=True,
        default='store_number',
        help="How an inbound ship-to party is matched to a child contact. "
             "The default is a starting point until the implementation guide says which identifier the buyer sends.",
    )
    ship_to_id_qualifier = fields.Char(
        string="Ship-to ID qualifier",
        default='92',
        required=True,
        help="N103 qualifier expected on the ship-to party. 92 is assigned by the buyer. UL is the usual GLN qualifier.",
    )
    case_uom_id = fields.Many2one(
        'uom.uom',
        string="Case unit",
        required=True,
        help="The Odoo unit that represents one case for this customer. "
             "Its barcode on each product is the case GTIN-14.",
    )
    case_uom_x12 = fields.Char(
        string="Case unit code",
        default='CA',
        required=True,
        help="X12 unit code for a case. Some guides use CS instead of CA.",
    )
    price_tolerance = fields.Float(
        string="Price tolerance",
        digits=(12, 4),
        default=0.0,
        help="Largest absolute difference allowed between the purchase-order case price and the Odoo price. "
             "Zero means the prices must match at the currency precision.",
    )
    department_ref_qualifier = fields.Char(string="Department qualifier", default='DP', required=True)

    require_855 = fields.Boolean(
        string="855 is required",
        help="When set, a failure to build the 855 is posted on the sales order. "
             "Confirming the order is not blocked. TODO: the implementation guide may require the order to stay open until the 855 is accepted.",
    )
    ack_type_code = fields.Char(
        string="855 acknowledgement type",
        default='AC',
        required=True,
        help="BAK02. AC is a detailed acknowledgement. The guide may require AD, AT or another code.",
    )
    ack_line_status_code = fields.Char(
        string="Default line status",
        default='IA',
        required=True,
        help="ACK01 used for every line until line-level exceptions are defined.",
    )
    ack_date_qualifier = fields.Char(
        string="855 date qualifier",
        default='068',
        required=True,
        help="ACK04. 068 is a current scheduled ship date in many retail guides. Confirm with the guide.",
    )

    asn_structure = fields.Selection(
        [
            ('pack', 'Pack level (shipment, order, pack, item)'),
            ('order', 'Order level (shipment, order, item)'),
        ],
        string="856 structure",
        required=True,
        default='order',
        help="Pack level adds a pack HL. Order level stops at the item under the order. "
             "The guide decides which hierarchical structure the buyer accepts.",
    )
    asn_hierarchy_code = fields.Char(
        string="856 hierarchy code",
        help="BSN05. Leave empty to send 0001 for pack level and 0004 for order level.",
    )
    asn_purpose_code = fields.Char(string="856 purpose code", default='00', required=True)
    asn_transport_method = fields.Char(
        string="Transport method",
        default='M',
        help="TD504. M is motor. Leave empty to omit carrier routing until the guide names a method.",
    )
    asn_carrier_scac = fields.Char(
        string="Carrier SCAC",
        help="Used when the delivery has no carrier. This database does not depend on the delivery module.",
    )
    asn_pack_mark_qualifier = fields.Char(string="Pack mark qualifier", default='GM', required=True)
    asn_root_parent = fields.Char(
        string="Shipment parent HL",
        default='0',
        help="Parent id of the shipment level. Orderful's published 856 example uses 0. Clear it to omit the parent.",
    )
    include_lot_expiry = fields.Boolean(
        string="Include lot and best-before",
        help="Off by default. When on, lot numbers already present on the delivery are added to the 856. "
             "Best-before is included only when the lot has an expiration date (the product expiry module is not required). "
             "A delivery without lots is still sent.",
    )
    lot_ref_qualifier = fields.Char(string="Lot qualifier", default='LT', required=True)
    expiry_date_qualifier = fields.Char(
        string="Best-before qualifier",
        default='036',
        required=True,
        help="DTM01 for the best-before date. 036 is expiration. The guide may require a different qualifier.",
    )

    tds_amount_mode = fields.Selection(
        [
            ('implied_cents', 'Implied decimals (X12 N2)'),
            ('decimal', 'Decimal amount'),
        ],
        string="Invoice total format",
        required=True,
        default='implied_cents',
        help="Orderful's published 810 example sends the total without a decimal point. The guide may want a decimal.",
    )
    invoice_total_source = fields.Selection(
        [
            ('amount_total', 'Total including tax'),
            ('amount_untaxed', 'Untaxed amount'),
        ],
        string="Invoice total source",
        required=True,
        default='amount_total',
    )
    include_tax = fields.Boolean(
        string="Send tax (TXI)",
        help="Off until the guide says whether tax is sent as a TXI segment.",
    )
    tax_type_code = fields.Char(string="Tax type code", default='ST', required=True)
    terms_type_code = fields.Char(string="Terms type code", default='01', required=True)
    terms_basis_date_code = fields.Char(string="Terms basis date code", default='3', required=True)

    _partner_unique = models.Constraint(
        'unique(partner_id)',
        'This customer already has an EDI trading partner.',
    )
    _isa_company_unique = models.Constraint(
        'unique(company_id, orderful_isa_id)',
        'This Orderful partner ID is already used in this company.',
    )

    @api.constrains('partner_id')
    def _check_company_partner(self):
        for record in self:
            partner = record.partner_id
            if partner and partner != partner.commercial_partner_id:
                raise ValidationError(_(
                    "Link the trading partner to the customer company, not to a store or contact."
                ))

    @api.constrains('product_id_1', 'product_id_2', 'product_id_3')
    def _check_identifier_order(self):
        for record in self:
            methods = [method for method in record._identifier_methods()]
            if len(methods) != len(set(methods)):
                raise ValidationError(_("Each product identifier can appear only once in the fallback order."))

    def _identifier_methods(self):
        self.ensure_one()
        methods = []
        for method in (self.product_id_1, self.product_id_2, self.product_id_3):
            if method and method not in methods:
                methods.append(method)
        return methods

    def _qualifier_for(self, method):
        self.ensure_one()
        return {
            'buyer_article': self.qualifier_buyer_article,
            'gtin14': self.qualifier_gtin14,
            'upc': self.qualifier_upc,
        }[method]

    def _method_for_qualifier(self, qualifier):
        self.ensure_one()
        qualifier = (qualifier or '').strip()
        for method in self._identifier_methods():
            if self._qualifier_for(method) == qualifier:
                return method
        return False

    def document_enabled(self, code):
        self.ensure_one()
        return {
            '850': self.enable_850,
            '855': self.enable_855,
            '856': self.enable_856,
            '810': self.enable_810,
        }.get(code, False)

    def _buyer_article(self, product):
        code = self.env['dt.edi.buyer.code'].search([
            ('partner_id', '=', self.partner_id.id),
            ('product_id', '=', product.id),
        ], limit=1)
        return code.code or False

    def _case_gtin(self, product):
        packaging = self.env['product.uom'].search([
            ('product_id', '=', product.id),
            ('uom_id', '=', self.case_uom_id.id),
        ], limit=1)
        return packaging.barcode or False

    def _product_identifier_value(self, product, method):
        self.ensure_one()
        if method == 'buyer_article':
            return self._buyer_article(product)
        if method == 'gtin14':
            return self._case_gtin(product)
        if method == 'upc':
            return product.barcode or False
        return False

    def _product_id_pairs(self, product):
        """Identifier pairs in the partner's fallback order, skipping blanks."""
        pairs = []
        for method in self._identifier_methods():
            value = self._product_identifier_value(product, method)
            if value:
                pairs.append((self._qualifier_for(method), value))
        return pairs

    def _find_product(self, pairs):
        """Match one purchase-order line. Return ``(product, errors)``.

        The configured order is the priority. The first method that is present
        on the line and matches a product wins. A qualifier that is not in the
        partner's list is ignored.
        """
        self.ensure_one()
        errors = []
        tried = []
        for method in self._identifier_methods():
            qualifier = self._qualifier_for(method)
            values = [value for pair_qualifier, value in pairs if pair_qualifier == qualifier]
            if not values:
                continue
            value = values[0]
            tried.append(f"{method} {qualifier}={value}")
            product, ambiguous = self._lookup_product(method, value)
            if ambiguous:
                errors.append(_(
                    "Product identifier %(qualifier)s %(value)s matches more than one product.",
                    qualifier=qualifier,
                    value=value,
                ))
                return self.env['product.product'], errors
            if product:
                return product, errors
        if not tried:
            errors.append(_("The line has none of the product identifiers configured for this customer."))
        else:
            errors.append(_(
                "No product matched %(tried)s.",
                tried=', '.join(tried),
            ))
        return self.env['product.product'], errors

    def _lookup_product(self, method, value):
        if method == 'buyer_article':
            codes = self.env['dt.edi.buyer.code'].search([
                ('partner_id', '=', self.partner_id.id),
                ('code', '=', value),
            ])
            products = codes.product_id
        elif method == 'gtin14':
            barcodes = self.env['product.uom'].search([
                ('barcode', '=', value),
                ('uom_id', '=', self.case_uom_id.id),
            ])
            products = barcodes.product_id
        elif method == 'upc':
            products = self.env['product.product'].search([('barcode', '=', value)])
        else:
            products = self.env['product.product']
        if len(products) > 1:
            return self.env['product.product'], True
        return products[:1], False

    def _match_ship_to(self, party):
        """Return the child contact for one ship-to party, or an empty recordset.

        ``_match_ship_to_extra`` is the hook for a rule the guide adds later,
        such as matching on name and address. It returns an empty recordset.
        """
        self.ensure_one()
        code = (party.get('code') or '').strip()
        qualifier = (party.get('qualifier') or '').strip()
        if qualifier and qualifier != self.ship_to_id_qualifier:
            code = ''
        partner = self._match_ship_to_by_code(code) if code else self.env['res.partner']
        if not partner:
            partner = self._match_ship_to_extra(party)
        return partner

    def _match_ship_to_by_code(self, code):
        self.ensure_one()
        candidates = self.env['res.partner'].search([
            ('id', 'child_of', self.partner_id.id),
        ])
        if self.ship_to_match == 'gln':
            matches = candidates.filtered(lambda partner: code in self._partner_glns(partner))
        elif self.ship_to_match == 'store_number':
            matches = candidates.filtered(lambda partner: (partner.dt_edi_store_number or '').strip() == code)
        else:
            matches = candidates.filtered(lambda partner: (partner.ref or '').strip() == code)
        return matches[:1]

    def _partner_glns(self, partner):
        """GLNs from this module and, when installed, Odoo's global location number."""
        values = [(partner.dt_edi_gln or '').strip()]
        if 'global_location_number' in partner._fields:
            values.append((partner.global_location_number or '').strip())
        return [value for value in values if value]

    def _match_ship_to_extra(self, party):
        """TODO: extend when the implementation guide defines another ship-to rule."""
        self.ensure_one()
        return self.env['res.partner']

    def _expected_case_price(self, product, quantity, on_date):
        self.ensure_one()
        pricelist = self.partner_id.property_product_pricelist
        if pricelist:
            return pricelist._get_product_price(
                product,
                quantity or 1.0,
                uom=self.case_uom_id,
                date=on_date,
                currency=pricelist.currency_id,
            )
        each = product.uom_id
        case = self.case_uom_id
        if not each.factor or not case.factor:
            return product.lst_price
        return product.lst_price * (case.factor / each.factor)

    def _prices_match(self, expected, given, currency):
        self.ensure_one()
        if self.price_tolerance:
            return abs(float(expected) - float(given)) <= self.price_tolerance + 1e-9
        return currency.compare_amounts(float(expected), float(given)) == 0

    def _line_ack_status(self, order_line):
        """ACK01 for one sales line.

        TODO: the implementation guide must define backorder, price-change and
        rejection codes. Until then every line uses the partner's default.
        """
        self.ensure_one()
        return self.ack_line_status_code or 'IA'

    def _ship_to_identification(self, partner):
        """The (qualifier, code) pair to write on an outbound ship-to, if we have one."""
        self.ensure_one()
        if self.ship_to_match == 'gln':
            glns = self._partner_glns(partner)
            if glns:
                return (self.ship_to_id_qualifier, glns[0])
        if self.ship_to_match == 'store_number' and partner.dt_edi_store_number:
            return (self.ship_to_id_qualifier, partner.dt_edi_store_number.strip())
        if self.ship_to_match == 'partner_ref' and partner.ref:
            return (self.ship_to_id_qualifier, partner.ref.strip())
        return None

    def _hierarchy_code(self):
        self.ensure_one()
        if self.asn_hierarchy_code:
            return self.asn_hierarchy_code
        return '0001' if self.asn_structure == 'pack' else '0004'

    def _stream(self):
        self.ensure_one()
        if self.orderful_stream:
            return self.orderful_stream
        return OrderfulClient(self.env).params()['stream']

    def action_fetch_inbound_850(self):
        return self.env['dt.edi.message'].action_fetch_inbound_850()
