Public Community Version
========================

Anonymous visitors and callers with no selected database see Odoo 19
Community. Logged-in internal users still receive the real release.

Install this module in each database. That covers routes once a
database is selected.

No-database routes
------------------

``/web/version``, ``/json/version`` and ``/web/webclient/version_info``
are served from server-wide modules when no database matches (for
example an unknown ``Host`` and a ``--db-filter`` that matches
nothing). Add this module to that list. It does not open a database
or a registry at import time.

Command line::

    --load=base,web,rpc,web_public_community_version

Configuration file::

    server_wide_modules = base,web,rpc,web_public_community_version

With ``--load``, anonymous version and traceback masking covers every
database served by that process, including databases where this module
is not installed. Logged-in internal users on those databases still
receive the real release and their tracebacks.

Proxy alternative
-----------------

If the process cannot be started with that ``--load`` line, block or
replace these paths on the reverse proxy for hosts that do not map to
a database:

* ``/web/version``
* ``/json/version``
* ``/web/webclient/version_info``

Return the Community body: ``server_version`` ``19.0``,
``server_version_info`` ``[19, 0, 0, "final", 0, ""]``,
``server_serie`` ``19.0``, ``protocol_version`` ``1``. Also drop the
JSON-RPC error field ``debug`` on those hosts. A proxy does not cover
``/jsonrpc`` or ``/xmlrpc`` version calls unless those paths are
blocked too.

Other public Odoo links
-----------------------

The website footer, the login page and the portal sidebar no longer
show "Powered by Odoo". Sale and purchase portal "Connect with your
software" modals keep the UBL copy field and drop the odoo.com
promotion. These public links are left in place:

* ``/website/info`` (optional Odoo Information page) links to
  www.odoo.com and to app pages. It is not in the default menu.
* The portal security form links to the external API documentation
  only when debug mode is on and API keys are allowed.
* ``marketing_card`` public cards include "Powered By Odoo" when that
  module is installed.
* Mail layouts are messages, not pages. Backend settings and the
  database-manager privacy link are not public portal or website pages.

Rollback
--------

Uninstalling the module from a database is not a full rollback while
it remains in ``--load`` or ``server_wide_modules``. Anonymous version
answers and error ``debug`` masking stay active until the module is
removed from ``server_wide_modules`` and Odoo restarts.

Full rollback, in this order:

1. In each database, uninstall the bridge modules
   (``web_public_community_version_http``,
   ``web_public_community_version_portal``,
   ``web_public_community_version_sale``,
   ``web_public_community_version_purchase``), then uninstall
   ``web_public_community_version``.
2. Remove ``web_public_community_version`` from ``--load`` or from
   ``server_wide_modules``.
3. Restart the Odoo instance.

After that restart, version answers and tracebacks are stock again.
