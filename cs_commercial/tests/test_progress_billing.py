from odoo import fields
from odoo.exceptions import AccessError, UserError, ValidationError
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

    def _wizard(self, job, percent=None, amount=None, co_percent=None,
                period_end=None):
        wiz_form = Form(self.env["cs.progress.claim.wizard"].with_user(
            self.pm).with_context(default_project_id=job.id))
        if amount is not None:
            wiz_form.input_mode = "amount"
            wiz_form.amount_input = amount
        else:
            wiz_form.percent_input = percent
        if period_end:
            wiz_form.period_end = period_end
        if co_percent:
            for i in range(len(wiz_form.line_ids)):
                with wiz_form.line_ids.edit(i) as line:
                    if line.co_number in co_percent:
                        line.percent_done = co_percent[line.co_number]
        return wiz_form.save()

    def _send(self, job, percent, period_end, invoice=True):
        wiz = self._wizard(job, percent=percent, period_end=period_end)
        pa = self.env["cs.payment.application"].browse(
            wiz.action_send()["res_id"])
        if invoice:
            pa.with_user(self.acct).action_approve_and_invoice()
        return pa

    def _seq_next(self, job):
        seq = self.env["ir.sequence"].sudo().search([
            ("code", "=", "cs.payment.application.p%s" % job.id)], limit=1)
        return seq.number_next if seq else None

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

        # Final claim of what the claims can bill. The $5,000 change is
        # still only a draft quote, so billed to date does not cover the
        # revised contract and holdback must not draft yet.
        wiz2 = self._wizard(self.job, percent=100)
        self.assertEqual(wiz2.line_ids.previous_billed, 5000)
        self.assertFalse(wiz2.is_final)
        pa2 = self.env["cs.payment.application"].browse(
            wiz2.action_send()["res_id"])
        self.assertAlmostEqual(pa2.percent_complete, 100.0)
        self.assertEqual(pa2.this_period, 55000)
        self.assertEqual(pa2.current_due, 49500)
        pa2.with_user(self.acct).action_approve_and_invoice()
        self.assertFalse(pa2.holdback_invoice_id)
        self._ensure_income_account()
        self.env.ref("cs_controls.product_change_order").taxes_id = [(5, 0, 0)]
        so = co2.sale_order_id
        so.action_confirm()
        so_inv = so._create_invoices()
        so_inv.action_post()
        self.assertTrue(pa2._cs_is_final())
        hb_move = pa2._cs_auto_release_holdback()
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
        # Posting the quote covers the revised contract. Holdback is the
        # claim's own 11,000, drafted once.
        job = self.job.with_user(self.pm)
        self.assertEqual(job.cs_billed_to_date, 115000)
        self.assertEqual(job.cs_billed_remaining, 0)
        self.assertAlmostEqual(job.cs_billed_percent, 100.0)
        self.assertEqual(job.cs_holdback_withheld, 11000)
        self.assertIn("Draft", job.cs_holdback_invoice_status)
        self.assertEqual(co1.cs_bill_state, "billed")
        self.assertIn("Claim", co1.cs_billed_on)
        self.assertEqual(co2.cs_bill_state, "billed")
        self.assertIn(so.name, co2.cs_billed_on)
        self.assertIn(so_inv.name, co2.cs_billed_on)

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
            "cs_holdback_invoice_status": {}, "cs_billing_co_ids": {},
            "cs_payment_application_ids": {"fields": {"name": {}}}})

    def _ensure_income_account(self):
        """A posted invoice needs an income account. Load the generic chart
        once, then point the change-order product at an income account."""
        company = self.env.company
        if not company.chart_template:
            self.env["account.chart.template"].try_loading(
                "generic_coa", company, install_demo=False)
        income = self.env["account.account"].search([
            ("account_type", "=", "income"),
            ("company_ids", "in", company.id),
        ], limit=1)
        self.assertTrue(income, "generic chart has an income account")
        product = self.env.ref("cs_controls.product_change_order")
        if not product.property_account_income_id:
            product.property_account_income_id = income
        progress = self.env["cs.payment.application"]._cs_progress_product()
        if not progress.property_account_income_id:
            progress.property_account_income_id = income
        return income

    def _move_ids(self):
        return set(self.env["account.move"].sudo().search([]).ids)

    def _claim_ids(self):
        return set(self.env["cs.payment.application"].sudo().search([]).ids)

    # ---- Billing tab: changes are part of billed / left to bill ----------
    def test_so_billed_changes_count_in_billed_to_date(self):
        """(a) Original 25,000 plus 34,840.24 already billed on sales orders
        reads as fully billed. The three changes are billed, not a side tile.
        (e) The claim stays at 0% holdback with its holdback invoice; opening
        Bill progress and discarding does not add lines or invoices."""
        self._ensure_income_account()
        job = self._job("PB Screenshot", 25000.0, 10.0)
        amounts = (20000.0, 10000.0, 4840.24)
        cos = []
        for amount, title in zip(amounts, ("Reader A", "Reader B", "Reader C")):
            co = self._co(job, amount, title)
            co.action_bill_via_sale()
            cos.append(co)
        so = cos[0].sale_order_id
        self.assertEqual(cos[2].sale_order_id, so)
        so.action_confirm()
        so_invoice = so._create_invoices()
        so_invoice.action_post()
        self.assertEqual(so_invoice.state, "posted")
        pa = self.env["cs.payment.application"].with_user(self.pm).create({
            "project_id": job.id, "completed_to_date": 25000.0,
            "holdback_percent": 0.0,
            "period_end": fields.Date.to_date("2026-11-11")})
        pa.action_submit()
        pa.with_user(self.acct).action_approve_and_invoice()
        self.assertFalse(pa.holdback_invoice_id,
                         "0% holdback does not draft a holdback invoice")
        hb = pa.with_user(self.acct)._cs_create_holdback_invoice()
        hb.action_post()
        self.assertEqual(hb.state, "posted")
        self.assertTrue(pa.holdback_released)
        self.assertFalse(pa.line_ids, "this claim has no schedule of values")

        moves = self._move_ids()
        claims = self._claim_ids()
        lines = list(pa.line_ids.ids)
        job_pm = job.with_user(self.pm)
        self.assertAlmostEqual(job_pm.cs_contract_value, 59840.24, places=2)
        self.assertAlmostEqual(job_pm.cs_billed_to_date, 59840.24, places=2)
        self.assertAlmostEqual(job_pm.cs_billed_percent, 100.0, places=2)
        self.assertAlmostEqual(job_pm.cs_billed_remaining, 0.0, places=2)
        self.assertEqual(job_pm.cs_holdback_withheld, 0.0)
        self.assertEqual(set(job_pm.cs_billing_co_ids.ids), {c.id for c in cos})
        for co in cos:
            co_pm = co.with_user(self.pm)
            self.assertEqual(co_pm.cs_bill_state, "billed")
            self.assertEqual(
                dict(co_pm._fields["cs_bill_state"].selection)["billed"],
                "Billed")
            self.assertIn("Sales order %s" % co.sale_order_id.name,
                          co_pm.cs_billed_on)
            self.assertIn(so_invoice.name, co_pm.cs_billed_on)
        # Claim math is unchanged: 100% of what claims can bill, holdback 0.
        self.assertAlmostEqual(pa.percent_complete, 100.0, places=2)
        self.assertEqual(pa.holdback_to_date, 0.0)
        self.assertTrue(pa._cs_is_final())
        self.assertFalse(pa._cs_auto_release_holdback())

        wiz = self._wizard(job, percent=100, period_end="2026-11-30")
        self.assertFalse(wiz.line_ids,
                         "sales-order changes are not claim lines")
        self.assertAlmostEqual(wiz.billed_to_date, 59840.24, places=2)
        self.assertIn("Nothing new", wiz.warning or "")
        with self.assertRaises(UserError):
            wiz.action_send()
        wiz.unlink()
        self.assertEqual(self._move_ids(), moves)
        self.assertEqual(self._claim_ids(), claims)
        self.assertEqual(pa.line_ids.ids, lines)
        self.assertEqual(pa.holdback_invoice_id, hb)
        self.assertEqual(hb.state, "posted")

    def test_unbilled_approved_change_is_left_to_bill(self):
        """(b) An approved change with no sales order, no posted or sent
        invoice and no claim is not billed yet, is left to bill, and is a
        Bill progress line. Draft and submitted changes are not."""
        job = self._job("PB Open Change", 20000.0, 0.0)
        approved = self._co(job, 7500.0, "Not billed yet")
        self.env["cs.change.order"].create({
            "project_id": job.id, "title": "Still a draft", "state": "draft",
            "amount_approved": 9999.0})
        self.env["cs.change.order"].create({
            "project_id": job.id, "title": "Waiting on the client",
            "state": "submitted", "amount_approved": 8888.0})
        moves = self._move_ids()
        claims = self._claim_ids()
        job_pm = job.with_user(self.pm)
        self.assertAlmostEqual(job_pm.cs_contract_value, 27500.0, places=2)
        self.assertEqual(job_pm.cs_billed_to_date, 0.0)
        self.assertAlmostEqual(job_pm.cs_billed_remaining, 27500.0, places=2)
        self.assertEqual(job_pm.cs_billing_co_ids, approved)
        self.assertEqual(approved.cs_bill_state, "not_billed")
        self.assertEqual(
            dict(approved._fields["cs_bill_state"].selection)["not_billed"],
            "Not billed yet")
        self.assertFalse(approved.cs_billed_on)
        wiz = self._wizard(job, percent=0)
        self.assertEqual(wiz.line_ids.change_order_id, approved)
        wiz.unlink()
        self.assertEqual(self._move_ids(), moves)
        self.assertEqual(self._claim_ids(), claims)

    def test_claim_billed_change_is_not_added_from_the_sales_order(self):
        """(c) A change billed on a claim stays billed. Putting it on a
        sales order afterwards does not add it a second time."""
        job = self._job("PB Once", 10000.0, 0.0)
        co = self._co(job, 4000.0, "On the claim")
        pa = self.env["cs.payment.application"].browse(
            self._wizard(job, percent=100).action_send()["res_id"])
        pa.with_user(self.acct).action_approve_and_invoice()
        co.action_bill_via_sale()
        job_pm = job.with_user(self.pm)
        self.assertEqual(job_pm.cs_billed_to_date, 14000.0)
        self.assertEqual(job_pm.cs_billed_remaining, 0.0)
        self.assertEqual(co.cs_bill_state, "billed")
        self.assertIn("Claim %s" % pa.name, co.cs_billed_on)
        self.assertNotIn(co.sale_order_id.name, co.cs_billed_on)

    def test_bill_progress_refuses_sales_order_change(self):
        """(d) Bill progress will not put a sales-order change on a claim
        or on the claim's invoice, even if a line is forced onto the screen."""
        job = self._job("PB No Double", 10000.0, 0.0)
        co = self._co(job, 3000.0, "Already on the sales order")
        co.action_bill_via_sale()
        wiz = self._wizard(job, percent=50)
        self.assertFalse(wiz.line_ids)
        self.env["cs.progress.claim.wizard.line"].create({
            "wizard_id": wiz.id,
            "change_order_id": co.id,
            "contract_amount": co.amount_approved,
            "percent_done": 100.0,
        })
        pa = self.env["cs.payment.application"].browse(
            wiz.action_send()["res_id"])
        self.assertFalse(pa.line_ids.filtered("change_order_id"))
        self.assertNotIn(co.name, " ".join(pa.line_ids.mapped("description")))
        pa.with_user(self.acct).action_approve_and_invoice()
        names = pa.invoice_id.invoice_line_ids.mapped("name")
        self.assertFalse(any(co.name in (n or "") for n in names), names)
        self.assertNotIn(pa.invoice_id, co.invoice_ids)

    def test_so_billed_change_does_not_release_holdback_early(self):
        """Counting a sales-order change as billed must not make an 80%
        claim look final, and must not change the holdback on that claim."""
        job = self._job("PB Eighty", 25000.0, 10.0)
        co = self._co(job, 34840.24, "Billed outside the claim")
        co.action_bill_via_sale()
        moves = self._move_ids()
        pa = self._pa(job, 20000.0, "04-30", "invoiced")
        self.assertAlmostEqual(pa.percent_complete, 80.0, places=2)
        self.assertEqual(pa.holdback_to_date, 2000.0)
        self.assertFalse(pa._cs_is_final())
        self.assertFalse(pa.holdback_invoice_id)
        self.assertFalse(pa._cs_auto_release_holdback())
        # The progress invoice is the only new move.
        self.assertEqual(self._move_ids() - moves, {pa.invoice_id.id})
        job_pm = job.with_user(self.pm)
        # Draft quote: not in billed to date. The claim's 20,000 is.
        self.assertEqual(job_pm.cs_billed_to_date, 20000.0)
        self.assertAlmostEqual(job_pm.cs_billed_remaining, 39840.24, places=2)
        self.assertEqual(job_pm.cs_holdback_withheld, 2000.0)
        self.assertEqual(co.cs_bill_state, "not_billed")
        self.assertEqual(
            co.cs_billed_on,
            "Sales order %s · not invoiced" % co.sale_order_id.name)

    def test_draft_quote_is_not_billed_until_invoiced(self):
        """A change only on a sales order, including a draft quote, stays
        Not billed yet. Posting or sending the invoice counts it. Bill
        progress still will not put it on a claim. Writing the change
        updates the Billing figures without a manual cache clear."""
        self._ensure_income_account()
        job = self._job("PB Draft Quote", 10000.0, 0.0)
        self.assertEqual(job.cs_billed_to_date, 0.0)
        self.assertEqual(job.cs_billed_remaining, 10000.0)
        co = self._co(job, 2400.0, "On a draft quote")
        self.assertEqual(job.cs_billing_co_ids, co)
        self.assertAlmostEqual(job.cs_billed_remaining, 12400.0)
        self.assertEqual(job.cs_billed_to_date, 0.0)
        self.assertEqual(co.cs_bill_state, "not_billed")
        co.action_bill_via_sale()
        self.assertEqual(co.cs_bill_state, "not_billed")
        self.assertEqual(
            co.cs_billed_on,
            "Sales order %s · not invoiced" % co.sale_order_id.name)
        self.assertEqual(job.cs_billed_to_date, 0.0)
        self.assertAlmostEqual(job.cs_billed_remaining, 12400.0)
        wiz = self._wizard(job, percent=50)
        self.assertNotIn(co, wiz.line_ids.change_order_id)
        wiz.unlink()
        so = co.sale_order_id
        so.action_confirm()
        self.assertEqual(co.cs_bill_state, "not_billed")
        self.assertEqual(job.cs_billed_to_date, 0.0)
        invoice = so._create_invoices()
        invoice.action_post()
        self.assertEqual(co.cs_bill_state, "billed")
        self.assertIn(so.name, co.cs_billed_on)
        self.assertIn(invoice.name, co.cs_billed_on)
        self.assertNotIn("not invoiced", co.cs_billed_on)
        self.assertAlmostEqual(job.cs_billed_to_date, 2400.0)
        self.assertAlmostEqual(job.cs_billed_remaining, 10000.0)

    def test_partial_claim_and_draft_quote_on_example_job(self):
        """125 Example Rd shape: 125,000 original, 8,500 with 3,400 on the
        claim, 2,400 on a draft quote. The 3,400 stays inside billed to
        date; the quote does not."""
        job = self._job("125 Example Rd", 125000.0, 0.0)
        job.cs_code = "TMPL"
        partial = self._co(job, 8500.0, "Partly on the claim")
        quote = self._co(job, 2400.0, "Draft quote only")
        pa = self.env["cs.payment.application"].with_user(self.pm).create({
            "project_id": job.id,
            "holdback_percent": 0.0,
            "period_end": fields.Date.to_date("2026-11-11"),
            "line_ids": [
                (0, 0, {
                    "sequence": 10, "item_no": "1",
                    "description": "Base contract",
                    "scheduled_value": 125000.0,
                    "this_period_amount": 50000.0,
                }),
                (0, 0, {
                    "sequence": 20, "item_no": partial.name,
                    "description": "%s — %s" % (partial.name, partial.title),
                    "change_order_id": partial.id,
                    "scheduled_value": 8500.0,
                    "this_period_amount": 3400.0,
                }),
            ],
        })
        self.assertEqual(pa.completed_to_date, 53400.0)
        pa.action_submit()
        pa.with_user(self.acct).action_approve_and_invoice()
        quote.action_bill_via_sale()
        cur = job.currency_id
        job_pm = job.with_user(self.pm)
        self.assertAlmostEqual(job_pm.cs_contract_value, 135900.0, places=2)
        self.assertEqual(job_pm.cs_billed_to_date, 53400.0)
        self.assertAlmostEqual(job_pm.cs_billed_remaining, 82500.0, places=2)
        self.assertAlmostEqual(
            job_pm.cs_billed_percent, 53400.0 / 135900.0 * 100.0, places=4)
        self.assertEqual(partial.cs_bill_state, "not_billed")
        self.assertEqual(
            partial.cs_billed_on,
            "%s of %s on Claim %s" % (
                cur.format(3400.0), cur.format(8500.0), pa.name))
        self.assertEqual(quote.cs_bill_state, "not_billed")
        self.assertEqual(
            quote.cs_billed_on,
            "Sales order %s · not invoiced" % quote.sale_order_id.name)
        wiz = self._wizard(job, percent=100)
        self.assertNotIn(quote, wiz.line_ids.change_order_id)
        self.assertIn(partial, wiz.line_ids.change_order_id)
        wiz.unlink()

    def test_so_invoice_counts_only_this_change_line(self):
        """An invoice of one change on a shared sales order does not bill
        the other change. A partial invoice of the change's own line bills
        only that untaxed amount. A draft flagged sent does not count."""
        self._ensure_income_account()
        job = self._job("PB Shared SO", 10000.0, 0.0)
        first = self._co(job, 1000.0, "On the invoice")
        second = self._co(job, 4000.0, "Not on the invoice")
        first.action_bill_via_sale()
        second.action_bill_via_sale()
        so = first.sale_order_id
        self.assertEqual(second.sale_order_id, so)
        so.action_confirm()
        invoice = so._create_invoices()
        other = invoice.invoice_line_ids.filtered(
            lambda l: second.sale_line_id in l.sale_line_ids)
        other.unlink()
        invoice.is_move_sent = True
        self.assertEqual(invoice.state, "draft")
        self.assertEqual(first.cs_bill_state, "not_billed")
        self.assertEqual(second.cs_bill_state, "not_billed")
        self.assertEqual(job.cs_billed_to_date, 0.0)
        self.assertEqual(
            second.cs_billed_on,
            "Sales order %s · not invoiced" % so.name)
        invoice.action_post()
        cur = job.currency_id
        own = invoice.invoice_line_ids.filtered(
            lambda l: first.sale_line_id in l.sale_line_ids)
        self.assertTrue(own)
        self.assertAlmostEqual(sum(own.mapped("price_subtotal")), 1000.0, places=2)
        self.assertEqual(first.cs_bill_state, "billed")
        self.assertEqual(
            first.cs_billed_on,
            "Sales order %s · %s" % (so.name, invoice.name))
        self.assertEqual(second.cs_bill_state, "not_billed")
        self.assertEqual(
            second.cs_billed_on,
            "Sales order %s · not invoiced" % so.name)
        self.assertAlmostEqual(job.cs_billed_to_date, 1000.0, places=2)
        self.assertAlmostEqual(job.cs_billed_remaining, 14000.0, places=2)
        wiz = self._wizard(job, percent=10)
        self.assertNotIn(first, wiz.line_ids.change_order_id)
        self.assertNotIn(second, wiz.line_ids.change_order_id)
        wiz.unlink()

        job2 = self._job("PB Partial SO", 0.0, 0.0)
        part = self._co(job2, 4000.0, "Part of the line")
        part.action_bill_via_sale()
        so2 = part.sale_order_id
        so2.action_confirm()
        partial_inv = so2._create_invoices()
        partial_inv.invoice_line_ids.filtered(
            lambda l: part.sale_line_id in l.sale_line_ids).write(
                {"price_unit": 1000.0})
        partial_inv.action_post()
        self.assertEqual(part.cs_bill_state, "not_billed")
        self.assertEqual(
            part.cs_billed_on,
            "%s of %s on Sales order %s · %s" % (
                cur.format(1000.0), cur.format(4000.0),
                so2.name, partial_inv.name))
        self.assertAlmostEqual(job2.cs_billed_to_date, 1000.0, places=2)
        self.assertAlmostEqual(job2.cs_billed_remaining, 3000.0, places=2)

    def _plain_invoice(self, partner, lines, refund=False):
        """Posted customer invoice. `lines` are (name, price) product lines.
        A refund stores a positive price; billing treats it as a credit."""
        self._ensure_income_account()
        product = self.env.ref("cs_controls.product_change_order")
        product.taxes_id = [(5, 0, 0)]
        move = self.env["account.move"].create({
            "move_type": "out_refund" if refund else "out_invoice",
            "partner_id": partner.id,
            "invoice_line_ids": [(0, 0, {
                "product_id": product.id,
                "name": name,
                "quantity": 1.0,
                "price_unit": price,
            }) for name, price in lines],
        })
        move.action_post()
        return move

    def test_linked_invoice_does_not_count_unrelated_lines(self):
        """(a) A sale line that is not invoiced does not pick up orphan
        lines on a linked invoice. (b) With no sale line, a linked invoice
        counts only when its single product line is this change."""
        job = self._job("PB Orphans", 0.0, 0.0)
        with_sale = self._co(job, 9500.0, "Sale line not invoiced")
        with_sale.action_bill_via_sale()
        mixed = self._plain_invoice(job.partner_id, [
            ("Its work", 500.0), ("Unrelated", 9000.0)])
        self.assertFalse(mixed.invoice_line_ids.sale_line_ids)
        with_sale.invoice_ids = [(4, mixed.id)]
        self.assertEqual(with_sale.cs_bill_state, "not_billed")
        self.assertEqual(
            with_sale.cs_billed_on,
            "Sales order %s · not invoiced" % with_sale.sale_order_id.name)
        self.assertEqual(job.cs_billed_to_date, 0.0)

        bare = self._co(job, 10000.0, "No sale line")
        both = self._plain_invoice(job.partner_id, [
            ("The change", 3000.0), ("Unrelated", 7000.0)])
        bare.invoice_ids = [(4, both.id)]
        self.assertEqual(bare.cs_bill_state, "not_billed")
        self.assertFalse(bare.cs_billed_on)
        self.assertEqual(job.cs_billed_to_date, 0.0)

        only = self._co(job, 3000.0, "The whole invoice")
        single = self._plain_invoice(job.partner_id, [("Just this change", 3000.0)])
        only.invoice_ids = [(4, single.id)]
        self.assertEqual(only.cs_bill_state, "billed")
        self.assertIn(single.name, only.cs_billed_on)
        self.assertAlmostEqual(job.cs_billed_to_date, 3000.0, places=2)

    def test_claim_plus_own_invoice_and_wizard_will_not_rebill(self):
        """$5,000 on a claim for $2,000, then $3,000 posted on its own sale
        line: billed to date includes both, and Bill progress cannot invoice
        that $3,000 again. A $1,000 invoice leaves only the uninvoiced rest."""
        self._ensure_income_account()
        product = self.env.ref("cs_controls.product_change_order")
        product.taxes_id = [(5, 0, 0)]
        job = self._job("PB Split", 10000.0, 0.0)
        co = self._co(job, 5000.0, "Claim then invoice")
        pa = self.env["cs.payment.application"].with_user(self.pm).create({
            "project_id": job.id,
            "holdback_percent": 0.0,
            "period_end": fields.Date.to_date("2026-11-01"),
            "line_ids": [(0, 0, {
                "sequence": 10, "item_no": co.name,
                "description": co.name,
                "change_order_id": co.id,
                "scheduled_value": 5000.0,
                "this_period_amount": 2000.0,
            })],
        })
        self.assertEqual(pa.completed_to_date, 2000.0)
        pa.action_submit()
        pa.with_user(self.acct).action_approve_and_invoice()
        co.action_bill_via_sale()
        so = co.sale_order_id
        so.action_confirm()
        invoice = so._create_invoices()
        invoice.invoice_line_ids.filtered(
            lambda l: co.sale_line_id in l.sale_line_ids).write(
                {"price_unit": 3000.0})
        invoice.action_post()
        cur = job.currency_id
        self.assertEqual(co.cs_bill_state, "billed")
        self.assertEqual(
            co.cs_billed_on,
            "Claim %s · Sales order %s · %s" % (pa.name, so.name, invoice.name))
        self.assertAlmostEqual(job.cs_billed_to_date, 5000.0, places=2)
        moves = self._move_ids()
        claims = self._claim_ids()
        wiz = self._wizard(job, percent=100, period_end="2026-12-01")
        self.assertEqual(self._move_ids(), moves)
        self.assertEqual(self._claim_ids(), claims)
        co_line = wiz.line_ids.filtered(lambda l: l.change_order_id == co)
        self.assertTrue(co_line)
        self.assertEqual(co_line.billable_to_date, 2000.0)
        self.assertEqual(co_line.this_period, 0.0)
        # The screen may try to push the line to 100%. Send must not.
        co_line.percent_done = 100.0
        action = wiz.action_send()
        new = self.env["cs.payment.application"].browse(action["res_id"])
        sent = new.line_ids.filtered(lambda l: l.change_order_id == co)
        self.assertEqual(sent.this_period_amount, 0.0)
        new.with_user(self.acct).action_approve_and_invoice()
        names = new.invoice_id.invoice_line_ids.mapped("name")
        self.assertFalse(any(co.name in (n or "") and abs(
            new.invoice_id.invoice_line_ids.filtered(
                lambda l: co.name in (l.name or "")).price_unit) > 0
            for n in names))
        billed_co = new.invoice_id.invoice_line_ids.filtered(
            lambda l: co.name in (l.name or ""))
        self.assertFalse(billed_co)
        wiz.unlink()

        job2 = self._job("PB Split Partial", 10000.0, 0.0)
        co2 = self._co(job2, 5000.0, "Partly invoiced remainder")
        pa2 = self.env["cs.payment.application"].with_user(self.pm).create({
            "project_id": job2.id,
            "holdback_percent": 0.0,
            "period_end": fields.Date.to_date("2026-11-02"),
            "line_ids": [(0, 0, {
                "sequence": 10, "item_no": co2.name,
                "description": co2.name,
                "change_order_id": co2.id,
                "scheduled_value": 5000.0,
                "this_period_amount": 2000.0,
            })],
        })
        pa2.action_submit()
        pa2.with_user(self.acct).action_approve_and_invoice()
        co2.action_bill_via_sale()
        so2 = co2.sale_order_id
        so2.action_confirm()
        inv2 = so2._create_invoices()
        inv2.invoice_line_ids.write({"price_unit": 1000.0})
        inv2.action_post()
        self.assertEqual(co2.cs_bill_state, "not_billed")
        self.assertEqual(
            co2.cs_billed_on,
            "%s of %s on Claim %s · Sales order %s · %s" % (
                cur.format(3000.0), cur.format(5000.0),
                pa2.name, so2.name, inv2.name))
        self.assertAlmostEqual(job2.cs_billed_to_date, 3000.0, places=2)
        wiz2 = self._wizard(job2, percent=100)
        line2 = wiz2.line_ids.filtered(lambda l: l.change_order_id == co2)
        self.assertEqual(line2.billable_to_date, 4000.0)
        self.assertEqual(line2.this_period, 2000.0)
        line2.percent_done = 100.0
        new2 = self.env["cs.payment.application"].browse(
            wiz2.action_send()["res_id"])
        sent2 = new2.line_ids.filtered(lambda l: l.change_order_id == co2)
        self.assertEqual(sent2.this_period_amount, 2000.0)

    def test_credit_can_be_billed(self):
        """A negative change is its own line. 50% sends -$500. A positive
        change on the same job still sends. Discard creates nothing."""
        job = self._job("PB Credit Send", 10000.0, 0.0)
        credit = self._co(job, -1000.0, "Credit")
        moves = self._move_ids()
        claims = self._claim_ids()
        opened = self._wizard(job, percent=50)
        self.assertEqual(opened.line_ids.change_order_id, credit)
        self.assertEqual(opened.line_ids.billable_to_date, -1000.0)
        self.assertEqual(opened.line_ids.to_date, -500.0)
        self.assertEqual(opened.line_ids.this_period, -500.0)
        self.assertFalse(opened.warning)
        opened.unlink()
        self.assertEqual(self._move_ids(), moves)
        self.assertEqual(self._claim_ids(), claims)
        pa = self.env["cs.payment.application"].browse(
            self._wizard(job, percent=50).action_send()["res_id"])
        line = pa.line_ids.filtered(lambda l: l.change_order_id == credit)
        self.assertEqual(line.this_period_amount, -500.0)

        both = self._job("PB Credit And Extra", 10000.0, 0.0)
        cred2 = self._co(both, -1000.0, "Credit")
        extra = self._co(both, 2000.0, "Extra")
        wiz = self._wizard(both, percent=50)
        self.assertFalse(wiz.warning)
        self.assertEqual(len(wiz.line_ids), 2)
        sent = self.env["cs.payment.application"].browse(
            wiz.action_send()["res_id"])
        self.assertEqual(sent.line_ids.filtered(
            lambda l: l.change_order_id == cred2).this_period_amount, -500.0)
        self.assertEqual(sent.line_ids.filtered(
            lambda l: l.change_order_id == extra).this_period_amount, 1000.0)

    def test_credit_invoice_caps_the_claim(self):
        """A posted -$400 invoice on a -$1,000 credit leaves -$600 for the
        claim. A fully invoiced credit is not billed again."""
        job = self._job("PB Credit Cap", 10000.0, 0.0)
        partial = self._co(job, -1000.0, "Partly invoiced credit")
        inv = self._plain_invoice(
            job.partner_id, [("Credit part", 400.0)], refund=True)
        partial.invoice_ids = [(4, inv.id)]
        wiz = self._wizard(job, percent=100)
        line = wiz.line_ids.filtered(lambda l: l.change_order_id == partial)
        self.assertTrue(line, "the uninvoiced remainder is still a claim line")
        self.assertEqual(line.billable_to_date, -600.0)
        self.assertEqual(line._cs_cap_percent(), 60.0)
        self.assertEqual(line.this_period, -600.0)
        line.percent_done = 100.0
        pa = self.env["cs.payment.application"].browse(
            wiz.action_send()["res_id"])
        sent = pa.line_ids.filtered(lambda l: l.change_order_id == partial)
        self.assertEqual(sent.this_period_amount, -600.0)

        done = self._job("PB Credit Done", 10000.0, 0.0)
        full = self._co(done, -1000.0, "Fully invoiced credit")
        full_inv = self._plain_invoice(
            done.partner_id, [("Whole credit", 1000.0)], refund=True)
        full.invoice_ids = [(4, full_inv.id)]
        moves = self._move_ids()
        claims = self._claim_ids()
        wiz2 = self._wizard(done, percent=50)
        self.assertNotIn(full, wiz2.line_ids.change_order_id)
        wiz2.unlink()
        self.assertEqual(self._move_ids(), moves)
        self.assertEqual(self._claim_ids(), claims)
        pa2 = self.env["cs.payment.application"].browse(
            self._wizard(done, percent=50).action_send()["res_id"])
        self.assertFalse(pa2.line_ids.filtered(
            lambda l: l.change_order_id == full))

    def test_mixed_claim_and_so_invoice_does_not_release_holdback_early(self):
        """Base $10,000, change $5,000. Claim of $3,000 then $1,000 posted
        on the change. The next claim can read over 100% of what claims can
        bill and still must not draft holdback at $12,000 of $15,000.
        Reaching the revised contract does draft holdback, once, in draft."""
        self._ensure_income_account()
        self.env.ref("cs_controls.product_change_order").taxes_id = [(5, 0, 0)]
        job = self._job("PB Mixed Holdback", 10000.0, 10.0)
        co = self._co(job, 5000.0, "Then on the sales order")
        mails = self._mail_count()
        pa = self.env["cs.payment.application"].with_user(self.pm).create({
            "project_id": job.id,
            "holdback_percent": 10.0,
            "period_end": fields.Date.to_date("2026-10-01"),
            "line_ids": [
                (0, 0, {
                    "sequence": 10, "item_no": "1",
                    "description": "Base contract",
                    "scheduled_value": 10000.0,
                    "this_period_amount": 1000.0,
                }),
                (0, 0, {
                    "sequence": 20, "item_no": co.name,
                    "description": co.name,
                    "change_order_id": co.id,
                    "scheduled_value": 5000.0,
                    "this_period_amount": 2000.0,
                }),
            ],
        })
        self.assertEqual(pa.completed_to_date, 3000.0)
        pa.action_submit()
        pa.with_user(self.acct).action_approve_and_invoice()
        self.assertFalse(pa.holdback_invoice_id)
        co.action_bill_via_sale()
        so = co.sale_order_id
        so.action_confirm()
        inv = so._create_invoices()
        inv.invoice_line_ids.write({"price_unit": 1000.0})
        inv.action_post()
        wiz = self._wizard(job, percent=70, period_end="2026-11-01")
        co_line = wiz.line_ids.filtered(lambda l: l.change_order_id == co)
        self.assertEqual(co_line.billable_to_date, 4000.0)
        co_line.percent_done = 100.0
        self.assertEqual(co_line.to_date, 4000.0)
        self.assertFalse(wiz.is_final)
        pa2 = self.env["cs.payment.application"].browse(
            wiz.action_send()["res_id"])
        pa2.with_user(self.acct).action_approve_and_invoice()
        self.assertAlmostEqual(pa2.percent_complete, 110.0, places=1)
        self.assertFalse(pa2._cs_is_final())
        self.assertFalse(pa2.holdback_invoice_id)
        self.assertAlmostEqual(job.cs_billed_to_date, 12000.0, places=2)
        self.assertAlmostEqual(job.cs_contract_value, 15000.0, places=2)

        wiz3 = self._wizard(job, percent=100, period_end="2026-12-01")
        self.assertTrue(wiz3.is_final)
        pa3 = self.env["cs.payment.application"].browse(
            wiz3.action_send()["res_id"])
        pa3.with_user(self.acct).action_approve_and_invoice()
        self.assertTrue(pa3._cs_is_final())
        hb = pa3.holdback_invoice_id
        self.assertTrue(hb)
        self.assertEqual(hb.state, "draft")
        self.assertFalse(hb.is_move_sent)
        self.assertFalse(pa3._cs_auto_release_holdback())
        self.assertEqual(self._mail_count(), mails)

    def test_outside_change_is_not_offered_twice(self):
        """Marked-billed and an unattributable multi-line invoice stay off
        the claim. A single attributable line leaves only the remainder."""
        job = self._job("PB No Double", 10000.0, 0.0)
        marked = self._co(job, 3000.0, "Marked billed")
        marked.state = "billed"
        self.assertEqual(marked.cs_billed_on, "Marked billed")
        self.assertEqual(job.cs_billed_to_date, 3000.0)
        moves = self._move_ids()
        claims = self._claim_ids()
        wiz = self._wizard(job, percent=50)
        self.assertNotIn(marked, wiz.line_ids.change_order_id)
        wiz.unlink()
        self.assertEqual(self._move_ids(), moves)
        self.assertEqual(self._claim_ids(), claims)
        sent = self.env["cs.payment.application"].browse(
            self._wizard(job, percent=50).action_send()["res_id"])
        self.assertFalse(sent.line_ids.filtered(
            lambda l: l.change_order_id == marked))

        shared = self._job("PB Shared Invoice", 10000.0, 0.0)
        co = self._co(shared, 3000.0, "One line of a bigger invoice")
        inv = self._plain_invoice(shared.partner_id, [
            ("This change", 3000.0), ("Another change", 4000.0)])
        co.invoice_ids = [(4, inv.id)]
        self.assertEqual(co.cs_bill_state, "not_billed")
        moves = self._move_ids()
        claims = self._claim_ids()
        wiz = self._wizard(shared, percent=50)
        self.assertNotIn(co, wiz.line_ids.change_order_id)
        wiz.unlink()
        self.assertEqual(self._move_ids(), moves)
        self.assertEqual(self._claim_ids(), claims)
        sent = self.env["cs.payment.application"].browse(
            self._wizard(shared, percent=50).action_send()["res_id"])
        self.assertFalse(sent.line_ids.filtered(
            lambda l: l.change_order_id == co))

        rest = self._job("PB Remainder", 10000.0, 0.0)
        part = self._co(rest, 3000.0, "Single invoice line")
        one = self._plain_invoice(rest.partner_id, [("Just this change", 1000.0)])
        part.invoice_ids = [(4, one.id)]
        wiz = self._wizard(rest, percent=100)
        line = wiz.line_ids.filtered(lambda l: l.change_order_id == part)
        self.assertEqual(line.billable_to_date, 2000.0)
        self.assertEqual(line.this_period, 2000.0)
        pa = self.env["cs.payment.application"].browse(
            wiz.action_send()["res_id"])
        self.assertEqual(pa.line_ids.filtered(
            lambda l: l.change_order_id == part).this_period_amount, 2000.0)
        pa.with_user(self.acct).action_approve_and_invoice()
        self.assertAlmostEqual(rest.cs_billed_to_date, 13000.0, places=2)
        self.assertEqual(part.cs_bill_state, "billed")
        self.assertNotIn(pa.invoice_id, part.invoice_ids)

    def test_credit_claim_links_only_when_covered(self):
        """A credit billed halfway is not linked as fully billed."""
        job = self._job("PB Credit Link", 10000.0, 0.0)
        half = self._co(job, -1000.0, "Half credit")
        pa = self.env["cs.payment.application"].browse(
            self._wizard(job, percent=50).action_send()["res_id"])
        pa.with_user(self.acct).action_approve_and_invoice()
        self.assertNotIn(pa.invoice_id, half.invoice_ids)
        full_job = self._job("PB Credit Link Full", 10000.0, 0.0)
        full = self._co(full_job, -1000.0, "Whole credit")
        pa2 = self.env["cs.payment.application"].browse(
            self._wizard(full_job, percent=100).action_send()["res_id"])
        pa2.with_user(self.acct).action_approve_and_invoice()
        self.assertIn(pa2.invoice_id, full.invoice_ids)

    def test_unbilled_credit_is_not_billed(self):
        """A credit is not Billed just because zero is greater than a
        negative approved amount. It is not added into billed to date.
        A change marked billed with no document still says Marked billed."""
        job = self._job("PB Credit", 10000.0, 0.0)
        credit = self._co(job, -1000.0, "Credit not billed")
        self.assertEqual(credit.cs_bill_state, "not_billed")
        self.assertFalse(credit.cs_billed_on)
        self.assertEqual(job.cs_billed_to_date, 0.0)
        self.assertAlmostEqual(job.cs_contract_value, 9000.0, places=2)
        self.assertAlmostEqual(job.cs_billed_remaining, 9000.0, places=2)
        marked = self.env["cs.change.order"].create({
            "project_id": job.id, "title": "Closed on paper",
            "state": "billed", "amount_approved": 50.0})
        self.assertEqual(marked.cs_bill_state, "billed")
        self.assertEqual(marked.cs_billed_on, "Marked billed")
        self.assertEqual(job.cs_billed_to_date, 50.0)
        self.assertEqual(credit.cs_bill_state, "not_billed")

    def test_empty_contract_mentions_billing_tab(self):
        job = self._job("PB Empty", 0.0, 0.0)
        wiz = self._wizard(job, percent=100)
        self.assertIn("Billing tab", wiz.warning or "")
        self.assertNotIn("Money", wiz.warning or "")

    def _pa_dated(self, job, completed, period, application):
        pa = self.env["cs.payment.application"].with_user(self.pm).create({
            "project_id": job.id,
            "completed_to_date": completed,
            "period_end": fields.Date.to_date(period),
            "date_application": fields.Date.to_date(application),
        })
        pa.action_submit()
        pa.with_user(self.acct).action_approve()
        pa.with_user(self.acct).action_create_invoice()
        return pa

    def test_backdated_period_to_is_refused(self):
        """Period to before the last invoiced claim is refused. The screen,
        the claim and the invoice never split, and 60% to 80% cannot be
        billed twice."""
        job = self._job("PB Backdated", 100000.0, 10.0)
        pa1 = self._send(job, 30, "2026-11-01")
        pa2 = self._send(job, 60, "2026-11-20")
        self.assertEqual(
            (pa2.previous_completed, pa2.this_period, pa2.current_due),
            (30000, 30000, 27000))
        self.assertEqual(pa2.invoice_id.amount_untaxed, 27000)
        frozen = (
            (pa1.this_period, pa1.current_due, pa1.invoice_id.amount_untaxed),
            (pa2.previous_completed, pa2.this_period, pa2.current_due,
             pa2.invoice_id.amount_untaxed))
        claims = self._claim_ids()
        seq = self._seq_next(job)

        wiz = self._wizard(job, percent=80, period_end="2026-11-10")
        self.assertTrue(wiz.warning)
        self.assertIn(pa2.name, wiz.warning)
        self.assertIn("Nov 20, 2026", wiz.warning)
        self.assertEqual(wiz.previous_claim_id, pa2)
        self.assertEqual(wiz.this_period, 20000)
        self.assertEqual(wiz.amount_due, 18000)
        with self.assertRaises(ValidationError):
            wiz.action_send()
        wiz.unlink()
        self.assertEqual(self._claim_ids(), claims)
        self.assertEqual(self._seq_next(job), seq)
        self.assertEqual(job.cs_billed_to_date, 60000)
        self.assertAlmostEqual(job.cs_billed_percent, 60.0)

        with self.assertRaises(ValidationError):
            self.env["cs.payment.application"].with_user(self.pm).create({
                "project_id": job.id,
                "completed_to_date": 80000.0,
                "period_end": fields.Date.to_date("2026-11-10"),
            })
        self.assertEqual(self._claim_ids(), claims)
        self.assertEqual(self._seq_next(job), seq)
        self.assertEqual(
            (pa1.this_period, pa1.current_due, pa1.invoice_id.amount_untaxed),
            frozen[0])
        self.assertEqual(
            (pa2.previous_completed, pa2.this_period, pa2.current_due,
             pa2.invoice_id.amount_untaxed), frozen[1])

        pa3 = self._send(job, 80, "2026-11-20")
        self.assertEqual(pa3.previous_completed, 60000)
        self.assertEqual(pa3.this_period, 20000)
        self.assertEqual(pa3.this_period_holdback, 2000)
        self.assertEqual(pa3.current_due, 18000)
        self.assertEqual(pa3.invoice_id.amount_untaxed, 18000)
        self.assertEqual(pa3.invoice_id.state, "draft")
        self.assertFalse(pa3.holdback_invoice_id)
        self.assertEqual(job.cs_billed_to_date, 80000)
        self.assertEqual(
            self.env["cs.change.order"]._cs_job_billing(job)["last"], pa3)
        again = self._wizard(job, percent=80, period_end="2026-11-25")
        self.assertEqual(again.previous_claim_id, pa3)
        self.assertIn("Nothing new", again.warning or "")
        self.assertEqual(
            (pa1.this_period, pa1.current_due, pa1.invoice_id.amount_untaxed),
            frozen[0])
        self.assertEqual(
            (pa2.previous_completed, pa2.this_period, pa2.current_due,
             pa2.invoice_id.amount_untaxed), frozen[1])

        draft = self.env["cs.payment.application"].with_user(self.pm).create({
            "project_id": job.id,
            "completed_to_date": 90000.0,
            "period_end": fields.Date.to_date("2026-11-25"),
        })
        with self.assertRaises(ValidationError):
            draft.write({"period_end": fields.Date.to_date("2026-11-10")})
        self.assertEqual(draft.period_end, fields.Date.to_date("2026-11-25"))

    def test_future_period_to_defaults_today_is_refused(self):
        """An earlier claim dated in the future, and Period to left at
        today, is the same refusal. On or after that claim still bills
        from it."""
        job = self._job("PB Future", 100000.0, 10.0)
        pa = self._send(job, 30, "2026-12-15")
        claims = self._claim_ids()
        seq = self._seq_next(job)
        wiz = self._wizard(job, percent=60)
        self.assertEqual(wiz.period_end, fields.Date.context_today(self))
        self.assertLess(wiz.period_end, pa.period_end)
        self.assertIn(pa.name, wiz.warning or "")
        self.assertIn("Dec 15, 2026", wiz.warning or "")
        self.assertEqual(wiz.previous_claim_id, pa)
        with self.assertRaises(ValidationError):
            wiz.action_send()
        wiz.unlink()
        self.assertEqual(self._claim_ids(), claims)
        self.assertEqual(self._seq_next(job), seq)
        self.assertEqual(job.cs_billed_to_date, 30000)

        nxt = self._send(job, 60, "2026-12-15")
        self.assertEqual(nxt.previous_completed, 30000)
        self.assertEqual(nxt.this_period, 30000)
        self.assertEqual(nxt.current_due, 27000)
        self.assertEqual(nxt.invoice_id.amount_untaxed, 27000)
        self.assertEqual(
            self.env["cs.change.order"]._cs_job_billing(job)["last"], nxt)
        self.assertEqual(job.cs_billed_to_date, 60000)

    def test_same_period_end_bills_from_the_later_application(self):
        """Two invoiced claims can share a Period to. The later application
        date is the previous claim. A Period to before that day is refused."""
        job = self._job("PB Same Day", 100000.0, 10.0)
        pa1 = self._pa_dated(job, 30000, "2026-09-30", "2026-09-30")
        pa2 = self._pa_dated(job, 60000, "2026-11-11", "2026-11-11")
        pa3 = self._pa_dated(job, 80000, "2026-11-11", "2026-11-12")
        self.assertEqual(pa2.previous_completed, 30000)
        self.assertEqual(pa3.previous_completed, 60000)
        self.assertEqual(pa3.this_period, 20000)
        self.assertEqual(pa3.invoice_id.amount_untaxed, 18000)
        self.assertEqual(
            self.env["cs.change.order"]._cs_job_billing(job)["last"], pa3)
        self.assertEqual(job.cs_billed_to_date, 80000)

        early = self._wizard(job, percent=90, period_end="2026-11-10")
        self.assertIn(pa3.name, early.warning or "")
        self.assertIn("Nov 11, 2026", early.warning or "")
        claims = self._claim_ids()
        with self.assertRaises(ValidationError):
            early.action_send()
        early.unlink()
        with self.assertRaises(ValidationError):
            self.env["cs.payment.application"].with_user(self.pm).create({
                "project_id": job.id,
                "completed_to_date": 90000.0,
                "period_end": fields.Date.to_date("2026-11-11"),
                "date_application": fields.Date.to_date("2026-11-11"),
            })
        self.assertEqual(self._claim_ids(), claims)
        self.assertEqual(job.cs_billed_to_date, 80000)

        wiz = self._wizard(job, percent=90, period_end="2026-11-11")
        self.assertFalse(wiz.warning)
        self.assertEqual(wiz.previous_claim_id, pa3)
        self.assertIn(pa3.name, wiz.last_claim_label)
        self.assertEqual(wiz.this_period, 10000)
        self.assertEqual(wiz.amount_due, 9000)
        pa4 = self.env["cs.payment.application"].browse(
            wiz.action_send()["res_id"])
        self.assertEqual(pa4.previous_completed, 80000)
        self.assertEqual(pa4.this_period, 10000)
        self.assertEqual(pa4.current_due, 9000)
        pa4.with_user(self.acct).action_approve_and_invoice()
        self.assertEqual(pa4.invoice_id.amount_untaxed, 9000)
        self.assertEqual(pa4.invoice_id.state, "draft")
        self.assertEqual(job.cs_billed_to_date, 90000)
        self.assertEqual(
            self.env["cs.change.order"]._cs_job_billing(job)["last"], pa4)
        self.assertEqual(pa1.this_period, 30000)
        self.assertEqual(pa1.sudo().invoice_id.amount_untaxed, 27000)
        self.assertEqual(pa2.previous_completed, 30000)
        self.assertEqual(pa2.sudo().invoice_id.amount_untaxed, 27000)
        self.assertEqual(pa3.previous_completed, 60000)
        self.assertEqual(pa3.this_period, 20000)
        self.assertEqual(pa3.sudo().invoice_id.amount_untaxed, 18000)

    def test_in_order_claims_holdback_and_cancel(self):
        """30 / 60 / 85 / 100 in order. Holdback stays a draft, and only at
        100%. Cancelling the screen saves nothing and takes no number. A
        change billed on a sales order is not offered. No email."""
        job = self._job("PB In Order", 100000.0, 10.0)
        mails = self._mail_count()
        claims = self._claim_ids()
        seq = self._seq_next(job)
        opened = self._wizard(job, percent=30, period_end="2026-11-01")
        self.assertFalse(opened.warning)
        opened.unlink()
        self.assertEqual(self._claim_ids(), claims)
        self.assertEqual(self._seq_next(job), seq)

        steps = (
            (30, "2026-11-01", 0, 30000, 3000, 27000, False),
            (60, "2026-11-20", 30000, 30000, 3000, 27000, False),
            (85, "2026-12-01", 60000, 25000, 2500, 22500, False),
            (100, "2026-12-15", 85000, 15000, 1500, 13500, True),
        )
        last = self.env["cs.payment.application"]
        for percent, period, prev, this, hold, due, final in steps:
            wiz = self._wizard(job, percent=percent, period_end=period)
            self.assertFalse(wiz.warning, wiz.warning)
            self.assertEqual(wiz.this_period, this)
            self.assertEqual(wiz.holdback_this_period, hold)
            self.assertEqual(wiz.amount_due, due)
            self.assertEqual(bool(wiz.is_final), final)
            if last:
                self.assertEqual(wiz.previous_claim_id, last)
            pa = self.env["cs.payment.application"].browse(
                wiz.action_send()["res_id"])
            if percent == 30:
                with self.assertRaises(AccessError):
                    pa.with_user(self.pm).action_approve()
                with self.assertRaises(AccessError):
                    pa.with_user(self.pm).action_create_invoice()
                with self.assertRaises(AccessError):
                    pa.with_user(self.pm).action_approve_and_invoice()
            pa.with_user(self.acct).action_approve_and_invoice()
            self.assertEqual(pa.state, "invoiced")
            self.assertEqual(pa.previous_completed, prev)
            self.assertEqual(pa.this_period, this)
            self.assertEqual(pa.this_period_holdback, hold)
            self.assertEqual(pa.current_due, due)
            self.assertEqual(pa.invoice_id.state, "draft")
            self.assertEqual(pa.invoice_id.amount_untaxed, due)
            self.assertFalse(pa.invoice_id.is_move_sent)
            if final:
                holdback = pa.holdback_invoice_id
                self.assertTrue(holdback)
                self.assertEqual(holdback.amount_untaxed, 10000)
                self.assertEqual(holdback.state, "draft")
                self.assertFalse(holdback.is_move_sent)
                self.assertNotEqual(holdback, pa.invoice_id)
            else:
                self.assertFalse(pa.holdback_invoice_id)
            last = pa
        self.assertEqual(job.cs_billed_to_date, 100000)
        self.assertEqual(
            self.env["cs.change.order"]._cs_job_billing(job)["last"], last)
        with self.assertRaises(AccessError):
            last.with_user(self.pm).action_release_holdback()
        self.assertEqual(self._mail_count(), mails)

        co_job = self._job("PB Billed CO Offer", 50000.0, 0.0)
        co = self._co(co_job, 5000.0, "Already billed")
        co.action_bill_via_sale()
        before = self._claim_ids()
        co_seq = self._seq_next(co_job)
        offer = self._wizard(co_job, percent=10, period_end="2026-11-01")
        self.assertNotIn(co, offer.line_ids.change_order_id)
        offer.unlink()
        self.assertEqual(self._claim_ids(), before)
        self.assertEqual(self._seq_next(co_job), co_seq)
        self.assertEqual(self._mail_count(), mails)

    def test_pm_cannot_rewrite_approved_or_invoiced_claim(self):
        """A project manager cannot change an approved or invoiced claim.
        Create Invoice keeps the figures Accounting approved. Rollback is
        still cancel, clear the invoice link, then an administrator unlink."""
        job = self._job("PB Locked", 100000.0, 10.0)
        pa = self._send(job, 20, "2026-11-01")
        self.assertEqual(pa.completed_to_date, 20000)
        self.assertEqual(pa.invoice_id.amount_untaxed, 18000)
        invoice = pa.invoice_id
        line = pa.line_ids[:1]
        line_amount = line.this_period_amount

        def unchanged():
            self.assertEqual(pa.state, "invoiced")
            self.assertEqual(pa.completed_to_date, 20000)
            self.assertEqual(pa.this_period, 20000)
            self.assertEqual(pa.current_due, 18000)
            self.assertEqual(pa.invoice_id, invoice)
            self.assertEqual(line.this_period_amount, line_amount)

        pm = pa.with_user(self.pm)
        for vals in (
                {"completed_to_date": 1.0},
                {"invoice_id": False},
                {"state": "cancelled"},
                {"state": "draft"},
                {"period_end": fields.Date.to_date("2026-10-01")},
                {"date_application": fields.Date.to_date("2026-10-01")},
                {"holdback_invoice_id": False},
                {"holdback_released": False}):
            with self.assertRaises(AccessError):
                pm.write(dict(vals))
            unchanged()
        with self.assertRaises(AccessError):
            line.with_user(self.pm).write({"this_period_amount": 1.0})
        with self.assertRaises(AccessError):
            line.with_user(self.pm).unlink()
        with self.assertRaises(AccessError):
            self.env["cs.payment.application.line"].with_user(self.pm).create({
                "application_id": pa.id,
                "description": "Extra line",
                "this_period_amount": 1.0,
            })
        unchanged()
        with self.assertRaises(AccessError):
            pm.action_reset()
        with self.assertRaises(AccessError):
            pm.action_cancel()
        unchanged()
        with self.assertRaises(ValidationError):
            pa.with_user(self.acct).write({
                "period_end": fields.Date.to_date("2026-10-01")})
        unchanged()

        job2 = self._job("PB Approved", 100000.0, 10.0)
        approved = self.env["cs.payment.application"].browse(
            self._wizard(job2, percent=20, period_end="2026-11-02").action_send()[
                "res_id"])
        approved.with_user(self.acct).action_approve()
        self.assertEqual(approved.state, "approved")
        self.assertEqual(approved.completed_to_date, 20000)
        with self.assertRaises(AccessError):
            approved.with_user(self.pm).write({"completed_to_date": 90000.0})
        with self.assertRaises(AccessError):
            approved.with_user(self.pm).action_reset()
        self.assertEqual(approved.state, "approved")
        self.assertEqual(approved.completed_to_date, 20000)
        approved.with_user(self.acct).action_create_invoice()
        self.assertEqual(approved.state, "invoiced")
        self.assertEqual(approved.completed_to_date, 20000)
        self.assertEqual(approved.invoice_id.amount_untaxed, 18000)
        self.assertEqual(approved.invoice_id.state, "draft")
        self.assertFalse(approved.holdback_invoice_id)
        self.assertFalse(approved.invoice_id.is_move_sent)

        submitted = self.env["cs.payment.application"].browse(
            self._wizard(self._job("PB Withdraw", 100000.0, 10.0),
                         percent=10, period_end="2026-11-03").action_send()[
                             "res_id"])
        submitted.with_user(self.pm).action_reset()
        self.assertEqual(submitted.state, "draft")

        admin = self.env["res.users"].with_context(
            no_reset_password=True).create({
                "name": "pb_admin",
                "login": "pb_admin_lock",
                "email": "pb_admin_lock@example.com",
                "group_ids": [(6, 0, [
                    self.env.ref("base.group_user").id,
                    self.env.ref("cs_core.group_cs_admin").id,
                ])],
            })
        # The unlink guard runs first, for every user, while the claim is
        # still invoiced. The refusal is that guard, not the access rule.
        for user in (self.pm, self.acct, admin):
            with self.assertRaises(ValidationError) as refused:
                pa.with_user(user).unlink()
            self.assertIn("cannot be deleted", str(refused.exception))
        self.assertTrue(pa.exists())
        self.assertEqual(invoice.amount_untaxed, 18000)
        pa.with_user(self.acct).write({
            "invoice_id": False, "state": "cancelled"})
        self.assertEqual(pa.state, "cancelled")
        self.assertFalse(pa.invoice_id)
        pa.with_user(admin).unlink()
        self.assertFalse(pa.exists())

    def test_direct_state_write_cannot_skip_the_period_order(self):
        """A draft created before a later claim was billed must not be
        submitted, approved or invoiced by writing state on its own."""
        job = self._job("PB State Order", 100000.0, 10.0)
        early = self.env["cs.payment.application"].with_user(self.pm).create({
            "project_id": job.id,
            "completed_to_date": 10000.0,
            "period_end": fields.Date.to_date("2026-11-01"),
        })
        later = self._pa(job, 30000.0, "11-20", "invoiced")
        self.assertEqual(later.state, "invoiced")
        self.assertEqual(early.state, "draft")

        with self.assertRaises(ValidationError):
            early.with_user(self.pm).write({"state": "submitted"})
        self.assertEqual(early.state, "draft")
        with self.assertRaises(ValidationError):
            early.action_submit()
        self.assertEqual(early.state, "draft")
        with self.assertRaises(AccessError):
            early.with_user(self.pm).write({"state": "approved"})
        with self.assertRaises(ValidationError):
            early.with_user(self.acct).write({"state": "approved"})
        with self.assertRaises(ValidationError):
            early.with_user(self.acct).write({"state": "invoiced"})
        self.assertEqual(early.state, "draft")
        with self.assertRaises(ValidationError):
            early.with_user(self.acct).action_approve()
        self.assertEqual(early.state, "draft")

        # A claim that does sort after the last one can still be submitted
        # and approved by a direct state write.
        nxt = self.env["cs.payment.application"].with_user(self.pm).create({
            "project_id": job.id,
            "completed_to_date": 50000.0,
            "period_end": fields.Date.to_date("2026-12-01"),
        })
        nxt.with_user(self.pm).write({"state": "submitted"})
        self.assertEqual(nxt.state, "submitted")
        nxt.with_user(self.acct).write({"state": "approved"})
        self.assertEqual(nxt.state, "approved")
        self.assertEqual(early.state, "draft")

    def test_pm_cannot_revert_claim_by_touching_the_invoice(self):
        """Invoice rights do not let a project manager cancel, reset, delete,
        edit or credit a claim invoice or its holdback invoice. The claim
        stays invoiced and keeps the link. An ordinary invoice still cancels.
        Accounting can still cancel the claim invoice, which reverts the claim."""
        pm_books = self.env["res.users"].with_context(
            no_reset_password=True).create({
                "name": "pb_pm_books",
                "login": "pb_pm_books",
                "email": "pb_pm_books@example.com",
                "group_ids": [(6, 0, [
                    self.env.ref("base.group_user").id,
                    self.env.ref("cs_core.group_cs_pm").id,
                    self.env.ref("project.group_project_manager").id,
                    self.env.ref("account.group_account_invoice").id,
                ])],
            })
        job = self._job("PB Invoice Lock", 100000.0, 10.0)
        pa = self.env["cs.payment.application"].browse(
            self._send(job, 20, "2026-11-01").id)
        move = pa.invoice_id
        self.assertEqual(pa.state, "invoiced")
        self.assertEqual(move.state, "draft")

        def unchanged(posted=False):
            self.assertEqual(pa.state, "invoiced")
            self.assertEqual(pa.invoice_id, move)
            self.assertEqual(move.state, "posted" if posted else "draft")

        for attempt in (
                lambda: move.with_user(pm_books).write({"ref": "pm edit"}),
                lambda: move.with_user(pm_books).button_cancel(),
                lambda: move.with_user(pm_books).unlink(),
                lambda: move.with_user(pm_books)._reverse_moves()):
            with self.assertRaises(AccessError) as refused:
                attempt()
            self.assertIn("progress claim", str(refused.exception))
            unchanged()

        self._ensure_income_account()
        move.with_user(self.acct).action_post()
        self.assertEqual(move.state, "posted")
        for attempt in (
                lambda: move.with_user(pm_books).button_draft(),
                lambda: move.with_user(pm_books).button_cancel(),
                lambda: move.with_user(pm_books).action_post(),
                lambda: move.with_user(pm_books)._reverse_moves()):
            with self.assertRaises(AccessError) as refused:
                attempt()
            self.assertIn("progress claim", str(refused.exception))
            unchanged(posted=True)
        reversal = self.env["account.move.reversal"].with_context(
            active_model="account.move", active_ids=[move.id]).create({
                "journal_id": move.journal_id.id})
        with self.assertRaises(AccessError) as refused:
            reversal.with_user(pm_books).refund_moves()
        self.assertIn("progress claim", str(refused.exception))
        unchanged(posted=True)
        self.assertFalse(self.env["account.move"].search([
            ("reversed_entry_id", "=", move.id)]))

        self._ensure_income_account()
        product = self.env["cs.payment.application"]._cs_progress_product()
        product.taxes_id = [(5, 0, 0)]
        other = self.env["account.move"].with_user(pm_books).create({
            "move_type": "out_invoice",
            "partner_id": self.client.id,
            "invoice_line_ids": [(0, 0, {
                "product_id": product.id,
                "name": "Not a claim",
                "quantity": 1.0,
                "price_unit": 25.0,
            })],
        })
        other.button_cancel()
        self.assertEqual(other.state, "cancel")
        unchanged(posted=True)

        acct_job = self._job("PB Acct Cancels Invoice", 100000.0, 10.0)
        acct_pa = self.env["cs.payment.application"].browse(
            self._send(acct_job, 20, "2026-11-04").id)
        acct_move = acct_pa.invoice_id
        acct_move.with_user(self.acct).button_cancel()
        self.assertEqual(acct_move.state, "cancel")
        self.assertEqual(acct_pa.state, "approved")
        self.assertFalse(acct_pa.invoice_id)

        hb_job = self._job("PB Holdback Invoice Lock", 100000.0, 10.0)
        hb_pa = self.env["cs.payment.application"].browse(
            self._send(hb_job, 100, "2026-11-05").id)
        holdback = hb_pa.holdback_invoice_id
        self.assertTrue(holdback)
        self.assertTrue(hb_pa.holdback_released)
        self.assertEqual(holdback.state, "draft")
        for attempt in (
                lambda: holdback.with_user(pm_books).button_cancel(),
                lambda: holdback.with_user(pm_books).write({"ref": "pm"}),
                lambda: holdback.with_user(pm_books).unlink()):
            with self.assertRaises(AccessError) as refused:
                attempt()
            self.assertIn("progress claim", str(refused.exception))
        self.assertEqual(hb_pa.state, "invoiced")
        self.assertEqual(hb_pa.holdback_invoice_id, holdback)
        self.assertTrue(hb_pa.holdback_released)
        self.assertEqual(hb_pa.invoice_id.state, "draft")
        holdback.with_user(self.acct).button_cancel()
        self.assertEqual(holdback.state, "cancel")
        self.assertFalse(hb_pa.holdback_invoice_id)
        self.assertFalse(hb_pa.holdback_released)
        self.assertEqual(hb_pa.state, "invoiced")
        self.assertTrue(hb_pa.invoice_id)
