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
