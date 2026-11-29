from datetime import timedelta

from odoo import api, fields, models


class ProjectProject(models.Model):
    _inherit = "project.project"

    def _cs_exec_summary(self):
        """Per-project executive KPIs for the summary report.

        Private (not callable over RPC). Budget and forecast are read with
        sudo only for users in the money groups; everyone else gets 0 and
        ``show_money`` False, so the report hides those columns."""
        self.ensure_one()
        today = fields.Date.today()

        def cnt(model, dom):
            return self.env[model].search_count(
                [("project_id", "=", self.id)] + dom)

        open_co = self.env["cs.change.order"].search([
            ("project_id", "=", self.id),
            ("state", "not in", ("closed", "cancelled", "rejected"))])
        show_money = any(self.env.user.has_group(g)
                         for g in self.env["cs.dashboard"]._MONEY_GROUPS)
        budget = self.env["cs.project.budget"]
        if show_money:
            budget = budget.sudo().search(
                [("project_id", "=", self.id)], limit=1)
        return {
            "show_money": show_money,
            "progress": round((self.task_completion_percentage or 0.0) * 100.0),
            "rfi_open": cnt("cs.rfi", [("state", "in",
                            ("draft", "open", "sent", "answered"))]),
            "rfi_overdue": cnt("cs.rfi", [("date_required", "<", today),
                            ("state", "in", ("draft", "open", "sent"))]),
            "sub_pending": cnt("cs.submittal", [("state", "in",
                            ("draft", "requested", "received", "review",
                             "submitted", "revise"))]),
            "co_open": len(open_co),
            "exposure": sum(open_co.mapped("exposure")),
            "deficiencies": cnt("cs.punch.item",
                            [("state", "not in", ("closed", "cancelled"))]),
            "incidents": cnt("cs.incident",
                            [("state", "not in", ("closed", "cancelled"))]),
            "budget": budget.amount_budget if budget else 0.0,
            "forecast": budget.amount_forecast if budget else 0.0,
            "currency": self.env.company.currency_id,
        }


