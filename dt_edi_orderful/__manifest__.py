# License OPL-1. See the module manifest license key.
{
    'name': 'Orderful EDI',
    'summary': 'EDI connector for Orderful standard X12 JSON (850, 855, 856, 810)',
    'description': """
Connect Odoo to the Orderful EDI network for a grocery direct-store-delivery flow.
Inbound 850 purchase orders become draft sales orders. Outbound 855, 856 and 810
documents are built as Orderful standard X12 JSON and sent only by an EDI manager.
Partner-specific rules stay on the trading partner record. Test mode is on by
default and never posts a document to Orderful.
    """,
    'version': '19.0.1.0.0',
    'author': 'Digitree',
    'license': 'OPL-1',
    'category': 'Sales/Sales',
    'depends': [
        'sale_management',
        'sale_stock',
        'stock',
        'account',
        'contacts',
    ],
    'data': [
        'security/edi_security.xml',
        'security/ir.model.access.csv',
        'data/ir_config_parameter.xml',
        'data/ir_sequence.xml',
        'data/ir_cron.xml',
        'views/res_config_settings_views.xml',
        'views/res_partner_views.xml',
        'views/product_views.xml',
        'views/dt_edi_partner_views.xml',
        'views/dt_edi_buyer_code_views.xml',
        'views/dt_edi_message_views.xml',
        'views/sale_order_views.xml',
        'views/stock_picking_views.xml',
        'views/account_move_views.xml',
        'views/menus.xml',
    ],
    'installable': True,
    'application': True,
    'uninstall_hook': 'uninstall_hook',
}
