from odoo import api, fields, models
from odoo.exceptions import UserError, ValidationError
from odoo.tools import float_compare, float_is_zero, float_round

# How the Bill progress screen builds a claim (see the notes file):
# - The base contract is one line. "% complete" is the share of the
#   ORIGINAL contract done to date; "$ this period" adds to what the base
#   line has already billed.
# - Every approved change order the claims may bill is its own line, numbered
#   with the CO number, with its own "% done to date". In % mode each CO line
#   follows the % typed for the job (never below what it already billed) and
#   can be changed per line; in $ mode CO lines stay where they were unless
#   edited.
# - Changes billed on the sales order (or marked billed outside a claim) are
#   shown for information only and never become claim lines.
# - Lines add up to the revised contract less SO-billed changes, so a change
#   is never counted in the contract and again on top of it.


class CsProgressClaimWizard(models.TransientModel):
    _name = "cs.progress.claim.wizard"
    _description = "Bill progress (progress claim)"

    project_id = fields.Many2one("project.project", required=True,
                                 readonly=True, ondelete="cascade")
    currency_id = fields.Many2one("res.currency",
                                  compute="_compute_context_figures")
    partner_name = fields.Char(compute="_compute_context_figures")
    original_contract = fields.Monetary(compute="_compute_context_figures")
    approved_co_total = fields.Monetary(string="Approved changes",
                                        compute="_compute_context_figures")
    revised_contract = fields.Monetary(compute="_compute_context_figures")
    co_outside_total = fields.Monetary(
        string="Changes billed on sales order",
        compute="_compute_context_figures")
    co_outside_note = fields.Char(compute="_compute_context_figures")
    claimable_contract = fields.Monetary(compute="_compute_context_figures")
    holdback_percent = fields.Float(compute="_compute_context_figures")
    previous_claim_id = fields.Many2one("cs.payment.application",
                                        compute="_compute_context_figures")
    billed_to_date = fields.Monetary(compute="_compute_context_figures")
    billed_percent = fields.Float(compute="_compute_context_figures")
    last_claim_label = fields.Char(compute="_compute_context_figures")
    previous_base = fields.Monetary(compute="_compute_context_figures")
    previous_base_percent = fields.Float(compute="_compute_context_figures")
    pending_claim_label = fields.Char(compute="_compute_context_figures")

    input_mode = fields.Selection(
        [("percent", "% complete"), ("amount", "$ this period")],
        string="Enter", default="percent", required=True)
    percent_input = fields.Float(
        string="Base contract % complete", digits=(16, 1),
        compute="_compute_percent_default", store=True, readonly=False,
        help="Share of the original contract done to date.")
    amount_input = fields.Monetary(string="Base contract $ this period")
    period_end = fields.Date(string="Period to", required=True,
                             default=fields.Date.context_today)
    note = fields.Text(string="Note for Accounting")

    line_ids = fields.One2many("cs.progress.claim.wizard.line", "wizard_id",
                               string="Change orders",
                               compute="_compute_line_ids", store=True,
                               readonly=False)

    base_to_date = fields.Monetary(compute="_compute_preview")
    base_this_period = fields.Monetary(compute="_compute_preview")
    co_this_period = fields.Monetary(compute="_compute_preview")
    completed_to_date = fields.Monetary(compute="_compute_preview")
    new_percent = fields.Float(compute="_compute_preview")
    this_period = fields.Monetary(string="This period",
                                  compute="_compute_preview")
    holdback_this_period = fields.Monetary(string="Holdback",
                                           compute="_compute_preview")
    amount_due = fields.Monetary(string="Amount due",
                                 compute="_compute_preview")
    is_final = fields.Boolean(compute="_compute_preview")
    warning = fields.Char(compute="_compute_preview")

    # ------------------------------------------------------------------
    @api.model
    def _cs_holdback_percent(self, project):
        project = project.sudo()
        if not project.cs_holdback_applies:
            return 0.0
        if project.cs_holdback_percent:
            return project.cs_holdback_percent
        param = self.env["ir.config_parameter"].sudo().get_param(
            "cs.holdback_percent")
        try:
            return float(param) if param not in (None, False, "") else 10.0
        except (TypeError, ValueError):
            return 10.0

    def _cs_claimable_changes(self, project, cos, outside, prev):
        """Changes Bill progress may put on the next claim.

        A sales-order change that was never on a claim stays out. A change
        a previous claim already billed stays, and is capped later. A change
        marked billed, paid or closed with no claim line stays out. An
        outside change with no sales order is offered only when a posted
        non-claim amount can be attributed to it and some of the approved
        amount is still unbilled.
        """
        CO = self.env["cs.change.order"]
        claim_moves = CO._cs_claim_move_ids(project)
        cur = project.sudo().currency_id or self.env.company.currency_id
        rnd = cur.rounding
        prev_ids = set(prev.line_ids.filtered(
            "change_order_id").mapped("change_order_id").ids)
        claim_cos = (cos - outside) | prev.line_ids.mapped(
            "change_order_id").sudo()
        for co in outside:
            if co.id in prev_ids or CO._cs_live_sale_order(co):
                continue
            if co.state in ("billed", "paid", "closed"):
                continue
            if not CO._cs_posted_change_lines(co, claim_moves):
                continue
            ceiling = co._cs_next_claim_ceiling(0.0, claim_moves, cur)
            if float_is_zero(ceiling, precision_rounding=rnd):
                continue
            claim_cos |= co
        return claim_cos

    @api.model
    def _cs_project_cos(self, project):
        CO = self.env["cs.change.order"].sudo()
        cos = CO.search([("project_id", "=", project.id),
                         ("state", "in", ("approved", "billed", "paid",
                                          "closed"))], order="name, id")
        outside = cos._cs_billed_outside_claims()
        return cos, outside

    @api.model
    def _cs_previous(self, project):
        """Same claim the Billing tab calls the last one, and the claim a
        new application uses as previous once its Period to sorts after it."""
        return self.env["cs.payment.application"]._cs_latest_billed(project)

    def _cs_period_problem(self):
        """A Period to that sorts before the latest billed claim.

        The application date on the claim this screen creates is today.
        Same Period to is allowed when today sorts after that claim.
        """
        self.ensure_one()
        claims = self.env["cs.payment.application"]
        last = self.previous_claim_id
        if not last or not self.period_end:
            return ""
        application = fields.Date.context_today(self)
        if claims._cs_sorts_after(self.period_end, application, last):
            return ""
        return claims._cs_period_order_message(self.period_end, last)

    @api.depends("project_id")
    def _compute_context_figures(self):
        for wiz in self:
            project = wiz.project_id.sudo()
            cos, outside = self._cs_project_cos(project)
            prev = self._cs_previous(project)
            original = project.cs_contract_amount or 0.0
            approved = sum(cos.mapped("amount_approved"))
            out_total = sum(outside.mapped("amount_approved"))
            wiz.currency_id = project.currency_id or self.env.company.currency_id
            wiz.partner_name = project.partner_id.name or False
            wiz.original_contract = original
            wiz.approved_co_total = approved
            wiz.revised_contract = original + approved
            wiz.co_outside_total = out_total
            wiz.co_outside_note = ", ".join(
                "%s on %s" % (co.name, co.sale_order_id.name or "invoice")
                for co in outside) or False
            wiz.claimable_contract = original + approved - out_total
            wiz.holdback_percent = self._cs_holdback_percent(project)
            wiz.previous_claim_id = prev
            # Same figures as the Billing tab: claims plus changes billed
            # outside claims. The claim itself still bills only claimable work.
            snap = self.env["cs.change.order"]._cs_job_billing(project)
            wiz.billed_to_date = snap["billed_to_date"]
            wiz.billed_percent = snap["percent"]
            wiz.last_claim_label = (
                "%s · %s · %.0f%%" % (
                    prev.name, prev.period_end and
                    prev.period_end.strftime("%b %d, %Y") or "",
                    prev.percent_complete) if prev else "No claims yet")
            co_prev = sum(prev.line_ids.filtered("change_order_id").mapped(
                "completed_to_date"))
            wiz.previous_base = prev.completed_to_date - co_prev
            wiz.previous_base_percent = (
                wiz.previous_base / original * 100.0 if original else 0.0)
            pending = self.env["cs.payment.application"].sudo().search([
                ("project_id", "=", project.id),
                ("state", "in", ("draft", "submitted"))], limit=1)
            wiz.pending_claim_label = (
                "%s is still %s. Withdraw it or have Accounting approve it "
                "before starting another claim." % (
                    pending.name,
                    "waiting for approval" if pending.state == "submitted"
                    else "a draft")) if pending else False

    @api.depends("project_id")
    def _compute_percent_default(self):
        for wiz in self:
            wiz.percent_input = float_round(wiz.previous_base_percent, 1)

    @api.depends("project_id")
    def _compute_line_ids(self):
        for wiz in self:
            project = wiz.project_id
            if not project:
                wiz.line_ids = [(5, 0, 0)]
                continue
            cos, outside = self._cs_project_cos(project)
            prev = self._cs_previous(project)
            prev_by_co = {
                pl.change_order_id.id: pl.completed_to_date
                for pl in prev.line_ids.filtered("change_order_id")}
            # A sales-order change that was never on a claim stays out.
            # One that a claim already billed stays, capped at the uninvoiced
            # remainder. A change with no sales order but a partial posted
            # invoice is offered for that remainder only.
            claim_cos = self._cs_claimable_changes(
                project, cos, outside, prev)
            CO = self.env["cs.change.order"]
            claim_moves = CO._cs_claim_move_ids(project)
            cur = project.sudo().currency_id or self.env.company.currency_id
            cmds = [(5, 0, 0)]
            for co in claim_cos.sorted(lambda c: (c.name or "", c.id)):
                done = prev_by_co.get(co.id, 0.0)
                ceiling = co._cs_next_claim_ceiling(done, claim_moves, cur)
                rnd = cur.rounding
                if (float_is_zero(done, precision_rounding=rnd)
                        and float_is_zero(ceiling, precision_rounding=rnd)):
                    continue
                approved = co.amount_approved or 0.0
                floor = (done / approved * 100.0) if approved else 0.0
                cap = (ceiling / approved * 100.0) if approved else 0.0
                pct = min(floor, cap) if approved else 0.0
                cmds.append((0, 0, {
                    "change_order_id": co.id,
                    "contract_amount": approved,
                    "previous_billed": done,
                    "previous_percent": floor,
                    "billable_to_date": ceiling,
                    "percent_done": pct,
                }))
            wiz.line_ids = cmds

    @api.onchange("percent_input", "input_mode")
    def _onchange_percent_input(self):
        """% mode: change orders follow the job's % (never below what they
        already billed). The PM can still change a line."""
        if self.input_mode != "percent":
            return
        for line in self.line_ids:
            floor = line.previous_percent or 0.0
            cap = line._cs_cap_percent()
            line.percent_done = min(max(self.percent_input, floor), cap)

    @api.depends("input_mode", "percent_input", "amount_input", "period_end",
                 "line_ids.to_date", "line_ids.this_period", "project_id")
    def _compute_preview(self):
        for wiz in self:
            cur = wiz.currency_id or self.env.company.currency_id
            prev = wiz.previous_claim_id
            if wiz.input_mode == "percent":
                base = cur.round(wiz.original_contract
                                 * (wiz.percent_input or 0.0) / 100.0)
            else:
                base = cur.round(wiz.previous_base + (wiz.amount_input or 0.0))
            co_to_date = sum(wiz.line_ids.mapped("to_date"))
            completed = base + co_to_date
            hb_to_date = completed * (wiz.holdback_percent or 0.0) / 100.0
            wiz.base_to_date = base
            wiz.base_this_period = base - wiz.previous_base
            wiz.co_this_period = sum(wiz.line_ids.mapped("this_period"))
            wiz.completed_to_date = completed
            wiz.this_period = completed - prev.completed_to_date
            wiz.holdback_this_period = hb_to_date - prev.holdback_to_date
            wiz.amount_due = (completed - hb_to_date) \
                - prev.earned_less_holdback
            wiz.new_percent = (completed / wiz.claimable_contract * 100.0
                               if wiz.claimable_contract else 0.0)
            # Final means the job's billed-to-date would cover the revised
            # contract, same figures as the Billing tab. percent_complete
            # can read over 100 when a claim still carries a change that a
            # sales order also bills, and that must not draft holdback.
            CO = self.env["cs.change.order"]
            snap = CO._cs_job_billing(
                wiz.project_id,
                header=completed,
                claim_amounts={
                    line.change_order_id.id: line.to_date
                    for line in wiz.line_ids},
            )
            rnd_cov = (wiz.currency_id or self.env.company.currency_id).rounding
            wiz.is_final = (
                not float_is_zero(snap["revised"], precision_rounding=rnd_cov)
                and CO._cs_covers(snap["billed_to_date"], snap["revised"],
                                  rnd_cov))
            wiz.warning = wiz._cs_problem() or False

    def _cs_problem(self):
        """First reason this claim can't be sent, in plain words."""
        self.ensure_one()
        cur = self.currency_id or self.env.company.currency_id
        rnd = cur.rounding
        if self.pending_claim_label:
            return self.pending_claim_label
        period_problem = self._cs_period_problem()
        if period_problem:
            return period_problem
        if not self.claimable_contract:
            return "This job has no contract value yet (Billing tab)."
        if float_compare(self.base_to_date, self.original_contract,
                         precision_rounding=rnd) > 0:
            return "The base contract can't go over 100%."
        if float_compare(self.base_to_date, self.previous_base,
                         precision_rounding=rnd) < 0:
            return ("The base contract is already billed to %.1f%%. Enter "
                    "that or more." % self.previous_base_percent)
        CO = self.env["cs.change.order"]
        for line in self.line_ids:
            if line.percent_done > 100.0 + 1e-6:
                return "%s can't go over 100%%." % line.change_order_id.name
            approved = line.contract_amount or 0.0
            if CO._cs_regressed(line.to_date, line.previous_billed,
                                approved, rnd):
                return "%s is already billed to %.0f%%." % (
                    line.change_order_id.name, line.previous_percent)
            if CO._cs_past_ceiling(line.to_date, line.billable_to_date,
                                   approved, rnd):
                return ("%s already has the rest on a posted invoice."
                        % line.change_order_id.name)
        if float_compare(self.this_period, 0.0, precision_rounding=rnd) <= 0:
            return "Nothing new to bill yet."
        return ""

    def _cs_refresh_lines(self):
        """Only the % typed per line comes from the screen. Values, what was
        billed before and which changes may be billed are re-read here."""
        self.ensure_one()
        cos, outside = self._cs_project_cos(self.project_id)
        prev = self.previous_claim_id
        prev_by_co = {pl.change_order_id.id: pl.completed_to_date
                      for pl in prev.line_ids.filtered("change_order_id")}
        allowed = self._cs_claimable_changes(
            self.project_id, cos, outside, prev)
        CO = self.env["cs.change.order"]
        claim_moves = CO._cs_claim_move_ids(self.project_id)
        cur = self.currency_id or self.env.company.currency_id
        rnd = cur.rounding
        seen = set()
        for line in self.line_ids:
            co = line.change_order_id.sudo()
            if co not in allowed or co.id in seen:
                line.unlink()
                continue
            seen.add(co.id)
            done = prev_by_co.get(co.id, 0.0)
            approved = co.amount_approved or 0.0
            ceiling = co._cs_next_claim_ceiling(done, claim_moves, cur)
            if (float_is_zero(done, precision_rounding=rnd)
                    and float_is_zero(ceiling, precision_rounding=rnd)):
                line.unlink()
                continue
            floor = (done / approved * 100.0) if approved else 0.0
            cap = (ceiling / approved * 100.0) if approved else 0.0
            pct = min(max(line.percent_done or 0.0, floor), cap)
            line.write({
                "contract_amount": approved,
                "previous_billed": done,
                "previous_percent": floor,
                "billable_to_date": ceiling,
                "percent_done": pct,
            })
        missing = allowed.filtered(lambda c: c.id not in seen)
        for co in missing:
            done = prev_by_co.get(co.id, 0.0)
            approved = co.amount_approved or 0.0
            ceiling = co._cs_next_claim_ceiling(done, claim_moves, cur)
            if (float_is_zero(done, precision_rounding=rnd)
                    and float_is_zero(ceiling, precision_rounding=rnd)):
                continue
            floor = (done / approved * 100.0) if approved else 0.0
            cap = (ceiling / approved * 100.0) if approved else 0.0
            self.env["cs.progress.claim.wizard.line"].create({
                "wizard_id": self.id, "change_order_id": co.id,
                "contract_amount": approved,
                "previous_billed": done, "previous_percent": floor,
                "billable_to_date": ceiling,
                "percent_done": min(floor, cap)})

    # ------------------------------------------------------------------
    def action_send(self):
        """Create the claim, submit it, and leave Accounting a to-do. Draft
        only from here on: nothing is invoiced, posted or emailed."""
        self.ensure_one()
        self._cs_refresh_lines()
        problem = self._cs_problem()
        if problem:
            if problem == self._cs_period_problem():
                raise ValidationError(problem)
            raise UserError(problem)
        project = self.project_id
        lines = [(0, 0, {
            "sequence": 10, "item_no": "1",
            "description": "Base contract",
            "scheduled_value": self.original_contract,
            "previous_completed": self.previous_base,
            "this_period_amount": self.base_this_period,
        })]
        seq = 20
        cur = self.currency_id or self.env.company.currency_id
        rnd = cur.rounding
        for line in self.line_ids.sorted(
                lambda l: (l.change_order_id.name or "", l.id)):
            if (float_is_zero(line.to_date, precision_rounding=rnd)
                    and float_is_zero(line.previous_billed,
                                      precision_rounding=rnd)):
                continue
            co = line.change_order_id.sudo()
            # Keep a credit's this-period (negative). Clip it to the
            # uninvoiced remainder, which is negative for a credit.
            room = line.billable_to_date - line.previous_billed
            this_period = self.env["cs.change.order"]._cs_fit(
                room, line.this_period, rnd)
            if (float_is_zero(this_period, precision_rounding=rnd)
                    and float_is_zero(line.previous_billed,
                                      precision_rounding=rnd)):
                continue
            lines.append((0, 0, {
                "sequence": seq, "item_no": co.name,
                "description": "%s — %s" % (co.name, co.title or ""),
                "change_order_id": co.id,
                "scheduled_value": line.contract_amount,
                "previous_completed": line.previous_billed,
                "this_period_amount": this_period,
            }))
            seq += 10
        pa = self.env["cs.payment.application"].create({
            "project_id": project.id,
            "period_end": self.period_end,
            "original_contract": self.original_contract,
            "holdback_percent": self.holdback_percent,
            "line_ids": lines,
        })
        pa.action_submit()
        if self.note:
            pa.message_post(body=self.note, subtype_xmlid="mail.mt_note")
        pa._cs_schedule_approval_activity()
        return {
            "type": "ir.actions.act_window",
            "res_model": "cs.payment.application",
            "res_id": pa.id,
            "views": [[False, "form"]],
            "target": "current",
        }


