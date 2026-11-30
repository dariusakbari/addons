from datetime import date

from odoo import SUPERUSER_ID, api, fields, models
from odoo.exceptions import AccessError, ValidationError
from odoo.tools import float_compare, float_is_zero

# Fields filled by _compute_progress. They read the latest earlier claim on
# the same job, so they're recomputed on sibling claims when one changes.
_PROGRESS_FIELDS = (
    "approved_co_total", "revised_contract", "percent_complete",
    "previous_completed", "this_period", "holdback_to_date",
    "this_period_holdback", "earned_less_holdback", "previous_payments",
    "current_due")
# A claim counts as "billed" (and is the base for the next one) once it is
# approved or invoiced. The next claim has to sort after every billed claim
# on the job (period end, then application date, then id). Bill progress,
# the saved claim, its invoice and the Billing tab all use that same
# previous claim. The same period end is allowed when the application date
# or the id is later, as on the claims that share 2026-11-11.
_BILLED_STATES = ("approved", "invoiced")
# States whose figures may still be recomputed when an earlier claim changes.
# Invoiced claims keep the figures their invoice was raised from.
_OPEN_STATES = ("draft", "submitted", "approved")
_ACCOUNTING_GROUPS = ("cs_core.group_cs_accounting", "cs_core.group_cs_admin")
APPROVAL_SUMMARY = "Approve progress claim"


