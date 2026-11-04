import re

from odoo.tests import HttpCase, tagged


@tagged("post_install", "-at_install")
class TestSafetyRoute(HttpCase):
    """The /safety/* QR routes (QA M3): GET never creates a report; Start is
    a POST with a CSRF token; projects are read as the user (no sudo)."""

    def setUp(self):
        super().setUp()
        self.project = self.env["project.project"].create({"name": "RT-SAFE"})
        self.private_project = self.env["project.project"].create(
            {"name": "RT-PRIVATE-HIDDEN", "privacy_visibility": "followers"})
        self.tpl = self.env.ref("cs_hse_templates.tpl_toolbox")
        self.user = self.env["res.users"].create({
            "name": "Route Tester", "login": "route_tester",
            "password": "route_tester_pw",
            "group_ids": [(4, self.env.ref("cs_core.group_cs_safety").id),
                          (4, self.env.ref("base.group_user").id)]})
        self.authenticate("route_tester", "route_tester_pw")
        self.Report = self.env["cs.safety.report"]

    def _csrf(self, content):
        m = re.search(rb'name="csrf_token" value="([^"]+)"', content)
        self.assertTrue(m, "start page must carry a CSRF token")
        return m.group(1).decode()

    def test_get_does_not_create_and_post_starts(self):
        base = self.Report.search_count([])
        resp = self.url_open("/safety/new?template_id=%s&project_id=%s"
                             % (self.tpl.id, self.project.id))
        self.assertEqual(resp.status_code, 200)
        self.assertIn(b"Start report", resp.content)
        self.assertEqual(self.Report.search_count([]), base,
                         "GET must not create a report")
        token = self._csrf(resp.content)
        self.url_open("/safety/start", data={
            "csrf_token": token, "template_id": self.tpl.id,
            "project_id": self.project.id})
        self.assertEqual(self.Report.search_count([]), base + 1)

    def test_post_without_csrf_is_rejected(self):
        base = self.Report.search_count([])
        resp = self.url_open("/safety/start", data={
            "template_id": self.tpl.id, "project_id": self.project.id})
        self.assertNotEqual(resp.status_code, 200)
        self.assertEqual(self.Report.search_count([]), base)

    def test_missing_project_shows_picker(self):
        base = self.Report.search_count([])
        resp = self.url_open("/safety/new?template_id=%s" % self.tpl.id)
        self.assertEqual(resp.status_code, 200)
        self.assertIn(b"Select the project", resp.content)
        self.assertEqual(self.Report.search_count([]), base)

    def test_private_project_not_revealed(self):
        base = self.Report.search_count([])
        resp = self.url_open("/safety/new?template_id=%s&project_id=%s"
                             % (self.tpl.id, self.private_project.id))
        self.assertNotIn(b"RT-PRIVATE-HIDDEN", resp.content)
        self.assertIn(b"out of date", resp.content)
        resp = self.url_open("/safety/qr_poster?template_id=%s&project_id=%s"
                             % (self.tpl.id, self.private_project.id))
        self.assertNotIn(b"RT-PRIVATE-HIDDEN", resp.content)
        self.assertEqual(self.Report.search_count([]), base)
        # an accessible project still gets its poster
        resp = self.url_open("/safety/qr_poster?template_id=%s&project_id=%s"
                             % (self.tpl.id, self.project.id))
        self.assertIn(b"RT-SAFE", resp.content)
