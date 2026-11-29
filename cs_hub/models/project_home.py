from odoo import api, fields, models


class ProjectProject(models.Model):
    _inherit = "project.project"

    # Project header (display only, never stored): the sales order number,
    # the job's own code when it is not a template code (e.g. TMPL), and the
    # client, shown above the project name on the form.
    cs_so_name = fields.Char(string="Sales Order No.",
                             compute="_compute_cs_header")
    cs_job_code = fields.Char(string="Job No.", compute="_compute_cs_header")
    cs_client_name = fields.Char(string="Client", compute="_compute_cs_header")

    @api.depends_context("uid")
    @api.depends("cs_code", "partner_id")
    def _compute_cs_header(self):
        template_codes = set(self.sudo().with_context(active_test=False).search(
            [("is_template", "=", True)]).mapped("cs_code")) - {False, ""}
        for rec in self:
            # sudo: show the SO number to users without Sales access.
            so = rec.sudo().sale_order_id or rec.sudo().reinvoiced_sale_order_id
            code = rec.cs_code or ""
            rec.cs_so_name = so.name if so else False
            rec.cs_job_code = code if code and code not in template_codes \
                and code != rec.cs_so_name else False
            rec.cs_client_name = rec.sudo().partner_id.name or False


# What "needs attention" means on the project home. Each entry: count field,
# model, record action, list title, domain builder (today -> domain).
_ATTENTION = {
    "cs_rfi_overdue_count": (
        "cs.rfi", "cs_controls.action_cs_rfi", "Overdue RFIs",
        lambda t: [("state", "in", ("draft", "open", "sent")),
                   ("date_required", "<", t)]),
    "cs_sub_overdue_count": (
        "cs.submittal", "cs_controls.action_cs_submittal", "Overdue submittals",
        lambda t: [("state", "in", ("draft", "requested", "received", "review",
                                    "submitted", "revise")),
                   ("date_required_submit", "<", t)]),
    "cs_co_awaiting_count": (
        "cs.change.order", "cs_controls.action_cs_co",
        "Change orders awaiting client",
        lambda t: [("state", "=", "submitted")]),
    "cs_si_open_count": (
        "cs.site.instruction", "cs_field.action_cs_si",
        "Field memos not acknowledged",
        lambda t: [("state", "=", "issued")]),
    "cs_punch_open_count": (
        "cs.punch.item", "cs_field.action_cs_punch", "Open deficiencies",
        lambda t: [("state", "not in", ("closed", "cancelled"))]),
    "cs_incident_open_count": (
        "cs.incident", "cs_hse.action_cs_incident", "Open incidents",
        lambda t: [("state", "not in", ("closed", "cancelled"))]),
}

# Quick-create buttons on the project home: method suffix -> (model, title).
_QUICK = {
    "daily_log": ("cs.daily.log", "New daily log"),
    "rfi": ("cs.rfi", "New RFI"),
    "flha": ("cs.flha", "New FLHA"),
    "punch": ("cs.punch.item", "New deficiency"),
}


class ProjectProjectHome(models.Model):
    _inherit = "project.project"

    cs_rfi_overdue_count = fields.Integer(compute="_compute_cs_attention")
    cs_sub_overdue_count = fields.Integer(compute="_compute_cs_attention")
    cs_co_awaiting_count = fields.Integer(compute="_compute_cs_attention")
    cs_si_open_count = fields.Integer(compute="_compute_cs_attention")
    cs_punch_open_count = fields.Integer(compute="_compute_cs_attention")
    cs_incident_open_count = fields.Integer(compute="_compute_cs_attention")
    cs_attention_count = fields.Integer(
        string="Needs attention", compute="_compute_cs_attention")

    @api.depends_context("uid")
    def _compute_cs_attention(self):
        """Counts as the current user sees them (record rules apply); a
        register the user cannot read counts 0. Display only, not stored."""
        today = fields.Date.context_today(self)
        counts = {}
        for fname, (model, _xmlid, _title, dom) in _ATTENTION.items():
            Model = self.env[model]
            counts[fname] = {}
            if not Model.has_access("read") or not self.ids:
                continue
            for project, n in Model._read_group(
                    dom(today) + [("project_id", "in", self.ids)],
                    ["project_id"], ["__count"]):
                counts[fname][project.id] = n
        for rec in self:
            total = 0
            for fname in _ATTENTION:
                n = counts[fname].get(rec.id, 0)
                rec[fname] = n
                total += n
            rec.cs_attention_count = total

    def _cs_open_attention(self, fname):
        self.ensure_one()
        model, xmlid, title, dom = _ATTENTION[fname]
        try:
            action = self.env["ir.actions.act_window"]._for_xml_id(xmlid)
        except ValueError:
            action = {"type": "ir.actions.act_window", "res_model": model,
                      "views": [[False, "list"], [False, "form"]]}
        action.update({
            "domain": dom(fields.Date.context_today(self))
            + [("project_id", "=", self.id)],
            "context": {"default_project_id": self.id},
            "display_name": "%s — %s" % (self.display_name, title),
        })
        return action

    def action_cs_open_rfi_overdue(self):
        return self._cs_open_attention("cs_rfi_overdue_count")

    def action_cs_open_sub_overdue(self):
        return self._cs_open_attention("cs_sub_overdue_count")

    def action_cs_open_co_awaiting(self):
        return self._cs_open_attention("cs_co_awaiting_count")

    def action_cs_open_si_open(self):
        return self._cs_open_attention("cs_si_open_count")

    def action_cs_open_punch_open(self):
        return self._cs_open_attention("cs_punch_open_count")

    def action_cs_open_incident_open(self):
        return self._cs_open_attention("cs_incident_open_count")

    def _cs_quick_new(self, key):
        self.ensure_one()
        model, title = _QUICK[key]
        return {
            "type": "ir.actions.act_window", "name": title, "res_model": model,
            "views": [[False, "form"]], "target": "current",
            "context": {"default_project_id": self.id},
        }

    def action_cs_new_daily_log(self):
        return self._cs_quick_new("daily_log")

    def action_cs_new_rfi(self):
        return self._cs_quick_new("rfi")

    def action_cs_new_flha(self):
        return self._cs_quick_new("flha")

    def action_cs_new_punch(self):
        return self._cs_quick_new("punch")
