from odoo.exceptions import AccessError
from odoo.tests import TransactionCase, tagged

# Shared configuration / library models with no project or company owner.
SHARED_MODELS = {"cs.escalation.rule", "cs.submittal.spec", "cs.worker.cert"}


@tagged("post_install", "-at_install")
class TestChildRecordRules(TransactionCase):
    """QA P-H1: child records (lines, revisions, ...) are protected like their
    parent, for project privacy (non-member field user) and for
    multi-company (Company-B PM). Follows QA's repro steps."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        G = lambda x: cls.env.ref(x).id

        def mk(login, groups, company=None):
            vals = {"name": login, "login": login,
                    "group_ids": [(6, 0, [G(g) for g in groups])]}
            if company:
                vals.update({"company_id": company.id,
                             "company_ids": [(6, 0, company.ids)]})
            return cls.env["res.users"].create(vals)

        cls.company_a = cls.env.company
        cls.company_b = cls.env["res.company"].create({"name": "Child Co B"})
        cls.pm_b = mk("child_pm_b", ["base.group_user", "cs_core.group_cs_pm",
                                     "cs_core.group_cs_accounting"], cls.company_b)
        cls.pm_a = mk("child_pm_a", ["base.group_user", "cs_core.group_cs_pm",
                                     "cs_core.group_cs_accounting"])
        cls.field = mk("child_field", ["base.group_user", "cs_core.group_cs_field"])
        cls.p_a = cls.env["project.project"].create({
            "name": "Child A", "company_id": cls.company_a.id,
            "privacy_visibility": "employees"})
        cls.p_priv = cls.env["project.project"].create({
            "name": "Child private", "company_id": cls.company_a.id,
            "privacy_visibility": "invited_users"})
        partner = cls.env["res.partner"].create({"name": "Child client"})

        def records(project):
            co = cls.env["cs.change.order"].create(
                {"title": "CO", "project_id": project.id, "partner_id": partner.id})
            co_line = cls.env["cs.change.order.line"].create({
                "order_id": co.id, "section": "labour", "description": "x",
                "quantity": 1, "unit_cost": 123.0})
            sub = cls.env["cs.submittal"].create(
                {"title": "SUB", "project_id": project.id})
            rev = cls.env["cs.submittal.revision"].create(
                {"submittal_id": sub.id, "revision": 0, "comments": "<p>c</p>"})
            tr = cls.env["cs.transmittal"].create({"project_id": project.id})
            tr_line = cls.env["cs.transmittal.line"].create(
                {"transmittal_id": tr.id, "description": "item"})
            bud = cls.env["cs.project.budget"].create({"project_id": project.id})
            bud_line = cls.env["cs.project.budget.line"].create(
                {"budget_id": bud.id, "section": "labour", "amount": 99999.0})
            return {"co_line": (co_line, "unit_cost"), "revision": (rev, "comments"),
                    "transmittal_line": (tr_line, "description"),
                    "budget_line": (bud_line, "amount")}
        cls.rec_a = records(cls.p_a)
        cls.rec_priv = records(cls.p_priv)

    def _readable(self, rec, user, fname):
        try:
            rec.with_user(user).read([fname])
            return True
        except AccessError:
            return False

    def test_company_b_pm_cannot_read_company_a_children(self):
        for key, (rec, fname) in self.rec_a.items():
            self.assertFalse(self._readable(rec, self.pm_b, fname),
                             "Company-B PM read company-A %s" % key)
            self.assertTrue(self._readable(rec, self.pm_a, fname),
                            "Company-A PM must read %s" % key)
            self.assertNotIn(rec, rec.with_user(self.pm_b).search(
                [("id", "=", rec.id)]))

    def test_non_member_field_user_cannot_read_private_children(self):
        for key in ("revision", "transmittal_line"):
            rec, fname = self.rec_priv[key]
            self.assertFalse(self._readable(rec, self.field, fname),
                             "non-member read private %s" % key)
            pub, fname = self.rec_a[key]
            self.assertTrue(self._readable(pub, self.field, fname),
                            "field user must read %s on an open project" % key)

    def test_member_field_user_reads_private_children(self):
        self.p_priv.message_subscribe(partner_ids=[self.field.partner_id.id])
        rec, fname = self.rec_priv["revision"]
        self.assertTrue(self._readable(rec, self.field, fname))

    # --------------------------------------------------- systematic audit
    def _parent_field(self, Model):
        """Required, cascade many2one to a cs.* / purchase.order parent."""
        for f in Model._fields.values():
            if (f.type == "many2one" and f.store and f.required
                    and f.ondelete == "cascade"
                    and (f.comodel_name.startswith("cs.")
                         or f.comodel_name == "purchase.order")):
                return f
        return None

    def test_every_model_has_company_scope(self):
        Rule = self.env["ir.rule"].sudo()
        missing = []
        for name in self.env.registry.models:
            if not name.startswith("cs.") or name in SHARED_MODELS:
                continue
            Model = self.env[name]
            if Model._abstract or Model._transient:
                continue
            rules = Rule.search([("model_id.model", "=", name), ("global", "=", True)])
            if not any("company_id" in (r.domain_force or "") and
                       "company_ids" in (r.domain_force or "") for r in rules):
                missing.append(name)
        self.assertFalse(missing, "no company rule (direct or via parent): %s" % missing)

    def test_children_mirror_parent_group_rules(self):
        """Every group-specific (non-portal) rule on a parent exists on the
        child with the same groups, written through the parent field."""
        Rule = self.env["ir.rule"].sudo()
        portal = self.env.ref("base.group_portal")
        problems = []
        for name in self.env.registry.models:
            if not name.startswith("cs."):
                continue
            Model = self.env[name]
            if Model._abstract or Model._transient or "company_id" in Model._fields:
                continue
            pf = self._parent_field(Model)
            if not pf:
                continue
            child_rules = Rule.search([("model_id.model", "=", name)])
            for pr in Rule.search([("model_id.model", "=", pf.comodel_name)]):
                if not pr.groups or portal in pr.groups:
                    continue
                if not any(cr.groups == pr.groups and
                           pf.name + "." in (cr.domain_force or "") or
                           (cr.groups == pr.groups and cr.domain_force == pr.domain_force)
                           for cr in child_rules):
                    problems.append("%s <- %s (%s)" % (name, pf.comodel_name, pr.name))
        self.assertFalse(problems, "child rules missing: %s" % problems)
