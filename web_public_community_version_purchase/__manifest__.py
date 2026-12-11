# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0.html).

{
    'name': 'Public Community Version Purchase',
    'version': '19.0.1.0.0',
    'category': 'Hidden',
    'author': 'Digitree',
    'website': 'https://digitree.ca',
    'summary': 'Hide the purchase portal Odoo promotion',
    'license': 'LGPL-3',
    'depends': ['web_public_community_version', 'purchase'],
    'data': [
        'views/purchase_portal_templates.xml',
    ],
    'auto_install': True,
    'installable': True,
    'application': False,
}
