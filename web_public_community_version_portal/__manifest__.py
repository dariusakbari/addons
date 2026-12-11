# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0.html).

{
    'name': 'Public Community Version Portal',
    'version': '19.0.1.0.0',
    'category': 'Hidden',
    'author': 'Digitree',
    'website': 'https://digitree.ca',
    'summary': 'Remove the portal sidebar Odoo brand link',
    'license': 'LGPL-3',
    'depends': ['web_public_community_version', 'portal'],
    'data': [
        'views/portal_templates.xml',
    ],
    'auto_install': True,
    'installable': True,
    'application': False,
}
