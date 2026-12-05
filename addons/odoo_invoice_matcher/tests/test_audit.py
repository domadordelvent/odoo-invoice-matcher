import logging
from time import perf_counter

from odoo import Command, fields
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import TransactionCase, tagged

from ..demo.scenarios import Scenario

_logger = logging.getLogger(__name__)


@tagged("post_install", "-at_install")
class TestInvoiceMatcher(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        company = cls.env.company
        if not company.chart_template:
            cls.env["account.chart.template"].try_loading("generic_coa", company)
        cls.scenario = Scenario(cls.env)
        cls.audit_model = cls.env["invoice.matcher.audit"]
        cls.result_model = cls.env["invoice.matcher.line"]
        cls.other_company = cls.env["res.company"].create({"name": "Fictitious Other Company"})
        cls.auditor = cls._make_user("matcher_auditor", with_audit=True)
        cls.regular_user = cls._make_user("matcher_regular", with_audit=False)

    @classmethod
    def _make_user(cls, login, *, with_audit):
        groups = [
            cls.env.ref("base.group_user").id,
            cls.env.ref("account.group_account_invoice").id,
            cls.env.ref("purchase.group_purchase_user").id,
            cls.env.ref("stock.group_stock_user").id,
        ]
        if with_audit:
            groups.append(cls.env.ref("odoo_invoice_matcher.group_auditor").id)
        return cls.env["res.users"].with_context(no_reset_password=True).create({
            "name": login, "login": login, "groups_id": [Command.set(groups)],
            "company_id": cls.env.company.id,
            "company_ids": [Command.set([cls.env.company.id, cls.other_company.id])],
        })

    def test_partial_full_and_accumulated(self):
        scenario = self.scenario
        scenario.receive(6)
        first = scenario.bill(4)
        audit = scenario.audit(first)
        self.assertEqual(audit.state, "conform")
        self.assertEqual(audit.line_ids.received, 6)
        self.assertEqual(audit.line_ids.billed, 4)
        second = scenario.bill(3)
        exception = scenario.audit(second)
        self.assertEqual(exception.state, "exception")
        self.assertEqual(exception.line_ids.snapshot["findings"][0]["code"], "over_received")
        scenario.receive(4)
        third = scenario.bill(3)
        complete = scenario.audit(third)
        self.assertEqual(complete.state, "conform")
        self.assertEqual(complete.line_ids.billed, 10)
        self.assertEqual(audit.line_ids.received, 6)

    def test_physical_return_and_credit(self):
        scenario = self.scenario
        original = scenario.receive(10)
        bill = scenario.bill(10)
        scenario.return_goods(original, 2)
        result = scenario.audit(bill)
        self.assertEqual(result.line_ids.received, 8)
        self.assertEqual(result.line_ids.odoo_billable, 0)
        self.assertEqual(result.state, "exception")
        credit = scenario.bill(2, refund=True)
        corrected = scenario.audit(credit)
        self.assertEqual(corrected.state, "conform")
        self.assertEqual(corrected.line_ids.billed, 8)

    def test_net_discount_and_tolerance(self):
        scenario = self.scenario
        scenario.receive(10)
        same_net = scenario.bill(2, price=9, discount=0)
        self.assertEqual(scenario.audit(same_net).state, "conform")
        different_net = scenario.bill(2, price=10, discount=5)
        audit = scenario.audit(different_net)
        self.assertEqual(audit.state, "exception")
        self.assertIn("net_price", [finding["code"] for finding in audit.line_ids.snapshot["findings"]])
        self.assertEqual(scenario.audit(different_net, price_tolerance=0.5).state, "conform")

    def test_missing_link_and_unsupported(self):
        scenario = self.scenario
        bill = scenario.bill(2, linked=False)
        audit = scenario.audit(bill)
        self.assertEqual(audit.state, "review")
        self.assertEqual(audit.line_ids.snapshot["findings"][0]["code"], "missing_purchase_line")
        tax = self.env["account.tax"].create({
            "name": "Fictitious division tax", "amount_type": "division", "amount": 1,
            "type_tax_use": "purchase",
        })
        scenario.line.taxes_id = tax
        linked = scenario.bill(1)
        audit = scenario.audit(linked)
        self.assertEqual(audit.state, "review")
        self.assertIn("unsupported_taxes", self._finding_codes(audit))

    def test_active_company_and_permissions(self):
        scenario = self.scenario
        bill = scenario.bill(2, linked=False)
        audit = self.audit_model.with_user(self.auditor).create({"name": "Auditor", "bill_id": bill.id})
        audit.action_run()
        self.assertEqual(audit.state, "review")
        self.assertTrue(audit.line_ids.read(["snapshot"]))
        hidden_context = {"allowed_company_ids": [self.other_company.id]}
        self.assertFalse(audit.with_context(**hidden_context).search([("id", "=", audit.id)]))
        with self.assertRaises(AccessError):
            audit.with_context(**hidden_context).read(["name"])
        with self.assertRaises(AccessError):
            audit.line_ids.with_context(**hidden_context).read(["snapshot"])
        with self.assertRaises(AccessError):
            self.audit_model.with_user(self.regular_user).search([])
        with self.assertRaises(AccessError):
            audit.line_ids.write({"summary": "Forged"})
        with self.assertRaises(AccessError):
            audit.write({"state": "conform"})
        with self.assertRaises(ValidationError):
            audit.action_run()
        with self.assertRaises(UserError):
            with self.env.cr.savepoint():
                self.audit_model.with_user(self.auditor).with_context(
                    allowed_company_ids=[self.env.company.id, self.other_company.id],
                ).create({
                    "name": "Invalid company",
                    "company_id": self.other_company.id,
                    "bill_id": bill.id,
                })

    def test_ambiguous_credit_requires_review(self):
        scenario = self.scenario
        scenario.receive(10)
        scenario.bill(4)
        credit = scenario.bill(1, refund=True, price=5)
        audit = scenario.audit(credit)
        self.assertEqual(audit.state, "review")
        self.assertEqual(audit.line_ids.snapshot["findings"][0]["code"], "ambiguous_credit")

    def test_hidden_linked_invoice_cannot_be_ignored(self):
        scenario = self.scenario
        scenario.receive(6)
        visible = scenario.bill(4)
        hidden = scenario.bill(3)
        self.env["ir.rule"].create({
            "name": "Hide a linked invoice line",
            "model_id": self.env["ir.model"]._get_id("account.move.line"),
            "domain_force": "[('id', 'not in', %s)]" % hidden.invoice_line_ids.ids,
        })
        audit = self.audit_model.with_user(self.auditor).create({
            "name": "Incomplete evidence", "bill_id": visible.id,
        })
        with self.assertRaises(AccessError):
            audit.action_run()
        self.assertEqual(audit.state, "draft")
        self.assertFalse(audit.line_ids)

    def test_bill_remains_editable_after_audit(self):
        bill = self.scenario.bill(1, linked=False)
        audit = self.scenario.audit(bill)
        bill.button_draft()
        self.assertEqual(bill.state, "draft")
        bill.action_post()
        self.assertEqual(bill.state, "posted")
        self.assertEqual(audit.state, "review")
        action_context = dict(
            self.env.context, active_model="account.move", active_id=bill.id, active_ids=bill.ids,
        )
        payment_register = self.env["account.payment.register"].with_context(action_context).create({})
        payments = payment_register._create_payments()
        self.assertTrue(payments)
        self.assertTrue(bill.currency_id.is_zero(bill.amount_residual))

    def test_multiple_partial_receipts_returns_and_credits(self):
        scenario = self.scenario
        first = scenario.receive(6)
        second = scenario.receive(4)
        one = scenario.return_goods(first, 1)
        two = scenario.return_goods(second, 2)
        two.to_refund = True
        one.purchase_line_id = False
        scenario.bill(4)
        invoice = scenario.bill(5)
        first_credit = scenario.bill(1, refund=True)
        excess = scenario.audit(first_credit)
        self.assertEqual(excess.state, "exception")
        self.assertEqual((excess.line_ids.received, excess.line_ids.billed), (7, 8))
        self.assertEqual(excess.line_ids.odoo_billable, 0)
        final_credit = scenario.bill(1, refund=True, reversal=invoice)
        matching = scenario.audit(final_credit)
        self.assertEqual(matching.state, "conform")
        self.assertEqual((matching.line_ids.received, matching.line_ids.billed), (7, 7))

    def test_unlinked_posted_reversal_requires_review_of_original(self):
        scenario = self.scenario
        scenario.receive(6)
        invoice = scenario.bill(4)
        scenario.bill(1, refund=True, linked=False, reversal=invoice)
        audit = scenario.audit(invoice)
        self.assertEqual(audit.state, "review")
        self.assertIn("unlinked_reversal", self._finding_codes(audit))

    def test_draft_and_cancelled_documents_excluded(self):
        scenario = self.scenario
        scenario.receive(6)
        invoice = scenario.bill(4)
        draft = scenario.bill(4)
        draft.button_draft()
        cancelled = scenario.bill(4)
        cancelled.button_draft()
        cancelled.button_cancel()
        audit = scenario.audit(invoice)
        self.assertEqual(audit.state, "conform")
        self.assertEqual(audit.line_ids.billed, 4)
        self.assertEqual(audit.line_ids.odoo_billable, -2)

    def test_dozen_to_units_with_zero_tolerance(self):
        scenario = self.scenario
        dozen = self.env.ref("uom.product_uom_dozen")
        scenario.line.product_qty = 12
        scenario.receive(12)
        invoice = scenario.bill(1, uom=dozen, price=120)
        audit = scenario.audit(invoice)
        self.assertEqual(audit.state, "conform")
        self.assertEqual((audit.line_ids.billed, audit.line_ids.received), (12, 12))

    def test_possible_duplicates_inside_available_quantity(self):
        scenario = self.scenario
        scenario.receive(10)
        invoice = scenario.bill(1, ref="SHIP/2026-001")
        duplicate = scenario.bill(1, linked=False, ref="SHIP/2026-001", price=11)
        audit = scenario.audit(invoice)
        self.assertEqual(audit.state, "review")
        candidate = audit.line_ids.filtered(lambda line: line.status == "review")
        self.assertEqual(candidate.snapshot["possible_duplicate_ids"], duplicate.ids)
        self.assertEqual(self._finding_codes(audit), ["possible_duplicate"])
        duplicate.button_draft()
        self.assertEqual(scenario.audit(invoice).state, "conform")

    def test_duplicate_reference_scoped_to_supplier_and_document_type(self):
        scenario = self.scenario
        scenario.receive(10)
        invoice = scenario.bill(4, ref="SHARED")
        scenario.bill(1, refund=True, ref="SHARED")
        different_supplier = Scenario(self.env)
        different_supplier.bill(1, ref="SHARED")
        self.assertEqual(scenario.audit(invoice).state, "conform")

    def test_identical_reference_in_another_active_company_is_not_a_duplicate(self):
        scenario = self.scenario
        scenario.receive(6)
        invoice = scenario.bill(4, ref="SHARED-COMPANY")
        other = self.env["account.move"].with_company(self.other_company).env
        other["account.chart.template"].try_loading("generic_coa", self.other_company)
        other_scenario = Scenario(other, partner=scenario.partner.with_env(other))
        other_scenario.receive(6)
        other_invoice = other_scenario.bill(4, ref="SHARED-COMPANY")
        active = self.audit_model.with_user(self.auditor).with_context(
            allowed_company_ids=[self.env.company.id, self.other_company.id],
        )
        for bill in (invoice, other_invoice):
            audit = active.create({
                "name": bill.display_name, "company_id": bill.company_id.id, "bill_id": bill.id,
            })
            audit.action_run()
            self.assertEqual(audit.state, "conform", self._finding_codes(audit))
            self.assertEqual(audit.line_ids.company_id, bill.company_id)

    def test_audit_leaves_source_fields_and_delete_flow_intact(self):
        scenario = self.scenario
        scenario.receive(6)
        bill = scenario.bill(4)

        def snapshot():
            return (
                bill.read(["state", "write_date", "amount_total"]),
                bill.line_ids.read(["write_date", "quantity", "price_unit"]),
                scenario.order.read(["state", "write_date"]),
                scenario.line.read(["write_date", "product_qty", "price_unit"]),
                scenario.line.move_ids.read(["state", "write_date", "quantity"]),
            )
        before = snapshot()
        audit = scenario.audit(bill)
        self.assertEqual(snapshot(), before)
        bill.button_draft()
        bill.with_context(force_delete=True).unlink()
        audit.invalidate_recordset(["bill_id"])
        self.assertFalse(audit.bill_id)
        self.assertEqual(audit.line_ids.snapshot["bill_id"], bill.id)

    def test_large_audit_batches_evidence_reads(self):
        scenario = self.scenario
        count = 120
        copied_values = scenario.line.copy_data({"order_id": scenario.order.id})[0]
        self.env["purchase.order.line"].create([dict(copied_values) for _ in range(count - 1)])
        lines = scenario.order.order_line
        for quantity in (6, 4):
            moves = lines.move_ids.filtered(lambda move: move.state not in ("done", "cancel"))
            self.assertEqual(len(moves), count)
            moves.write({"quantity": quantity, "picked": True})
            moves._action_done()
        documents = self.env["account.move"]
        for index in range(4):
            document = documents.create({
                "move_type": "in_invoice",
                "partner_id": scenario.partner.id,
                "invoice_date": fields.Date.today(),
                "ref": f"BATCH-{index}",
                "invoice_line_ids": [Command.create({
                    "product_id": scenario.product.id,
                    "purchase_line_id": line.id,
                    "quantity": 2.5,
                    "price_unit": 10,
                    "discount": 10,
                    "tax_ids": [Command.clear()],
                }) for line in lines],
            })
            document.action_post()
            documents |= document
        audit = self.audit_model.create({"name": "Volume", "bill_id": documents[-1].id})
        self.env.invalidate_all()
        start = perf_counter()
        before = self.env.cr.sql_log_count
        audit.action_run()
        queries = self.env.cr.sql_log_count - before
        _logger.info("Matcher volume: %s PO lines, %s queries, %.3f seconds", count, queries, perf_counter() - start)
        self.assertLess(queries, 100)
        self.assertEqual(audit.state, "conform")
        self.assertEqual(len(audit.line_ids), count)

    def _finding_codes(self, audit):
        return [finding["code"] for line in audit.line_ids for finding in line.snapshot["findings"]]
