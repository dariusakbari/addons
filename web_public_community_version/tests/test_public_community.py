# License LGPL-3.0 or later (https://www.gnu.org/licenses/lgpl-3.0.html).

import json
import re
import xmlrpc.client
from contextlib import contextmanager
from unittest.mock import patch

import odoo.http
import odoo.release
from odoo.tests import HttpCase, Transport, new_test_user, tagged
from odoo.tools import config, mute_logger, reset_cached_properties

COMMUNITY_INFO = [19, 0, 0, 'final', 0, '']
ENTERPRISE_INFO = (19, 0, 0, 'final', 0, 'e')
# release.version is bound at import, separately from version_info.
# Enterprise sets the string to 19.0+e while version_info ends with "e".
ENTERPRISE_VERSION = '19.0+e'

JSON_HEADERS = {'Content-Type': 'application/json'}


def _visible_html(html):
    html = re.sub(r'<script\b[^>]*>.*?</script>', '', html, flags=re.I | re.S)
    html = re.sub(r'<style\b[^>]*>.*?</style>', '', html, flags=re.I | re.S)
    return html


@tagged('post_install', '-at_install', 'public_community')
class TestPublicCommunityVersion(HttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.portal_user = new_test_user(
            cls.env,
            login='public_community_portal',
            groups='base.group_portal',
            password='portal-pass',
        )

    @contextmanager
    def _enterprise_release(self):
        """Simulate an Enterprise build.

        ``version_info`` is patched to end with ``e``, as requested.
        ``version`` is patched too because Odoo does not recompute that
        string from ``version_info`` on each call.
        """
        with (
            patch.object(odoo.release, 'version_info', ENTERPRISE_INFO),
            patch.object(odoo.release, 'version', ENTERPRISE_VERSION),
        ):
            yield

    def _json(self, url, params):
        response = self.url_open(
            url,
            data=json.dumps({
                'jsonrpc': '2.0',
                'method': 'call',
                'params': params,
                'id': 1,
            }),
            headers=JSON_HEADERS,
        )
        self.assertEqual(response.status_code, 200, response.text[:800])
        return response.json()

    def _assert_community_version(self, payload):
        self.assertEqual(payload['server_version'], '19.0')
        self.assertEqual(list(payload['server_version_info']), COMMUNITY_INFO)
        self.assertEqual(payload['server_serie'], '19.0')
        self.assertEqual(payload['protocol_version'], 1)
        blob = json.dumps(payload)
        self.assertNotIn('+e', blob)
        self.assertNotIn('"e"', blob)

    def _assert_enterprise_version(self, payload):
        self.assertEqual(payload['server_version'], ENTERPRISE_VERSION)
        self.assertEqual(list(payload['server_version_info']), list(ENTERPRISE_INFO))
        self.assertEqual(payload['server_serie'], '19.0')
        self.assertEqual(payload['protocol_version'], 1)

    def test_anonymous_version_endpoints(self):
        with self._enterprise_release():
            info = self._json('/web/webclient/version_info', {})['result']
            self._assert_community_version(info)

            for path in ('/web/version', '/json/version'):
                response = self.url_open(path)
                self.assertEqual(response.status_code, 200, response.text[:400])
                body = response.json()
                self._assert_community_version(body)
                self.assertEqual(body['version'], '19.0')
                self.assertEqual(list(body['version_info']), COMMUNITY_INFO)

            common = self._json('/jsonrpc', {
                'service': 'common',
                'method': 'version',
                'args': [],
            })['result']
            self._assert_community_version(common)

            about = self._json('/jsonrpc', {
                'service': 'common',
                'method': 'about',
                'args': [True],
            })['result']
            # Odoo 19 returns (message, version), not the version dict.
            self.assertIsInstance(about, list)
            self.assertEqual(len(about), 2)
            self.assertEqual(about[1], '19.0')
            self.assertNotIn('+e', json.dumps(about))
            self.assertNotIn('"e"', json.dumps(about))

            server_version = self._json('/jsonrpc', {
                'service': 'db',
                'method': 'server_version',
                'args': [],
            })['result']
            self.assertEqual(server_version, '19.0')

            self.assertEqual(list(self.xmlrpc_common.version()['server_version_info']), COMMUNITY_INFO)
            self._assert_community_version(self.xmlrpc_common.version())
            about_xml = self.xmlrpc_common.about(True)
            self.assertEqual(about_xml[1], '19.0')
            self.assertEqual(self.xmlrpc_db.server_version(), '19.0')

            xmlrpc1 = xmlrpc.client.ServerProxy(
                self.base_url() + '/xmlrpc/common',
                transport=Transport(self),
                allow_none=True,
            )
            self._assert_community_version(xmlrpc1.version())

    @mute_logger('odoo.http', 'odoo.addons.rpc.controllers.jsonrpc', 'odoo.addons.web_public_community_version.controllers.version')
    def test_nodb_version_routes_return_community(self):
        """No selected database uses the server-wide routing map.

        ``--db-filter`` matching nothing never loads installed-module
        controllers. Listing this module in ``server_wide_modules`` puts
        the same controllers on that map. The test rebuilds the map the
        way ``--load=base,web,rpc,web_public_community_version`` does.
        """
        options = config.options.new_child({
            'server_wide_modules': [
                'base', 'web', 'rpc', 'web_public_community_version',
            ],
        })
        with patch.object(config, 'options', options), \
             patch('odoo.http.db_list', return_value=[]), \
             patch('odoo.http.db_filter', return_value=[]):
            reset_cached_properties(odoo.http.root)
            try:
                with self._enterprise_release():
                    for path in ('/web/version', '/json/version'):
                        response = self.url_open(path, allow_redirects=False)
                        self.assertEqual(response.status_code, 200, response.text[:500])
                        body = response.json()
                        self._assert_community_version(body)
                        self.assertEqual(body['version'], '19.0')
                        self.assertEqual(list(body['version_info']), COMMUNITY_INFO)
                        self.assertNotIn('+e', response.text)

                    info = self._json('/web/webclient/version_info', {})['result']
                    self._assert_community_version(info)

                    payload = self._json('/jsonrpc', {
                        'service': 'common',
                        'method': 'this_method_is_not_real',
                        'args': [],
                    })
                    self.assertEqual(payload['error']['data']['debug'], '')
            finally:
                reset_cached_properties(odoo.http.root)

    def test_internal_user_keeps_real_version_info(self):
        self.authenticate('admin', 'admin')
        self.assertTrue(self.env.ref('base.user_admin')._is_internal())
        with self._enterprise_release():
            info = self._json('/web/webclient/version_info', {})['result']
            self._assert_enterprise_version(info)

    @mute_logger('odoo.addons.rpc.controllers.jsonrpc', 'odoo.addons.rpc.controllers.xmlrpc')
    def test_stateless_rpc_stays_community_with_internal_session(self):
        self.authenticate('admin', 'admin')
        with self._enterprise_release():
            common = self._json('/jsonrpc', {
                'service': 'common',
                'method': 'version',
                'args': [],
            })['result']
            self._assert_community_version(common)
            self.assertEqual(self.xmlrpc_common.version()['server_version'], '19.0')

    def test_portal_user_sees_community_version_info(self):
        self.authenticate(self.portal_user.login, 'portal-pass')
        with self._enterprise_release():
            info = self._json('/web/webclient/version_info', {})['result']
            self._assert_community_version(info)

    def test_public_pages_have_no_powered_by(self):
        with self._enterprise_release():
            login = self.url_open('/web/login')
            self.assertEqual(login.status_code, 200, login.text[:400])
            visible = _visible_html(login.text)
            self.assertNotIn('Powered by', visible)
            self.assertNotIn('utm_medium=auth', visible)
            self.assertNotIn('utm_medium=website', visible)
            self.assertNotIn('utm_medium=portal', visible)
            self.assertNotIn('web_enterprise', login.text)
            self.assertNotIn('+e', visible)

            brand = str(self.env['ir.qweb']._render('web.brand_promotion'))
            self.assertNotIn('Powered by', brand)
            self.assertNotIn('odoo.com', brand)

            if self.env.ref('website.layout', raise_if_not_found=False):
                home = self.url_open('/')
                self.assertEqual(home.status_code, 200, home.text[:400])
                home_visible = _visible_html(home.text)
                self.assertNotIn('Powered by', home_visible)
                self.assertNotIn('utm_medium=website', home_visible)
                self.assertNotIn('odoo.com/app/', home_visible)
                self.assertNotIn('web_enterprise', home.text)
                self.assertIn('content="Odoo"', home.text)
                # Non-website login layout: drop the website inherit and
                # render the card that carries the auth brand link.
                website_login = self.env.ref('website.login_layout', raise_if_not_found=False)
                if website_login:
                    website_login.active = False
                    self.env.registry.clear_all_caches()
                    plain_login = self.url_open('/web/login')
                    plain_visible = _visible_html(plain_login.text)
                    self.assertNotIn('Powered by', plain_visible)
                    self.assertNotIn('utm_medium=auth', plain_visible)
                    self.assertIn('Manage Databases', plain_visible)

    @mute_logger('odoo.http', 'odoo.addons.rpc.controllers.jsonrpc')
    def test_anonymous_json_error_has_empty_debug(self):
        with self._enterprise_release():
            payload = self._json('/jsonrpc', {
                'service': 'common',
                'method': 'this_method_is_not_real',
                'args': [],
            })
        data = payload['error']['data']
        self.assertIn('debug', data)
        self.assertEqual(data['debug'], '')
        self.assertNotIn('Traceback', json.dumps(data))
        self.assertTrue(data.get('message'))
        self.assertNotIn('/opt/', data['message'])

    @mute_logger('odoo.http', 'odoo.addons.rpc.controllers.jsonrpc')
    def test_internal_json_error_keeps_debug(self):
        self.authenticate('admin', 'admin')
        payload = self._json('/jsonrpc', {
            'service': 'common',
            'method': 'this_method_is_not_real',
            'args': [],
        })
        debug = payload['error']['data']['debug']
        self.assertIn('Traceback (most recent call last)', debug)
        self.assertIn('.py', debug)

    @mute_logger('odoo.http', 'odoo.addons.rpc.controllers.xmlrpc')
    def test_anonymous_xmlrpc_fault_has_no_traceback(self):
        with self.assertRaises(xmlrpc.client.Fault) as caught:
            self.xmlrpc_common.this_method_is_not_real()
        fault = caught.exception
        self.assertNotIn('Traceback', fault.faultString)
        self.assertNotIn('.py', fault.faultString)
        self.assertIn('this_method_is_not_real', fault.faultString)
