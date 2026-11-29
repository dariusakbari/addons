from odoo.tests import TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestCardHeader(TransactionCase):
    """Card header: SO number in the badge, site name as the title, and a
    template code (TMPL) never shown as the job's own number."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        env = cls.env
        cls.Dash = env["cs.dashboard"]
        cls.template = env["project.project"].create({
            "name": "CH Template", "is_template": True, "cs_code": "CHTMPL"})
        cls.customer = env["res.partner"].create({"name": "CH Customer"})
        product = env["product.product"].create({"name": "CH item", "list_price": 10.0})

        def so(ref=False):
            order = env["sale.order"].create({
                "partner_id": cls.customer.id, "client_order_ref": ref,
                "order_line": [(0, 0, {"product_id": product.id, "product_uom_qty": 1})]})
            order.action_confirm()
            return order

        cls.so_plain, cls.so_ref = so(), so("406 Example St")

        def job(name, order=None, code="CHTMPL"):
            vals = {"name": name, "cs_code": code, "partner_id": cls.customer.id}
            if order:
                vals["reinvoiced_sale_order_id"] = order.id
            return env["project.project"].create(vals)

        cls.p_no_name = job(cls.so_plain.name, cls.so_plain)
        cls.p_ref = job("406 Example St - %s" % cls.so_ref.name, cls.so_ref)
        cls.p_old = job("Bayview Example School", code="0476")
        for proj in (cls.p_no_name, cls.p_ref, cls.p_old):
            env["cs.rfi"].create({"subject": "CH RFI", "project_id": proj.id})

    def head(self, project):
        return self.Dash._card_header(project, {"CHTMPL"})

    def test_so_job_without_site_name(self):
        h = self.head(self.p_no_name)
        self.assertEqual(h["badge"], self.so_plain.name)
        self.assertEqual(h["title"], "")
        self.assertEqual(h["job_code"], "")

    def test_so_job_with_site_name(self):
        h = self.head(self.p_ref)
        self.assertEqual(h["badge"], self.so_ref.name)
        self.assertEqual(h["title"], "406 Example St")
        self.assertEqual(h["job_code"], "")

    def test_older_job_keeps_its_code(self):
        h = self.head(self.p_old)
        self.assertEqual(h["badge"], "0476")
        self.assertEqual(h["title"], "Bayview Example School")

    def test_payload_on_board(self):
        cards = {c["project_id"]: c for c in self.Dash.get_project_kpis()}
        card = cards.get(self.p_ref.id)
        self.assertTrue(card, "SO-linked job should be on the board")
        self.assertEqual(card["badge"], self.so_ref.name)
        self.assertEqual(card["title"], "406 Example St")
        self.assertEqual(card["job_code"], "", "template code must not show")
        # unchanged keys kept for anything reading the old payload
        self.assertEqual(card["code"], "CHTMPL")
