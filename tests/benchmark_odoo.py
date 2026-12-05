"""Run in Odoo shell on the disposable matcher_clean database after installation."""
import json
from datetime import timedelta
from time import perf_counter

from odoo import Command, fields
from odoo.addons.odoo_invoice_matcher.demo.scenarios import Scenario

if env.cr.dbname not in ("matcher_clean", "matcher_load"):
    raise RuntimeError("The benchmark requires a dedicated matcher_clean or matcher_load database")

setup_started = perf_counter()
company = env.company
label = "Matcher load test supplier"
partner = env["res.partner"].search([("name", "=", label)], limit=1)
dates = [fields.Date.today() - timedelta(days=offset) for offset in (2, 1, 0)]
bill_model = env["account.move"]
if not partner:
    # Accounting fixture setup can repeatedly compile Odoo's payment-state
    # query. Keep this setting local to the fixture transaction.
    env.cr.execute("SET LOCAL jit = off")
    partner = env["res.partner"].create({"name": label})
    scenario = Scenario(env, partner=partner)
    tax = env["account.tax"].create({
        "name": "Matcher load test VAT", "amount_type": "percent", "amount": 21,
        "type_tax_use": "purchase", "price_include_override": "tax_excluded",
    })
    foreign = env["res.currency"].create({
        "name": "XBW", "symbol": "XBW", "full_name": "Load test currency",
    })
    env["res.currency.rate"].create({
        "currency_id": foreign.id, "company_id": company.id, "rate": 1.2, "name": dates[0],
    })
    scenario.line.taxes_id = tax
    copy = scenario.line.copy_data({"order_id": scenario.order.id})[0]
    env["purchase.order.line"].create([dict(copy) for _ in range(99)])
    lines = scenario.order.order_line.sorted("id")
    moves = lines.move_ids
    moves.write({"quantity": 10, "picked": True})
    moves._action_done()
    values = []
    for index, line in enumerate(lines):
        date = dates[0 if index < 10 else 1 if index < 50 else 2]
        for offset in range(10):
            fx = offset % 4 == 0
            values.append({
                "move_type": "in_invoice", "partner_id": partner.id, "invoice_date": date,
                "ref": f"LOAD-{index:03d}-{offset}",
                "currency_id": (foreign if fx else company.currency_id).id,
                "invoice_line_ids": [Command.create({
                    "product_id": scenario.product.id, "purchase_line_id": line.id,
                    "quantity": 1, "price_unit": 12 if fx else 10, "discount": 10,
                    "tax_ids": [Command.set(tax.ids)],
                })],
            })
    for offset in range(0, len(values), 50):
        bill_model.create(values[offset:offset + 50]).action_post()
        if (offset + 50) % 100 == 0:
            print(json.dumps({"fixture_posted": offset + 50}), flush=True)
    groups = [env.ref(xmlid).id for xmlid in (
        "base.group_user", "account.group_account_invoice", "purchase.group_purchase_user",
        "stock.group_stock_user", "odoo_invoice_matcher.group_auditor",
    )]
    env["res.users"].with_context(no_reset_password=True).create({
        "name": "Matcher load test service", "login": "matcher-benchmark-service",
        "groups_id": [Command.set(groups)], "company_id": company.id,
        "company_ids": [Command.set(company.ids)],
    })
    env.cr.commit()

service = env["res.users"].search([("login", "=", "matcher-benchmark-service")], limit=1)
policy_model = env["invoice.matcher.policy"]
policy = policy_model.search([("company_id", "=", company.id)], limit=1) or policy_model.create({
    "company_id": company.id,
})
bill_domain = [("partner_id", "=", partner.id), ("state", "=", "posted")]
fixture = bill_model.search(bill_domain)
assert len(fixture) == 1000
dates = sorted(set(fixture.mapped("invoice_date")))
assert len(dates) == 3


def source_signature():
    # A stable signature over the invoice writes and amounts in the selected fixture.
    env.cr.execute("""
        SELECT md5(string_agg(concat_ws('|', id, write_date, state, amount_total), ',' ORDER BY id))
          FROM account_move WHERE partner_id = %s AND state = 'posted'
    """, [partner.id])
    return env.cr.fetchone()[0]

print(json.dumps({"fixture_seconds": round(perf_counter() - setup_started, 3)}), flush=True)
signature = source_signature()
for count, date_to in zip((100, 500, 1000), dates):
    schedule = env["invoice.matcher.schedule"].create({
        "name": f"Matcher load test {count}", "enabled": True, "company_id": company.id,
        "policy_id": policy.id, "user_id": service.id, "period": "fixed",
        "date_from": dates[0], "date_to": date_to, "batch_size": 50,
        "partner_ids": [Command.set(partner.ids)],
    })
    env.cr.commit()
    queries_before = env.cr.sql_log_count
    started, batches = perf_counter(), 0
    while True:
        schedule.action_queue()
        assert schedule._process_batch(company.id)
        env.cr.commit()
        env.invalidate_all(flush=False)
        batches += 1
        run = env["invoice.matcher.run"].search([("schedule_id", "=", schedule.id)], limit=1)
        if run.state != "running":
            break
        assert batches <= (count // 50)
    assert (run.count_audited, run.count_conform, run.count_with_issues, run.count_error) == (count, count, 0, 0)
    assert run.audit_ids and len(run.audit_ids) == count
    assert source_signature() == signature
    print(json.dumps({
        "bills": count, "batches": batches, "seconds": round(perf_counter() - started, 3),
        "queries": env.cr.sql_log_count - queries_before, "source_unchanged": True,
    }), flush=True)
    schedule.enabled = False
    env.cr.commit()
