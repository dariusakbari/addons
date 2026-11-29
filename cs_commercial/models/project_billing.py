from odoo import api, fields, models

_MONEY_GROUPS = "cs_core.group_cs_pm,cs_core.group_cs_accounting"


class ProjectProject(models.Model):
    """Progress billing on the job: the claims list and billed-to-date
    figures for the Money tab, and the Bill progress entry point. Display
    only; nothing here is stored on the project."""
    _inherit = "project.project"

    cs_payment_application_ids = fields.One2many(
        "cs.payment.application", "project_id", string="Progress Claims",
        groups=_MONEY_GROUPS)
    cs_billed_to_date = fields.Monetary(
        string="Billed to Date", currency_field="currency_id",
        compute="_compute_cs_billing", groups=_MONEY_GROUPS,
        help="Completed to date on the latest approved or invoiced claim.")
    cs_billed_percent = fields.Float(
        string="Billed %", compute="_compute_cs_billing", groups=_MONEY_GROUPS)
    cs_co_outside_total = fields.Monetary(
        string="Changes Billed on Sales Order", currency_field="currency_id",
        compute="_compute_cs_billing", groups=_MONEY_GROUPS)
    cs_billed_remaining = fields.Monetary(
        string="Left to Bill", currency_field="currency_id",
        compute="_compute_cs_billing", groups=_MONEY_GROUPS,
        help="Revised contract, less changes billed on the sales order, less "
             "billed to date on claims.")
    cs_holdback_withheld = fields.Monetary(
        string="Holdback Withheld", currency_field="currency_id",
        compute="_compute_cs_billing", groups=_MONEY_GROUPS)
    cs_holdback_invoice_status = fields.Char(
        string="Holdback Invoice", compute="_compute_cs_billing",
        groups=_MONEY_GROUPS)

    @api.depends_context("uid")
    def _compute_cs_billing(self):
        PA = self.env["cs.payment.application"].sudo()
        CO = self.env["cs.change.order"].sudo()
        for rec in self:
            if not isinstance(rec.id, int):
                rec.update({"cs_billed_to_date": 0.0, "cs_billed_percent": 0.0,
                            "cs_co_outside_total": 0.0,
                            "cs_billed_remaining": 0.0,
                            "cs_holdback_withheld": 0.0,
                            "cs_holdback_invoice_status": False})
                continue
            claims = PA.search([("project_id", "=", rec.id),
                                ("state", "in", ("approved", "invoiced"))])
            last = max(claims, key=lambda p: p._cs_sort_key()) if claims \
                else PA.browse()
            cos = CO.search([("project_id", "=", rec.id),
                             ("state", "in", ("approved", "billed", "paid",
                                              "closed"))])
            outside = sum(cos._cs_billed_outside_claims().mapped(
                "amount_approved"))
            revised = (rec.sudo().cs_contract_amount or 0.0) + sum(
                cos.mapped("amount_approved"))
            claimable = revised - outside
            rec.cs_billed_to_date = last.completed_to_date
            rec.cs_billed_percent = (last.completed_to_date / claimable * 100.0
                                     if claimable else 0.0)
            rec.cs_co_outside_total = outside
            rec.cs_billed_remaining = claimable - last.completed_to_date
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
