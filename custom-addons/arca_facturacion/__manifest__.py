{
    "name": "ARCA – Facturación Electrónica",
    "version": "19.0.1.1.0",
    "category": "Accounting/Localizations",
    "license": "LGPL-3",
    "author": "Community",
    "depends": ["point_of_sale", "sale_management", "contacts"],
    "external_dependencies": {"python": ["cryptography", "lxml", "requests", "qrcode"]},
    "data": [
        "security/groups.xml",
        "security/ir.model.access.csv",
        "security/rules.xml",
        "data/cron.xml",
        "views/arca_views.xml",
        "views/resumen_views.xml",
        "views/order_views.xml",
        "views/settings_views.xml",
        "report/comprobante_report.xml",
        "wizard/facturar_masivo_views.xml",
    ],
    "assets": {
        "point_of_sale._assets_pos": [
            "arca_facturacion/static/src/**/*",
        ],
        "web.assets_tests": [
            "arca_facturacion/static/tests/tours/**/*",
        ],
    },
    "installable": True,
    "application": True,
}
