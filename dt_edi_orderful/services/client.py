# License OPL-1. See the module manifest license key.
"""Orderful HTTP client.

``OrderfulClient._http_request`` is the only method that opens a network
connection. Tests replace it. While Odoo is running with ``--test-enable``,
``request`` refuses to go further unless the caller passed
``dt_edi_allow_http`` in the context, and even then the test suite patches
``_http_request`` so nothing is sent to Orderful.
"""
import json
import re
import socket
import ssl
from urllib import error, parse, request

from odoo import _
from odoo.exceptions import UserError
from odoo.tools import config
from odoo.tools.misc import str2bool

_BUCKET_ID = re.compile(r'[A-Za-z0-9_-]+')
_TIMEOUT = 30
_NETWORK_ERRORS = (
    error.URLError,
    TimeoutError,
    socket.timeout,
    socket.gaierror,
    ssl.SSLError,
    ConnectionError,
    OSError,
)


class OrderfulUncertain(UserError):
    """A POST may have reached Orderful. Do not send it again without confirmation.

    Orderful's public transaction API does not document an idempotency key or a
    lookup by our message id. ``idempotency_headers`` stays empty until that
    exists. A timed-out POST is stored as unknown and is sent again only by
    Force resend.
    """


class OrderfulClient:
    def __init__(self, env):
        self.env = env

    def _icp(self):
        return self.env['ir.config_parameter'].sudo()

    def _bool_param(self, key, default):
        raw = self._icp().get_param(key)
        if raw in (False, None, ''):
            return default
        return str2bool(str(raw), default)

    def params(self):
        icp = self._icp()
        base_url = (icp.get_param('dt_edi_orderful.base_url') or 'https://api.orderful.com').strip()
        limit_raw = icp.get_param('dt_edi_orderful.fetch_limit') or '30'
        try:
            fetch_limit = max(1, min(100, int(limit_raw)))
        except (TypeError, ValueError):
            fetch_limit = 30
        stream = (icp.get_param('dt_edi_orderful.stream') or 'test').strip().lower()
        if stream not in ('test', 'live'):
            stream = 'test'
        return {
            'base_url': base_url.rstrip('/'),
            'api_key': icp.get_param('dt_edi_orderful.api_key') or '',
            'sender_id': (icp.get_param('dt_edi_orderful.sender_id') or '').strip(),
            'sender_qualifier': (icp.get_param('dt_edi_orderful.sender_qualifier') or 'ZZ').strip() or 'ZZ',
            'test_mode': self._bool_param('dt_edi_orderful.test_mode', True),
            'auto_send': self._bool_param('dt_edi_orderful.auto_send', False),
            'bucket_id': (icp.get_param('dt_edi_orderful.poller_bucket_id') or '').strip(),
            'stream': stream,
            'fetch_limit': fetch_limit,
        }

    def test_mode(self):
        return self.params()['test_mode']

    def auto_send_enabled(self):
        return self.params()['auto_send']

    def _guard_tests(self):
        if config.get('test_enable') and not self.env.context.get('dt_edi_allow_http'):
            raise UserError(_(
                "Orderful HTTP is disabled while Odoo automated tests are running."
            ))

    def request(self, method, path, body=None, extra_headers=None):
        """Send one API call. Non-GET calls are refused while Test mode is on."""
        self._guard_tests()
        settings = self.params()
        if settings['test_mode'] and method.upper() != 'GET':
            raise UserError(_(
                "Test mode is on. Nothing was sent to Orderful."
            ))
        if not settings['api_key']:
            if not (config.get('test_enable') and self.env.context.get('dt_edi_allow_http')):
                raise UserError(_("Set the Orderful API key in Settings before calling Orderful."))
        self._validate_base_url(settings['base_url'])
        url = settings['base_url'] + path
        headers = {
            'Accept': 'application/json',
            'orderful-api-key': settings['api_key'] or '',
        }
        for key, value in (extra_headers or {}).items():
            if value:
                headers[str(key)] = str(value)
        payload = None
        if body is not None:
            headers['Content-Type'] = 'application/json'
            payload = json.dumps(body)
        try:
            status, raw = self._http_request(method.upper(), url, headers, payload)
        except _NETWORK_ERRORS as exc:
            if isinstance(exc, error.HTTPError):
                raise
            detail = getattr(exc, 'reason', exc)
            message = _(
                "Could not reach Orderful (%(kind)s): %(detail)s",
                kind=type(exc).__name__,
                detail=detail,
            )
            if method.upper() != 'GET' and self._send_is_uncertain(exc):
                raise OrderfulUncertain(message) from exc
            raise UserError(message) from exc
        parsed = self._parse(raw)
        if status < 200 or status >= 300:
            detail = raw[:500] if raw else ''
            if settings['api_key']:
                detail = detail.replace(settings['api_key'], '***')
            raise UserError(_(
                "Orderful returned HTTP %(status)s for %(method)s %(path)s. %(detail)s",
                status=status,
                method=method.upper(),
                path=path,
                detail=detail,
            ))
        return status, parsed

    def _validate_base_url(self, url):
        """Require https on an orderful.com host unless the override parameter is set."""
        if self._bool_param('dt_edi_orderful.allow_custom_base_url', False):
            return
        parsed = parse.urlparse(url or '')
        host = (parsed.hostname or '').lower()
        allowed = host == 'orderful.com' or host.endswith('.orderful.com')
        if parsed.scheme != 'https' or not allowed:
            raise UserError(_(
                "The Orderful base URL must be https on an orderful.com host. "
                "Set the system parameter dt_edi_orderful.allow_custom_base_url to use another host."
            ))

    @staticmethod
    def _send_is_uncertain(exc):
        """True when a POST timed out and Orderful may already have accepted it.

        DNS failures and connection refusals happen before a request is sent,
        so those stay retryable. A timeout means the request may have arrived.
        """
        reason = getattr(exc, 'reason', exc)
        if isinstance(reason, (TimeoutError, socket.timeout)):
            return True
        if isinstance(exc, (TimeoutError, socket.timeout)):
            return True
        text = str(reason).lower()
        return 'timed out' in text or 'timeout' in text

    def _http_request(self, method, url, headers, body):
        """Open the network connection. Replace this method in tests. Do not call it from anywhere else."""
        data = body.encode() if body is not None else None
        req = request.Request(url, data=data, headers=headers, method=method)
        try:
            with request.urlopen(req, timeout=_TIMEOUT) as response:
                return response.status, response.read().decode()
        except error.HTTPError as exc:
            raw = exc.read().decode(errors='replace')
            return exc.code, raw

    @staticmethod
    def _parse(raw):
        if not raw:
            return {}
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return {'_raw': raw[:2000]}

    def fetch_inbound(self):
        """Return the poller bucket payload as a list of transaction dicts."""
        settings = self.params()
        bucket_id = settings['bucket_id']
        if not bucket_id:
            raise UserError(_(
                "Set the Orderful poller bucket ID in Settings before fetching inbound documents."
            ))
        if not _BUCKET_ID.fullmatch(bucket_id):
            raise UserError(_("The poller bucket ID contains unexpected characters."))
        _status, payload = self.request(
            'GET',
            f'/v3/polling-buckets/{bucket_id}?limit={settings["fetch_limit"]}',
        )
        if isinstance(payload, list):
            return payload
        if isinstance(payload, dict):
            for key in ('data', 'transactions', 'items'):
                if isinstance(payload.get(key), list):
                    return payload[key]
        raise UserError(_("Orderful returned an unexpected poller response."))

    def approve_delivery(self, transaction):
        """Confirm retrieval of one polled transaction. Refused while Test mode is on."""
        path = self._approve_path(transaction)
        if not path:
            return 'missing'
        self.request('POST', path, {'note': 'Stored in Odoo'})
        return 'confirmed'

    def _approve_path(self, transaction):
        """Use Orderful's approve link only when it points at the configured base URL."""
        settings = self.params()
        delivery = transaction.get('delivery') if isinstance(transaction, dict) else None
        if not isinstance(delivery, dict):
            return ''
        approve = delivery.get('approve') if isinstance(delivery.get('approve'), dict) else {}
        href = str(approve.get('href') or '')
        base = settings['base_url']
        if href.startswith(base + '/'):
            return href[len(base):]
        source = str(delivery.get('href') or href)
        match = re.search(r'/deliver(?:y|ies)/([^/?#]+)', source)
        delivery_id = match.group(1) if match else ''
        if not delivery_id and delivery.get('id'):
            delivery_id = str(delivery['id'])
        if not delivery_id or not _BUCKET_ID.fullmatch(delivery_id):
            return ''
        return f'/v3/deliveries/{delivery_id}/approve'

    def create_transaction(self, body, message=None):
        """POST one outbound transaction. Test mode raises before any HTTP call."""
        if self.test_mode():
            raise UserError(_("Test mode is on. Nothing was sent to Orderful."))
        settings = self.params()
        if not settings['sender_id']:
            raise UserError(_("Set the Orderful sender ID in Settings before sending."))
        _status, payload = self.request(
            'POST',
            '/v3/transactions',
            body,
            extra_headers=self.idempotency_headers(message),
        )
        transaction_id = ''
        if isinstance(payload, dict):
            transaction_id = str(payload.get('id') or payload.get('transactionId') or '')
        if not transaction_id:
            raise UserError(_("Orderful accepted the call but did not return a transaction id."))
        return transaction_id

    def idempotency_headers(self, message):
        """Hook for an Orderful idempotency header, once Orderful documents one.

        The default is empty so we do not send an undocumented header.
        The stable key, when a header is added, should be the EDI message id.
        """
        return {}
