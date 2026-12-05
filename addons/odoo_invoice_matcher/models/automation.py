"""Bounded, resumable audit batches and company-scoped incident tracking."""
import hashlib
import json
import logging
from collections import Counter
from datetime import timedelta

from dateutil.relativedelta import relativedelta
from psycopg2 import OperationalError

from odoo import SUPERUSER_ID, _, api, fields, models
from odoo.exceptions import AccessError, ValidationError

from .economics import EconomicsCache

_logger = logging.getLogger(__name__)
_COMPANY_LOCK = 183018031
_DISPATCH_LIMIT = 20
POLICY_FIELDS = (
    "quantity_tolerance", "price_tolerance", "tax_tolerance",
    "quantity_tolerance_percent", "price_tolerance_percent", "tax_tolerance_percent",
)


class InvoiceMatcherPolicy(models.Model):
    _name = "invoice.matcher.policy"
    _description = "Company audit tolerances"
    _rec_name = "company_id"

    company_id = fields.Many2one("res.company", required=True, default=lambda self: self.env.company)
    quantity_tolerance = fields.Float(digits=(16, 8))
    price_tolerance = fields.Float(digits=(16, 8))
    tax_tolerance = fields.Float(digits=(16, 8))
    quantity_tolerance_percent = fields.Float(digits=(16, 8))
    price_tolerance_percent = fields.Float(digits=(16, 8))
    tax_tolerance_percent = fields.Float(digits=(16, 8))
    lock_revision = fields.Integer(readonly=True, copy=False)

    _sql_constraints = [
        ("company_unique", "unique(company_id)", "Configure one audit policy per company."),
        ("valid_tolerances", "CHECK(" + " AND ".join(
            f"{name} >= 0 AND {name} < 'Infinity'::numeric" for name in POLICY_FIELDS
        ) + ")", "Tolerances must be finite and non-negative."),
    ]

    def write(self, vals):
        if "company_id" in vals and any(row.company_id.id != vals["company_id"] for row in self):
            raise ValidationError(_("Create a separate tolerance policy for another company."))
        return super().write(vals)

    def _values(self):
        self.ensure_one()
        return {name: self[name] for name in POLICY_FIELDS}


