from odoo import fields
from odoo.exceptions import AccessError, UserError
from odoo.tests import Form, TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestProgressBilling(TransactionCase):
    """Progress claims: previous-claim math (B1/B2), Accounting-only
    approval/invoicing, the Bill progress screen with change orders on their
    own lines, holdback, and the draft holdback invoice at 100%."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        env = cls.env
        cls.client = env["res.partner"].create({"name": "PB Client"})
        base = env.ref("base.group_user")
        inv = env.ref("account.group_account_invoice")

        def mkuser(login, groups):
            return env["res.users"].with_context(no_reset_password=True).create({
                "name": login, "login": login, "email": "%s@example.com" % login,
                "group_ids": [(6, 0, [base.id] + [env.ref(g).id for g in groups])]})

        cls.pm = mkuser("pb_pm", ["cs_core.group_cs_pm",
                                  "project.group_project_manager"])
        cls.acct = mkuser("pb_acct", ["cs_core.group_cs_accounting",
                                      "account.group_account_invoice"])
        cls.job = cls._job("PB Job", 100000.0, 10.0)

    @classmethod
    def _job(cls, name, contract, holdback):
        return cls.env["project.project"].create({
            "name": name, "partner_id": cls.client.id,
            "privacy_visibility": "employees",
            "cs_contract_amount": contract,
            "cs_holdback_applies": bool(holdback),
            "cs_holdback_percent": holdback})

    def _pa(self, job, completed, day, state="approved"):
        pa = self.env["cs.payment.application"].with_user(self.pm).create({
            "project_id": job.id, "completed_to_date": completed,
            "period_end": fields.Date.to_date("2026-%s" % day)})
        pa.action_submit()
        if state in ("approved", "invoiced"):
            pa.with_user(self.acct).action_approve()
        if state == "invoiced":
            pa.with_user(self.acct).action_create_invoice()
        return pa.with_user(self.acct)

    def _co(self, job, amount, title):
        return self.env["cs.change.order"].create({
            "project_id": job.id, "title": title, "state": "approved",
            "amount_approved": amount})

    def _wizard(self, job, percent=None, amount=None, co_percent=None):
        wiz_form = Form(self.env["cs.progress.claim.wizard"].with_user(
            self.pm).with_context(default_project_id=job.id))
        if amount is not None:
            wiz_form.input_mode = "amount"
            wiz_form.amount_input = amount
        else:
            wiz_form.percent_input = percent
        if co_percent:
            for i in range(len(wiz_form.line_ids)):
                with wiz_form.line_ids.edit(i) as line:
                    if line.co_number in co_percent:
                        line.percent_done = co_percent[line.co_number]
        return wiz_form.save()

    def _mail_count(self):
        return (self.env["mail.mail"].sudo().search_count([]),
                self.env["mail.notification"].sudo().search_count(
                    [("notification_type", "=", "email")]))

    # ---- B1 / B2 ---------------------------------------------------------
    def test_third_claim(self):
        pa1 = self._pa(self.job, 30000, "01-31", "invoiced")
        pa2 = self._pa(self.job, 50000, "02-28", "invoiced")
        pa3 = self._pa(self.job, 80000, "03-31", "submitted")
        self.assertEqual(pa2.previous_completed, 30000)
        self.assertEqual(pa3.previous_completed, 50000)
        self.assertEqual(pa3.this_period, 30000)
        self.assertEqual(pa3.this_period_holdback, 3000)
        self.assertEqual(pa3.previous_payments, 45000)
        self.assertEqual(pa3.current_due, 27000)
        self.assertEqual(pa1.current_due + pa2.current_due + pa3.current_due,
                         72000)

    def test_cancel_middle_claim_corrects_later(self):
        self._pa(self.job, 30000, "01-31")
        pa2 = self._pa(self.job, 50000, "02-28")
        pa3 = self._pa(self.job, 80000, "03-31", "submitted")
        self.assertEqual(pa3.previous_completed, 50000)
        pa2.action_cancel()
        self.assertEqual(pa3.previous_completed, 30000)
        self.assertEqual(pa3.this_period, 50000)
        self.assertEqual(pa3.current_due, 72000 - 27000)

    def test_later_claim_not_counted_as_previous(self):
        self._pa(self.job, 30000, "01-31")
        pa2 = self._pa(self.job, 50000, "02-28")
        self._pa(self.job, 80000, "03-31")
        self.assertEqual(pa2.previous_completed, 30000)

    def test_single_live_shape_unchanged(self):
        """INT-PA-001 shape: one approved claim, $100 of $1,000, 0% holdback."""
        job = self._job("PB Internal", 1000.0, 0.0)
        pa = self._pa(job, 100, "07-26")
        self.assertAlmostEqual(pa.percent_complete, 10.0)
        self.assertEqual(pa.previous_completed, 0)
        self.assertEqual(pa.this_period, 100)
        self.assertEqual(pa.this_period_holdback, 0)
        self.assertEqual(pa.current_due, 100)

    # ---- server-side groups ------------------------------------------------
    def test_pm_cannot_approve_or_invoice(self):
        pa = self._pa(self.job, 30000, "01-31", "submitted").with_user(self.pm)
        with self.assertRaises(AccessError):
            pa.action_approve()
        with self.assertRaises(AccessError):
            pa.action_approve_and_invoice()
        with self.assertRaises(AccessError):
            pa.write({"state": "approved"})
        with self.assertRaises(AccessError):
            pa.action_create_invoice()
        with self.assertRaises(AccessError):
            pa.action_release_holdback()
        pa.action_reset()  # withdraw before approval
        self.assertEqual(pa.state, "draft")
        pa.action_submit()
        pa.with_user(self.acct).action_approve()
        self.assertEqual(pa.state, "approved")

    # ---- Bill progress screen ---------------------------------------------
    def test_wizard_change_orders_and_holdback(self):
        co1 = self._co(self.job, 10000, "Extra panel")
        co2 = self._co(self.job, 5000, "Billed on SO")
        co2.action_bill_via_sale()
        mails = self._mail_count()

        wiz = self._wizard(self.job, percent=50)
        self.assertEqual(wiz.revised_contract, 115000)
        self.assertEqual(wiz.co_outside_total, 5000)
        self.assertEqual(wiz.line_ids.change_order_id, co1,
                         "SO-billed change is never a claim line")
        self.assertEqual(wiz.line_ids.this_period, 5000, "CO follows the job %")
        self.assertEqual(wiz.this_period, 55000)
        self.assertEqual(wiz.holdback_this_period, 5500)
        self.assertEqual(wiz.amount_due, 49500)
        action = wiz.action_send()
        pa = self.env["cs.payment.application"].browse(action["res_id"])
        self.assertEqual(pa.state, "submitted")
        self.assertEqual(pa.current_due, 49500)
        self.assertEqual(pa.line_ids.filtered("change_order_id").item_no,
                         co1.name)
        act = pa.activity_ids.filtered(lambda a: a.summary == "Approve progress claim")
        self.assertEqual(len(act), 1)
        self.assertTrue(act.user_id.has_group("cs_core.group_cs_accounting"))
        self.assertNotEqual(act.user_id, self.pm)

        pa.with_user(self.acct).action_approve_and_invoice()
        self.assertFalse(pa.activity_ids.filtered(
            lambda a: a.summary == "Approve progress claim"))
        move = pa.invoice_id
        self.assertEqual(move.state, "draft")
        names = move.invoice_line_ids.mapped("name")
        self.assertTrue(any(co1.name in n for n in names), names)
        self.assertFalse(any(co2.name in n for n in names), names)
        hb = move.invoice_line_ids.filtered(lambda l: l.price_unit < 0)
        self.assertEqual(hb.price_unit, -5500)
        self.assertEqual(sum(move.invoice_line_ids.mapped("price_subtotal")),
                         49500)
        self.assertFalse(pa.holdback_invoice_id, "not final yet")

        # Final claim: 100%.
        wiz2 = self._wizard(self.job, percent=100)
        self.assertEqual(wiz2.line_ids.previous_billed, 5000)
        self.assertTrue(wiz2.is_final)
        pa2 = self.env["cs.payment.application"].browse(
            wiz2.action_send()["res_id"])
        self.assertAlmostEqual(pa2.percent_complete, 100.0)
        self.assertEqual(pa2.this_period, 55000)
        self.assertEqual(pa2.current_due, 49500)
        pa2.with_user(self.acct).action_approve_and_invoice()
        hb_move = pa2.holdback_invoice_id
        self.assertTrue(hb_move)
        self.assertEqual(hb_move.state, "draft")
        self.assertEqual(hb_move.amount_untaxed, 11000)
        self.assertNotEqual(hb_move, pa2.invoice_id)
        self.assertFalse(hb_move.is_move_sent)
        self.assertEqual(self._mail_count(), mails, "no email queued")
        # Idempotent: once per job.
        self.assertFalse(pa2._cs_auto_release_holdback())
        with self.assertRaises(Exception):
            pa2.action_release_holdback()
        self.assertIn(pa2.invoice_id, co1.invoice_ids)
        # Money tab figures.
        job = self.job.with_user(self.pm)
        self.assertEqual(job.cs_billed_to_date, 110000)
        self.assertEqual(job.cs_billed_remaining, 0)
        self.assertEqual(job.cs_holdback_withheld, 11000)
        self.assertIn("Draft", job.cs_holdback_invoice_status)

    def test_amount_mode_and_third_claim_via_wizard(self):
        for amount in (30000, 20000, 30000):
            wiz = self._wizard(self.job, amount=amount)
            pa = self.env["cs.payment.application"].browse(
                wiz.action_send()["res_id"])
            pa.with_user(self.acct).action_approve_and_invoice()
        self.assertEqual(pa.completed_to_date, 80000)
        self.assertEqual(pa.previous_completed, 50000)
        self.assertEqual(pa.invoice_id.amount_untaxed, 27000)

    def test_pending_claim_blocks_second(self):
        self._wizard(self.job, percent=20).action_send()
        wiz = self._wizard(self.job, percent=30)
        self.assertTrue(wiz.pending_claim_label)
        with self.assertRaises(UserError):
            wiz.action_send()

    def test_over_100_rejected(self):
        wiz = self._wizard(self.job, percent=101)
        with self.assertRaises(UserError):
            wiz.action_send()

    def test_zero_holdback_no_holdback_invoice(self):
        job = self._job("PB No Holdback", 20000.0, 0.0)
        wiz = self._wizard(job, percent=100)
        self.assertEqual(wiz.holdback_this_period, 0)
        pa = self.env["cs.payment.application"].browse(
            wiz.action_send()["res_id"])
        pa.with_user(self.acct).action_approve_and_invoice()
        self.assertEqual(pa.invoice_id.amount_untaxed, 20000)
        self.assertFalse(pa.holdback_invoice_id)
        self.assertFalse(pa.invoice_id.invoice_line_ids.filtered(
            lambda l: l.price_unit < 0))

    def test_screens_load(self):
        self.env["cs.progress.claim.wizard"].with_user(self.pm).get_views(
            [(False, "form")])
        self.job.with_user(self.pm).web_read({
            "cs_billed_to_date": {}, "cs_billed_remaining": {},
            "cs_holdback_invoice_status": {},
            "cs_payment_application_ids": {"fields": {"name": {}}}})
