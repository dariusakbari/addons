from odoo import http
from odoo.exceptions import AccessError
from odoo.http import request


class CsSafetyPortal(http.Controller):
    """Scan-to-start deep links for the printed safety QR codes.

    A posted QR always carries its project. Scanning opens a short
    "Start report" page for that project; the report is only created when
    the worker presses Start, which sends a POST with Odoo's CSRF token. A
    plain GET (a link, an <img>, a prefetch) never creates anything.

    Projects are always read as the signed-in user (no sudo), so a user can
    neither start a report on, nor print a poster for, a project they are
    not allowed to see.
    """

    @staticmethod
    def _to_int(value):
        try:
            return int(value)
        except (TypeError, ValueError):
            return 0

    def _published_template(self, template_id):
        tpl = request.env["cs.safety.template"].browse(
            self._to_int(template_id)).exists()
        return tpl if (tpl and tpl.state == "published") else None

    def _readable_project(self, project_id):
        """The project as the current user, or None if it does not exist or
        the user may not read it."""
        project = request.env["project.project"].browse(
            self._to_int(project_id)).exists()
        if not project:
            return None
        try:
            project.check_access("read")
        except AccessError:
            return None
        return project

    @staticmethod
    def _has_project(project_id):
        return project_id not in (None, "", "0", "false", "False")

    @http.route("/safety/new", type="http", auth="user", methods=["GET"],
                website=False)
    def safety_new(self, template_id=None, project_id=None, **kw):
        template = self._published_template(template_id)
        if not template:
            return request.redirect("/odoo")

        # Project carried by the QR -> confirmation page with a Start button.
        if self._has_project(project_id):
            project = self._readable_project(project_id)
            if not project:
                return request.render(
                    "cs_hse_templates.safety_qr_invalid",
                    {"template": template})
            return request.render(
                "cs_hse_templates.safety_start",
                {"template": template, "project": project})

        # Fallback only for a project-less QR: pick from real active projects
        # the user can see (record rules apply).
        projects = request.env["project.project"].search(
            [("active", "=", True), ("is_template", "=", False)], order="name")
        return request.render(
            "cs_hse_templates.safety_pick_project",
            {"template": template, "projects": projects})

    @http.route("/safety/start", type="http", auth="user", methods=["POST"],
                website=False, csrf=True)
    def safety_start(self, template_id=None, project_id=None, **kw):
        """Create the draft report (POST + CSRF token only)."""
        template = self._published_template(template_id)
        if not template:
            return request.redirect("/odoo")
        project = self._readable_project(project_id)
        if not project:
            return request.render(
                "cs_hse_templates.safety_qr_invalid", {"template": template})
        report = request.env["cs.safety.report"].create({
            "template_id": template.id, "project_id": project.id})
        return request.redirect(
            "/odoo/action-cs_hse_templates.action_cs_safety_report/%s"
            % report.id)

    @http.route("/safety/qr_poster", type="http", auth="user", methods=["GET"],
                website=False)
    def safety_qr_poster(self, template_id=None, project_id=None, **kw):
        """A print-ready, project-specific QR poster to post on site."""
        template = self._published_template(template_id)
        project = self._readable_project(project_id)
        if not template or not project:
            return request.redirect("/odoo")
        from odoo.addons.cs_hse.models.registers import _cs_make_qr
        qr = _cs_make_qr(template._qr_target_url(project_id=project.id))
        qr_uri = "data:image/png;base64,%s" % (qr.decode() if qr else "")
        return request.render("cs_hse_templates.safety_qr_poster", {
            "template": template, "project": project, "qr_uri": qr_uri})
