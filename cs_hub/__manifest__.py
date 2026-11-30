{
    "name": "Construction Project Hub",
    "summary": "Project-centric navigation: a project home and all construction records inside the project form",
    "version": "19.0.0.6.2",
    "author": "Construction Suite",
    "license": "OPL-1",
    "category": "Construction",
    "depends": ["cs_controls", "cs_field", "cs_hse", "cs_schedule", "cs_commercial"],
    "data": [
        "views/project_hub_views.xml",
        "views/cs_hub_menus.xml",
    ],
    "assets": {
        "web.assets_backend": [
            "cs_hub/static/src/project_home.scss",
        ],
    },
    "installable": True,
}
