from odoo.exceptions import AccessError
from odoo.tests import TransactionCase, tagged


def _mk(env, login, groups):
    return env["res.users"].with_context(no_reset_password=True).create({
        "name": login, "login": login,
        "group_ids": [(6, 0, [env.ref(g).id for g in groups])]})


@tagged("post_install", "-at_install")
class TestProjectPrivacyRegisters(TransactionCase):
    """QA R2-M2: incidents, risks, work permits, equipment inspections,
    drawings and site instructions (and site-instruction distribution) follow
    project privacy like RFIs: on a private project a field user sees them
    only as a project follower; PM / Safety / Admin see all."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        env = cls.env
        cls.field = _mk(env, "r2_field", ["base.group_user", "cs_core.group_cs_field"])
        cls.member = _mk(env, "r2_member", ["base.group_user", "cs_core.group_cs_field"])
        cls.pm = _mk(env, "r2_pm", ["base.group_user", "cs_core.group_cs_pm"])
        cls.safety = _mk(env, "r2_safety", ["base.group_user", "cs_core.group_cs_safety"])
        partner = env["res.partner"].create({"name": "R2 recipient", "email": "r2@example.com"})
        cls.sets = {}
        for privacy in ("followers", "invited_users", "employees"):
            p = env["project.project"].create({
                "name": "R2 %s" % privacy, "privacy_visibility": privacy,
                "company_id": env.company.id})
            p.message_subscribe(partner_ids=[cls.member.partner_id.id])
            recs = {
                "cs.incident": env["cs.incident"].create(
                    {"project_id": p.id, "incident_type": "near_miss"}),
                "cs.risk": env["cs.risk"].create({"project_id": p.id, "title": "R"}),
                "cs.work.permit": env["cs.work.permit"].create({
                    "project_id": p.id, "permit_type": "hot_work",
                    "valid_to": "2030-01-01 00:00:00"}),
                "cs.equipment.inspection": env["cs.equipment.inspection"].create(
                    {"project_id": p.id, "equipment_name": "Lift"}),
            }
            si = env["cs.site.instruction"].create({"project_id": p.id, "title": "SI"})
            recs["cs.site.instruction"] = si
            recs["cs.site.instruction.distribution"] = env[
                "cs.site.instruction.distribution"].create(
                {"instruction_id": si.id, "partner_id": partner.id})
            if "cs.drawing" in env:   # cs_documents installed
                recs["cs.drawing"] = env["cs.drawing"].create(
                    {"project_id": p.id, "title": "D", "cs_doc_number": "D-%s" % privacy})
            cls.sets[privacy] = recs
        env.flush_all()

    def _sees(self, rec, user):
        try:
            rec.with_user(user).read(["id"])
        except AccessError:
            return False
        return bool(rec.with_user(user).search([("id", "=", rec.id)]))

    def test_non_follower_field_user_blocked_on_private_projects(self):
        for privacy in ("followers", "invited_users"):
            for model, rec in self.sets[privacy].items():
                self.assertFalse(self._sees(rec, self.field),
                                 "%s on a %s project visible to a non-follower" % (model, privacy))

    def test_follower_and_open_project_still_visible(self):
        for privacy in ("followers", "invited_users"):
            for model, rec in self.sets[privacy].items():
                self.assertTrue(self._sees(rec, self.member), "%s hidden from a follower" % model)
        for model, rec in self.sets["employees"].items():
            self.assertTrue(self._sees(rec, self.field), "%s hidden on an open project" % model)

    def test_managers_see_all(self):
        hse = {"cs.incident", "cs.risk", "cs.work.permit", "cs.equipment.inspection"}
        for model, rec in self.sets["followers"].items():
            self.assertTrue(self._sees(rec, self.pm), "PM can't see %s" % model)
            if model in hse:
                self.assertTrue(self._sees(rec, self.safety), "Safety Lead can't see %s" % model)


@tagged("post_install", "-at_install")
class TestProjectCopyAsProjectAdmin(TransactionCase):
    """QA R2-M1: a Project Administrator without the CS PM / Accounting roles
    can duplicate a project, create one from a template and save one as a
    template; the restricted Original Contract is not copied."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        env = cls.env
        cls.admins = [
            _mk(env, "r2_pa_field", ["base.group_user", "project.group_project_manager",
                                     "cs_core.group_cs_field"]),
            _mk(env, "r2_pa_nocs", ["base.group_user", "project.group_project_manager"]),
        ]
        cls.pm = _mk(env, "r2_pa_pm", ["base.group_user", "project.group_project_manager",
                                       "cs_core.group_cs_pm"])
        cls.src = env["project.project"].create({
            "name": "R2 source", "cs_contract_amount": 777000.0,
            "privacy_visibility": "employees"})
        cls.tpl = env["project.project"].create({
            "name": "R2 template", "is_template": True, "cs_contract_amount": 500.0})

    def test_duplicate(self):
        for user in self.admins + [self.pm]:
            new = self.src.with_user(user).copy()
            self.assertTrue(new)
            self.assertEqual(new.sudo().cs_contract_amount, 0.0)

    def test_create_from_template(self):
        for user in self.admins + [self.pm]:
            new = self.tpl.with_user(user).action_create_from_template({"name": "R2 from tpl"})
            self.assertTrue(new)
            self.assertFalse(new.is_template)
            self.assertEqual(new.sudo().cs_contract_amount, 0.0)

    def test_save_as_template(self):
        for user in self.admins + [self.pm]:
            before = self.env["project.project"].search_count([("is_template", "=", True)])
            self.src.with_user(user).action_create_template_from_project()
            self.assertEqual(
                self.env["project.project"].search_count([("is_template", "=", True)]),
                before + 1)
        tpl = self.env["project.project"].search(
            [("is_template", "=", True), ("name", "ilike", "R2 source")], limit=1)
        self.assertEqual(tpl.cs_contract_amount, 0.0)