class CsProgressClaimWizardLine(models.TransientModel):
    _name = "cs.progress.claim.wizard.line"
    _description = "Bill progress: change order line"

    wizard_id = fields.Many2one("cs.progress.claim.wizard", required=True,
                                ondelete="cascade")
    currency_id = fields.Many2one(related="wizard_id.currency_id")
    change_order_id = fields.Many2one("cs.change.order", required=True,
                                      readonly=True)
    co_number = fields.Char(string="CO", compute="_compute_labels")
    co_title = fields.Char(compute="_compute_labels")
    contract_amount = fields.Monetary(string="Value", readonly=True)
    previous_billed = fields.Monetary(readonly=True)
    previous_percent = fields.Float(readonly=True)
    billable_to_date = fields.Monetary(
        readonly=True,
        help="Highest to-date this claim may bill, after posted invoices.")
    percent_done = fields.Float(string="% done", digits=(16, 1))

    def _cs_cap_percent(self):
        """Share of the change this claim may reach. 0 and negative ceilings
        are real (nothing left, or a credit), not "no cap"."""
        self.ensure_one()
        if not self.contract_amount:
            return 0.0
        return (self.billable_to_date or 0.0) / self.contract_amount * 100.0
    to_date = fields.Monetary(compute="_compute_amounts")
    this_period = fields.Monetary(string="This period",
                                  compute="_compute_amounts")

    @api.depends("change_order_id")
    def _compute_labels(self):
        for line in self:
            co = line.change_order_id.sudo()
            line.co_number = co.name
            line.co_title = co.title

    @api.depends("percent_done", "contract_amount", "previous_billed",
                 "billable_to_date")
    def _compute_amounts(self):
        for line in self:
            cur = line.currency_id or self.env.company.currency_id
            rnd = cur.rounding
            to_date = cur.round(
                line.contract_amount * (line.percent_done or 0.0) / 100.0)
            # Closed interval between what the claim already billed and the
            # ceiling. For a credit the ceiling is the more negative end.
            low = min(line.previous_billed, line.billable_to_date)
            high = max(line.previous_billed, line.billable_to_date)
            if float_compare(to_date, high, precision_rounding=rnd) > 0:
                to_date = high
            elif float_compare(to_date, low, precision_rounding=rnd) < 0:
                to_date = low
            line.to_date = cur.round(to_date)
            line.this_period = line.to_date - line.previous_billed
