from odoo.exceptions import AccessError
from odoo.tests import TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestCsRecordRules(TransactionCase):
    """QA H3 (project visibility) and H5 (multi-company) on RFIs, change
    orders and submittals."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.partner = cls.env["res.partner"].create({"name": "Sec Client"})
        base_user = cls.env.ref("base.group_user")

        def mkuser(login, group_xmlid, companies=None):
            vals = {
                "name": login, "login": login,
                "group_ids": [(6, 0, [base_user.id, cls.env.ref(group_xmlid).id])],
            }
            if companies:
                vals.update({"company_id": companies[0].id,
                             "company_ids": [(6, 0, companies.ids)]})
            return cls.env["res.users"].create(vals)

        cls.field_user = mkuser("sec_field", "cs_core.group_cs_field")
        cls.projects = {}
        cls.rfis = {}
        for vis in ("followers", "invited_users", "employees", "portal"):
            p = cls.env["project.project"].create(
                {"name": "SEC %s" % vis, "privacy_visibility": vis})
            cls.projects[vis] = p
            cls.rfis[vis] = cls.env["cs.rfi"].create(
                {"subject": "RFI %s" % vis, "project_id": p.id})
        # multi-company
        cls.company_a = cls.env.company
        cls.company_b = cls.env["res.company"].create({"name": "Sec Company B"})
        cls.pm_b = mkuser("sec_pm_b", "cs_core.group_cs_pm", cls.company_b)
        cls.project_b = cls.env["project.project"].create(
            {"name": "SEC B project", "company_id": cls.company_b.id})
        # Odoo projects may have no company (then their records are shared
        # across companies, as with project.task); pin this one to company A.
        cls.project_a = cls.env["project.project"].create(
            {"name": "SEC A project", "company_id": cls.company_a.id})
        cls.rfi_a = cls.env["cs.rfi"].create(
            {"subject": "RFI in A", "project_id": cls.project_a.id})
        cls.rfi_b = cls.env["cs.rfi"].create(
            {"subject": "RFI in B", "project_id": cls.project_b.id})
        cls.co_a = cls.env["cs.change.order"].create(
            {"title": "CO A", "project_id": cls.project_a.id})
        cls.sub_a = cls.env["cs.submittal"].create(
            {"title": "SUB A", "project_id": cls.project_a.id})

    # ---------------------------------------------------------------- H3
    def test_h3_visibility_matrix_non_member(self):
        Rfi = self.env["cs.rfi"].with_user(self.field_user)
        visible = Rfi.search([("id", "in", [r.id for r in self.rfis.values()])])
        self.assertNotIn(self.rfis["followers"], visible)
        self.assertNotIn(self.rfis["invited_users"], visible,
                         "invited_users projects must be private")
        self.assertIn(self.rfis["employees"], visible)
        self.assertIn(self.rfis["portal"], visible)
        with self.assertRaises(AccessError):
            self.rfis["invited_users"].with_user(self.field_user).read(["subject"])

    def test_h3_invited_member_sees_record(self):
        for vis in ("followers", "invited_users"):
            self.projects[vis].message_subscribe(
                partner_ids=[self.field_user.partner_id.id])
        Rfi = self.env["cs.rfi"].with_user(self.field_user)
        visible = Rfi.search([("id", "in", [r.id for r in self.rfis.values()])])
        self.assertIn(self.rfis["followers"], visible)
        self.assertIn(self.rfis["invited_users"], visible)

    def test_h3_no_rule_treats_only_followers_as_private(self):
        rules = self.env["ir.rule"].sudo().search(
            [("model_id.model", "=like", "cs.%")])
        for rule in rules:
            self.assertNotIn("'!=', 'followers'", rule.domain_force or "",
                             "rule %s still uses != followers" % rule.name)

    # ---------------------------------------------------------------- H5
    def test_h5_company_b_user_cannot_see_company_a(self):
        Rfi = self.env["cs.rfi"].with_user(self.pm_b)
        self.assertEqual(self.pm_b.company_ids, self.company_b)
        visible = Rfi.search([("id", "in", [self.rfi_a.id, self.rfi_b.id])])
        self.assertIn(self.rfi_b, visible)
        self.assertNotIn(self.rfi_a, visible)
        self.assertEqual(self.rfi_a.company_id, self.company_a)
        for rec in (self.rfi_a, self.co_a, self.sub_a):
            with self.assertRaises(AccessError):
                rec.with_user(self.pm_b).read(["name"])

    def test_h5_company_a_user_still_sees_own_records(self):
        pm_a = self.env["res.users"].create({
            "name": "sec_pm_a", "login": "sec_pm_a",
            "group_ids": [(6, 0, [self.env.ref("base.group_user").id,
                                  self.env.ref("cs_core.group_cs_pm").id])]})
        visible = self.env["cs.rfi"].with_user(pm_a).search(
            [("id", "in", [self.rfi_a.id, self.rfi_b.id])])
        self.assertIn(self.rfi_a, visible)
        self.assertNotIn(self.rfi_b, visible)

    def test_h5_every_company_model_has_a_global_company_rule(self):
        missing = []
        for name in self.env.registry.models:
            if not name.startswith("cs."):
                continue
            Model = self.env[name]
            field = Model._fields.get("company_id")
            if Model._abstract or Model._transient or not field or not field.store:
                continue
            rules = self.env["ir.rule"].sudo().search([
                ("model_id.model", "=", name), ("global", "=", True)])
            if not any("company_ids" in (r.domain_force or "") for r in rules):
                missing.append(name)
        self.assertFalse(missing, "no multi-company rule on: %s" % missing)
