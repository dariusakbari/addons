# License OPL-1. See the module manifest license key.
import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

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
        string="Fallback case unit",
        help="Used only when a product has no packaging unit and its buyer article does not name a case. "
             "The case that is sold is the product's own packaging unit (the one whose barcode is the case GTIN-14).",
    )
    case_uom_x12 = fields.Char(
        string="Case unit code",
        default='CA',
        required=True,
        help="X12 unit code for a case. Some guides use CS instead of CA. The quantity is still that product's own case size.",
    )
    allow_fractional_cases = fields.Boolean(
        string="Allow fractional cases",
        help="When off, an 850 quantity that is not a whole number of cases is a line error and the order is not created.",
    )
    price_decimal_places = fields.Integer(
        string="Price decimals",
        default=2,
        help="Decimal places for unit prices on the 855 and the 810. 16.80 stays 16.80, not 16.8.",
    )
    edi_timezone = fields.Char(
        string="EDI timezone",
        help="IANA timezone for every EDI date and time, for example America/Toronto. "
             "Leave empty to use the company contact's timezone, then the user's timezone.",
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
            ('tare', 'Tare level (shipment, order, one tare, item)'),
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
    asn_item_date = fields.Selection(
        [
            ('expiration', 'Expiration / best-before'),
            ('production', 'Production'),
            ('both', 'Expiration and production, when each date is known'),
        ],
        string="856 item date",
        default='expiration',
        required=True,
        help="Which lot date to send on the 856. Expiration uses the lot expiration or use date. "
             "Production uses production_date when that field exists.",
    )
    send_store_number_ref = fields.Boolean(
        string="Send store number as REF IT",
        help="When on, the ship-to store number is also written as REF*IT on the 856 order level and the 810.",
    )
    vendor_number = fields.Char(
        string="Vendor number",
        help="Sent as a REF segment when set. Loblaw's published maps use a DUNS on the 850 and a store number as REF*IT. Confirm the qualifier before go-live.",
    )
    vendor_number_qualifier = fields.Char(string="Vendor number qualifier", default='VR')
    gst_hst_number = fields.Char(
        string="GST/HST number",
        help="Supplier GST/HST registration, sent on the 810 summary TXI without spaces. "
             "The Loblaw map expects 15 characters, for example 105411199RT0001.",
    )
    gs1_company_prefix = fields.Char(
        related='company_id.dt_edi_gs1_prefix',
        readonly=False,
        string="GS1 company prefix",
    )
    sscc_extension_digit = fields.Char(
        related='company_id.dt_edi_sscc_extension',
        readonly=False,
        string="SSCC extension digit",
    )
    department_number = fields.Char(
        string="Department number",
        help="Default REF*DP when the sales order has no EDI department. "
             "Loblaw Independent and Affiliated DSD requires a 2-digit department. The number itself is still unconfirmed.",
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

    @api.constrains('edi_timezone')
    def _check_edi_timezone(self):
        for record in self:
            name = (record.edi_timezone or '').strip()
            if not name:
                continue
            if '..' in name or name.startswith(('/', '.')) or not all(part and part not in ('.', '..') for part in name.split('/')):
                raise ValidationError(_("EDI timezone %s is not a known IANA timezone.", name))
            try:
                ZoneInfo(name)
            except (ZoneInfoNotFoundError, ValueError, OSError):
                raise ValidationError(_("EDI timezone %s is not a known IANA timezone.", name)) from None

    @api.constrains('price_decimal_places')
    def _check_price_decimal_places(self):
        for record in self:
            if record.price_decimal_places < 0 or record.price_decimal_places > 6:
                raise ValidationError(_("Price decimals must be between 0 and 6."))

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

    def _buyer_code_for(self, product):
        return self.env['dt.edi.buyer.code'].search([
            ('partner_id', '=', self.partner_id.id),
            ('product_id', '=', product.id),
        ], limit=1)

    def _case_gtin(self, product, case_uom):
        if not case_uom:
            return False
        packaging = self.env['product.uom'].search([
            ('product_id', '=', product.id),
            ('uom_id', '=', case_uom.id),
        ], limit=1)
        return packaging.barcode or False

    def _resolve_case_uom(self, product):
        """The case unit for this product: buyer article, then the product's packaging, then the partner fallback."""
        self.ensure_one()
        buyer_code = self._buyer_code_for(product)
        if buyer_code.case_uom_id:
            return buyer_code.case_uom_id
        packagings = product.uom_ids
        if len(packagings) == 1:
            return packagings
        if len(packagings) > 1:
            barcoded = self.env['product.uom'].search([
                ('product_id', '=', product.id),
                ('uom_id', 'in', packagings.ids),
            ])
            units = barcoded.uom_id
            if len(units) == 1:
                return units
            return self.env['uom.uom']
        return self.case_uom_id or self.env['uom.uom']

    def _case_uom_for_sale_line(self, line):
        """Prefer the case already stored on the sales line."""
        self.ensure_one()
        product = line.product_id
        if line.product_uom_id and line.product_uom_id in product.uom_ids:
            return line.product_uom_id
        return self._resolve_case_uom(product)

    def _product_identifier_value(self, product, method, case_uom=None):
        self.ensure_one()
        if method == 'buyer_article':
            return self._buyer_article(product)
        if method == 'gtin14':
            uom = case_uom or self._resolve_case_uom(product)
            return self._case_gtin(product, uom)
        if method == 'upc':
            return product.barcode or False
        return False

    def _product_id_pairs(self, product, case_uom=None):
        """Identifier pairs in the partner's fallback order, skipping blanks."""
        self.ensure_one()
        uom = case_uom or self._resolve_case_uom(product)
        pairs = []
        for method in self._identifier_methods():
            value = self._product_identifier_value(product, method, uom)
            if value:
                pairs.append((self._qualifier_for(method), value))
        return pairs

    def _find_product(self, pairs):
        """Match one purchase-order line. Return ``(product, case_uom, errors)``.

        The configured order is the priority. A case GTIN selects the unit of
        measure that carries that barcode. An article number uses the case on
        the buyer-code record when one is set, otherwise the product's own case.
        """
        self.ensure_one()
        errors = []
        tried = []
        empty_uom = self.env['uom.uom']
        for method in self._identifier_methods():
            qualifier = self._qualifier_for(method)
            values = [value for pair_qualifier, value in pairs if pair_qualifier == qualifier]
            if not values:
                continue
            value = values[0]
            tried.append(f"{method} {qualifier}={value}")
            product, matched_uom, ambiguous = self._lookup_product(method, value)
            if ambiguous:
                errors.append(_(
                    "Product identifier %(qualifier)s %(value)s matches more than one product.",
                    qualifier=qualifier,
                    value=value,
                ))
                return self.env['product.product'], empty_uom, errors
            if product:
                case_uom = matched_uom or self._resolve_case_uom(product)
                return product, case_uom, errors
        if not tried:
            errors.append(_("The line has none of the product identifiers configured for this customer."))
        else:
            errors.append(_(
                "No product matched %(tried)s.",
                tried=', '.join(tried),
            ))
        return self.env['product.product'], empty_uom, errors

    def _lookup_product(self, method, value):
        """Return ``(product, case_uom, ambiguous)``. ``case_uom`` is set when the match names one."""
        empty_uom = self.env['uom.uom']
        matched_uom = empty_uom
        if method == 'buyer_article':
            codes = self.env['dt.edi.buyer.code'].search([
                ('partner_id', '=', self.partner_id.id),
                ('code', '=', value),
            ])
            products = codes.product_id
            if len(codes) == 1 and codes.case_uom_id:
                matched_uom = codes.case_uom_id
        elif method == 'gtin14':
            barcodes = self.env['product.uom'].search([('barcode', '=', value)])
            products = barcodes.product_id
            if len(barcodes) == 1:
                matched_uom = barcodes.uom_id
        elif method == 'upc':
            products = self.env['product.product'].search([('barcode', '=', value)])
        else:
            products = self.env['product.product']
        if len(products) > 1:
            return self.env['product.product'], empty_uom, True
        return products[:1], matched_uom, False

    def _match_ship_to(self, party):
        """Return ``(partner, ambiguous)``.

        ``_match_ship_to_extra`` is the hook for a rule the guide adds later,
        such as matching on name and address. It returns an empty recordset.
        """
        self.ensure_one()
        code = (party.get('code') or '').strip()
        qualifier = (party.get('qualifier') or '').strip()
        if qualifier and qualifier != self.ship_to_id_qualifier:
            code = ''
        if not code:
            return self._match_ship_to_extra(party), False
        matches = self._ship_to_matches(code)
        if len(matches) > 1:
            return self.env['res.partner'], True
        if len(matches) == 1:
            return matches, False
        return self._match_ship_to_extra(party), False

    def _ship_to_matches(self, code):
        self.ensure_one()
        candidates = self.env['res.partner'].search([
            ('id', 'child_of', self.partner_id.id),
        ])
        if self.ship_to_match == 'gln':
            return candidates.filtered(lambda partner: code in self._partner_glns(partner))
        if self.ship_to_match == 'store_number':
            wanted = self.env['res.partner']._normalize_edi_store_number(code)
            return candidates.filtered(
                lambda partner: partner._normalize_edi_store_number(partner.dt_edi_store_number) == wanted
            )
        return candidates.filtered(lambda partner: (partner.ref or '').strip() == code)

    def _partner_glns(self, partner):
        """Odoo's GLN when that field is installed, then this module's EDI GLN."""
        values = []
        if 'global_location_number' in partner._fields:
            values.append((partner.global_location_number or '').strip())
        values.append((partner.dt_edi_gln or '').strip())
        seen = []
        for value in values:
            if value and value not in seen:
                seen.append(value)
        return seen

    def _match_ship_to_extra(self, party):
        """TODO: extend when the implementation guide defines another ship-to rule."""
        self.ensure_one()
        return self.env['res.partner']

    def _expected_case_price(self, product, quantity, on_date, case_uom=None):
        self.ensure_one()
        case = case_uom or self._resolve_case_uom(product)
        if not case:
            return 0.0
        pricelist = self.partner_id.property_product_pricelist
        if pricelist:
            return pricelist._get_product_price(
                product,
                quantity or 1.0,
                uom=case,
                date=on_date,
                currency=pricelist.currency_id,
            )
        each = product.uom_id
        if not each.factor or not case.factor:
            return product.lst_price
        return product.lst_price * (case.factor / each.factor)

    def _edi_tz_name(self):
        """Partner setting, then the company contact, then the current user."""
        self.ensure_one()
        name = (self.edi_timezone or '').strip()
        if not name and self.company_id.partner_id.tz:
            name = self.company_id.partner_id.tz
        if not name and self.env.user.tz:
            name = self.env.user.tz
        return name or 'UTC'

    def _edi_zone(self):
        self.ensure_one()
        try:
            return ZoneInfo(self._edi_tz_name())
        except ZoneInfoNotFoundError:
            return ZoneInfo('UTC')

    def localize(self, value):
        """Return a naive local datetime or date. Dates that are not datetimes stay dates."""
        self.ensure_one()
        if not value:
            return value
        if isinstance(value, str):
            value = fields.Datetime.to_datetime(value)
        if isinstance(value, datetime):
            if value.tzinfo is None:
                value = value.replace(tzinfo=timezone.utc)
            return value.astimezone(self._edi_zone()).replace(tzinfo=None)
        return value

    def edi_date(self, value):
        local = self.localize(value)
        if isinstance(local, datetime):
            return local.date()
        return local

    def edi_today(self):
        self.ensure_one()
        return self.edi_date(fields.Datetime.now())

    def _price_places(self):
        self.ensure_one()
        places = self.price_decimal_places
        if places is False or places is None:
            return 2
        return int(places)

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
            return (self.ship_to_id_qualifier, self._outbound_store_number(partner))
        if self.ship_to_match == 'partner_ref' and partner.ref:
            return (self.ship_to_id_qualifier, partner.ref.strip())
        return None

    store_number_pad = fields.Integer(
        string="Store number width",
        default=0,
        help="Zero-pad a numeric store number to this width on outbound documents. "
             "The Loblaw DSD preset uses 5. Matching still treats 0758, 758 and 00758 as the same store.",
    )
    send_primary_product_id_only = fields.Boolean(
        string="Send only the first product id",
        help="When on, the 856 and 810 send one product qualifier. Loblaw's map lists UK only.",
    )
    send_bol_ref = fields.Boolean(
        string="Send bill of lading REF BM",
        help="856 shipment level. Loblaw's map, page 3, requires REF*BM.",
    )
    send_shipment_dates = fields.Boolean(
        string="Send shipped and estimated delivery dates",
        help="856 shipment DTM 011 and 017. Loblaw's map, page 3.",
    )
    send_item_detail = fields.Boolean(
        string="Send item description and pack",
        help="856 PID and PO4. Loblaw's map, pages 5 and 6.",
    )
    send_line_tax = fields.Boolean(
        string="Send line tax",
        help="810 item TXI. Loblaw's map, page 4, when a line has a mapped tax.",
    )
    tax_line_relationship = fields.Char(
        string="Line tax relationship",
        default='A',
        help="TXI07 on an item. Loblaw DSD uses A (Add) except Wholesale Club and Independent/Affiliate invoices.",
    )
    send_po_date = fields.Boolean(
        string="Send PO date",
        help="810 BIG03. Loblaw's map, page 2, required when a DSD purchase order was issued.",
    )
    send_delivery_dtm = fields.Boolean(
        string="Send delivery date",
        help="810 DTM 002. Loblaw's map, page 3, for direct-store suppliers.",
    )
    expired_lot_policy = fields.Selection(
        [('block', 'Block the 856'), ('warn', 'Warn and still build')],
        string="Expired lot",
        default='block',
        required=True,
    )
    stale_expiry_policy = fields.Selection(
        [('reject', 'Reject the date'), ('omit', 'Omit the date and warn')],
        string="Expiry close to lot creation",
        default='reject',
        required=True,
        help="A best-before within one day of the lot's creation date is not trusted.",
    )

    def _outbound_store_number(self, partner):
        """Strip whitespace, then zero-pad a numeric store number for the outbound document."""
        self.ensure_one()
        text = re.sub(r'\s+', '', (partner.dt_edi_store_number or '').strip())
        width = int(self.store_number_pad or 0)
        if width and text.isdigit():
            text = text.zfill(width)
        return text

    def _hierarchy_code(self):
        self.ensure_one()
        if self.asn_hierarchy_code:
            return self.asn_hierarchy_code
        if self.asn_structure in ('pack', 'tare'):
            return '0001'
        return '0004'

    def action_open_loblaw_preset(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _('Apply Loblaw DSD'),
            'res_model': 'dt.edi.loblaw.preset',
            'view_mode': 'form',
            'target': 'new',
            'context': {'default_partner_id': self.id},
        }

    def action_apply_loblaw_dsd(self):
        """Fill this partner from the published Loblaw DSD maps. Every value stays editable.

        The previous values are posted on the chatter before they are replaced.
        Production date 405 is not promised: it is sent only when a lot has that date.
        """
        self.ensure_one()
        values = {
            'enable_850': True,
            'enable_855': False,
            'enable_856': True,
            'enable_810': True,
            'require_855': False,
            'product_id_1': 'gtin14',
            'product_id_2': 'upc',
            'product_id_3': 'buyer_article',
            'qualifier_gtin14': 'UK',
            'case_uom_x12': 'CA',
            'ship_to_match': 'store_number',
            'ship_to_id_qualifier': '92',
            'send_store_number_ref': True,
            'store_number_pad': 5,
            'send_primary_product_id_only': True,
            'department_ref_qualifier': 'DP',
            'asn_structure': 'tare',
            'asn_hierarchy_code': '0001',
            'asn_purpose_code': 'ZZ',
            'asn_root_parent': False,
            'asn_transport_method': False,
            'asn_pack_mark_qualifier': 'GM',
            'include_lot_expiry': True,
            'lot_ref_qualifier': 'LT',
            'expiry_date_qualifier': '511',
            'asn_item_date': 'expiration',
            'send_bol_ref': True,
            'send_shipment_dates': True,
            'send_item_detail': True,
            'include_tax': True,
            'tax_type_code': 'BE',
            'send_line_tax': True,
            'tax_line_relationship': 'A',
            'send_po_date': True,
            'send_delivery_dtm': True,
            'expired_lot_policy': 'block',
            'stale_expiry_policy': 'reject',
            'guide_notes': (
                "Loblaw DSD preset from the public 5010 VICS maps. "
                "855 stays available and is off. Item dates use expiration 511 when the lot has one. "
                "Production date 405 is sent only when a lot actually has that date. "
                "Unconfirmed: ISA id LCLPEDI vs LCLPRODEDI, PO length 9 vs 10, the department number, "
                "REF*DP for No Frills, and one MAN for several SKUs."
            ),
        }
        changes = []
        for name, new in values.items():
            old = self[name]
            if old != new:
                label = self._fields[name].string
                changes.append(_(
                    "%(field)s: %(old)s → %(new)s",
                    field=label,
                    old=old if old not in (False, None, '') else _('(empty)'),
                    new=new if new not in (False, None, '') else _('(empty)'),
                ))
        self.write(values)
        self.message_post(body='\n'.join(str(line) for line in changes) or _(
            "Loblaw DSD choices were already set."
        ))
        return True

    def _stream(self):
        self.ensure_one()
        if self.orderful_stream:
            return self.orderful_stream
        return OrderfulClient(self.env).params()['stream']

    def action_fetch_inbound_850(self):
        return self.env['dt.edi.message'].action_fetch_inbound_850()
