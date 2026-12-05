from odoo import Command
from odoo.tests import TransactionCase, tagged

from ..demo.scenarios import Scenario


@tagged("post_install", "-at_install")
class TestInvoiceEconomics(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        company = cls.env.company
        if not company.chart_template:
            cls.env["account.chart.template"].try_loading("generic_coa", company)
        cls.foreign = (
            cls.env.ref("base.EUR") | cls.env.ref("base.USD") | cls.env.ref("base.GBP")
        ) - company.currency_id
        cls.foreign.write({"active": True})

    def _rate(self, currency, rate, date, *, company=True):
        return self.env["res.currency.rate"].create({
            "currency_id": currency.id, "rate": rate, "name": date,
            "company_id": self.env.company.id if company else False,
        })

    def _tax(self, amount, *, tax_type="percent", included=False):
        return self.env["account.tax"].create({
            "name": f"Test {tax_type} {amount}", "amount_type": tax_type, "amount": amount,
            "type_tax_use": "purchase", "company_id": self.env.company.id,
            "price_include_override": "tax_included" if included else "tax_excluded",
        })

    def _codes(self, audit):
        return [finding["code"] for row in audit.line_ids for finding in row.snapshot["findings"]]

    def _tax_row(self, audit):
        return audit.line_ids.filtered(lambda line: "tax_repartitions" in line.snapshot)

    def test_currency_conversion_uses_invoice_date_and_company_rate(self):
        target = self.foreign[0]
        used = self._rate(target, 1.2, "2024-01-01")
        self._rate(target, 7, "2024-01-10", company=False)
        self._rate(target, 2, "2024-02-01")
        scenario = Scenario(self.env)
        scenario.receive(10)
        invoice = scenario.bill(4, currency=target, date="2024-01-15", price=12)
        audit = scenario.audit(invoice)
        self.assertEqual(audit.state, "conform", self._codes(audit))
        conversion = audit.line_ids.snapshot["bills"][0]["conversion"]
        self.assertEqual(conversion["rates"][0]["id"], used.id)
        self.assertEqual(conversion["date"], "2024-01-15")
        self.assertAlmostEqual(float(conversion["factor"]), 1.2)

    def test_cross_rates_and_missing_historical_rate(self):
        source, target = self.foreign[:2]
        self._rate(source, 0.8, "2024-01-01")
        self._rate(target, 1.2, "2024-02-01")
        scenario = Scenario(self.env, currency=source)
        scenario.receive(10)
        invoice = scenario.bill(4, currency=target, date="2024-01-15", price=15)
        pending = scenario.audit(invoice)
        self.assertEqual(pending.state, "review")
        self.assertIn("missing_exchange_rate", self._codes(pending))
        self.assertEqual(pending.line_ids.billed, 4)
        self._rate(target, 1.2, "2024-01-01")
        valid = scenario.audit(invoice)
        self.assertEqual(valid.state, "conform", self._codes(valid))
        self.assertAlmostEqual(float(valid.line_ids.snapshot["bills"][0]["conversion"]["factor"]), 1.5)

    def test_cross_currency_rounds_extended_net_amount(self):
        target = self.foreign[0]
        self._rate(target, 1.037, "2024-01-01")
        scenario = Scenario(self.env)
        scenario.receive(10)
        invoice = scenario.bill(1, currency=target, date="2024-01-15", price=9.33, discount=0)
        audit = scenario.audit(invoice)
        self.assertEqual(audit.state, "conform", self._codes(audit))

    def test_included_percentage_and_excluded_fixed_rounding(self):
        scenario = Scenario(self.env)
        scenario.receive(10)
        taxes = self._tax(21, included=True) | self._tax(0.35, tax_type="fixed")
        scenario.line.taxes_id = taxes
        scenario.line.price_unit = 10.19
        invoice = scenario.bill(3.25, price=10.19, taxes=taxes)
        audit = scenario.audit(invoice)
        self.assertEqual(audit.state, "conform", self._codes(audit))
        persisted = self._tax_row(audit).snapshot["tax_repartitions"]
        self.assertEqual(len(persisted), 2)
        self.assertAlmostEqual(sum(float(row["expected"]) for row in persisted), invoice.amount_tax)

    def test_fiscal_position_remaps_source_taxes_instead_of_already_mapped_ids(self):
        scenario = Scenario(self.env)
        scenario.receive(10)
        default, order_tax, invoice_tax = self._tax(21) | self._tax(10) | self._tax(4)
        scenario.product.supplier_taxes_id = default
        positions = self.env["account.fiscal.position"]
        order_position = positions.create({
            "name": "Order map", "tax_ids": [Command.create({
                "tax_src_id": default.id, "tax_dest_id": order_tax.id,
            })],
        })
        bill_position = positions.create({
            "name": "Invoice map", "tax_ids": [Command.create({
                "tax_src_id": default.id, "tax_dest_id": invoice_tax.id,
            })],
        })
        scenario.order.fiscal_position_id = order_position
        scenario.line.taxes_id = order_tax
        good = scenario.bill(2, taxes=invoice_tax, position=bill_position)
        self.assertEqual(scenario.audit(good).state, "conform")
        bad = scenario.bill(2, taxes=order_tax, position=bill_position)
        audit = scenario.audit(bad)
        self.assertIn("tax_configuration", self._codes(audit))
        self.assertIn("tax_amount", self._codes(audit))
        self.assertEqual(audit.state, "exception")
        scenario.line.taxes_id = default
        self.assertIn("uncertain_fiscal_position", self._codes(scenario.audit(good)))

    def test_global_rounding_and_tax_credit(self):
        self.env.company.tax_calculation_rounding_method = "round_globally"
        scenario = Scenario(self.env)
        scenario.receive(10)
        tax = self._tax(21, included=True)
        scenario.line.write({"taxes_id": [Command.set(tax.ids)], "price_unit": 21.53, "discount": 0})
        bill = self.env["account.move"].create({
            "move_type": "in_invoice", "partner_id": scenario.partner.id, "invoice_date": "2024-01-15",
            "invoice_line_ids": [Command.create({
                "product_id": scenario.product.id, "purchase_line_id": scenario.line.id,
                "quantity": 1, "price_unit": 21.53, "tax_ids": [Command.set(tax.ids)],
            }) for _ in range(2)],
        })
        bill.action_post()
        self.assertAlmostEqual(bill.amount_tax, 7.47)
        credit = scenario.bill(1, refund=True, price=21.53, discount=0, taxes=tax, reversal=bill)
        audit = scenario.audit(credit)
        self.assertEqual(audit.state, "conform", self._codes(audit))
        self.assertEqual(len(self._tax_row(audit)), 2)

    def test_expected_vs_manually_adjusted_tax_and_tolerance(self):
        scenario = Scenario(self.env)
        scenario.receive(10)
        tax = self._tax(10)
        scenario.line.taxes_id = tax
        invoice = scenario.bill(2, taxes=tax)
        invoice.button_draft()
        totals = invoice.tax_totals
        totals["subtotals"][0]["tax_groups"][0]["tax_amount_currency"] += 0.02
        invoice.tax_totals = totals
        invoice.action_post()
        self.assertAlmostEqual(invoice.amount_tax, 1.82)
        audit = scenario.audit(invoice)
        self.assertIn("tax_amount", self._codes(audit))
        self.assertEqual(scenario.audit(invoice, tax_tolerance=0.02).state, "conform")
        self.assertEqual(scenario.audit(invoice, tax_tolerance_percent=2).state, "conform")

    def test_foreign_invoice_with_fixed_tax_as_ordinary_auditor(self):
        target = self.foreign[0]
        self._rate(target, 1.2, "2024-01-01")
        scenario = Scenario(self.env)
        scenario.receive(10)
        taxes = self._tax(21) | self._tax(0.35, tax_type="fixed")
        scenario.line.taxes_id = taxes
        invoice = scenario.bill(3, currency=target, date="2024-01-15", price=12, taxes=taxes)
        groups = [
            self.env.ref(xml_id).id for xml_id in (
                "base.group_user", "account.group_account_invoice", "purchase.group_purchase_user",
                "stock.group_stock_user", "odoo_invoice_matcher.group_auditor",
            )
        ]
        auditor = self.env["res.users"].with_context(no_reset_password=True).create({
            "name": "Fiscal auditor", "login": "matcher-fiscal-auditor", "groups_id": [Command.set(groups)],
        })
        audit = self.env["invoice.matcher.audit"].with_user(auditor).create({
            "name": "Tax and FX with auditor permissions", "bill_id": invoice.id,
        })
        audit.action_run()
        self.assertEqual(audit.state, "conform", self._codes(audit))
        self.assertEqual(len(self._tax_row(audit).snapshot["tax_repartitions"]), 2)

    def test_unallocated_line_blocks_document_tax_conformity(self):
        scenario = Scenario(self.env)
        scenario.receive(10)
        tax = self._tax(21)
        scenario.line.taxes_id = tax
        invoice = scenario.bill(1, taxes=tax)
        invoice.button_draft()
        invoice.write({"invoice_line_ids": [Command.create({
            "product_id": scenario.product.id, "quantity": 1, "price_unit": 1,
            "tax_ids": [Command.set(tax.ids)],
        })]})
        invoice.action_post()
        audit = scenario.audit(invoice)
        self.assertEqual(audit.state, "review")
        self.assertIn("incomplete_tax_allocation", self._codes(audit))

    def test_future_company_currency_rate_is_not_used(self):
        target = self.foreign[0]
        self._rate(target, 1.2, "2024-01-01")
        self._rate(self.env.company.currency_id, 0.8, "2024-02-01")
        scenario = Scenario(self.env)
        scenario.receive(10)
        invoice = scenario.bill(1, currency=target, date="2024-01-15", price=15)
        audit = scenario.audit(invoice)
        self.assertEqual(audit.state, "review", self._codes(audit))
        self.assertIn("missing_exchange_rate", self._codes(audit))

    def test_hidden_company_rate_does_not_fall_back_to_visible_global_rate(self):
        target = self.foreign[0]
        hidden = self._rate(target, 1.2, "2024-01-01")
        self._rate(target, 1.0, "2024-01-02", company=False)
        scenario = Scenario(self.env)
        scenario.receive(10)
        invoice = scenario.bill(1, currency=target, date="2024-01-15", price=10)
        groups = [self.env.ref(xml).id for xml in (
            "base.group_user", "account.group_account_invoice", "purchase.group_purchase_user",
            "stock.group_stock_user", "odoo_invoice_matcher.group_auditor",
        )]
        auditor = self.env["res.users"].with_context(no_reset_password=True).create({
            "name": "Restricted rate auditor", "login": "restricted-rate-auditor",
            "groups_id": [Command.set(groups)],
        })
        self.env["ir.rule"].create({
            "name": "Hide the authoritative company rate",
            "model_id": self.env["ir.model"]._get_id("res.currency.rate"),
            "domain_force": "[('id', '!=', %s)]" % hidden.id,
        })
        audit = self.env["invoice.matcher.audit"].with_user(auditor).create({
            "name": "Restricted currency evidence", "bill_id": invoice.id,
        })
        audit.action_run()
        self.assertEqual(audit.state, "review", self._codes(audit))
        self.assertIn("restricted_exchange_rate", self._codes(audit))
        conversion = audit.line_ids.snapshot["bills"][0]["conversion"]
        self.assertEqual(conversion["rates"], [])
