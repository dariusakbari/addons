# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0.html).

"""Strip server paths from anonymous error responses.

``odoo.http.serialize_exception`` always fills ``debug`` with
``traceback.format_exception``. JSON-RPC puts that string in
``error.data.debug``. There is no model or controller hook around that
function: ``JsonRPCDispatcher.handle_error`` calls it directly.

XML-RPC has the same leak in ``xmlrpc_handle_exception_int`` and
``xmlrpc_handle_exception_string``. Unexpected faults use the formatted
traceback as the fault string, which includes absolute paths and the
OS user. User-facing faults (``UserError``, ``AccessError``, ...) already
carry a message only and are left alone.

The wrappers no-op on a database where this module is not installed,
unless the process loaded it with ``server_wide_modules`` / ``--load``.
A request that has no database has no internal user, so the traceback
is removed there too. ``restore`` puts the original functions back on
uninstall.
"""

import xmlrpc.client

import odoo.http
import odoo.tools
from odoo.tools import config
from odoo.addons.rpc.controllers import xmlrpc as xmlrpc_mod

from .version_mask import (
    _XMLRPC_MESSAGE_ERRORS,
    is_internal_session,
)

MODULE = 'web_public_community_version'

_original_serialize_exception = odoo.http.serialize_exception
_original_xmlrpc_int = xmlrpc_mod.xmlrpc_handle_exception_int
_original_xmlrpc_str = xmlrpc_mod.xmlrpc_handle_exception_string
_applied = False


def _loaded_server_wide():
    try:
        return MODULE in (config['server_wide_modules'] or [])
    except Exception:
        return False


def _module_active():
    """Whether this request should hide server details.

    No registry means no database was selected. This module is only
    imported when a database installed it or ``--load`` listed it, and
    in that situation there is no internal session to exempt.
    """
    try:
        registry = request_registry()
    except Exception:
        registry = None
    if registry is None or _loaded_server_wide():
        return True
    return MODULE in registry._init_modules


def request_registry():
    from odoo.http import request
    try:
        return request.registry
    except RuntimeError:
        return None


def _hide_server_details():
    if not _module_active():
        return False
    return not is_internal_session()


def serialize_exception(exception, *, message=None, arguments=None):
    payload = _original_serialize_exception(
        exception, message=message, arguments=arguments,
    )
    if _hide_server_details() and isinstance(payload, dict):
        payload['debug'] = ''
    return payload


def _xmlrpc_fault_without_traceback(exception, as_int):
    message = odoo.tools.exception_to_unicode(exception)
    if as_int:
        fault = xmlrpc.client.Fault(
            xmlrpc_mod.RPC_FAULT_CODE_APPLICATION_ERROR, message,
        )
    else:
        # Version 1 faults put the message in faultCode and leave the
        # string empty, matching the non-traceback branches upstream.
        fault = xmlrpc.client.Fault(message, '')
    return xmlrpc_mod.dumps(fault)


def xmlrpc_handle_exception_int(exception):
    if _hide_server_details() and not isinstance(exception, _XMLRPC_MESSAGE_ERRORS):
        return _xmlrpc_fault_without_traceback(exception, as_int=True)
    return _original_xmlrpc_int(exception)


def xmlrpc_handle_exception_string(exception):
    if _hide_server_details() and not isinstance(exception, _XMLRPC_MESSAGE_ERRORS):
        return _xmlrpc_fault_without_traceback(exception, as_int=False)
    return _original_xmlrpc_str(exception)


def apply():
    """Install the wrappers. Safe to call more than once."""
    global _applied
    if _applied:
        return
    odoo.http.serialize_exception = serialize_exception
    xmlrpc_mod.xmlrpc_handle_exception_int = xmlrpc_handle_exception_int
    xmlrpc_mod.xmlrpc_handle_exception_string = xmlrpc_handle_exception_string
    _applied = True


def restore():
    """Put back the stock functions. Used by the uninstall hook."""
    global _applied
    if not _applied:
        return
    if odoo.http.serialize_exception is serialize_exception:
        odoo.http.serialize_exception = _original_serialize_exception
    if xmlrpc_mod.xmlrpc_handle_exception_int is xmlrpc_handle_exception_int:
        xmlrpc_mod.xmlrpc_handle_exception_int = _original_xmlrpc_int
    if xmlrpc_mod.xmlrpc_handle_exception_string is xmlrpc_handle_exception_string:
        xmlrpc_mod.xmlrpc_handle_exception_string = _original_xmlrpc_str
    _applied = False