class InvoiceMatcherSchedule(models.Model):
    _name = "invoice.matcher.schedule"
    _description = "Invoice audit schedule"
    _check_company_auto = True
    _order = "next_run, id"

    name = fields.Char(required=True)
    enabled = fields.Boolean(default=False)
    company_id = fields.Many2one(
        "res.company", required=True, default=lambda self: self.env.company, index=True,
    )
    policy_id = fields.Many2one(
        "invoice.matcher.policy", required=True, check_company=True, ondelete="restrict",
        domain="[('company_id', '=', company_id)]",
    )
    user_id = fields.Many2one("res.users", required=True, string="Audit service user")
    responsible_ids = fields.Many2many("res.users", string="Internal notification recipients")
    partner_ids = fields.Many2many("res.partner", string="Suppliers", check_company=True)
    period = fields.Selection(
        [("rolling", "Rolling days"), ("fixed", "Fixed dates")], required=True, default="rolling",
    )
    rolling_days = fields.Integer(default=30)
    date_from = fields.Date()
    date_to = fields.Date()
    interval_number = fields.Integer(required=True, default=1)
    interval_unit = fields.Selection(
        [("minutes", "Minutes"), ("hours", "Hours"), ("days", "Days"), ("weeks", "Weeks")],
        required=True, default="days",
    )
    batch_size = fields.Integer(required=True, default=20)
    next_run = fields.Datetime(required=True, default=fields.Datetime.now, index=True)
    run_ids = fields.One2many("invoice.matcher.run", "schedule_id", readonly=True)

    @api.constrains(
        "policy_id", "company_id", "user_id", "responsible_ids", "partner_ids", "period",
        "date_from", "date_to", "rolling_days", "interval_number", "batch_size",
    )
    def _check_configuration(self):
        for schedule in self:
            if schedule.policy_id.company_id != schedule.company_id:
                raise ValidationError(_("Select the policy of the schedule company."))
            if not schedule._authorized_user(schedule.user_id, service=True):
                raise ValidationError(_("Select an active internal auditor assigned to the schedule company."))
            if any(not schedule._authorized_user(user) for user in schedule.responsible_ids):
                raise ValidationError(_("Recipients must be active internal auditors assigned to the schedule company."))
            if schedule.interval_number < 1 or not 1 <= schedule.batch_size <= 100:
                raise ValidationError(_("Use a positive interval and a batch size between 1 and 100."))
            if schedule.period == "rolling" and schedule.rolling_days < 1:
                raise ValidationError(_("Use a positive number of rolling days."))
            try:
                now = fields.Datetime.now()
                now + relativedelta(**{schedule.interval_unit: schedule.interval_number})
                if schedule.period == "rolling":
                    now.date() - timedelta(days=schedule.rolling_days - 1)
            except (OverflowError, ValueError) as error:
                raise ValidationError(_("The schedule interval or period exceeds the supported date range.")) from error
            if schedule.period == "fixed" and (
                not schedule.date_from or not schedule.date_to or schedule.date_from > schedule.date_to
            ):
                raise ValidationError(_("Enter a valid inclusive date range."))

    def _authorized_user(self, user, *, service=False):
        user = user.sudo()
        return bool(
            user and user.active and not user.share
            and (not service or user.id != SUPERUSER_ID)
            and self.company_id in user.company_ids
            and user.with_user(user).has_group("odoo_invoice_matcher.group_auditor")
        )

    def write(self, vals):
        if "company_id" in vals and any(
            row.company_id.id != vals["company_id"] and row.sudo().run_ids for row in self
        ):
            raise ValidationError(_("Create a new schedule to change company after an execution."))
        return super().write(vals)

    def action_queue(self):
        self.check_access("write")
        if not self.env.is_system():
            raise AccessError(_("Only system administrators can queue schedules."))
        self.filtered("enabled").write({"next_run": fields.Datetime.now()})

    @api.model
    def _cron_dispatch(self):
        due = self.sudo().search([
            ("enabled", "=", True), ("next_run", "<=", fields.Datetime.now()),
        ], limit=_DISPATCH_LIMIT)
        jobs = [(record.id, record.company_id.id) for record in due]
        for schedule_id, company_id in jobs:
            try:
                # A batch and its checkpoint are committed together. A failed
                # transaction cannot roll back progress of another schedule.
                with self.env.registry.cursor() as cr:
                    env = api.Environment(cr, SUPERUSER_ID, {})
                    env[self._name].browse(schedule_id)._process_batch(company_id)
            except OperationalError:
                _logger.warning("Invoice audit schedule %s will retry its batch", schedule_id, exc_info=True)
            except Exception:
                _logger.exception("Invoice audit schedule %s could not commit its batch", schedule_id)
                self._defer_failed_schedule(schedule_id, company_id)

        outbox = self.env["invoice.matcher.run"].sudo().search([
            ("notification_state", "=", "pending"),
            ("notification_due_at", "<=", fields.Datetime.now()),
        ], order="notification_due_at, id", limit=_DISPATCH_LIMIT)
        for run_id in outbox.ids:
            try:
                with self.env.registry.cursor() as cr:
                    env = api.Environment(cr, SUPERUSER_ID, {})
                    env[outbox._name].browse(run_id)._deliver_notification()
            except Exception:
                _logger.exception("Could not commit notification for audit run %s", run_id)

    @api.model
    def _defer_failed_schedule(self, schedule_id, company_id):
        # A permanently failing configuration should not monopolize the due
        # queue or change the last successfully committed run checkpoint.
        try:
            with self.env.registry.cursor() as cr:
                env = api.Environment(cr, SUPERUSER_ID, {})
                schedule = env[self._name].browse(schedule_id)
                if schedule._lock_company(company_id):
                    schedule.flush_recordset(["next_run", "company_id", "enabled"])
                    now = fields.Datetime.now()
                    cr.execute(
                        """UPDATE invoice_matcher_schedule
                              SET next_run = %s
                            WHERE id = %s AND company_id = %s AND enabled AND next_run <= %s""",
                        [now + timedelta(minutes=5), schedule_id, company_id, now],
                    )
                    schedule.invalidate_recordset(["next_run"], flush=False)
        except Exception:
            _logger.exception("Could not defer failed audit schedule %s", schedule_id)

    @api.model
    def _lock_company(self, company_id):
        self.env.cr.execute("SELECT pg_try_advisory_xact_lock(%s, %s)", [_COMPANY_LOCK, company_id])
        return self.env.cr.fetchone()[0]

    def _process_batch(self, company_id):
        self.ensure_one()
        if not self.env.su:
            raise AccessError(_("Automatic batch execution is reserved for the dispatcher."))
        if not self._lock_company(company_id):
            return False
        # The row lock also serializes configuration changes and stale dispatches.
        self.env.cr.execute(
            "SELECT id FROM invoice_matcher_schedule WHERE id = %s FOR UPDATE", [self.id],
        )
        if not self.env.cr.fetchone():
            return False
        self.invalidate_recordset()
        now = fields.Datetime.now()
        if self.company_id.id != company_id or not self.enabled or self.next_run > now:
            return False
        # A concurrent commit made after this transaction's snapshot must
        # cause a retry, even when it came from a different schedule.
        self.env.cr.execute(
            """UPDATE invoice_matcher_policy
                  SET lock_revision = COALESCE(lock_revision, 0) + 1
                WHERE id = %s""", [self.policy_id.id],
        )
        runs = self.env["invoice.matcher.run"]
        run = runs.search([("schedule_id", "=", self.id), ("state", "=", "running")], limit=1)
        if not run:
            run = self._start_run(now)
        user = run.user_id
        if not self._authorized_user(user, service=True):
            run._finish("failed", "service_user_unavailable")
            return True

        # Elevation discovers the selected IDs only; origin contents and the
        # whole matching process are read as the configured audit user.
        bills = self.env["account.move"].search(
            run._bill_domain() + [("id", ">", run.cursor_bill_id), ("id", "<=", run.upper_bill_id)],
            order="id", limit=run.batch_size + 1,
        )
        counters = Counter()
        economics_cache = EconomicsCache()
        for bill in bills[:run.batch_size]:
            try:
                with self.env.cr.savepoint():
                    audit = run._audit_bill(bill.id, economics_cache)
                    run._reconcile(audit)
            except OperationalError:
                raise
            except Exception as error:
                _logger.warning("Invoice audit run %s failed on bill %s", run.id, bill.id, exc_info=True)
                run._record_error(bill.id, "access_denied" if isinstance(error, AccessError) else "audit_failed")
                economics_cache = EconomicsCache()
                counters["error"] += 1
            else:
                counters[audit.state] += 1

        run.write({
            "cursor_bill_id": bills[:run.batch_size][-1].id if bills else run.cursor_bill_id,
            **{f"count_{state}": run[f"count_{state}"] + count for state, count in counters.items()},
        })
        if len(bills) > run.batch_size:
            self.next_run = now + timedelta(minutes=1)
        else:
            run._finish("partial" if run.count_error else "done")
        return True

    def _start_run(self, now):
        today = fields.Date.context_today(self.with_user(self.user_id))
        date_from = self.date_from if self.period == "fixed" else today - timedelta(days=self.rolling_days - 1)
        date_to = self.date_to if self.period == "fixed" else today
        run = self.env["invoice.matcher.run"].create({
            "name": _("%(schedule)s · %(time)s", schedule=self.name, time=now),
            "schedule_id": self.id, "company_id": self.company_id.id, "user_id": self.user_id.id,
            "started_at": now, "date_from": date_from, "date_to": date_to, "batch_size": self.batch_size,
            "configuration": {
                "policy": self.policy_id._values(), "policy_id": self.policy_id.id,
                "supplier_ids": self.partner_ids.commercial_partner_id.ids,
                "responsible_ids": self.responsible_ids.ids,
                "interval_number": self.interval_number, "interval_unit": self.interval_unit,
            },
        })
        run.upper_bill_id = self.env["account.move"].search(run._bill_domain(), order="id desc", limit=1).id or 0
        return run