class CsDashboard(models.AbstractModel):
    _name = "cs.dashboard"
    _description = "Construction Dashboard Data"

    # Groups allowed to see monetary figures (budget / cost / change value).
    _MONEY_GROUPS = ("cs_core.group_cs_pm", "cs_core.group_cs_accounting",
                     "cs_core.group_cs_admin")
    _CONSTRUCTION_MODELS = [
        "cs.rfi", "cs.change.order", "cs.submittal", "cs.punch.item",
        "cs.incident", "cs.field.issue", "cs.work.permit",
    ]
    _EXPOSURE_DOMAIN = [("state", "not in", ("closed", "cancelled", "rejected"))]
    _RFI_OPEN = ("draft", "open", "sent", "answered")
    _SUB_PENDING = ("draft", "requested", "received", "review", "submitted",
                    "revise")

    @api.model
    def _win(self, name, model, domain, ctx=None):
        return {
            "type": "ir.actions.act_window", "name": name, "res_model": model,
            "views": [[False, "list"], [False, "form"]],
            "domain": domain, "context": ctx or {},
        }

    @api.model
    def _money(self, currency, amount):
        return "%s%s" % (currency, "{:,.0f}".format(amount or 0.0))

    @api.model
    def _counts_by_project(self, model, domain):
        """Return {project_id: count} for a domain, grouped by project.
        Empty for a model the user has no access to."""
        out = {}
        if not self.env[model].has_access("read"):
            return out
        for grp in self.env[model].read_group(domain, ["project_id"],
                                               ["project_id"]):
            if grp.get("project_id"):
                out[grp["project_id"][0]] = grp["project_id_count"]
        return out

    @api.model
    def _activity_counts_by_project(self):
        """Return ({pid: pending}, {pid: overdue}) for scheduled activities on
        the project's construction records — the 'needs a human' signal."""
        today = fields.Date.to_string(fields.Date.context_today(self))
        models = [m for m in self._CONSTRUCTION_MODELS
                  if self.env[m].has_access("read")]
        acts = self.env["mail.activity"].search_read(
            [("res_model", "in", models)],
            ["res_model", "res_id", "date_deadline"])
        by_model = {}
        for a in acts:
            by_model.setdefault(a["res_model"], set()).add(a["res_id"])
        rec_project = {}
        for model, ids in by_model.items():
            for rec in self.env[model].browse(list(ids)).exists():
                rec_project[(model, rec.id)] = (
                    rec.project_id.id if rec.project_id else False)
        pending, overdue, by_pid = {}, {}, {}
        for a in acts:
            pid = rec_project.get((a["res_model"], a["res_id"]))
            if not pid:
                continue
            pending[pid] = pending.get(pid, 0) + 1
            by_pid.setdefault(pid, {}).setdefault(
                a["res_model"], set()).add(a["res_id"])
            if a["date_deadline"] and str(a["date_deadline"]) < today:
                overdue[pid] = overdue.get(pid, 0) + 1
        return pending, overdue, by_pid

    @api.model
    def _new_action(self, name, model, pid):
        """A quick-create action pre-scoped to the project."""
        return {
            "type": "ir.actions.act_window", "name": name, "res_model": model,
            "views": [[False, "form"]], "target": "current",
            "context": {"default_project_id": pid},
        }

    @api.model
    def _activity_action(self, name, model_ids):
        """Open the project's scheduled activities (across its construction
        records) in one list."""
        leaves = []
        for model, ids in model_ids.items():
            if ids:
                leaves.append(["&", ("res_model", "=", model),
                               ("res_id", "in", list(ids))])
        if not leaves:
            domain = [("id", "=", 0)]
        else:
            domain = ["|"] * (len(leaves) - 1)
            for leaf in leaves:
                domain += leaf
        view = self.env.ref("cs_dashboards.view_cs_activity_list")
        return {
            "type": "ir.actions.act_window", "name": name,
            "res_model": "mail.activity", "views": [[view.id, "list"]],
            "domain": domain,
        }

    @api.model
    def _card_header(self, project, template_codes=()):
        """Badge / title / secondary code for a project card header.

        Badge: the sales order number when the job came from (or is linked
        to) a sales order, otherwise the project code. Title: the project
        name without the sales order number in it, so "406 Pritchard Unit 8 -
        S00031" reads "406 Pritchard Unit 8" next to an S00031 badge. A name
        that is only the SO number gives an empty title (the card shows a
        "no site name yet" hint). Secondary code: the project code, when it
        is a real job number (not a template code such as TMPL) and differs
        from the badge. Display only; nothing is written.
        """
        # sudo: the SO number is shown to users without Sales access, the
        # same way the board already finds SO-linked jobs with sudo.
        so = project.sudo().sale_order_id \
            if "sale_order_id" in project._fields else False
        if not so and "reinvoiced_sale_order_id" in project._fields:
            so = project.sudo().reinvoiced_sale_order_id
        so_name = so.name if so else ""
        name = project.name or ""
        code = project.cs_code or ""
        if code in template_codes:
            code = ""
        title = name
        if so_name:
            title = " - ".join(part for part in (
                s.strip() for s in name.split(" - ")) if part != so_name)
        badge = so_name or code
        return {
            "so_name": so_name,
            "badge": badge,
            "title": title,
            "job_code": code if code and code != badge else "",
        }

    @api.model
    def get_project_kpis(self):
        """One card per construction project: progress + grouped metric
        sections (RFIs, Submittals & changes, Field & safety) with urgency
        tones (amber = due soon, red = overdue) and a commercial footer shown
        only to PM / Accounting / Admin.
        """
        today = fields.Date.context_today(self)
        icp = self.env["ir.config_parameter"].sudo()
        rfi_lead = int(icp.get_param("cs.rfi_reminder_days", 2) or 2)
        sub_lead = int(icp.get_param("cs.submittal_reminder_days", 7) or 7)
        rfi_soon = today + timedelta(days=rfi_lead)
        sub_soon = today + timedelta(days=sub_lead)

        rfi_open_dom = [("state", "in", self._RFI_OPEN)]
        rfi_soon_dom = rfi_open_dom + [("date_required", ">=", today),
                                       ("date_required", "<=", rfi_soon)]
        rfi_over_dom = [("date_required", "<", today),
                        ("state", "in", ("draft", "open", "sent"))]
        sub_dom = [("state", "in", self._SUB_PENDING)]
        sub_soon_dom = sub_dom + [("date_required_submit", ">=", today),
                                  ("date_required_submit", "<=", sub_soon)]
        co_await_dom = [("state", "=", "submitted")]
        co_unb_dom = [("state", "=", "approved")]
        co_open_dom = [("state", "not in",
                        ("closed", "cancelled", "rejected", "billed", "paid"))]
        sub_over_dom = sub_dom + [("date_required_submit", "<", today)]
        punch_dom = [("state", "not in", ("closed", "cancelled"))]
        inc_dom = [("state", "not in", ("closed", "cancelled"))]
        fi_dom = [("state", "=", "submitted")]
        wp_dom = [("state", "=", "active")]

        c = {
            "rfi_open": self._counts_by_project("cs.rfi", rfi_open_dom),
            "rfi_soon": self._counts_by_project("cs.rfi", rfi_soon_dom),
            "rfi_over": self._counts_by_project("cs.rfi", rfi_over_dom),
            "sub": self._counts_by_project("cs.submittal", sub_dom),
            "sub_soon": self._counts_by_project("cs.submittal", sub_soon_dom),
            "co_await": self._counts_by_project("cs.change.order", co_await_dom),
            "co_unb": self._counts_by_project("cs.change.order", co_unb_dom),
            "punch": self._counts_by_project("cs.punch.item", punch_dom),
            "inc": self._counts_by_project("cs.incident", inc_dom),
            "fi": self._counts_by_project("cs.field.issue", fi_dom),
            "wp": self._counts_by_project("cs.work.permit", wp_dom),
            "co_open": self._counts_by_project("cs.change.order", co_open_dom),
            "sub_over": self._counts_by_project("cs.submittal", sub_over_dom),
            "rfi_total": self._counts_by_project("cs.rfi", []),
            "sub_total": self._counts_by_project("cs.submittal", []),
            "co_total": self._counts_by_project("cs.change.order", []),
            "punch_total": self._counts_by_project("cs.punch.item", []),
        }
        act_pending, act_overdue, act_by_pid = \
            self._activity_counts_by_project()
        doc_ref = self.env.ref("cs_documents.action_cs_doc_register",
                               raise_if_not_found=False)
        doc_action_id = doc_ref.id if doc_ref else False

        proj_ids = set()
        for model in self._CONSTRUCTION_MODELS:
            if not self.env[model].has_access("read"):
                continue
            for grp in self.env[model].read_group([], ["project_id"],
                                                  ["project_id"]):
                if grp.get("project_id"):
                    proj_ids.add(grp["project_id"][0])
        # Also surface real construction jobs linked to a CONFIRMED (accepted)
        # sales order, even before they have any records yet — so an accepted
        # estimate/contract shows up immediately. Projects tied to draft or sent
        # quotations are deliberately excluded (a job isn't real until accepted),
        # and generic per-SO "Tasks" projects (no confirmed SO, no records) stay
        # out.
        confirmed = self.env["project.project"].sudo().search([
            ("active", "=", True), ("is_template", "=", False),
            ("sale_order_id.state", "in", ("sale", "done")),
        ])
        proj_ids |= set(confirmed.ids)
        # Manually-created projects whose generating SO line is on a confirmed
        # order (covers jobs linked via the sale line rather than sale_order_id).
        gen_lines = self.env["sale.order.line"].sudo().search([
            ("project_id", "!=", False),
            ("order_id.state", "in", ("sale", "done")),
        ])
        proj_ids |= set(gen_lines.mapped("project_id").ids)
        # QA R3-M1 / P-1: the ids above come from sudo searches and from
        # per-model read_group (a PM / Admin / Safety Lead can see records on
        # projects they cannot open). Keep only projects the user can read, so
        # the dashboard neither crashes nor shows their name, customer or
        # progress.
        projects = self.env["project.project"].browse(
            sorted(proj_ids))._filtered_access("read")
        # Drop completed / cancelled jobs from the active dashboard: a folded
        # stage (Done, Cancelled) or a "Complete" status update takes a project
        # off the board. They remain fully accessible under Projects.
        projects = projects.filtered(
            lambda p: p.active and not p.is_template
            # sudo: stage_id needs the 'Project stages' group
            and not p.sudo().stage_id.fold
            and p.last_update_status != "done").sorted(
            key=lambda p: (p.cs_code or "", p.name or ""))

        show_money = any(self.env.user.has_group(g) for g in self._MONEY_GROUPS)
        # Contract value shows to the same finance-trusted roles as the other
        # money KPIs: Project Managers, Accounting and Construction
        # Administrators (owners) — never field/other employees.
        show_contract = show_money
        currency = self.env.company.currency_id.symbol or "$"
        exposure, budgets, po_committed = {}, {}, {}
        if show_money:
            for grp in self.env["cs.change.order"].sudo().read_group(
                    self._EXPOSURE_DOMAIN, ["project_id", "exposure:sum"],
                    ["project_id"]):
                if grp.get("project_id"):
                    exposure[grp["project_id"][0]] = grp.get("exposure") or 0.0
            for bud in self.env["cs.project.budget"].sudo().search([]):
                budgets[bud.project_id.id] = bud
            # Open purchase commitment per project: uninvoiced value of
            # confirmed purchase-order / subcontract lines allocated to each
            # project's analytic account.
            acct_to_pid = {p.account_id.id: p.id
                           for p in projects if p.account_id}
            if acct_to_pid and "purchase.order.line" in self.env:
                pols = self.env["purchase.order.line"].sudo().search([
                    ("state", "in", ("purchase", "done")),
                    ("analytic_distribution", "!=", False)])
                for line in pols:
                    for key, pct in (line.analytic_distribution or {}).items():
                        for a in str(key).split(","):
                            if not a.isdigit():
                                continue
                            tgt = acct_to_pid.get(int(a))
                            if not tgt:
                                continue
                            qty = line.product_qty or 0.0
                            remaining = (max(0.0, (qty - line.qty_invoiced) / qty)
                                         if qty else 1.0)
                            po_committed[tgt] = po_committed.get(tgt, 0.0) + \
                                line.price_subtotal * remaining * pct / 100.0

        def tone(v, base):
            return base if v else "muted"

        # Codes that belong to project templates (e.g. "TMPL"): a job copied
        # from a template inherits that code, so it must not be shown as the
        # job's own number on the card.
        template_codes = set(self.env["project.project"].sudo().with_context(
            active_test=False).search([("is_template", "=", True)]).mapped(
                "cs_code")) - {False, ""}

        result = []
        for p in projects:
            label = p.cs_code or p.name or ""
            pid = p.id

            def win(name, model, dom):
                return self._win("%s — %s" % (label, name), model,
                                 [("project_id", "=", pid)] + dom)

            # At-a-glance status strip (done / total per workflow), colour-coded
            # like the reference board: green = nothing outstanding, amber = work
            # in progress, red = something overdue, grey = none on this job.
            def badge(blabel, outstanding, overdue, total, action):
                done = max(0, total - outstanding)
                if not total:
                    btone = "muted"
                elif overdue:
                    btone = "red"
                elif outstanding:
                    btone = "amber"
                else:
                    btone = "green"
                return {"label": blabel, "text": "%d/%d" % (done, total),
                        "tone": btone, "action": action}

            status_badges = [
                badge("RFIs", c["rfi_open"].get(pid, 0),
                      c["rfi_over"].get(pid, 0), c["rfi_total"].get(pid, 0),
                      win("All RFIs", "cs.rfi", [])),
                badge("Changes", c["co_open"].get(pid, 0), 0,
                      c["co_total"].get(pid, 0),
                      win("All change orders", "cs.change.order", [])),
                badge("Submittals", c["sub"].get(pid, 0),
                      c["sub_over"].get(pid, 0), c["sub_total"].get(pid, 0),
                      win("All submittals", "cs.submittal", [])),
                badge("Deficiencies", c["punch"].get(pid, 0), 0,
                      c["punch_total"].get(pid, 0),
                      win("Open deficiencies", "cs.punch.item", punch_dom)),
            ]

            rfis = [
                {"label": "Open", "value": c["rfi_open"].get(pid, 0),
                 "tone": tone(c["rfi_open"].get(pid, 0), "accent"),
                 "action": win("Open RFIs", "cs.rfi", rfi_open_dom)},
                {"label": "Due soon", "value": c["rfi_soon"].get(pid, 0),
                 "tone": tone(c["rfi_soon"].get(pid, 0), "amber"),
                 "action": win("RFIs due soon", "cs.rfi", rfi_soon_dom)},
                {"label": "Overdue", "value": c["rfi_over"].get(pid, 0),
                 "tone": tone(c["rfi_over"].get(pid, 0), "red"),
                 "action": win("Overdue RFIs", "cs.rfi", rfi_over_dom)},
                {"label": "Total", "value": c["rfi_total"].get(pid, 0),
                 "tone": "muted",
                 "action": win("All RFIs", "cs.rfi", [])},
            ]
            changes = [
                {"label": "Pending submittals", "value": c["sub"].get(pid, 0),
                 "tone": tone(c["sub"].get(pid, 0), "accent"),
                 "action": win("Pending submittals", "cs.submittal", sub_dom)},
                {"label": "Subm. due soon", "value": c["sub_soon"].get(pid, 0),
                 "tone": tone(c["sub_soon"].get(pid, 0), "amber"),
                 "action": win("Submittals due soon", "cs.submittal",
                               sub_soon_dom)},
                {"label": "Awaiting client", "value": c["co_await"].get(pid, 0),
                 "tone": tone(c["co_await"].get(pid, 0), "amber"),
                 "action": win("Awaiting client", "cs.change.order",
                               co_await_dom)},
                {"label": "Approved, unbilled", "value": c["co_unb"].get(pid, 0),
                 "tone": tone(c["co_unb"].get(pid, 0), "amber"),
                 "action": win("Approved, unbilled", "cs.change.order",
                               co_unb_dom)},
                {"label": "Submittals total", "value": c["sub_total"].get(pid, 0),
                 "tone": "muted",
                 "action": win("All submittals", "cs.submittal", [])},
                {"label": "Changes total", "value": c["co_total"].get(pid, 0),
                 "tone": "muted",
                 "action": win("All change orders", "cs.change.order", [])},
            ]
            field_safety = [
                {"label": "Deficiencies", "value": c["punch"].get(pid, 0),
                 "tone": tone(c["punch"].get(pid, 0), "amber"),
                 "action": win("Open deficiencies", "cs.punch.item", punch_dom)},
                {"label": "Incidents", "value": c["inc"].get(pid, 0),
                 "tone": tone(c["inc"].get(pid, 0), "red"),
                 "action": win("Open incidents", "cs.incident", inc_dom)},
                {"label": "Field issues", "value": c["fi"].get(pid, 0),
                 "tone": tone(c["fi"].get(pid, 0), "accent"),
                 "action": win("Field issues to PM", "cs.field.issue", fi_dom)},
                {"label": "Work permits", "value": c["wp"].get(pid, 0),
                 "tone": tone(c["wp"].get(pid, 0), "info"),
                 "action": win("Active work permits", "cs.work.permit", wp_dom)},
            ]

            money = []
            if show_money:
                bud = budgets.get(pid)
                committed = po_committed.get(pid, 0.0)
                change_exposure = exposure.get(pid, 0.0)
                actual = 0.0
                if p.account_id:
                    lines = self.env["account.analytic.line"].sudo().search(
                        [("account_id", "=", p.account_id.id),
                         ("amount", "<", 0)])
                    actual = -sum(lines.mapped("amount"))
                money = []
                if show_contract:
                    money.append(
                        {"label": "Contract",
                         "value": self._money(currency, p.cs_contract_value),
                         "action": win(
                             "Approved change orders", "cs.change.order",
                             [("state", "in",
                               ("approved", "billed", "paid", "closed"))])})
                money += [
                    {"label": "Budget",
                     "value": self._money(currency, bud.amount_budget) if bud
                              else "—",
                     "action": win("Budget", "cs.project.budget", [])},
                    {"label": "Committed",
                     "value": self._money(currency, committed),
                     "action": win("Purchase orders & subcontracts",
                                   "purchase.order", [])},
                    {"label": "Change exposure",
                     "value": self._money(currency, change_exposure),
                     "action": win("Open change orders", "cs.change.order",
                                   self._EXPOSURE_DOMAIN)},
                    {"label": "Actual cost",
                     "value": self._money(currency, actual),
                     "action": self._win(
                         "%s — Cost entries" % label, "account.analytic.line",
                         [("account_id", "=", p.account_id.id)])
                         if p.account_id else False},
                    {"label": "Variance",
                     "value": self._money(
                         currency,
                         bud.amount_budget - actual - committed)
                              if bud else "—",
                     "tone": ("red" if bud and
                              (bud.amount_budget - actual - committed) < 0
                              else "muted"),
                     "action": win("Budget", "cs.project.budget", [])},
                ]

            pct = round((p.task_completion_percentage or 0.0) * 100.0)
            result.append({
                "project_id": pid,
                "code": p.cs_code or "",
                "name": p.name or "",
                **self._card_header(p, template_codes),
                "partner": p.partner_id.name or "",
                "tags": p.tag_ids.mapped("name"),
                "progress": pct,
                "status_badges": status_badges,
                "tasks_done": p.closed_task_count,
                "tasks_total": p.task_count,
                "tasks_open": p.open_task_count,
                "tasks_action": self._win("%s — Tasks" % label, "project.task",
                                          [("project_id", "=", pid)]),
                "activity": {
                    "pending": act_pending.get(pid, 0),
                    "overdue": act_overdue.get(pid, 0),
                    "action": self._activity_action(
                        "%s — Activities" % label, act_by_pid.get(pid, {})),
                },
                "quick_actions": [
                    {"label": "New RFI", "icon": "fa-question-circle",
                     "action": self._new_action(
                         "New RFI — %s" % label, "cs.rfi", pid)},
                    {"label": "New CO", "icon": "fa-exchange",
                     "action": self._new_action(
                         "New Change Order — %s" % label,
                         "cs.change.order", pid)},
                    {"label": "Daily Log", "icon": "fa-pencil-square-o",
                     "action": self._new_action(
                         "New Daily Log — %s" % label, "cs.daily.log", pid)},
                    {"label": "Safety Report", "icon": "fa-shield",
                     "action": self._new_action(
                         "New Safety Report — %s" % label,
                         "cs.safety.report", pid)},
                    {"label": "Upload Drawing", "icon": "fa-upload",
                     "action": doc_action_id},
                ],
                "sections": [
                    {"name": "RFIs", "metrics": rfis},
                    {"name": "Submittals & changes", "metrics": changes},
                    {"name": "Field & safety", "metrics": field_safety},
                ],
                "money": money,
            })
        return result