class CsPaymentApplication(models.Model):
    """AIA G702-style progress billing / application for payment."""
    _name = "cs.payment.application"
    _description = "Progress Billing / Payment Application"
    _inherit = ["mail.thread", "mail.activity.mixin", "cs.legacy.mixin"]
    _order = "project_id, date_application desc, id desc"

    name = fields.Char(string="Application No.", readonly=True, copy=False,
                       default="New")
    project_id = fields.Many2one("project.project", required=True, index=True,
                                 ondelete="restrict", tracking=True)
    company_id = fields.Many2one(related="project_id.company_id", store=True)
    currency_id = fields.Many2one("res.currency", compute="_compute_currency_id")
    partner_id = fields.Many2one("res.partner", string="Client",
                                 compute="_compute_partner_id", store=True,
                                 readonly=False)
    date_application = fields.Date(default=fields.Date.context_today,
                                   tracking=True)
    period_start = fields.Date(tracking=True)
    period_end = fields.Date(string="Period To", required=True, tracking=True)
    state = fields.Selection([
        ("draft", "Draft"), ("submitted", "Submitted"),
        ("approved", "Approved"), ("invoiced", "Invoiced"),
        ("cancelled", "Cancelled")],
        default="draft", tracking=True, index=True, copy=False)

    # Contract sum
    original_contract = fields.Monetary(currency_field="currency_id",
                                        tracking=True)
    approved_co_total = fields.Monetary(string="Approved Changes",
                                        currency_field="currency_id",
                                        compute="_compute_progress", store=True)
    revised_contract = fields.Monetary(string="Revised Contract",
                                       currency_field="currency_id",
                                       compute="_compute_progress", store=True)

    # Work completed
    completed_to_date = fields.Monetary(
        string="Completed to Date", currency_field="currency_id", tracking=True,
        help="Total value of work completed and stored materials to date.")
    percent_complete = fields.Float(string="% Complete",
                                    compute="_compute_progress", store=True)
    previous_completed = fields.Monetary(currency_field="currency_id",
                                         compute="_compute_progress", store=True)
    this_period = fields.Monetary(string="This Period",
                                  currency_field="currency_id",
                                  compute="_compute_progress", store=True)

    # Holdback
    holdback_percent = fields.Float(string="Holdback %", tracking=True)
    holdback_to_date = fields.Monetary(currency_field="currency_id",
                                       compute="_compute_progress", store=True)
    this_period_holdback = fields.Monetary(currency_field="currency_id",
                                           compute="_compute_progress", store=True)

    # Payment
    earned_less_holdback = fields.Monetary(currency_field="currency_id",
                                           compute="_compute_progress", store=True)
    previous_payments = fields.Monetary(currency_field="currency_id",
                                        compute="_compute_progress", store=True)
    current_due = fields.Monetary(string="Current Payment Due",
                                  currency_field="currency_id",
                                  compute="_compute_progress", store=True)

    invoice_id = fields.Many2one("account.move", copy=False, readonly=True)

    # Schedule of Values (AIA G703 continuation sheet)
    line_ids = fields.One2many("cs.payment.application.line", "application_id",
                               string="Schedule of Values", copy=True)
    use_sov = fields.Boolean(string="Uses Schedule of Values",
                             compute="_compute_use_sov", store=True)
    sov_scheduled_total = fields.Monetary(
        string="Scheduled Total", currency_field="currency_id",
        compute="_compute_sov_totals", store=True)

    # Holdback release
    holdback_released = fields.Boolean(copy=False, readonly=True)
    holdback_invoice_id = fields.Many2one("account.move", copy=False,
                                          readonly=True,
                                          string="Holdback Invoice")

    @api.depends("line_ids")
    def _compute_use_sov(self):
        for rec in self:
            rec.use_sov = bool(rec.line_ids)

    @api.depends("line_ids.scheduled_value")
    def _compute_sov_totals(self):
        for rec in self:
            rec.sov_scheduled_total = sum(rec.line_ids.mapped("scheduled_value"))

    @api.depends("company_id.currency_id")
    def _compute_currency_id(self):
        for rec in self:
            rec.currency_id = (rec.company_id.currency_id
                               or rec.env.company.currency_id)

    @api.depends("project_id.partner_id")
    def _compute_partner_id(self):
        for rec in self:
            if not rec.partner_id:
                rec.partner_id = rec.project_id.partner_id

    @api.depends("project_id", "original_contract", "completed_to_date",
                 "holdback_percent", "period_end", "date_application")
    def _compute_progress(self):
        """Cumulative figures come from this claim; "previous" figures come
        from the latest *earlier* approved/invoiced claim on the same job
        (ordered by period end, then application date, then id). Each claim's
        completed / holdback / earned figures are already cumulative, so
        they're never summed across claims."""
        for rec in self:
            cos = self.env["cs.change.order"].sudo().search([
                ("project_id", "=", rec.project_id.id),
                ("state", "in", ("approved", "billed", "paid", "closed")),
            ])
            rec.approved_co_total = sum(cos.mapped("amount_approved"))
            rec.revised_contract = rec.original_contract + rec.approved_co_total
            # Changes billed on the sales order are part of the revised
            # contract but never billed by a claim, so "% complete" is
            # measured against what the claims can bill.
            claimable = rec.revised_contract - sum(
                cos._cs_billed_outside_claims().mapped("amount_approved"))
            rec.percent_complete = (
                (rec.completed_to_date / claimable * 100.0)
                if claimable else 0.0)

            prev = rec._cs_previous_claim()
            rec.previous_completed = prev.completed_to_date
            prev_holdback = prev.holdback_to_date
            prev_earned = prev.earned_less_holdback

            rec.this_period = rec.completed_to_date - rec.previous_completed
            rec.holdback_to_date = (
                rec.completed_to_date * (rec.holdback_percent or 0.0) / 100.0)
            rec.this_period_holdback = rec.holdback_to_date - prev_holdback
            rec.earned_less_holdback = (
                rec.completed_to_date - rec.holdback_to_date)
            rec.previous_payments = prev_earned
            rec.current_due = rec.earned_less_holdback - prev_earned

    def _cs_sort_key(self):
        self.ensure_one()
        rid = self._origin.id if self._origin else self.id
        return (self.period_end or date.min, self.date_application or date.min,
                rid if isinstance(rid, int) else float("inf"))

    @api.model
    def _cs_billed_claims(self, project, exclude=None):
        if not project or not isinstance(project.id, int):
            return self.browse()
        domain = [("project_id", "=", project.id),
                  ("state", "in", list(_BILLED_STATES))]
        if exclude:
            ids = [claim_id for claim_id in exclude.ids
                   if isinstance(claim_id, int)]
            if ids:
                domain.append(("id", "not in", ids))
        return self.sudo().search(domain)

    @api.model
    def _cs_latest_billed(self, project, exclude=None):
        """Approved or invoiced claim that sorts last on the job.

        This is the previous claim of anything that bills after it, and the
        claim the Billing tab shows as the last one.
        """
        claims = self._cs_billed_claims(project, exclude=exclude)
        if not claims:
            return self.browse()
        return max(claims, key=lambda claim: claim._cs_sort_key())

    @api.model
    def _cs_sorts_after(self, period_end, date_application, last, record_id=None):
        """True when these dates sort after `last`.

        A claim that has no id yet sorts after a billed claim with the same
        period end and application date: the id it is about to receive is
        higher.
        """
        if not last:
            return True
        own = record_id if isinstance(record_id, int) else float("inf")
        return ((period_end or date.min, date_application or date.min, own)
                > last._cs_sort_key())

    @api.model
    def _cs_period_order_message(self, period_end, last):
        def fmt(value):
            return value.strftime("%b %d, %Y") if value else ""

        if period_end and last.period_end and period_end < last.period_end:
            return (
                "Period to is %s, which is before the last claim %s "
                "(Period to %s). Use %s or a later date so this claim "
                "bills on from %s."
                % (fmt(period_end), last.name, fmt(last.period_end),
                   fmt(last.period_end), last.name))
        return (
            "The last claim %s is already Period to %s (applied %s). "
            "This claim would be ordered before %s, so it would not bill "
            "on from it. Use a Period to after %s."
            % (last.name, fmt(last.period_end), fmt(last.date_application),
               last.name, fmt(last.period_end)))

    @api.model
    def _cs_assert_sorts_after_last(self, project, period_end, date_application,
                                    record_id=None):
        exclude = (self.browse(record_id) if isinstance(record_id, int)
                   else self.browse())
        last = self._cs_latest_billed(project, exclude=exclude)
        if self._cs_sorts_after(period_end, date_application, last, record_id):
            return
        raise ValidationError(
            self._cs_period_order_message(period_end, last))

    def _cs_assert_existing_after_last(self):
        for rec in self:
            if (rec.state in _BILLED_STATES or rec.state == "cancelled"
                    or not rec.project_id or not rec.period_end):
                continue
            self._cs_assert_sorts_after_last(
                rec.project_id, rec.period_end, rec.date_application, rec.id)

    def _cs_previous_claim(self):
        """Latest approved or invoiced claim on this job that sorts before
        this one. Empty when this is the first. A new claim is refused
        unless it sorts after every billed claim, so this is the same claim
        Bill progress and the Billing tab use."""
        self.ensure_one()
        if not self.project_id:
            return self.browse()
        key = self._cs_sort_key()
        earlier = self._cs_billed_claims(
            self.project_id, exclude=self).filtered(
                lambda claim: claim._cs_sort_key() < key)
        if not earlier:
            return self.browse()
        return max(earlier, key=lambda claim: claim._cs_sort_key())

    def _cs_check_locked(self):
        """Approved and invoiced claims belong to Accounting. Anyone else
        is refused, including a project manager clearing the invoice link
        or moving the claim backwards. Withdrawing a claim that is still
        submitted stays allowed."""
        if self.env.su:
            return
        if not any(rec.state in _BILLED_STATES for rec in self):
            return
        user = self.env.user
        if any(user.has_group(group) for group in _ACCOUNTING_GROUPS):
            return
        raise AccessError(
            "Only Construction Accounting or a Construction Administrator "
            "can change an approved or invoiced progress claim.")

    def _cs_reject_locked_date_changes(self, vals):
        """Period to and the application date are the sort key. Changing
        either one on an approved or invoiced claim recomputes its previous
        figures. They stay as they were when the claim was approved."""
        if self.env.su:
            return
        watched = [name for name in ("period_end", "date_application")
                   if name in vals]
        if not watched:
            return
        for rec in self:
            if rec.state not in _BILLED_STATES:
                continue
            for name in watched:
                new = fields.Date.to_date(vals[name]) if vals[name] else False
                if new != rec[name]:
                    raise ValidationError(
                        "Period to and the application date on %s cannot be "
                        "changed after the claim is approved or invoiced."
                        % rec.name)

    def _cs_recompute_siblings(self, project_ids=None):
        """Mark the progress figures of the other open claims on the same
        job(s) for recompute, so cancelling / resetting / approving one claim
        never leaves later claims with stale "previous" figures."""
        project_ids = set(project_ids or ()) | set(self.mapped("project_id").ids)
        if not project_ids:
            return
        siblings = self.sudo().search([
            ("project_id", "in", list(project_ids)),
            ("state", "in", _OPEN_STATES),
            ("id", "not in", self.ids),
        ])
        if siblings:
            for fname in _PROGRESS_FIELDS:
                self.env.add_to_compute(self._fields[fname], siblings)

    def _cs_check_accounting(self, what):
        """Approve / invoice / holdback release: Construction Accounting or
        Admin only, enforced on the server (not just hidden buttons)."""
        if self.env.su:
            return
        user = self.env.user
        if not any(user.has_group(g) for g in _ACCOUNTING_GROUPS):
            raise AccessError(
                "Only Construction Accounting or a Construction Administrator "
                "can %s a progress claim." % what)

    def _cs_is_final(self):
        """True when billed to date covers the revised contract.

        percent_complete stays the claimable figure and is not used here.
        A change that a claim still carries, and that a sales order has
        also started to bill, must not make holdback look due early.
        """
        self.ensure_one()
        self.env.flush_all()
        CO = self.env["cs.change.order"]
        snap = CO._cs_job_billing(self.project_id)
        rnd = (self.currency_id or self.env.company.currency_id).rounding
        if float_is_zero(snap["revised"], precision_rounding=rnd):
            return False
        return CO._cs_covers(snap["billed_to_date"], snap["revised"], rnd)

    @api.onchange("project_id")
    def _onchange_project_holdback(self):
        """Fill the contract sum and holdback from the chosen project as soon
        as it's selected. A project's legitimate 0% holdback is preserved."""
        if self.project_id:
            self.original_contract = self.project_id.cs_contract_amount
            self.holdback_percent = self.project_id.cs_holdback_percent

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            project = None
            if vals.get("project_id"):
                project = self.env["project.project"].browse(vals["project_id"])
                # Before the number is taken, so a refused Period to leaves
                # the sequence where it was.
                if vals.get("state") != "cancelled" and vals.get("period_end"):
                    application = vals.get("date_application")
                    self._cs_assert_sorts_after_last(
                        project, fields.Date.to_date(vals["period_end"]),
                        fields.Date.to_date(application) if application
                        else fields.Date.context_today(self))
                if vals.get("name", "New") == "New":
                    vals["name"] = self._cs_next_number(
                        project, "cs.payment.application", "PA")
                # Inherit the contract sum / holdback from the project, but
                # only when the caller didn't pass a value. Testing membership
                # (not truthiness) means an explicit 0% holdback is honoured.
                if "original_contract" not in vals:
                    vals["original_contract"] = project.cs_contract_amount
                if "holdback_percent" not in vals:
                    vals["holdback_percent"] = project.cs_holdback_percent
            self._cs_check_protected_vals(vals)
        recs = super().create(vals_list)
        recs._cs_recompute_siblings()
        return recs

    def _cs_check_protected_vals(self, vals):
        """Approval and invoice links can only be set by Accounting/Admin,
        whatever the client calls (the ACL lets PMs write the record)."""
        if vals.get("state") in _BILLED_STATES or any(
                vals.get(f) for f in ("invoice_id", "holdback_invoice_id",
                                      "holdback_released")):
            self._cs_check_accounting("approve or invoice")

    def _cs_assert_write_stays_after_last(self, vals):
        """Check the dates this write would store, before anything is saved.

        A direct state write is included. Submit, approve and the buttons
        already check; writing state on its own must not skip that, or a
        draft whose Period to is before the last billed claim can be marked
        submitted or approved anyway.
        """
        new_state = vals.get("state")
        entering = new_state in ("submitted", "approved", "invoiced")
        dates_changed = bool(
            {"period_end", "date_application", "project_id"} & set(vals))
        if not dates_changed and not entering:
            return
        Project = self.env["project.project"]
        for rec in self:
            # Already approved or invoiced. Becoming invoiced is not a new
            # place in the order, and the dates on those claims are frozen.
            if rec.state in _BILLED_STATES:
                continue
            if rec.state == "cancelled" and not entering:
                continue
            project = rec.project_id
            if vals.get("project_id"):
                project = Project.browse(vals["project_id"])
            period = rec.period_end
            if "period_end" in vals:
                period = (fields.Date.to_date(vals["period_end"])
                          if vals["period_end"] else False)
            application = rec.date_application
            if "date_application" in vals:
                application = (fields.Date.to_date(vals["date_application"])
                               if vals["date_application"] else False)
            if not project or not period:
                continue
            self._cs_assert_sorts_after_last(
                project, period, application, rec.id)

    def write(self, vals):
        self._cs_check_locked()
        self._cs_reject_locked_date_changes(vals)
        self._cs_check_protected_vals(vals)
        self._cs_assert_write_stays_after_last(vals)
        old_projects = set(self.mapped("project_id").ids)
        res = super().write(vals)
        if {"state", "completed_to_date", "period_end", "date_application",
                "holdback_percent", "project_id", "line_ids"} & set(vals):
            self._cs_recompute_siblings(old_projects)
        return res

    def _set_state(self, allowed_from, new_state):
        for rec in self:
            if rec.state not in allowed_from:
                raise ValidationError(
                    "Invalid transition %s -> %s on %s"
                    % (rec.state, new_state, rec.name))
        self.write({"state": new_state})

    def action_submit(self):
        self._cs_assert_existing_after_last()
        for rec in self:
            if not rec.period_end:
                raise ValidationError(
                    "%s needs a period-end date." % rec.name)
            if rec.completed_to_date <= rec.previous_completed:
                raise ValidationError(
                    "%s: completed-to-date must exceed the previously billed "
                    "amount (%s)." % (rec.name, rec.previous_completed))
        self._set_state(("draft",), "submitted")

    def action_approve(self):
        self._cs_check_accounting("approve")
        self._cs_assert_existing_after_last()
        self._set_state(("submitted",), "approved")
        self._cs_clear_approval_activity()

    def action_approve_and_invoice(self):
        """One tap for Accounting: approve, then create the draft invoice
        (and, on the final claim, the draft holdback invoice)."""
        self.ensure_one()
        self._cs_check_accounting("approve")
        self.action_approve()
        return self.action_create_invoice()

    def _cs_clear_approval_activity(self):
        acts = self.env["mail.activity"].sudo().search([
            ("res_model", "=", self._name), ("res_id", "in", self.ids),
            ("summary", "=", APPROVAL_SUMMARY)])
        acts.unlink()

    def _cs_schedule_approval_activity(self):
        """A to-do for one Accounting user to approve the claim. No email:
        quick_update skips the assignment notification, so it only shows in
        their Odoo activities."""
        acct = self.env.ref("cs_core.group_cs_accounting")
        admin = self.env.ref("cs_core.group_cs_admin")
        root = self.env.ref("base.user_root")
        users = acct.sudo().all_user_ids.filtered(
            lambda u: u.active and not u.share and u != root
            and u.id != self.env.uid)
        # Plain Accounting users before Administrators, then oldest first.
        users = users.sorted(lambda u: (admin in u.all_group_ids, u.id))
        approver = users[:1]
        if not approver:
            return self.env["mail.activity"]
        todo = self.env.ref("mail.mail_activity_data_todo",
                            raise_if_not_found=False)
        acts = self.env["mail.activity"]
        for rec in self:
            acts |= rec.sudo().with_context(
                mail_activity_quick_update=True).activity_schedule(
                activity_type_id=todo.id if todo else False,
                summary=APPROVAL_SUMMARY,
                note="%s · %.1f%% · %s due. Approve and draft the invoice." % (
                    rec.name, rec.percent_complete,
                    rec.currency_id.format(rec.current_due)),
                user_id=approver.id)
        return acts

    def action_reset(self):
        # Submitted and cancelled can go back to draft for the project
        # manager. Approved and invoiced cannot: that would let a PM redo
        # figures Accounting already accepted.
        if any(rec.state in _BILLED_STATES for rec in self):
            self._cs_check_locked()
        elif not self.env.user.has_group("cs_core.group_cs_pm"):
            raise ValidationError(
                "Only project managers can reset a payment application.")
        self._set_state(("submitted", "approved", "cancelled"), "draft")
        self._cs_clear_approval_activity()

    def action_cancel(self):
        if any(rec.state in _BILLED_STATES for rec in self):
            self._cs_check_locked()
        for rec in self:
            if rec.invoice_id:
                raise ValidationError(
                    "%s already has an invoice; cancel the invoice first."
                    % rec.name)
        self._set_state(("draft", "submitted", "approved"), "cancelled")
        self._cs_clear_approval_activity()

    def action_load_schedule(self):
        """Build the Schedule of Values from the project's approved budget,
        carrying forward previous-completed values from the most recent
        prior application (matched by description)."""
        self.ensure_one()
        if self.state != "draft":
            raise ValidationError(
                "%s: load the schedule while still in draft." % self.name)
        budget = self.env["cs.project.budget"].search(
            [("project_id", "=", self.project_id.id)], limit=1)
        if not budget or not budget.line_ids:
            raise ValidationError(
                "%s: the project has no budget lines to build a schedule "
                "from. Add a project budget first, or enter the schedule "
                "lines manually." % self.name)
        prior = self.search([
            ("project_id", "=", self.project_id.id),
            ("state", "in", ("approved", "invoiced")),
            ("id", "!=", self.id),
        ], order="date_application desc, id desc", limit=1)
        prior_map = {}
        for pl in prior.line_ids:
            prior_map[(pl.description or "").strip().lower()] = pl.completed_to_date
        self.line_ids.unlink()
        vals = []
        seq = 10
        for bl in budget.line_ids:
            desc = bl.description or dict(budget.line_ids._fields[
                "section"].selection).get(bl.section, bl.section)
            vals.append((0, 0, {
                "sequence": seq,
                "item_no": str(seq // 10),
                "description": desc,
                "budget_line_id": bl.id,
                "scheduled_value": bl.amount,
                "previous_completed": prior_map.get(
                    (desc or "").strip().lower(), 0.0),
            }))
            seq += 10
        self.write({"line_ids": vals})
        return True

    def _sync_completed_from_lines(self):
        """Roll the line completed-to-date totals up into the header so all
        the existing progress math (this-period, holdback, due) reuses it."""
        for rec in self:
            if rec.line_ids:
                total = sum(rec.line_ids.mapped("completed_to_date"))
                if rec.completed_to_date != total:
                    rec.completed_to_date = total

    @api.model
    def _cs_progress_product(self):
        # sudo (B5): Accounting users may not have product create rights, so
        # the first claim invoice on a new database shouldn't fail for them.
        Product = self.env["product.product"].sudo()
        product = Product.search(
            [("name", "=", "Construction Progress Billing")], limit=1)
        if not product:
            product = Product.create({
                "name": "Construction Progress Billing",
                "type": "service",
                "invoice_policy": "order",
                "list_price": 0.0,
                "purchase_ok": False,
            })
        return product.with_env(self.env)

    def action_create_invoice(self):
        self.ensure_one()
        self._cs_check_accounting("invoice")
        if self.state != "approved":
            raise ValidationError(
                "%s must be approved before invoicing." % self.name)
        if self.invoice_id:
            raise ValidationError("%s already has an invoice." % self.name)
        if not self.partner_id:
            raise ValidationError(
                "%s has no client to invoice." % self.name)
        product = self._cs_progress_product()
        period = self.period_end and self.period_end.strftime("%Y-%m-%d") or ""
        analytic = self._cs_analytic_distribution()
        lines = []
        if self.line_ids:
            # One invoice line per Schedule-of-Values item billed this period,
            # each carrying the project's analytic account for job costing.
            for sl in self.line_ids:
                if not sl.this_period_amount:
                    continue
                lines.append((0, 0, {
                    "product_id": product.id,
                    "name": "%s — %s" % (self.name, sl.description or ""),
                    "quantity": 1.0,
                    "price_unit": sl.this_period_amount,
                    "analytic_distribution": analytic or False,
                }))
        if not lines:
            lines.append((0, 0, {
                "product_id": product.id,
                "name": "%s — progress billing to %s" % (self.name, period),
                "quantity": 1.0,
                "price_unit": self.this_period,
                "analytic_distribution": analytic or False,
            }))
        if self.this_period_holdback:
            lines.append((0, 0, {
                "product_id": product.id,
                "name": "Holdback withheld (%.1f%%)" % (self.holdback_percent or 0.0),
                "quantity": 1.0,
                "price_unit": -self.this_period_holdback,
                "analytic_distribution": analytic or False,
            }))
        move = self.env["account.move"].create({
            "move_type": "out_invoice",
            "partner_id": self.partner_id.id,
            "invoice_origin": self.name,
            "invoice_line_ids": lines,
        })
        self.invoice_id = move
        self.state = "invoiced"
        # Change orders this claim bills in full are linked to its invoice,
        # so posting it moves them to Billed (cs_ux) like an SO invoice.
        for sl in self.line_ids.filtered("change_order_id"):
            # Same-sign cover. A credit billed to -500 of -1,000 is not full.
            if self.env["cs.change.order"]._cs_covers(
                    sl.completed_to_date, sl.scheduled_value,
                    self.currency_id.rounding):
                sl.change_order_id.sudo().invoice_ids = [(4, move.id)]
        # Final claim: draft the holdback invoice too (never posted/sent).
        self._cs_auto_release_holdback()
        return {
            "type": "ir.actions.act_window",
            "res_model": "account.move",
            "res_id": move.id,
            "view_mode": "form",
        }

    def _cs_holdback_already_released(self):
        """Holdback is released once per job: any claim on the project with a
        live (not cancelled) holdback invoice counts."""
        self.ensure_one()
        return bool(self.sudo().search_count([
            ("project_id", "=", self.project_id.id),
            ("holdback_invoice_id", "!=", False),
            ("holdback_invoice_id.state", "!=", "cancel"),
        ]))

    def _cs_auto_release_holdback(self):
        """At 100% complete, create the draft holdback-release invoice for
        the holdback withheld to date. Idempotent; no-op at 0% holdback.
        Does not post the invoice and sends nothing."""
        self.ensure_one()
        if not self._cs_is_final() or self.holdback_released:
            return self.env["account.move"]
        if float_is_zero(self.holdback_to_date,
                         precision_rounding=self.currency_id.rounding):
            return self.env["account.move"]
        if self._cs_holdback_already_released() or not self.partner_id:
            return self.env["account.move"]
        return self._cs_create_holdback_invoice()

    def _cs_analytic_distribution(self):
        """Analytic distribution dict targeting the project's analytic account
        so billed revenue lands on the job for cost/revenue reporting."""
        self.ensure_one()
        account = self.project_id.account_id
        return {str(account.id): 100.0} if account else {}

    def action_release_holdback(self):
        """Invoice the accumulated holdback back to the client (final release).
        Only allowed once the work is essentially complete."""
        self.ensure_one()
        self._cs_check_accounting("release holdback on")
        if self.state not in ("approved", "invoiced"):
            raise ValidationError(
                "%s must be approved before releasing holdback." % self.name)
        if self.holdback_released or self._cs_holdback_already_released():
            raise ValidationError(
                "%s: holdback has already been released." % self.name)
        if not self._cs_is_final():
            raise ValidationError(
                "%s: holdback is normally released only at 100%% complete "
                "(currently %.1f%%)." % (self.name, self.percent_complete))
        if not self.holdback_to_date:
            raise ValidationError(
                "%s: there is no holdback to release." % self.name)
        if not self.partner_id:
            raise ValidationError("%s has no client to invoice." % self.name)
        move = self._cs_create_holdback_invoice()
        return {
            "type": "ir.actions.act_window",
            "res_model": "account.move",
            "res_id": move.id,
            "view_mode": "form",
        }

    def _cs_create_holdback_invoice(self):
        """Draft customer invoice for the holdback withheld to date (this
        claim's cumulative holdback, which equals the sum withheld on every
        claim). Created in draft only: no post, no email."""
        self.ensure_one()
        product = self._cs_progress_product()
        analytic = self._cs_analytic_distribution()
        move = self.env["account.move"].create({
            "move_type": "out_invoice",
            "partner_id": self.partner_id.id,
            "invoice_origin": "%s — holdback release" % self.name,
            "invoice_line_ids": [(0, 0, {
                "product_id": product.id,
                "name": "%s — holdback release (%.1f%%)" % (
                    self.name, self.holdback_percent or 0.0),
                "quantity": 1.0,
                "price_unit": self.holdback_to_date,
                "analytic_distribution": analytic or False,
            })],
        })
        self.holdback_invoice_id = move
        self.holdback_released = True
        return move

    def action_view_invoice(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "res_model": "account.move",
            "res_id": self.invoice_id.id,
            "view_mode": "form",
        }

    def action_view_holdback_invoice(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "res_model": "account.move",
            "res_id": self.holdback_invoice_id.id,
            "view_mode": "form",
        }

    def unlink(self):
        self._cs_unlink_guard()
        projects = self.mapped("project_id").ids
        res = super().unlink()
        self.env["cs.payment.application"]._cs_recompute_siblings(projects)
        return res


class CsChangeOrder(models.Model):
    _inherit = "cs.change.order"

    cs_claim_line_ids = fields.One2many(
        "cs.payment.application.line", "change_order_id",
        string="Claim Lines")
    cs_bill_state = fields.Selection(
        [("billed", "Billed"), ("not_billed", "Not billed yet")],
        string="Billing", compute="_compute_cs_bill_display")
    cs_billed_on = fields.Char(
        string="Billed on", compute="_compute_cs_bill_display",
        help="Where this change was billed. A sales order that is not "
             "invoiced yet is named here and is not counted as billed.")

    @api.depends(
        "state", "amount_approved", "sale_order_id", "sale_line_id",
        "sale_order_id.state",
        "sale_line_id.invoice_lines.price_subtotal",
        "sale_line_id.invoice_lines.move_id.state",
        "invoice_ids.state", "invoice_ids.invoice_line_ids.price_subtotal",
        "invoice_ids.invoice_line_ids.sale_line_ids",
        "cs_claim_line_ids.completed_to_date",
        "cs_claim_line_ids.application_id.state",
        "cs_claim_line_ids.application_id.invoice_id",
        "project_id")
    def _compute_cs_bill_display(self):
        snaps = {}
        for project in self.mapped("project_id"):
            if isinstance(project.id, int):
                snaps[project.id] = self._cs_job_billing(project)
        for co in self:
            row = snaps.get(co.project_id.id, {}).get("rows", {}).get(co.id, {})
            co.cs_bill_state = row.get("state") or "not_billed"
            co.cs_billed_on = row.get("where") or False

    def _cs_billed_outside_claims(self):
        """Approved changes that are billed (or queued to bill) somewhere
        other than a progress claim, so a claim must never bill them:
        - it has a line on a live sales order (Bill via Sales Order), or
        - it is linked to a live invoice that isn't a claim invoice, or
        - it was marked Billed/Paid/Closed and no claim line bills it.
        Read with sudo: PMs may not have Sales/Invoicing access."""
        cos = self.sudo()
        if not cos:
            return self.browse()
        claim_cos = self.env["cs.payment.application.line"].sudo().search([
            ("change_order_id", "in", cos.ids),
            ("application_id.state", "!=", "cancelled"),
        ]).mapped("change_order_id")
        PA = self.env["cs.payment.application"].sudo()
        claim_moves = PA.search([
            ("project_id", "in", cos.mapped("project_id").ids),
            "|", ("invoice_id", "!=", False),
            ("holdback_invoice_id", "!=", False),
        ])
        claim_move_ids = set(claim_moves.mapped("invoice_id").ids) | set(
            claim_moves.mapped("holdback_invoice_id").ids)
        outside = cos.browse()
        for co in cos:
            on_so = co.sale_line_id and co.sale_line_id.order_id.state != "cancel"
            other_invoices = co.invoice_ids.filtered(
                lambda m: m.state != "cancel" and m.id not in claim_move_ids)
            marked = co.state in ("billed", "paid", "closed") \
                and co not in claim_cos
            if on_so or other_invoices or marked:
                outside |= co
        return self.browse(outside.ids)

    @api.model
    def _cs_covers(self, counted, approved, rounding):
        """True when `counted` bills `approved` in full, same sign.

        A zero count does not cover a credit: 0 >= -100 is not "billed".
        """
        if float_is_zero(approved, precision_rounding=rounding):
            return False
        if float_is_zero(counted, precision_rounding=rounding):
            return False
        same_sign = (counted > 0 and approved > 0) or (
            counted < 0 and approved < 0)
        if not same_sign:
            return False
        return float_compare(abs(counted), abs(approved),
                             precision_rounding=rounding) >= 0

    @api.model
    def _cs_room(self, approved, already, rounding):
        """How much of `approved` is not already covered, same sign."""
        if float_is_zero(approved, precision_rounding=rounding):
            return 0.0
        if float_is_zero(already, precision_rounding=rounding):
            return approved
        if self._cs_covers(already, approved, rounding):
            return 0.0
        same = (already > 0 and approved > 0) or (already < 0 and approved < 0)
        if not same:
            return approved
        return approved - already

    @api.model
    def _cs_fit(self, room, amount, rounding):
        """Clip `amount` so it stays inside `room`, same sign."""
        if (float_is_zero(room, precision_rounding=rounding)
                or float_is_zero(amount, precision_rounding=rounding)):
            return 0.0
        same = (room > 0 and amount > 0) or (room < 0 and amount < 0)
        if not same:
            return 0.0
        if self._cs_covers(amount, room, rounding):
            return room
        return amount

    @api.model
    def _cs_past_ceiling(self, value, ceiling, approved, rounding):
        """Beyond the ceiling, in the direction of the approved amount."""
        if approved < 0:
            return float_compare(value, ceiling, precision_rounding=rounding) < 0
        return float_compare(value, ceiling, precision_rounding=rounding) > 0

    @api.model
    def _cs_regressed(self, value, previous, approved, rounding):
        """Back toward zero from what a claim already billed."""
        if approved < 0:
            return float_compare(value, previous, precision_rounding=rounding) > 0
        return float_compare(value, previous, precision_rounding=rounding) < 0

    @api.model
    def _cs_live_sale_order(self, co):
        so = (co.sale_order_id or co.sale_line_id.order_id).sudo()
        if so and so.state != "cancel":
            return so
        return so.browse()

    @api.model
    def _cs_job_billing(self, project, header=None, claim_amounts=None):
        """Display figures for one job. Nothing is written.

        Billed to date is the latest approved or invoiced claim's completed
        to date, plus the untaxed amount of this change's own posted invoice
        lines (its sales-order line, or a non-claim invoice linked on the
        change). Another line on the same sales order does not count. A
        draft invoice, even one flagged sent, does not count. A claim that
        already billed the change is not added again from the sales order.
        Draft and submitted changes are left out.
        """
        PA = self.env["cs.payment.application"].sudo()
        empty_rows = {}
        if not project or not isinstance(project.id, int):
            return {
                "changes": self.browse(),
                "outside": self.browse(),
                "last": PA.browse(),
                "billed_to_date": 0.0,
                "percent": 0.0,
                "remaining": 0.0,
                "revised": 0.0,
                "rows": empty_rows,
            }
        project = project.sudo()
        cos = self.sudo().search([
            ("project_id", "=", project.id),
            ("state", "in", ("approved", "billed", "paid", "closed")),
        ], order="name, id")
        outside = cos._cs_billed_outside_claims()
        last = PA._cs_latest_billed(project)
        lines = self.env["cs.payment.application.line"].sudo().search([
            ("change_order_id", "in", cos.ids),
            ("application_id.state", "in", _BILLED_STATES),
        ]) if cos else self.env["cs.payment.application.line"]
        best = {}
        for line in lines:
            cur_line = best.get(line.change_order_id.id)
            if (not cur_line or line.application_id._cs_sort_key()
                    >= cur_line.application_id._cs_sort_key()):
                best[line.change_order_id.id] = line
        claim_moves = PA.search([
            ("project_id", "=", project.id),
            "|", ("invoice_id", "!=", False),
            ("holdback_invoice_id", "!=", False),
        ])
        claim_move_ids = set(claim_moves.mapped("invoice_id").ids) | set(
            claim_moves.mapped("holdback_invoice_id").ids)
        cur = project.currency_id or self.env.company.currency_id
        rnd = cur.rounding
        if header is None:
            header = last.completed_to_date or 0.0
        extra = 0.0
        rows = {}
        for co in cos:
            line = best.get(co.id)
            if claim_amounts is None:
                claim_amt = line.completed_to_date if line else 0.0
            else:
                claim_amt = claim_amounts.get(co.id, 0.0)
            on_claim = not float_is_zero(claim_amt, precision_rounding=rnd)
            so = self._cs_live_sale_order(co)
            invoiced_lines = self._cs_posted_change_lines(co, claim_move_ids)
            invoiced = cur.round(sum(
                self._cs_untaxed(inv_line) for inv_line in invoiced_lines))
            has_document = bool(
                so or line or co.invoice_ids.filtered(
                    lambda m: m.state != "cancel" and m.id not in claim_move_ids))
            approved = co.amount_approved or 0.0
            # The claim header already contains claim_amt. Add only the
            # posted invoice portion that still fits under the approved amount.
            room = self._cs_room(approved, claim_amt if on_claim else 0.0, rnd)
            add = cur.round(self._cs_fit(room, invoiced, rnd))
            counted = (claim_amt if on_claim else 0.0) + add
            if on_claim and line and not float_is_zero(add, precision_rounding=rnd):
                where = self._cs_claim_and_invoice_where(
                    line, so, invoiced_lines.move_id, counted, approved, cur, rnd)
            elif on_claim and line:
                if self._cs_covers(claim_amt, approved, rnd):
                    where = self._cs_claim_where(line)
                else:
                    where = "%s of %s on Claim %s" % (
                        cur.format(claim_amt), cur.format(approved),
                        line.application_id.name)
            elif on_claim:
                where = False
            elif not float_is_zero(add, precision_rounding=rnd):
                where = self._cs_invoice_where(
                    so, invoiced_lines.move_id, counted, approved, cur, rnd)
            elif co.state in ("billed", "paid", "closed") and not has_document:
                counted = approved
                add = counted
                where = "Marked billed"
            elif so and so.name and so.name != "/":
                counted = 0.0
                add = 0.0
                where = "Sales order %s · not invoiced" % so.name
            else:
                counted = 0.0
                add = 0.0
                where = False
            extra += add
            rows[co.id] = {
                "state": "billed" if self._cs_covers(counted, approved, rnd)
                else "not_billed",
                "where": where or False,
            }
        revised = cur.round((project.cs_contract_amount or 0.0)
                            + sum(cos.mapped("amount_approved")))
        billed = cur.round(header + extra)
        remaining = cur.round(revised - billed)
        percent = ((billed / revised * 100.0)
                   if not float_is_zero(revised, precision_rounding=rnd) else 0.0)
        return {
            "changes": self.browse(cos.ids),
            "outside": self.browse(outside.ids),
            "last": last,
            "billed_to_date": billed,
            "percent": percent,
            "remaining": remaining,
            "revised": revised,
            "rows": rows,
        }

    @api.model
    def _cs_claim_where(self, line):
        """Plain label for a change billed in full on a progress claim."""
        pa = line.application_id.sudo()
        bits = ["Claim %s" % pa.name]
        inv = pa.invoice_id.sudo()
        if inv and inv.state != "cancel" and inv.name and inv.name != "/":
            bits.append(inv.name)
        return " · ".join(bits)

    @api.model
    def _cs_posted_change_lines(self, co, claim_move_ids):
        """Posted invoice lines that bill this change, and no others.

        A sale line counts only its own invoice lines. Orphan product lines
        on a linked invoice are not this change. With no sale line, a linked
        invoice counts only when its single product line has no sale line of
        its own, so an unrelated line cannot be attributed by accident.
        A draft invoice flagged sent is not invoiced.
        """
        co = co.sudo()
        lines = self.env["account.move.line"].sudo()
        sale_line = co.sale_line_id
        if sale_line:
            lines |= sale_line.invoice_lines
        else:
            for move in co.invoice_ids:
                if move.state != "posted" or move.id in claim_move_ids:
                    continue
                product_lines = move.invoice_line_ids.filtered(
                    lambda l: l.display_type == "product")
                orphans = product_lines.filtered(lambda l: not l.sale_line_ids)
                # Another product line, or more than one orphan, cannot be
                # split safely between this change and unrelated work.
                if len(product_lines) == 1 and len(orphans) == 1:
                    lines |= orphans
        return lines.filtered(
            lambda l: l.move_id.state == "posted"
            and l.move_id.id not in claim_move_ids
            and l.display_type == "product")

    @api.model
    def _cs_claim_move_ids(self, project):
        PA = self.env["cs.payment.application"].sudo()
        if not project or not isinstance(project.id, int):
            return set()
        claim_moves = PA.search([
            ("project_id", "=", project.id),
            "|", ("invoice_id", "!=", False),
            ("holdback_invoice_id", "!=", False),
        ])
        return set(claim_moves.mapped("invoice_id").ids) | set(
            claim_moves.mapped("holdback_invoice_id").ids)

    def _cs_next_claim_ceiling(self, claim_amt, claim_move_ids, currency):
        """Highest to-date the next claim may carry for this change.

        Posted non-claim invoices already billed some of it, so the claim
        cannot bill that part again. The amount already on the claim stays.
        """
        self.ensure_one()
        rnd = currency.rounding
        invoiced = currency.round(sum(
            self._cs_untaxed(line)
            for line in self._cs_posted_change_lines(self, claim_move_ids)))
        approved = self.amount_approved or 0.0
        room = self._cs_room(approved, claim_amt or 0.0, rnd)
        still_open = currency.round(room - self._cs_fit(room, invoiced, rnd))
        return currency.round((claim_amt or 0.0) + still_open)

    @api.model
    def _cs_untaxed(self, line):
        """Untaxed line amount. A refund counts against the change."""
        amount = line.price_subtotal
        if line.move_id.move_type in ("out_refund", "in_refund"):
            amount = -amount
        return amount

    @api.model
    def _cs_invoice_where(self, so, moves, amount, approved, cur, rounding):
        """Sales order and invoice numbers, or the partial 'X of Y' form."""
        bits = []
        if so and so.name and so.name != "/":
            bits.append("Sales order %s" % so.name)
        names = []
        for move in moves.sorted(lambda m: (m.name or "", m.id)):
            if move.name and move.name != "/":
                names.append(move.name)
        if names:
            bits.append(", ".join(dict.fromkeys(names)))
        place = " · ".join(bits) if bits else "Invoice"
        if self._cs_covers(amount, approved, rounding):
            return place
        return "%s of %s on %s" % (
            cur.format(amount), cur.format(approved), place)

    @api.model
    def _cs_claim_and_invoice_where(self, line, so, moves, counted, approved,
                                    cur, rounding):
        """Claim plus the sales order and invoice, partial when not covered."""
        pa = line.application_id.sudo()
        bits = ["Claim %s" % pa.name]
        if so and so.name and so.name != "/":
            bits.append("Sales order %s" % so.name)
        names = []
        for move in moves.sorted(lambda m: (m.name or "", m.id)):
            if (move.state == "posted" and move.name and move.name != "/"
                    and move != pa.invoice_id):
                names.append(move.name)
        if names:
            bits.append(", ".join(dict.fromkeys(names)))
        place = " · ".join(bits)
        if self._cs_covers(counted, approved, rounding):
            return place
        return "%s of %s on %s" % (
            cur.format(counted), cur.format(approved), place)


class CsPaymentApplicationLine(models.Model):
    """One row of the Schedule of Values (AIA G703 continuation sheet)."""
    _name = "cs.payment.application.line"
    _description = "Payment Application — Schedule of Values Line"
    _order = "application_id, sequence, id"

    application_id = fields.Many2one("cs.payment.application", required=True,
                                     ondelete="cascade", index=True)
    currency_id = fields.Many2one(related="application_id.currency_id")
    sequence = fields.Integer(default=10)
    item_no = fields.Char(string="Item #")
    description = fields.Char(required=True)
    change_order_id = fields.Many2one(
        "cs.change.order", string="Change Order", index="btree_not_null",
        ondelete="restrict",
        help="Set on lines that bill an approved change order, so each change "
             "is its own numbered line and is never billed twice.")
    budget_line_id = fields.Many2one("cs.project.budget.line",
                                     string="Budget Line",
                                     help="Links this schedule item to a "
                                          "project budget line for job costing.")
    scheduled_value = fields.Monetary(currency_field="currency_id",
                                      help="Contract value allocated to this "
                                           "item.")
    previous_completed = fields.Monetary(
        string="From Previous", currency_field="currency_id",
        help="Work completed and stored on prior applications.")
    this_period_amount = fields.Monetary(
        string="This Period", currency_field="currency_id",
        help="Value of work completed this application.")
    materials_stored = fields.Monetary(
        string="Materials Stored", currency_field="currency_id",
        help="Presently stored materials not yet incorporated.")
    completed_to_date = fields.Monetary(
        string="Completed & Stored to Date", currency_field="currency_id",
        compute="_compute_amounts", store=True)
    percent = fields.Float(string="%", compute="_compute_amounts", store=True)
    balance_to_finish = fields.Monetary(
        string="Balance to Finish", currency_field="currency_id",
        compute="_compute_amounts", store=True)
    holdback = fields.Monetary(currency_field="currency_id",
                               compute="_compute_amounts", store=True)

    @api.depends("scheduled_value", "previous_completed", "this_period_amount",
                 "materials_stored", "application_id.holdback_percent")
    def _compute_amounts(self):
        for rec in self:
            rec.completed_to_date = (rec.previous_completed
                                     + rec.this_period_amount
                                     + rec.materials_stored)
            rec.percent = ((rec.completed_to_date / rec.scheduled_value * 100.0)
                           if rec.scheduled_value else 0.0)
            rec.balance_to_finish = rec.scheduled_value - rec.completed_to_date
            pct = rec.application_id.holdback_percent or 0.0
            rec.holdback = rec.completed_to_date * pct / 100.0

    def _cs_sync_header(self):
        self.mapped("application_id")._sync_completed_from_lines()

    @api.model_create_multi
    def create(self, vals_list):
        parents = self.env["cs.payment.application"].browse([
            vals["application_id"] for vals in vals_list
            if vals.get("application_id")])
        parents._cs_check_locked()
        recs = super().create(vals_list)
        recs._cs_sync_header()
        return recs

    def write(self, vals):
        self.mapped("application_id")._cs_check_locked()
        res = super().write(vals)
        self._cs_sync_header()
        return res

    def unlink(self):
        apps = self.mapped("application_id")
        apps._cs_check_locked()
        res = super().unlink()
        apps._sync_completed_from_lines()
        return res


class AccountMove(models.Model):
    """Keep a Payment Application in sync with its invoice: if the invoice is
    cancelled or deleted, revert the application so it can be re-billed and
    isn't left stranded in the 'invoiced' state.

    That revert is sudo, so it is only reached after the acting user is
    checked. A project manager with invoice rights must not clear the claim
    by cancelling, resetting, deleting, editing or crediting the invoice.
    Other customer invoices are not claim invoices and are left alone.
    """
    _inherit = "account.move"

    def _cs_linked_claim_ids(self):
        """Ids of these moves that are a claim invoice or a holdback invoice."""
        ids = [move_id for move_id in self.ids if isinstance(move_id, int)]
        if not ids:
            return set()
        claims = self.env["cs.payment.application"].sudo().search([
            "|", ("invoice_id", "in", ids),
            ("holdback_invoice_id", "in", ids),
        ])
        return (set(claims.mapped("invoice_id").ids)
                | set(claims.mapped("holdback_invoice_id").ids))

    def _cs_check_claim_invoice_actor(self):
        """Refuse the change unless this user may rewrite the claim.

        sudo and the superuser are the server itself (the revert, installs).
        Construction Accounting and a Construction Administrator are the
        people who post, correct and roll back a claim invoice.
        """
        # sudo, and the system user the server uses for its own work.
        # A signed-in project manager is neither.
        if self.env.su or self.env.uid == SUPERUSER_ID:
            return
        if not (set(self.ids) & self._cs_linked_claim_ids()):
            return
        user = self.env.user
        if any(user.has_group(group) for group in _ACCOUNTING_GROUPS):
            return
        raise AccessError(
            "Only Construction Accounting or a Construction Administrator "
            "can change an invoice raised from a progress claim.")

    def _cs_revert_applications(self, move_ids):
        PA = self.env["cs.payment.application"].sudo()
        for pa in PA.search([("invoice_id", "in", move_ids)]):
            vals = {"invoice_id": False}
            if pa.state == "invoiced":
                vals["state"] = "approved"
            pa.write(vals)
        for pa in PA.search([("holdback_invoice_id", "in", move_ids)]):
            pa.write({"holdback_invoice_id": False,
                      "holdback_released": False})

    def write(self, vals):
        self._cs_check_claim_invoice_actor()
        res = super().write(vals)
        if vals.get("state") == "cancel":
            self._cs_revert_applications(self.ids)
        return res

    def button_draft(self):
        # Resetting the linked invoice to draft also reverts the application,
        # so a corrected invoice can be regenerated cleanly.
        self._cs_check_claim_invoice_actor()
        res = super().button_draft()
        self._cs_revert_applications(self.ids)
        return res

    def button_cancel(self):
        self._cs_check_claim_invoice_actor()
        return super().button_cancel()

    def action_post(self):
        self._cs_check_claim_invoice_actor()
        return super().action_post()

    def _reverse_moves(self, default_values_list=None, cancel=False):
        self._cs_check_claim_invoice_actor()
        return super()._reverse_moves(
            default_values_list=default_values_list, cancel=cancel)

    def unlink(self):
        self._cs_check_claim_invoice_actor()
        move_ids = self.ids
        # Revert links before the rows disappear (state won't auto-revert).
        self._cs_revert_applications(move_ids)
        return super().unlink()
