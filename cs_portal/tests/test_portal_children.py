from odoo.exceptions import AccessError
from odoo.tests.common import TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestCsPortalChildRecords(TransactionCase):
    """QA H4: portal users read submittal revisions and transmittal lines
    only when the parent record is shared with them."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        project = cls.env["project.project"].create({"name": "P901 Portal Child"})
        cls.consultant = cls.env["res.partner"].create({"name": "Consultant C"})
        cls.portal_user = cls.env["res.users"].create({
            "name": "Portal Child", "login": "portal.child.test",
            "partner_id": cls.consultant.id,
            "group_ids": [(6, 0, [cls.env.ref("base.group_portal").id])]})
        Sub = cls.env["cs.submittal"]
        cls.sub_shared = Sub.create({
            "title": "Shared sub", "project_id": project.id,
            "cs_portal_partner_ids": [(4, cls.consultant.id)]})
        cls.sub_private = Sub.create({"title": "Private sub", "project_id": project.id})
        Rev = cls.env["cs.submittal.revision"]
        cls.rev_shared = Rev.create({"submittal_id": cls.sub_shared.id,
                                     "revision": 0, "comments": "<p>ok</p>"})
        cls.rev_private = Rev.create({"submittal_id": cls.sub_private.id,
                                      "revision": 0, "comments": "<p>secret</p>"})
        Tr = cls.env["cs.transmittal"]
        cls.tr_shared = Tr.create({"project_id": project.id,
                                   "cs_portal_partner_ids": [(4, cls.consultant.id)]})
        cls.tr_private = Tr.create({"project_id": project.id})
        Line = cls.env["cs.transmittal.line"]
        cls.line_shared = Line.create({"transmittal_id": cls.tr_shared.id,
                                       "description": "Shared drawing"})
        cls.line_private = Line.create({"transmittal_id": cls.tr_private.id,
                                        "description": "Private drawing"})

    def test_revisions_only_for_shared_submittals(self):
        Rev = self.env["cs.submittal.revision"].with_user(self.portal_user)
        found = Rev.search([])
        self.assertIn(self.rev_shared, found)
        self.assertNotIn(self.rev_private, found)
        with self.assertRaises(AccessError):
            self.rev_private.with_user(self.portal_user).read(["comments"])

    def test_transmittal_lines_only_for_shared_transmittals(self):
        Line = self.env["cs.transmittal.line"].with_user(self.portal_user)
        found = Line.search([])
        self.assertIn(self.line_shared, found)
        self.assertNotIn(self.line_private, found)
        with self.assertRaises(AccessError):
            self.line_private.with_user(self.portal_user).read(["description"])
