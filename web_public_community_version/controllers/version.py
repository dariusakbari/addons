# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0.html).

import logging

import xmlrpc.client

from odoo.addons.rpc.controllers import RPC, RPC_DEPRECATION_NOTICE, _check_request
from odoo.addons.rpc.controllers.xmlrpc import dumps
from odoo.addons.web.controllers.webclient import WebClient
from odoo.http import dispatch_rpc, request, route

from odoo.addons.web_public_community_version.version_mask import (
    _MISS,
    community_rpc_result,
    version_for_current_request,
)

_logger = logging.getLogger(__name__)


class PublicCommunityWebClient(WebClient):
    @route('/web/webclient/version_info', type='jsonrpc', auth='none')
    def version_info(self):
        # Session cookie is loaded for auth='none'. Internal users keep
        # the real release; everyone else gets the Community payload.
        return version_for_current_request()


class PublicCommunityRPC(RPC):
    @route(['/web/version', '/json/version'], type='http', auth='none', readonly=True)
    def version(self):
        payload = version_for_current_request()
        # Keep the historical version/version_info keys and also publish
        # the common.version keys callers were told to expect.
        body = dict(payload)
        body['version'] = payload['server_version']
        body['version_info'] = payload['server_version_info']
        return request.make_json_response(body)

    @route('/jsonrpc', type='jsonrpc', auth='none', save_session=False)
    def jsonrpc(self, service, method, args):
        masked = community_rpc_result(service, method, args)
        if masked is not _MISS:
            # Same deprecation notice and cursor close as the stock route.
            _logger.warning(RPC_DEPRECATION_NOTICE, __name__)
            _check_request()
            return masked
        return super().jsonrpc(service, method, args)

    def _xmlrpc(self, service):
        """Stateless XML-RPC. Version methods always answer as Community.

        ``xmlrpc_1`` and ``xmlrpc_2`` are the routed methods and both call
        ``_xmlrpc``. Overriding this one covers ``/xmlrpc`` and ``/xmlrpc/2``
        without copying their fault handling.
        """
        data = request.httprequest.get_data()
        params, method = xmlrpc.client.loads(data, use_datetime=True)
        masked = community_rpc_result(service, method, params)
        if masked is not _MISS:
            result = masked
        else:
            result = dispatch_rpc(service, method, params)
        return dumps((result,))
