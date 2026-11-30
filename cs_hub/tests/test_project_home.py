from datetime import timedelta

from odoo import fields
from odoo.tests import TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestProjectHome(TransactionCase):
    """Project home: header values, needs-attention counts and their
    filtered lists, quick-create defaults, and the form loading for a PM."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        env = cls.env
        cls.template = env["project.project"].create({
            "name": "PH Template", "is_template": True, "cs_code": "PHTMPL"})
        cls.customer = env["res.partner"].create({"name": "PH Customer"})
        product = env["product.product"].create({"name": "PH item", "list_price": 10.0})
        cls.so = env["sale.order"].create({
            "partner_id": cls.customer.id,
            "order_line": [(0, 0, {"product_id": product.id, "product_uom_qty": 1})]})
        cls.so.action_confirm()
        cls.job = env["project.project"].create({
            "name": cls.so.name, "cs_code": "PHTMPL", "partner_id": cls.customer.id,
            "reinvoiced_sale_order_id": cls.so.id})
        cls.old = env["project.project"].create({"name": "PH Old School", "cs_code": "0476"})
        past = fields.Date.today() - timedelta(days=3)
        Rfi = env["cs.rfi"]
        Rfi.create({"project_id": cls.job.id, "subject": "late", "state": "open", "date_required": past})
        Rfi.create({"project_id": cls.job.id, "subject": "closed", "state": "closed", "date_required": past})
        env["cs.change.order"].create({"project_id": cls.job.id, "title": "awaiting", "state": "submitted"})
        env["cs.punch.item"].create({"project_id": cls.job.id, "description": "open item"})
        cls.pm = env["res.users"].with_context(no_reset_password=True).create({
            "name": "ph_pm", "login": "ph_pm", "email": "ph_pm@example.com",
            "group_ids": [(6, 0, [env.ref("base.group_user").id,
                                  env.ref("project.group_project_manager").id,
                                  env.ref("cs_core.group_cs_pm").id])]})

    def test_header(self):
        self.assertEqual(self.job.cs_so_name, self.so.name)
        self.assertFalse(self.job.cs_job_code, "template code is not a job number")
        self.assertEqual(self.job.cs_client_name, "PH Customer")
        self.assertFalse(self.old.cs_so_name)
        self.assertEqual(self.old.cs_job_code, "0476")

    def test_attention_counts(self):
        job = self.job.with_user(self.pm)
        self.assertEqual(job.cs_rfi_overdue_count, 1)
        self.assertEqual(job.cs_co_awaiting_count, 1)
        self.assertEqual(job.cs_punch_open_count, 1)
        self.assertEqual(job.cs_attention_count, 3)
        self.assertEqual(self.old.with_user(self.pm).cs_attention_count, 0)

    def test_tile_opens_filtered_list(self):
        action = self.job.with_user(self.pm).action_cs_open_rfi_overdue()
        recs = self.env["cs.rfi"].search(action["domain"])
        self.assertEqual(recs.mapped("subject"), ["late"])

    def test_quick_create_defaults_project(self):
        action = self.job.action_cs_new_daily_log()
        self.assertEqual(action["res_model"], "cs.daily.log")
        self.assertEqual(action["context"]["default_project_id"], self.job.id)

    def test_form_loads_for_pm(self):
        arch = self.env["project.project"].with_user(self.pm).get_views(
            [(False, "form")])["views"]["form"]["arch"]
        for name in ("cs_controls", "cs_field", "cs_safety", "cs_schedule", "cs_money"):
            self.assertIn('name="%s"' % name, arch)
        self.assertIn("o_cs_home", arch)
        self.job.with_user(self.pm).web_read({
            "cs_so_name": {}, "cs_attention_count": {}, "cs_rfi_ids": {"fields": {"name": {}}},
            "cs_punch_ids": {"fields": {"name": {}}}, "cs_tbt_ids": {"fields": {"name": {}}}})

    def test_bill_progress_entry_and_money_tab(self):
        arch = self.env["project.project"].with_user(self.pm).get_views(
            [(False, "form")])["views"]["form"]["arch"]
        self.assertIn('name="action_cs_bill_progress"', arch)
        self.assertIn('name="cs_payment_application_ids"', arch)
        self.assertIn('name="cs_holdback_invoice_status"', arch)
        self.assertIn('string="Billing"', arch)
        self.assertNotIn('string="Money"', arch)
        self.assertIn('name="cs_money"', arch)
        self.assertIn('name="cs_billing_co_ids"', arch)
        self.assertIn('name="cs_bill_state"', arch)
        self.assertIn('width="140px"', arch)
        self.assertIn('width="136px"', arch)
        self.assertIn('name="cs_billed_on"', arch)
        self.assertIn("% of contract value", arch)
        self.assertNotIn("Changes billed on SO", arch)
        action = self.job.with_user(self.pm).action_cs_bill_progress()
        self.assertEqual(action["res_model"], "cs.progress.claim.wizard")
        self.assertEqual(action["target"], "new")
        self.assertEqual(action["context"]["default_project_id"], self.job.id)
        self.job.with_user(self.pm).web_read({
            "cs_billed_to_date": {}, "cs_billed_remaining": {},
            "cs_holdback_withheld": {}, "cs_holdback_invoice_status": {},
            "cs_payment_application_ids": {"fields": {"name": {}, "state": {}}}})
