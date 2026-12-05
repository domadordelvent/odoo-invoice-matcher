"""Execute through Odoo shell against matcher_demo."""
import os

from odoo import Command
from odoo.addons.odoo_invoice_matcher.demo.scenarios import Scenario

if env.cr.dbname != "matcher_demo":
    raise RuntimeError("Demo seed is only for matcher_demo")

admin = env.ref("base.user_admin")
group = env.ref("odoo_invoice_matcher.group_auditor")
admin.write({"groups_id": [Command.link(group.id)]})
if password := os.environ.get("MATCHER_DEMO_PASSWORD"):
    admin.password = password
if not env["invoice.matcher.audit"].search_count([("name", "=", "Demo — partial receipt")]):
    if not env.company.chart_template:
        env["account.chart.template"].try_loading("generic_coa", env.company)
    scenario = Scenario(env)
    receipt = scenario.receive(6)
    first = scenario.bill(4)
    scenario.audit(first, "Demo — partial receipt")
    second = scenario.bill(2, price=11)
    scenario.audit(second, "Demo — price difference")
    scenario.return_goods(receipt, 2)
    scenario.audit(second, "Demo — physical return")
    credit = scenario.bill(2, refund=True)
    scenario.audit(credit, "Demo — credited return")
    scenario.audit(scenario.bill(1, linked=False), "Demo — no purchase order")
if not env["invoice.matcher.audit"].search_count([("name", "=", "Demo — quantity restored by credit")]):
    scenario = Scenario(env)
    receipt = scenario.receive(10)
    invoice = scenario.bill(10)
    scenario.return_goods(receipt, 2)
    scenario.audit(invoice, "Demo — returned units awaiting credit")
    credit = scenario.bill(2, refund=True)
    scenario.audit(credit, "Demo — quantity restored by credit")
if not env["invoice.matcher.audit"].search_count([("name", "=", "Demo 2 — historical currency and fixed tax")]):
    currencies = env["res.currency"].create([
        {"name": "XFA", "full_name": "Fictitious currency A", "symbol": "XFA"},
        {"name": "XFB", "full_name": "Fictitious currency B", "symbol": "XFB"},
    ])
    foreign, without_rate = currencies
    env["res.currency.rate"].create({
        "currency_id": foreign.id, "company_id": env.company.id,
        "rate": 1.2, "name": "2024-01-01",
    })
    fixed, included = env["account.tax"].create([
        {"name": "Demo fixed levy", "amount_type": "fixed", "amount": 0.35,
         "type_tax_use": "purchase", "price_include_override": "tax_excluded"},
        {"name": "Demo included tax", "amount_type": "percent", "amount": 21,
         "type_tax_use": "purchase", "price_include_override": "tax_included"},
    ])
    scenario = Scenario(env)
    scenario.receive(10)
    scenario.line.taxes_id = fixed
    invoice = scenario.bill(4, currency=foreign, date="2024-01-15", price=12, taxes=fixed)
    scenario.audit(invoice, "Demo 2 — historical currency and fixed tax")
    invoice = scenario.bill(2, currency=without_rate, date="2024-01-15", price=10, taxes=fixed)
    scenario.audit(invoice, "Demo 2 — missing historical exchange rate")

    scenario = Scenario(env)
    scenario.receive(10)
    scenario.line.taxes_id = included
    invoice = scenario.bill(3.25, taxes=included)
    scenario.audit(invoice, "Demo 2 — included tax")
    wrong = scenario.bill(1, taxes=fixed)
    scenario.audit(wrong, "Demo 2 — tax discrepancy")
schedule_model = env["invoice.matcher.schedule"]
schedule = schedule_model.search([("name", "=", "Demo 3 — automatic audit")], limit=1)
if not schedule:
    groups = [env.ref(xml_id).id for xml_id in (
        "base.group_user", "account.group_account_invoice", "purchase.group_purchase_user",
        "stock.group_stock_user", "odoo_invoice_matcher.group_auditor",
    )]
    service = env["res.users"].with_context(no_reset_password=True).create({
        "name": "Fictitious audit service", "login": "matcher-demo-service",
        "email": "matcher-service@example.invalid", "groups_id": [Command.set(groups)],
        "company_id": env.company.id, "company_ids": [Command.set(env.company.ids)],
    })
    policy_model = env["invoice.matcher.policy"]
    policy = policy_model.search([("company_id", "=", env.company.id)], limit=1) or policy_model.create({
        "company_id": env.company.id,
    })
    scenario = Scenario(env)
    scenario.receive(10)
    scenario.bill(4, price=11)
    schedule = schedule_model.create({
        "name": "Demo 3 — automatic audit", "enabled": True,
        "company_id": env.company.id, "policy_id": policy.id, "user_id": service.id,
        "partner_ids": [Command.set(scenario.partner.ids)],
        "responsible_ids": [Command.set(admin.ids)], "rolling_days": 30,
        "interval_number": 1, "interval_unit": "days",
    })
    for _iteration in range(2):
        schedule.action_queue()
        schedule._process_batch(env.company.id)
        schedule.run_ids[:1]._deliver_notification()
    # Resolve the fictitious finding without changing its source documents.
    policy.price_tolerance = 1
    schedule.action_queue()
    schedule._process_batch(env.company.id)
    schedule.run_ids[:1]._deliver_notification()
env.cr.commit()