class InvoiceMatcherRun(models.Model):
    _name = "invoice.matcher.run"
    _inherit = "mail.thread"
    _description = "Automatic invoice audit execution"
    _check_company_auto = True
    _order = "id desc"

    name = fields.Char(required=True)
    company_id = fields.Many2one("res.company", required=True, index=True)
    schedule_id = fields.Many2one("invoice.matcher.schedule", required=True, check_company=True, index=True, ondelete="restrict")
    user_id = fields.Many2one("res.users", required=True, ondelete="restrict")
    started_at = fields.Datetime(required=True)
    finished_at = fields.Datetime()
    date_from = fields.Date(required=True)
    date_to = fields.Date(required=True)
    state = fields.Selection([
        ("running", "Running"), ("done", "Completed"),
        ("partial", "Completed with errors"), ("failed", "Failed"),
    ], required=True, default="running")
    failure = fields.Char()
    configuration = fields.Json()
    configuration_text = fields.Text(compute="_compute_configuration_text")
    batch_size = fields.Integer()
    upper_bill_id = fields.Integer()
    cursor_bill_id = fields.Integer()
    count_conform = fields.Integer()
    count_exception = fields.Integer()
    count_review = fields.Integer()
    count_error = fields.Integer()
    count_audited = fields.Integer(compute="_compute_totals")
    count_with_issues = fields.Integer(compute="_compute_totals")
    count_new = fields.Integer()
    count_persistent = fields.Integer()
    count_resolved = fields.Integer()
    audit_ids = fields.One2many("invoice.matcher.audit", "automatic_run_id")
    event_ids = fields.One2many("invoice.matcher.event", "run_id")
    notification_id = fields.Many2one("mail.message", ondelete="set null", groups="base.group_system")
    notification_state = fields.Selection([
        ("none", "No changes to notify"), ("pending", "Pending delivery"),
        ("sent", "Delivered"), ("skipped", "No eligible recipients"),
    ], default="none", required=True, index=True)
    notification_due_at = fields.Datetime(index=True)

    @api.depends("configuration")
    def _compute_configuration_text(self):
        for run in self:
            run.configuration_text = json.dumps(run.configuration, indent=2, ensure_ascii=False)

    @api.depends("count_conform", "count_exception", "count_review")
    def _compute_totals(self):
        for run in self:
            run.count_with_issues = run.count_exception + run.count_review
            run.count_audited = run.count_conform + run.count_with_issues

    def _bill_domain(self):
        domain = [
            ("company_id", "=", self.company_id.id), ("state", "=", "posted"),
            ("move_type", "in", ["in_invoice", "in_refund"]),
            ("invoice_date", ">=", self.date_from), ("invoice_date", "<=", self.date_to),
        ]
        if self.configuration["supplier_ids"]:
            domain.append(("commercial_partner_id", "in", self.configuration["supplier_ids"]))
        return domain

    def _audit_bill(self, bill_id, economics_cache=None):
        model = self.env["invoice.matcher.audit"].with_user(self.user_id).sudo(False).with_context(
            allowed_company_ids=[self.company_id.id],
        )
        bill = model.env["account.move"].browse(bill_id)
        bill.check_access("read")
        audit = model.create({
            "name": self.env._("Automatic audit · %s", bill.display_name),
            "company_id": self.company_id.id, "bill_id": bill.id, **self.configuration["policy"],
        })
        audit._run_audit(economics_cache)
        audit._link_automatic_run(self)
        return audit

    def _finding_keys(self, audit):
        for result in audit.line_ids:
            snapshot = result.snapshot
            for finding in snapshot.get("findings", ()):
                code = finding["code"]
                scope = (
                    snapshot.get("purchase_line_id"), snapshot.get("document_id"), snapshot.get("source_document_id"),
                    snapshot.get("invoice_line_ids") if not snapshot.get("purchase_line_id") else None,
                    finding["reference"] if code in ("net_price", "tax_amount", "tax_configuration") else None,
                )
                key = hashlib.sha256(json.dumps((code, scope), sort_keys=True).encode()).hexdigest()
                yield key, code

    def _reconcile(self, audit):
        model = self.env["invoice.matcher.incident"]
        by_key = {
            incident.fingerprint: incident for incident in model.search([
                ("company_id", "=", self.company_id.id), ("bill_key", "=", audit.bill_id.id),
            ])
        }
        seen = dict(self._finding_keys(audit))
        events = []
        for key, code in seen.items():
            incident = by_key.get(key)
            kind = "persistent" if incident and incident.open else "new"
            if incident:
                incident.write({"open": True, "last_audit_id": audit.id})
            else:
                incident = model.create({
                    "company_id": self.company_id.id, "bill_id": audit.bill_id.id,
                    "bill_key": audit.bill_id.id, "fingerprint": key, "code": code,
                    "first_audit_id": audit.id, "last_audit_id": audit.id,
                })
            events.append(self._event_values(kind, audit.bill_id.id, audit.id, incident.id, code))
        # Incomplete evidence must not close findings omitted by narrower checks.
        if audit.state != "review":
            for key, incident in by_key.items():
                if key not in seen and incident.open:
                    incident.write({"open": False, "last_audit_id": audit.id})
                    events.append(self._event_values(
                        "resolved", audit.bill_id.id, audit.id, incident.id, incident.code,
                    ))
        self.env["invoice.matcher.event"].create(events)

    def _event_values(self, kind, bill_id, audit_id, incident_id, code):
        return {
            "run_id": self.id, "kind": kind, "bill_id": bill_id, "bill_key": bill_id,
            "audit_id": audit_id, "incident_id": incident_id, "code": code,
        }

    def _record_error(self, bill_id, code):
        values = self._event_values("error", bill_id, False, False, code)
        values["bill_id"] = False
        self.env["invoice.matcher.event"].create(values)

    def _finish(self, state, failure=False):
        self.ensure_one()
        if self.state != "running":
            return
        event_model = self.env["invoice.matcher.event"]
        counts = dict(event_model._read_group([("run_id", "=", self.id)], ["kind"], ["__count"]))
        now = fields.Datetime.now()
        self.write({
            "state": state, "finished_at": now, "failure": failure,
            "count_new": counts.get("new", 0), "count_persistent": counts.get("persistent", 0),
            "count_resolved": counts.get("resolved", 0),
        })
        self.schedule_id.next_run = now + relativedelta(**{
            self.configuration["interval_unit"]: self.configuration["interval_number"],
        })
        if self.count_new or self.count_resolved or self._has_new_errors():
            self.write({"notification_state": "pending", "notification_due_at": now})

    def _deliver_notification(self):
        self.ensure_one()
        if not self.env.su:
            raise AccessError(_("Automatic delivery is reserved for the dispatcher."))
        self.env.cr.execute(
            "SELECT id FROM invoice_matcher_run WHERE id = %s FOR UPDATE SKIP LOCKED", [self.id],
        )
        if not self.env.cr.fetchone():
            return False
        self.invalidate_recordset(["notification_state", "notification_due_at"])
        if self.notification_state != "pending" or self.notification_due_at > fields.Datetime.now():
            return False
        try:
            with self.env.cr.savepoint():
                self._notify_responsibles()
        except OperationalError:
            raise
        except Exception:
            _logger.exception("Internal notification for audit run %s will be retried", self.id)
            self.notification_due_at = fields.Datetime.now() + timedelta(minutes=5)
        return True

    def _notify_responsibles(self):
        recipients = self.env["res.users"].browse(self.configuration["responsible_ids"]).exists().filtered(
            lambda user: self.schedule_id._authorized_user(user),
        )
        if recipients:
            self.notification_id = self.message_notify(
                subject=self.env._("Automatic invoice audit summary"),
                body=self.env._(
                    "Audited: %(audited)s. Conform: %(conform)s. With findings: %(issues)s. "
                    "New: %(new)s. Persistent: %(persistent)s. Resolved: %(resolved)s. Errors: %(errors)s.",
                    audited=self.count_audited, conform=self.count_conform, issues=self.count_with_issues,
                    new=self.count_new, persistent=self.count_persistent, resolved=self.count_resolved,
                    errors=self.count_error + int(bool(self.failure)),
                ),
                partner_ids=recipients.partner_id.ids, notify_author=True,
            ).id
        self.notification_state = "sent" if recipients else "skipped"

    def _has_new_errors(self):
        if not (self.count_error or self.failure):
            return False
        previous = self.search([
            ("schedule_id", "=", self.schedule_id.id), ("id", "<", self.id),
            ("state", "!=", "running"),
        ], limit=1)
        events = self.env["invoice.matcher.event"]
        errors = events.search([("run_id", "in", (previous | self).ids), ("kind", "=", "error")])
        by_run = {
            run_id: {(event.bill_key, event.code) for event in rows}
            for run_id, rows in errors.grouped("run_id").items()
        }
        return bool(
            (self.failure and self.failure != previous.failure)
            or by_run.get(self, set()) - by_run.get(previous, set())
        )

    def message_notify(self, **kwargs):
        if not self.env.su:
            raise AccessError(_("Only the dispatcher can notify audit recipients."))
        return super().message_notify(**kwargs)

    def _notify_get_recipients(self, message, msg_vals, **kwargs):
        recipients = super()._notify_get_recipients(message, msg_vals, **kwargs)
        explicit = set(msg_vals.get("partner_ids", message.partner_ids.ids))
        return [
            {**recipient, "notif": "inbox"}
            for recipient in recipients if recipient["id"] in explicit
        ]


