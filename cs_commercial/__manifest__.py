{
    "name": "Construction Commercial & Resources",
    "summary": "Project budgets, restricted labour rates, worker certifications",
    "version": "19.0.0.12.0",
    "author": "Construction Suite",
    "license": "OPL-1",
    "category": "Construction",
    "depends": ["cs_controls", "analytic", "purchase"],
    "data": [
        "security/ir.model.access.csv",
        "security/cs_company_rules.xml",
        "security/cs_child_rules.xml",
        "views/cs_commercial_views.xml",
        "views/cs_payment_views.xml",
        "views/cs_purchase_views.xml",
        "report/cs_payment_report.xml",
        "wizard/progress_claim_wizard_views.xml",
    ],
    "assets": {
        "web.assets_backend": [
            "cs_commercial/static/src/progress_claim.scss",
        ],
    },
    "installable": True,
    "application": False,
}
