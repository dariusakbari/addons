from odoo.exceptions import AccessError
from odoo.tests import TransactionCase, tagged

CONTRACT_FIELDS = ["cs_contract_amount", "cs_change_order_approved",
                   "cs_contract_value"]


@tagged("post_install", "-at_install")
class TestExecSummaryMoney(TransactionCase):
    """QA M2 / P-M1 / P-L2: budget, forecast and contract figures are not
    exposed to non-money roles. The budget has a real line, so the test
    would fail if the sudo read leaked (Estimator would get 50,000)."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.project = cls.env["project.project"].create(
            {"name": "M2 Project", "cs_contract_amount": 777000.0})
        cls.budget = cls.env["cs.project.budget"].create(
            {"project_id": cls.project.id})
        cls.env["cs.project.budget.line"].create({
            "budget_id": cls.budget.id, "section": "labour", "amount": 50000.0})
        cls.env.flush_all()

        def mkuser(login, *group_xmlids):
            return cls.env["res.users"].create({
                "name": login, "login": login,
                "group_ids": [(6, 0, [cls.env.ref("base.group_user").id] + [
                    cls.env.ref(g).id for g in group_xmlids])]})
        cls.estimator = mkuser("m2_estimator", "cs_core.group_cs_estimator")
        cls.field = mkuser("m2_field", "cs_core.group_cs_field")
        cls.plain = mkuser("m2_plain")
        cls.pm = mkuser("m2_pm", "cs_core.group_cs_pm")
        cls.acct = mkuser("m2_acct", "cs_core.group_cs_accounting")

    def test_budget_has_value(self):
        self.assertEqual(self.budget.amount_budget, 50000.0)

    def test_not_callable_over_rpc(self):
        P = type(self.env["project.project"])
        self.assertFalse(hasattr(P, "cs_exec_summary"),
                         "public RPC method must be gone")

    def test_estimator_gets_no_money(self):
        s = self.project.with_user(self.estimator)._cs_exec_summary()
        self.assertFalse(s["show_money"])
        self.assertEqual(s["budget"], 0.0)
        self.assertEqual(s["forecast"], 0.0)

    def test_pm_gets_money(self):
        s = self.project.with_user(self.pm)._cs_exec_summary()
        self.assertTrue(s["show_money"])
        self.assertEqual(s["budget"], 50000.0)

    def test_estimator_cannot_read_budget_fields(self):
        with self.assertRaises(AccessError):
            self.project.with_user(self.estimator).read(["cs_budget_total"])
        self.assertEqual(
            self.project.with_user(self.pm).read(["cs_budget_total"])[0]
            ["cs_budget_total"], 50000.0)

    def test_contract_fields_restricted(self):
        """P-M1: contract amount / approved changes / contract value."""
        for user in (self.estimator, self.field, self.plain):
            for fname in CONTRACT_FIELDS:
                with self.assertRaises(AccessError, msg="%s %s" % (user.login, fname)):
                    self.project.with_user(user).read([fname])
        for user in (self.pm, self.acct):
            vals = self.project.with_user(user).read(CONTRACT_FIELDS)[0]
            self.assertEqual(vals["cs_contract_amount"], 777000.0)
            self.assertEqual(vals["cs_contract_value"], 777000.0)
