{
    "name": "Invoice Matcher",
    "version": "18.0.3.0.1",
    "license": "LGPL-3",
    "depends": ["purchase_stock", "account", "mail"],
    "data": [
        "security/security.xml",
        "security/ir.model.access.csv",
        "views/audit.xml",
        "views/automation.xml",
        "data/cron.xml",
    ],
    "application": True,
}
