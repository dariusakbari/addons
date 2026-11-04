from odoo.tests import TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestDigestEscaping(TransactionCase):
    """QA M1: user-typed text in the digest is HTML-escaped."""

    def test_user_text_is_escaped(self):
        evil = '<a href="http://evil.example">x</a><img src="http://t.example/p.gif">'
        user = self.env["res.users"].create({
            "name": "PM <b>bold</b>", "login": "digest_escape_pm"})
        html = str(self.env["cs.weekly.digest"]._digest_html(
            user, [("RFIs <i>overdue</i>", 1, ["RFI-1 — %s" % evil])],
            self.env["project.project"]))
        self.assertNotIn("<a href", html)
        self.assertNotIn("<img", html)
        self.assertNotIn("<b>bold</b>", html)
        self.assertNotIn("<i>overdue</i>", html)
        self.assertIn("&lt;a href=", html)
        self.assertIn("&lt;b&gt;bold&lt;/b&gt;", html)
        # the digest's own markup is still real HTML
        self.assertIn("<li style=", html)
        self.assertIn("<h3 style=", html)