class InvoiceMatcherIncident(models.Model):
    _name = "invoice.matcher.incident"
    _description = "Tracked invoice audit finding"
    _check_company_auto = True

    company_id = fields.Many2one("res.company", required=True, index=True)
    bill_id = fields.Many2one("account.move", check_company=True, ondelete="set null")
    bill_key = fields.Integer(required=True)
    fingerprint = fields.Char(required=True)
    code = fields.Char(required=True)
    open = fields.Boolean(default=True)
    first_audit_id = fields.Many2one("invoice.matcher.audit", check_company=True)
    last_audit_id = fields.Many2one("invoice.matcher.audit", check_company=True)

    _sql_constraints = [
        ("unique_finding", "unique(company_id, bill_key, fingerprint)", "This finding is already tracked."),
    ]


class InvoiceMatcherEvent(models.Model):
    _name = "invoice.matcher.event"
    _description = "Automatic audit finding transition or error"
    _check_company_auto = True

    run_id = fields.Many2one("invoice.matcher.run", required=True, ondelete="cascade", index=True)
    company_id = fields.Many2one(related="run_id.company_id", store=True, index=True)
    bill_id = fields.Many2one("account.move", check_company=True, ondelete="set null")
    bill_key = fields.Integer(required=True)
    audit_id = fields.Many2one("invoice.matcher.audit", check_company=True)
    incident_id = fields.Many2one("invoice.matcher.incident", check_company=True)
    code = fields.Char(required=True)
    kind = fields.Selection([
        ("new", "New"), ("persistent", "Persistent"), ("resolved", "Resolved"), ("error", "Error"),
    ], required=True)
