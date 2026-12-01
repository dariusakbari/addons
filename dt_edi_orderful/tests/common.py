# License OPL-1. See the module manifest license key.
import json
import os
from datetime import date
from unittest.mock import patch

from odoo.fields import Command
from odoo.tests import TransactionCase, new_test_user, tagged

from odoo.addons.dt_edi_orderful.services.client import OrderfulClient


def fixture_path():
    return os.path.join(os.path.dirname(__file__), 'fixtures', 'orderful_850_sample.json')


def load_fixture():
    with open(fixture_path(), encoding='utf-8') as handle:
        return json.load(handle)


@tagged('post_install', '-at_install')
class OrderfulCase(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.http_calls = []

        def forbidden_http(self, method, url, headers, body):
            raise AssertionError(f'Unexpected Orderful HTTP {method} {url}')

        cls.startClassPatcher(patch.object(OrderfulClient, '_http_request', forbidden_http))
        cls._ensure_chart()
        cls._build_catalog()

    @classmethod
    def _ensure_chart(cls):
        company = cls.env.company
        if company.chart_template:
            return
        cls.env['account.chart.template'].try_loading('generic_coa', company, install_demo=False)

    @classmethod
    def _build_catalog(cls):
        cls.env['ir.config_parameter'].sudo().set_param('dt_edi_orderful.sender_id', 'MAPLECASE')
        cls.env['ir.config_parameter'].sudo().set_param('dt_edi_orderful.poller_bucket_id', 'bucket-1')
        cls.env['ir.config_parameter'].sudo().set_param('dt_edi_orderful.test_mode', 'True')
        unit = cls.env.ref('uom.product_uom_unit')
        cls.case = cls.env['uom.uom'].create({
            'name': 'Case of 12',
            'relative_uom_id': unit.id,
            'relative_factor': 12.0,
        })
        canada = cls.env.ref('base.ca')
        state = cls.env['res.country.state'].search([
            ('country_id', '=', canada.id),
            ('code', '=', 'NS'),
        ], limit=1)
        cls.customer = cls.env['res.partner'].create({
            'name': 'Northwind Markets',
            'is_company': True,
            'street': '500 Demo Street',
            'city': 'Halifax',
            'zip': 'B3H 0A0',
            'state_id': state.id,
            'country_id': canada.id,
            'customer_rank': 1,
        })
        cls.store = cls.env['res.partner'].create({
            'name': 'Northwind Store 0142',
            'parent_id': cls.customer.id,
            'type': 'delivery',
            'street': '42 Sample Road',
            'city': 'Halifax',
            'zip': 'B3H 1A1',
            'state_id': state.id,
            'country_id': canada.id,
            'dt_edi_store_number': '0142',
            'dt_edi_gln': '9999999999996',
        })
        cls.granola = cls._product('Maple Crunch Granola 12x500g', '990497300014', 2.0, '10990497300011')
        cls.oats = cls._product('River Oat Cookies 12x400g', '036000291452', 1.5, '1036000291451')
        cls.env['dt.edi.buyer.code'].create([
            {'partner_id': cls.customer.id, 'product_id': cls.granola.id, 'code': 'NW-GRAN-12'},
            {'partner_id': cls.customer.id, 'product_id': cls.oats.id, 'code': 'NW-OAT-12'},
        ])
        cls.trading = cls.env['dt.edi.partner'].create({
            'partner_id': cls.customer.id,
            'orderful_isa_id': 'NORTHWIND',
            'case_uom_id': cls.case.id,
            'enable_850': True,
            'enable_855': True,
            'enable_856': True,
            'enable_810': True,
            'ship_to_match': 'store_number',
            'ship_to_id_qualifier': '92',
        })
        cls.sales_user = new_test_user(cls.env, login='edi_sales', groups='sales_team.group_sale_salesman')
        cls.edi_user = new_test_user(
            cls.env,
            login='edi_manager',
            groups='dt_edi_orderful.group_edi_manager',
        )
        warehouse = cls.env['stock.warehouse'].search([('company_id', '=', cls.env.company.id)], limit=1)
        cls.warehouse = warehouse
        for product in (cls.granola, cls.oats):
            cls.env['stock.quant']._update_available_quantity(product, warehouse.lot_stock_id, 500)

    @classmethod
    def _product(cls, name, upc, list_price, gtin):
        product = cls.env['product.product'].create({
            'name': name,
            'type': 'consu',
            'is_storable': True,
            'list_price': list_price,
            'barcode': upc,
            'invoice_policy': 'order',
            'uom_ids': [Command.link(cls.case.id)],
            'taxes_id': [Command.clear()],
        })
        cls.env['product.uom'].create({
            'product_id': product.id,
            'uom_id': cls.case.id,
            'barcode': gtin,
        })
        return product

    def _http(self, handler):
        return patch.object(OrderfulClient, '_http_request', handler)

    def _allow(self, record=None):
        if record is not None:
            return record.with_context(dt_edi_allow_http=True)
        return self.env(context={**self.env.context, 'dt_edi_allow_http': True})

    def _draft_order(self, po_number='NW-PO-2002', qty=10):
        order = self.env['sale.order'].create({
            'partner_id': self.customer.id,
            'partner_shipping_id': self.store.id,
            'client_order_ref': po_number,
            'dt_edi_department': '14',
            'dt_edi_requested_ship_date': date(2026, 3, 8),
            'order_line': [Command.create({
                'product_id': self.granola.id,
                'product_uom_qty': qty,
                'product_uom_id': self.case.id,
                'dt_edi_line_number': '1',
            })],
        })
        line = order.order_line
        if line.product_uom_id != self.case:
            line.write({'product_uom_id': self.case.id, 'product_uom_qty': qty})
        return order
