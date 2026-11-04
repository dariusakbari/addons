from odoo.tests import TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestDashboardPrivateProjects(TransactionCase):
    """QA R3-M1: the CS dashboard lists only projects the user can open. A
    followers-only project the user doesn't follow, with construction records
    and a confirmed sales order, neither crashes the dashboard nor shows up
    (name / customer / progress) for PM, Construction Admin or Accounting."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        env = cls.env
        G = lambda x: env.ref(x).id
        cls.users = {
            k: env["res.users"].with_context(no_reset_password=True).create({
                "name": "dp_" + k, "login": "dp_" + k, "email": "dp_%s@example.com" % k,
                "group_ids": [(6, 0, [G("base.group_user"), G("project.group_project_user"), G(g)])]})
            for k, g in (("pm", "cs_core.group_cs_pm"), ("admin", "cs_core.group_cs_admin"),
                         ("accounting", "cs_core.group_cs_accounting"))}
        cls.customer = env["res.partner"].create({"name": "DP Secret Customer"})
        cls.private = env["project.project"].create({
            "name": "DP Private Job", "privacy_visibility": "followers",
            "partner_id": cls.customer.id, "company_id": env.company.id})
        cls.open = env["project.project"].create({
            "name": "DP Open Job", "privacy_visibility": "employees",
            "company_id": env.company.id})
        for proj in (cls.private, cls.open):
            for i in range(3):
                env["cs.rfi"].create({"subject": "DP RFI %s" % i, "project_id": proj.id})
            env["cs.change.order"].create({"title": "DP CO", "project_id": proj.id,
                                           "partner_id": cls.customer.id})
        if "sale_order_id" in env["project.project"]._fields:
            product = env["product.product"].create({"name": "DP item", "list_price": 10.0})
            so = env["sale.order"].create({
                "partner_id": cls.customer.id,
                "order_line": [(0, 0, {"product_id": product.id, "product_uom_qty": 1})]})
            so.action_confirm()
            cls.private.sale_order_id = so
        env.flush_all()

    def setUp(self):
        super().setUp()
        self.env.invalidate_all()

    def test_dashboard_hides_unreadable_projects(self):
        for role, user in self.users.items():
            with self.subTest(role=role):
                self.env.invalidate_all()
                cards = self.env["cs.dashboard"].with_user(user).get_project_kpis()
                ids = [c["project_id"] for c in cards]
                self.assertNotIn(self.private.id, ids)
                self.assertIn(self.open.id, ids)
                text = str(cards)
                self.assertNotIn("DP Private Job", text)
                self.assertNotIn("DP Secret Customer", text)
