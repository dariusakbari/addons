# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0.html).

{
    'name': 'Public Community Version',
    'version': '19.0.1.0.0',
    'category': 'Hidden',
    'summary': 'Show Odoo 19 Community on public pages and anonymous RPC',
    'license': 'LGPL-3',
    'depends': ['web', 'rpc'],
    'data': [
        'views/brand_promotion_templates.xml',
    ],
    'uninstall_hook': 'uninstall_hook',
    'installable': True,
    'application': False,
}
