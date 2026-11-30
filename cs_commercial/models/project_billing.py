from odoo import api, fields, models

_MONEY_GROUPS = "cs_core.group_cs_pm,cs_core.group_cs_accounting"


class ProjectProject(models.Model):
    """Progress billing on the job: the claims list and billed-to-date
    figures for the Billing tab, and the Bill progress entry point. Display
    only; nothing here is stored on the project."""
    _inherit = "project.project"

    cs_payment_application_ids = fields.One2many(
        "cs.payment.application", "project_id", string="Progress Claims",
        groups=_MONEY_GROUPS)
    cs_billed_to_date = fields.Monetary(
        string="Billed to Date", currency_field="currency_id",
        compute="_compute_cs_billing", groups=_MONEY_GROUPS,
        help="Latest approved or invoiced claim, plus approved changes "
             "billed on a posted or sent invoice that no claim has billed.")
    cs_billed_percent = fields.Float(
        string="Billed %", compute="_compute_cs_billing", groups=_MONEY_GROUPS)
    cs_co_outside_total = fields.Monetary(
        string="Changes Billed on Sales Order", currency_field="currency_id",
        compute="_compute_cs_billing", groups=_MONEY_GROUPS)
    cs_billed_remaining = fields.Monetary(
        string="Left to Bill", currency_field="currency_id",
        compute="_compute_cs_billing", groups=_MONEY_GROUPS,
        help="Contract value less billed to date. An approved change that "
             "has not been billed yet is included here.")
    cs_holdback_withheld = fields.Monetary(
        string="Holdback Withheld", currency_field="currency_id",
        compute="_compute_cs_billing", groups=_MONEY_GROUPS)
    cs_holdback_invoice_status = fields.Char(
        string="Holdback Invoice", compute="_compute_cs_billing",
        groups=_MONEY_GROUPS)
    cs_billing_co_ids = fields.Many2many(
        "cs.change.order", string="Changes", compute="_compute_cs_billing",
        groups=_MONEY_GROUPS,
        help="Approved changes on this job, with whether each one has been "
             "billed. Draft and submitted changes are not listed.")
    # Same records as the hub's change list. Present so a write on a change
    # invalidates these display figures in the same environment.
    cs_billing_source_co_ids = fields.One2many(
        "cs.change.order", "project_id", string="Billing Source Changes")

    @api.depends(
        "cs_contract_amount",
        "cs_payment_application_ids.state",
        "cs_payment_application_ids.completed_to_date",
        "cs_payment_application_ids.holdback_to_date",
        "cs_payment_application_ids.holdback_invoice_id",
        "cs_payment_application_ids.line_ids.completed_to_date",
        "cs_payment_application_ids.line_ids.change_order_id",
        "cs_billing_source_co_ids.state",
        "cs_billing_source_co_ids.amount_approved",
        "cs_billing_source_co_ids.sale_line_id",
        "cs_billing_source_co_ids.sale_order_id",
        "cs_billing_source_co_ids.sale_order_id.state",
        "cs_billing_source_co_ids.sale_order_id.invoice_ids.state",
        "cs_billing_source_co_ids.sale_order_id.invoice_ids.is_move_sent",
        "cs_billing_source_co_ids.sale_line_id.order_id",
        "cs_billing_source_co_ids.sale_line_id.order_id.state",
        "cs_billing_source_co_ids.sale_line_id.order_id.invoice_ids.state",
        "cs_billing_source_co_ids.sale_line_id.order_id.invoice_ids.is_move_sent",
        "cs_billing_source_co_ids.invoice_ids.state",
        "cs_billing_source_co_ids.invoice_ids.is_move_sent",
        "cs_billing_source_co_ids.cs_claim_line_ids.completed_to_date",
        "cs_billing_source_co_ids.cs_claim_line_ids.application_id.state")
    @api.depends_context("uid")
    def _compute_cs_billing(self):
        PA = self.env["cs.payment.application"].sudo()
        CO = self.env["cs.change.order"]
        for rec in self:
            if not isinstance(rec.id, int):
                rec.update({"cs_billed_to_date": 0.0, "cs_billed_percent": 0.0,
                            "cs_co_outside_total": 0.0,
                            "cs_billed_remaining": 0.0,
                            "cs_holdback_withheld": 0.0,
                            "cs_holdback_invoice_status": False})
                rec.cs_billing_co_ids = CO.browse()
                continue
            snap = CO._cs_job_billing(rec)
            last = snap["last"]
            rec.cs_billed_to_date = snap["billed_to_date"]
            rec.cs_billed_percent = snap["percent"]
            rec.cs_co_outside_total = sum(
                snap["outside"].mapped("amount_approved"))
            rec.cs_billed_remaining = snap["remaining"]
            rec.cs_billing_co_ids = snap["changes"]
            rec.cs_holdback_withheld = last.holdback_to_date
            hb = PA.search([("project_id", "=", rec.id),
                            ("holdback_invoice_id", "!=", False),
                            ("holdback_invoice_id.state", "!=", "cancel")],
                           limit=1).holdback_invoice_id
            if hb:
                rec.cs_holdback_invoice_status = (
                    "Draft holdback invoice, not posted" if hb.state == "draft"
                    else "%s · %s" % (hb.name, dict(hb._fields["state"].selection
                                                   ).get(hb.state, hb.state)))
            elif last.holdback_to_date:
                rec.cs_holdback_invoice_status = "Not yet (drafted at 100%)"
            else:
                rec.cs_holdback_invoice_status = "No holdback withheld"

    def action_cs_bill_progress(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": "Bill progress",
            "res_model": "cs.progress.claim.wizard",
            "view_mode": "form",
            "views": [[False, "form"]],
            "target": "new",
            "context": {"default_project_id": self.id,
                        "dialog_size": "medium"},
        }

    def action_cs_open_claims(self):
        self.ensure_one()
        action = self.env["ir.actions.act_window"]._for_xml_id(
            "cs_commercial.action_cs_payapp")
        action.update({
            "domain": [("project_id", "=", self.id)],
            "context": {"default_project_id": self.id},
            "display_name": "%s — Progress claims" % self.display_name,
        })
        return action
