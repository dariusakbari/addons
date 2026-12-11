# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0.html).

{
    'name': 'Public Community Version',
    'version': '19.0.1.0.0',
    'category': 'Hidden',
    'author': 'Digitree',
    'website': 'https://digitree.ca',
    'summary': 'Show Odoo 19 Community on public pages and anonymous RPC',
    'description': """
Public version and error responses report Odoo 19 Community.

Install the module in each database. Routes served before a database
is selected (/web/version, /json/version, /web/webclient/version_info)
only load server-wide modules, so add this one there as well:

    --load=base,web,rpc,web_public_community_version

or, in the server configuration file:

    server_wide_modules = base,web,rpc,web_public_community_version

Nothing in this module touches a database at import time, so that
--load line is safe on a process that has not selected a database.

Proxy alternative: if the process cannot use --load, block or replace
/web/version, /json/version and /web/webclient/version_info on hosts
that do not map to a database, and return the Community JSON body
(server_version 19.0, server_version_info [19, 0, 0, "final", 0, ""],
server_serie 19.0, protocol_version 1). Also drop JSON-RPC error
"debug" values on those hosts. A proxy does not cover /jsonrpc or
/xmlrpc version calls unless those paths are blocked too.

Uninstalling the module from a database is not a full rollback while
it remains in --load or server_wide_modules. Anonymous version answers
and error debug masking stay active until the module is removed from
server_wide_modules and Odoo restarts.

Full rollback, in this order:
1. In each database, uninstall the bridge modules
   (web_public_community_version_http, web_public_community_version_portal,
   web_public_community_version_sale, web_public_community_version_purchase),
   then uninstall web_public_community_version.
2. Remove web_public_community_version from --load or server_wide_modules.
3. Restart the Odoo instance.
After that restart, version answers and tracebacks are stock again.
""",
    'license': 'LGPL-3',
    'depends': ['web', 'rpc'],
    'data': [
        'views/brand_promotion_templates.xml',
    ],
    'uninstall_hook': 'uninstall_hook',
    'installable': True,
    'application': False,
}
