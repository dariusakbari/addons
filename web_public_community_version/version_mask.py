# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0.html).

"""Community edition values for anonymous and non-internal callers.

Odoo Enterprise publishes the same numbers as Community with an extra
edition flag: ``release.version`` ends with ``+e`` (or the flag is
concatenated, ``19.0e``) and the last item of ``release.version_info``
is ``e`` or ``+e``. Public answers use the Community shape instead.
"""

import odoo
import odoo.release
from odoo.exceptions import AccessDenied, AccessError, MissingError, RedirectWarning, UserError
from odoo.http import request
from odoo.modules.registry import Registry

# service.common.exp_about(extended=True) returns (message, version).
# Older releases returned the version dict. Both shapes are sanitized.
_EDITION_FLAGS = ('e', '+e')
_MISS = object()


def community_version_payload():
    """Version dict a Community server of this serie would publish."""
    info = list(odoo.release.version_info)
    if info and info[-1] in _EDITION_FLAGS:
        info[-1] = ''
    version = odoo.release.version or ''
    if version.endswith('+e'):
        version = version[:-2]
    else:
        serie = odoo.release.serie or ''
        # release.py appends version_info[-1], so the flag "e" becomes "19.0e".
        if serie and version == f'{serie}e':
            version = serie
    return {
        'server_version': version,
        'server_version_info': tuple(info),
        'server_serie': odoo.release.serie,
        'protocol_version': 1,
    }


def real_version_payload():
    """Live release values, including the Enterprise flag when present.

    ``exp_version`` caches the dict at import, so a change to
    ``odoo.release.version_info`` after startup would be invisible.
    Reading the release attributes here keeps internal answers equal to
    what this process is actually running.
    """
    return {
        'server_version': odoo.release.version,
        'server_version_info': odoo.release.version_info,
        'server_serie': odoo.release.serie,
        'protocol_version': 1,
    }


def is_internal_session():
    """True when the current HTTP request has an internal user's session.

    ``auth='none'`` still loads the session cookie, then clears the
    environment user. The session id is what distinguishes a logged-in
    internal user from an anonymous caller. Portal users are not internal.
    Any failure is treated as not internal, so a broken lookup cannot
    leak a traceback or the edition flag.
    """
    try:
        session = request.session
        uid = session.uid if session else None
    except RuntimeError:
        return False
    except Exception:
        return False
    if not uid:
        return False

    try:
        env = request.env
        cursor = env.cr if env is not None else None
        if cursor is not None and not cursor.closed:
            user = env['res.users'].sudo().browse(uid)
            if user.exists():
                return bool(user._is_internal())
    except Exception:
        pass

    try:
        dbname = request.db or (request.session.db if request.session else None)
        if not dbname:
            return False
        with Registry(dbname).cursor() as cr:
            user = odoo.api.Environment(cr, uid, {})['res.users'].browse(uid)
            if not user.exists():
                return False
            return bool(user._is_internal())
    except Exception:
        return False


def version_for_current_request():
    """Community payload, unless this request's session is an internal user."""
    if is_internal_session():
        return real_version_payload()
    return community_version_payload()


def mask_session_version(env, info):
    """Replace edition fields on session info sent to non-internal users.

    Public session info only gains ``server_version`` once a session uid
    exists. Portal users have one and are not internal, so they would
    otherwise receive the Enterprise flag in the page HTML.
    ``websocket_worker_version`` is the same on Community and is left as-is.
    """
    if not info:
        return info
    try:
        internal = bool(env.user._is_internal())
    except Exception:
        internal = False
    if internal:
        return info
    if 'server_version' in info or 'server_version_info' in info:
        public = community_version_payload()
        info['server_version'] = public['server_version']
        info['server_version_info'] = public['server_version_info']
    return info


def community_about(args):
    """Stock ``about`` shape, with the edition flag removed.

    Odoo 19 returns ``(message, release.version)`` when ``extended`` is
    true, and the message alone otherwise. A dict (older servers) is
    replaced by the Community version dict.
    """
    args = list(args or [])
    extended = bool(args[0]) if args else False
    result = odoo.service.common.exp_about(extended)
    if not extended:
        return result
    public = community_version_payload()
    if isinstance(result, dict):
        return public
    if isinstance(result, (tuple, list)) and len(result) >= 2:
        return (result[0], public['server_version'])
    return public['server_version']


def community_rpc_result(service, method, args):
    """Community answer for stateless version RPC, or ``_MISS``.

    ``/jsonrpc`` and ``/xmlrpc`` do not keep a session. Every caller,
    including one that also sends an internal session cookie, gets the
    Community value.
    """
    if service == 'common' and method == 'version':
        return community_version_payload()
    if service == 'common' and method == 'about':
        return community_about(args)
    if service == 'db' and method == 'server_version':
        return community_version_payload()['server_version']
    return _MISS


# Exception types whose XML-RPC fault string is already a message, not a
# traceback. Those stay on the stock path.
_XMLRPC_MESSAGE_ERRORS = (RedirectWarning, AccessError, AccessDenied, UserError, MissingError)
