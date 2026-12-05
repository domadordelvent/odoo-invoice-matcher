import logging
from contextlib import nullcontext
from datetime import timedelta
from time import perf_counter
from unittest.mock import patch

from psycopg2 import IntegrityError, OperationalError

from odoo import Command, fields, sql_db
from odoo.exceptions import AccessError, ValidationError
from odoo.tests import TransactionCase, tagged

from ..demo.scenarios import Scenario

_logger = logging.getLogger(__name__)


@tagged("post_install", "-at_install")
class TestInvoiceAutomation(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = cls.env.company
        if not cls.company.chart_template:
            cls.env["account.chart.template"].try_loading("generic_coa", cls.company)
        groups = [cls.env.ref(xml).id for xml in (
            "base.group_user", "account.group_account_invoice", "purchase.group_purchase_user",
            "stock.group_stock_user", "odoo_invoice_matcher.group_auditor",
        )]
        cls.service, cls.responsible = cls.env["res.users"].with_context(no_reset_password=True).create([
            {"name": name, "login": login, "email": f"{login}@example.invalid",
             "groups_id": [Command.set(groups)]}
            for name, login in (("Audit service", "matcher-service"), ("Controller", "matcher-controller"))
        ])
        cls.responsible.notification_type = "email"
        cls.policy = cls.env["invoice.matcher.policy"].create({"company_id": cls.company.id})
        cls.schedule_model = cls.env["invoice.matcher.schedule"]
        cls.run_model = cls.env["invoice.matcher.run"]
        cls.scenario = Scenario(cls.env)
        cls.scenario.receive(10)

    def _schedule(self, **overrides):
        return self.schedule_model.create({
            "name": "Test nightly reconciliation", "enabled": True,
            "company_id": self.company.id, "policy_id": self.policy.id, "user_id": self.service.id,
            "responsible_ids": [Command.set(self.responsible.ids)],
            "partner_ids": [Command.set(self.scenario.partner.ids)], **overrides,
        })

    def _tick(self, schedule, *, queue=True, deliver=True):
        if queue:
            schedule.action_queue()
        self.assertTrue(schedule._process_batch(schedule.company_id.id))
        run = self.run_model.search([("schedule_id", "=", schedule.id)], limit=1)
        if deliver and run.notification_state == "pending":
            run._deliver_notification()
        return run

    def test_ir_cron_dispatches_due_schedule_and_respects_frequency(self):
        self.scenario.bill(2)
        schedule = self._schedule(interval_number=2, interval_unit="hours")
        cron = self.env.ref("odoo_invoice_matcher.ir_cron_invoice_matcher")
        # Standard TransactionCase fixtures are uncommitted. Let the server
        # action reuse the test transaction; the lock has a separate real
        # PostgreSQL connection test below.
        with patch.object(self.env.registry, "cursor", return_value=nullcontext(self.env.cr)):
            cron.method_direct_trigger()
        self.env.invalidate_all()
        run = schedule.run_ids
        self.assertEqual((run.state, run.count_audited, run.count_conform), ("done", 1, 1))
        self.assertEqual(run.audit_ids.executed_by, self.service)
        self.assertGreaterEqual(schedule.next_run - run.finished_at, timedelta(hours=2))
        self.assertFalse(schedule._process_batch(self.company.id))
        self.assertEqual(schedule.run_ids, run)

    def test_new_persistent_resolved_and_reopened_notification(self):
        self.scenario.bill(2, price=11)
        schedule = self._schedule()
        first = self._tick(schedule)
        self.assertEqual((first.count_audited, first.count_with_issues, first.count_new), (1, 1, 1))
        self.assertEqual(first.notification_state, "sent")
        message = first.notification_id
        self.assertTrue(message)
        self.assertFalse(first._deliver_notification())
        notifications = self.env["mail.notification"].search([("mail_message_id", "=", message.id)])
        self.assertEqual(notifications.res_partner_id, self.responsible.partner_id)
        self.assertEqual(notifications.notification_type, "inbox")
        sibling = self._schedule(name="Overlapping scope")
        persistent = self._tick(sibling)
        self.assertEqual((persistent.count_new, persistent.count_persistent), (0, 1))
        self.assertFalse(persistent.notification_id)
        first_snapshot = dict(first.configuration)
        self.policy.price_tolerance = 1
        resolved = self._tick(schedule)
        self.assertEqual((resolved.count_resolved, resolved.count_conform), (1, 1))
        self.assertEqual(resolved.notification_state, "sent")
        self.assertEqual(first.configuration, first_snapshot)
        self.policy.price_tolerance = 0
        reopened = self._tick(sibling)
        self.assertEqual(reopened.count_new, 1)
        self.assertEqual(reopened.event_ids.incident_id, first.event_ids.incident_id)

    def test_pending_evidence_preserves_previous_finding(self):
        bill = self.scenario.bill(2, price=11)
        schedule = self._schedule()
        first = self._tick(schedule)
        self.assertTrue(first.event_ids.incident_id.open)
        bill.button_draft()
        bill.invoice_line_ids.purchase_line_id = False
        bill.action_post()
        review = self._tick(schedule)
        self.assertEqual(review.count_review, 1)
        self.assertEqual(review.count_resolved, 0)
        self.assertTrue(first.event_ids.incident_id.open)

    def test_batch_resume_after_transaction_error_and_policy_is_frozen(self):
        first_bill = self.scenario.bill(2)
        second_scenario = Scenario(self.env, partner=self.scenario.partner)
        second_scenario.receive(10)
        second_bill = second_scenario.bill(2, price=11)
        schedule = self._schedule(batch_size=1)
        first = self._tick(schedule)
        self.assertEqual(first.state, "running")
        self.assertEqual(first.cursor_bill_id, first_bill.id)
        self.policy.price_tolerance = 50
        with patch.object(type(self.run_model), "_reconcile", side_effect=OperationalError("simulated SQL retry")):
            with self.assertRaises(OperationalError), self.env.cr.savepoint():
                self._tick(schedule)
        first.invalidate_recordset()
        self.assertEqual(first.cursor_bill_id, first_bill.id)
        self.assertEqual(first.audit_ids.bill_id, first_bill)
        run = self._tick(schedule)
        self.assertEqual(run, first)
        self.assertEqual(run.audit_ids.bill_id, first_bill | second_bill)
        self.assertEqual((run.count_audited, run.count_exception, run.count_error), (2, 1, 0))

    def test_period_supplier_filter_and_access_error_are_isolated(self):
        today = fields.Date.today()
        good = self.scenario.bill(2)
        bad = self.scenario.bill(1, linked=False)
        self.scenario.bill(1, linked=False, date=today - timedelta(days=2))
        other = Scenario(self.env)
        other.bill(2, linked=False)
        self.env["ir.rule"].create({
            "name": "Hide one selected bill", "model_id": self.env["ir.model"]._get_id("account.move"),
            "domain_force": "[('id', '!=', %s)]" % bad.id,
        })
        schedule = self._schedule(period="fixed", date_from=today, date_to=today)
        run = self._tick(schedule)
        self.assertEqual((run.state, run.count_audited, run.count_error), ("partial", 1, 1))
        self.assertEqual(run.audit_ids.bill_id, good)
        self.assertEqual(run.event_ids.bill_key, bad.id)
        self.assertFalse(run.event_ids.bill_id)
        self.assertEqual(run.event_ids.code, "access_denied")
        self.assertFalse(self._tick(schedule).notification_id)

    def test_permissions_and_company_configuration(self):
        schedule = self._schedule()
        self.scenario.bill(1)
        other_company = self.env["res.company"].create({"name": "Other audit company"})
        with self.assertRaises(ValidationError), self.env.cr.savepoint():
            self._schedule(company_id=other_company.id)
        with self.assertRaises(ValidationError), self.env.cr.savepoint():
            self._schedule(user_id=self.env.ref("base.user_root").id)
        with self.assertRaises(AccessError):
            schedule.with_user(self.responsible).action_queue()
        with self.assertRaises(AccessError):
            self.policy.with_user(self.responsible).write({"price_tolerance": 100})
        self.policy.price_tolerance = 0.1
        self.assertEqual(
            self.env["invoice.matcher.audit"].with_user(self.responsible).default_get(
                ["company_id", "price_tolerance"],
            )["price_tolerance"], 0.1,
        )
        run = self._tick(schedule)
        self.assertEqual(run.with_user(self.responsible).read(["state"])[0]["state"], "done")
        with self.assertRaises(AccessError):
            run.with_user(self.responsible).write({"count_conform": 999})
        self.responsible.company_ids = [Command.link(other_company.id)]
        with self.assertRaises(AccessError):
            run.with_user(self.responsible).with_context(allowed_company_ids=other_company.ids).read(["state"])

    def test_revoked_service_and_recipient_access_are_rechecked(self):
        self.scenario.bill(2, price=11)
        schedule = self._schedule()
        run = self._tick(schedule, deliver=False)
        self.responsible.active = False
        self.assertTrue(run._deliver_notification())
        self.assertEqual(run.notification_state, "skipped")
        self.assertFalse(run.notification_id)
        self.service.active = False
        failed = self._tick(schedule)
        self.assertEqual((failed.state, failed.failure, failed.count_audited), ("failed", "service_user_unavailable", 0))

    def test_delivery_retry_does_not_repeat_audits(self):
        self.scenario.bill(2, price=11)
        schedule = self._schedule()
        run = self._tick(schedule, deliver=False)
        audits = run.audit_ids
        with patch.object(type(self.run_model), "message_notify", side_effect=RuntimeError("simulated Discuss outage")):
            self.assertTrue(run._deliver_notification())
        self.assertEqual(run.notification_state, "pending")
        self.assertFalse(run._deliver_notification())
        run.notification_due_at = fields.Datetime.now()
        self.assertTrue(run._deliver_notification())
        self.assertEqual(run.notification_state, "sent")
        self.assertEqual(run.audit_ids, audits)

    def test_company_lock_uses_independent_postgresql_transactions(self):
        schedule = self._schedule()
        self.scenario.bill(2)
        with sql_db.db_connect(self.env.cr.dbname).cursor() as concurrent:
            concurrent.execute("SELECT pg_try_advisory_xact_lock(%s, %s)", [183018031, self.company.id])
            self.assertTrue(concurrent.fetchone()[0])
            self.assertFalse(schedule._process_batch(self.company.id))
            self.assertFalse(schedule.run_ids)
            alternate = self.env["res.company"].create({"name": "Unrelated lock scope"})
            self.assertTrue(schedule._lock_company(alternate.id))
        run = self._tick(schedule)
        self.assertEqual(run.count_audited, 1)

    def test_bounded_batches_under_invoice_volume(self):
        count, batch_size = 24, 6
        for _ in range(count):
            self.scenario.bill(1, linked=False)
        schedule = self._schedule(batch_size=batch_size, responsible_ids=[Command.clear()])
        self.env.invalidate_all()
        start = perf_counter()
        before = self.env.cr.sql_log_count
        run = self._tick(schedule)
        first_queries = self.env.cr.sql_log_count - before
        self.assertEqual((run.state, run.count_audited), ("running", batch_size))
        for _ in range((count // batch_size) - 1):
            self.assertEqual(self._tick(schedule), run)
        _logger.info(
            "Automatic volume: %s invoices, batches of %s, %s queries first batch, %.3f seconds",
            count, batch_size, first_queries, perf_counter() - start,
        )
        self.assertLess(first_queries, 250)
        self.assertEqual((run.state, run.count_audited, run.count_review, run.count_new), ("done", count, count, count))
        self.assertEqual(len(run.audit_ids), count)

    def test_database_rejects_duplicate_audit_in_same_run(self):
        first_bill = self.scenario.bill(2)
        self.scenario.bill(2)
        run = self._tick(self._schedule(batch_size=1))
        self.assertEqual(run.state, "running")
        with self.assertRaises(IntegrityError), self.env.cr.savepoint():
            run._audit_bill(first_bill.id)
        self.assertEqual(run.audit_ids.bill_id, first_bill)

    def test_failed_dispatch_is_deferred_without_discarding_checkpoint(self):
        self.scenario.bill(2)
        self.scenario.bill(2)
        schedule = self._schedule(batch_size=1)
        run = self._tick(schedule)
        schedule.action_queue()
        cursor = run.cursor_bill_id
        with patch.object(self.env.registry, "cursor", return_value=nullcontext(self.env.cr)):
            schedule._defer_failed_schedule(schedule.id, self.company.id)
        schedule.invalidate_recordset(["next_run"])
        self.assertGreater(schedule.next_run, fields.Datetime.now())
        self.assertEqual((run.cursor_bill_id, run.state), (cursor, "running"))

    def test_batch_reuses_fiscal_evidence_without_mixing_audit_snapshots(self):
        tax = self.env["account.tax"].create({
            "name": "Batch test VAT", "amount_type": "percent", "amount": 21,
            "type_tax_use": "purchase", "price_include_override": "tax_excluded",
        })
        self.scenario.line.taxes_id = tax
        first = self.scenario.bill(1, taxes=tax)
        second = self.scenario.bill(2, taxes=tax)
        run = self._tick(self._schedule(batch_size=2))
        self.assertEqual((run.count_audited, run.count_conform), (2, 2))
        for audit in run.audit_ids:
            self.assertIn(audit.bill_id, first | second)
            self.assertEqual({row.snapshot["bill_id"] for row in audit.line_ids}, {audit.bill_id.id})
            self.assertEqual(
                {row.snapshot["document_id"] for row in audit.line_ids if "tax_repartitions" in row.snapshot},
                {first.id, second.id},
            )
