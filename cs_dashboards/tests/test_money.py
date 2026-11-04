from odoo.exceptions import AccessError
from odoo.tests import TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestExecSummaryMoney(TransactionCase):
    """QA M2: budget/forecast figures are not exposed to non-money roles."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.project = cls.env["project.project"].create({"name": "M2 Project"})
        cls.env["cs.project.budget"].create({"project_id": cls.project.id})

        def mkuser(login, group_xmlid):
            return cls.env["res.users"].create({
                "name": login, "login": login,
                "group_ids": [(6, 0, [cls.env.ref("base.group_user").id,
                                      cls.env.ref(group_xmlid).id])]})
        cls.estimator = mkuser("m2_estimator", "cs_core.group_cs_estimator")
        cls.pm = mkuser("m2_pm", "cs_core.group_cs_pm")

    def test_not_callable_over_rpc(self):
        P = type(self.env["project.project"])
        self.assertFalse(hasattr(P, "cs_exec_summary"),
                         "public RPC method must be gone")
        self.assertTrue(self.env["project.project"]._cs_exec_summary.__name__
                        .startswith("_"))

    def test_estimator_gets_no_money(self):
        s = self.project.with_user(self.estimator)._cs_exec_summary()
        self.assertFalse(s["show_money"])
        self.assertEqual(s["budget"], 0.0)
        self.assertEqual(s["forecast"], 0.0)

    def test_pm_gets_money(self):
        s = self.project.with_user(self.pm)._cs_exec_summary()
        self.assertTrue(s["show_money"])

    def test_estimator_cannot_read_budget_fields(self):
        with self.assertRaises(AccessError):
            self.project.with_user(self.estimator).read(["cs_budget_total"])
        self.project.with_user(self.pm).read(["cs_budget_total"])
