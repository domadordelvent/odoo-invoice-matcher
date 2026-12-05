"""Read-only Odoo adapter for invoice-currency and fiscal evidence."""
from collections import defaultdict
from decimal import Decimal

from odoo.exceptions import AccessError

from ..engine import Comparison

ZERO = Decimal(0)
SUPPORTED_TAXES = {"fixed", "percent"}


def decimal(value):
    return Decimal(str(value))


def normalize(quantity, source, target):
    if source == target:
        return decimal(quantity)
    return decimal(quantity) * decimal(target.factor) / decimal(source.factor)


class EconomicsCache:
    """Normalized read-only inputs for one batch transaction and auditor."""

    def __init__(self):
        self.rates = {}
        self.order_prices = {}
        self.lines = {}
        self.documents = {}


class Economics:
    def __init__(self, audit, cache=None):
        self.audit = audit
        self.env = audit.env
        self.company = audit.company_id
        self.tax = self.env["account.tax"]
        self.cache = cache or EconomicsCache()

    def _rate(self, source, target, date):
        key = (source.id, target.id, date)
        if key not in self.cache.rates:
            self.cache.rates[key] = self._find_rate(source, target, date)
        return self.cache.rates[key]

    def _find_rate(self, source, target, date):
        details = {"from": source.name, "to": target.name, "date": str(date) if date else None, "rates": []}
        if source == target:
            return 1.0, details
        if not date:
            return None, details
        for currency in source | target:
            model = self.env["res.currency.rate"]
            # Discover the reference row with complete visibility, but read
            # its values only if the auditor has access. A hidden preferred
            # company rate must not silently fall back to a visible global rate.
            rate = model.browse(model.sudo().search([
                ("currency_id", "=", currency.id),
                ("company_id", "in", [False, self.company.root_id.id]),
                ("name", "<=", date),
            ], order="company_id, name desc", limit=1).ids)
            try:
                rate.check_access("read")
            except AccessError:
                details["restricted_currency"] = currency.name
                return None, details
            if not rate:
                is_base = currency == self.company.currency_id
                uses_implicit_one = is_base and currency._get_rates(self.company, date).get(currency.id) == 1
                if not uses_implicit_one:
                    details["missing_currency"] = currency.name
                    return None, details
            if rate:
                details["rates"].append({
                    "id": rate.id, "currency": currency.name, "date": str(rate.name),
                    "company_id": rate.company_id.id, "technical_rate": str(rate.rate),
                })
        # Odoo otherwise silently uses a future record or 1.0 when no eligible rate exists.
        return source._convert(1.0, target, self.company, date, round=False), details

    def _read_taxes(self, taxes):
        taxes.check_access("read")
        if any(tax.company_id not in self.company.parent_ids | self.company for tax in taxes):
            raise AccessError(self.env._("Tax evidence belongs to a different company."))

    def _net_unit(self, base):
        self.tax._add_tax_details_in_base_line(base, self.company, rounding_method="round_globally")
        return decimal(base["tax_details"]["raw_total_excluded_currency"]) / decimal(base["quantity"])

    def _order_price(self, purchase):
        if purchase.id not in self.cache.order_prices:
            base = purchase._prepare_base_line_for_taxes_computation()
            base["quantity"] = 1.0
            self.cache.order_prices[purchase.id] = self._net_unit(base)
        return self.cache.order_prices[purchase.id]

    def line(self, item):
        if item.id not in self.cache.lines:
            self.cache.lines[item.id] = self._prepare_line(item)
        return self.cache.lines[item.id]

    def _prepare_line(self, item):
        purchase = item.purchase_line_id
        order = purchase.order_id
        invoice = item.move_id
        order_position = order.fiscal_position_id
        bill_position = invoice.fiscal_position_id
        positions = order_position | bill_position
        positions.check_access("read")
        if any(position.company_id not in self.company.parent_ids | self.company for position in positions):
            raise AccessError(self.env._("Fiscal position evidence belongs to a different company."))
        order_taxes = purchase.taxes_id
        expected_taxes = order_taxes
        self._read_taxes(order_taxes | item.tax_ids)
        details = {
            "id": item.id, "document": invoice.display_name, "price": str(item.price_unit),
            "discount": str(item.discount), "cash_rounding_id": invoice.invoice_cash_rounding_id.id,
            "order_fiscal_position_id": order_position.id, "invoice_fiscal_position_id": bill_position.id,
            "order_tax_ids": order_taxes.ids, "applied_tax_ids": item.tax_ids.ids,
        }
        if not purchase.product_uom or not item.product_uom_id or (
            item.product_uom_id.category_id != purchase.product_uom.category_id
        ) or item.quantity <= 0 or item.is_downpayment or purchase.is_downpayment:
            return "unsupported_invoice_line", details, None
        if not purchase.product_id or purchase.product_id != item.product_id:
            return "product_mismatch", details, None
        if invoice.commercial_partner_id != order.partner_id.commercial_partner_id:
            return "supplier_mismatch", details, None
        if order_position != bill_position:
            supplier_taxes = purchase.product_id.supplier_taxes_id._filter_taxes_by_company(self.company)
            self._read_taxes(supplier_taxes)
            if set(order_position.map_tax(supplier_taxes).ids) != set(order_taxes.ids):
                return "uncertain_fiscal_position", details, None
            expected_taxes = bill_position.map_tax(supplier_taxes)
        self._read_taxes(expected_taxes)
        details["expected_tax_ids"] = expected_taxes.ids
        taxes = order_taxes | expected_taxes | item.tax_ids
        if taxes:
            details["tax_definitions"] = [{
                "id": tax.id, "type": tax.amount_type, "amount": str(tax.amount),
                "price_included": tax.price_include, "sequence": tax.sequence,
                "affects_subsequent_base": tax.include_base_amount,
                "base_affected_by_previous": tax.is_base_affected,
            } for tax in taxes.sorted("id")]
        if any(tax.amount_type not in SUPPORTED_TAXES for tax in taxes):
            return "unsupported_taxes", details, None
        rate, conversion = self._rate(order.currency_id, invoice.currency_id, invoice.invoice_date)
        details["conversion"] = conversion
        if rate is None:
            if "restricted_currency" in conversion:
                return "restricted_exchange_rate", details, None
            return ("missing_exchange_rate" if invoice.invoice_date else "missing_invoice_date"), details, None
        conversion["factor"] = str(rate)

        factor = normalize(1, item.product_uom_id, purchase.product_uom)
        order_price = self._order_price(purchase)
        # Apply the standard conversion factor without rounding the unit price.
        expected = order_price * decimal(rate)
        actual_base = self.tax._prepare_base_line_for_taxes_computation(item)
        observed = self._net_unit(actual_base) / factor
        same_basis = (
            invoice.currency_id == order.currency_id and set(expected_taxes.ids) == set(order_taxes.ids)
            and item.product_uom_id == purchase.product_uom
        )
        expected_base = self.tax._prepare_base_line_for_taxes_computation(
            item, tax_ids=expected_taxes,
            price_unit=purchase.price_unit if same_basis else float(expected * factor),
            discount=purchase.discount if same_basis else 0.0,
            special_mode=False if same_basis else "total_excluded",
            rate=invoice.invoice_currency_rate,
            sign=invoice.direction_sign,
            is_refund=invoice.move_type == "in_refund",
        )
        details.update(
            order_net_price=str(order_price), expected_net_price=str(expected),
            net_price=str(observed), currency=invoice.currency_id.name,
            units_per_invoice_unit=str(factor),
        )
        return None, details, expected_base

    def document(self, invoice, journal_lines):
        if invoice.id not in self.cache.documents:
            self.cache.documents[invoice.id] = self._prepare_document(invoice, journal_lines)
        checks, snapshot, pending = self.cache.documents[invoice.id]
        return checks, dict(snapshot), pending

    def _prepare_document(self, invoice, journal_lines):
        """Compare posted tax journal amounts with expected Odoo tax repartitions."""
        commercial = journal_lines.filtered(lambda line: line.display_type == "product")
        posted_taxes = journal_lines.filtered("tax_repartition_line_id")
        adjustments = journal_lines.filtered(lambda line: line.display_type in ("epd", "rounding"))
        if not (
            commercial.tax_ids or commercial.purchase_line_id.taxes_id or posted_taxes
            or invoice.fiscal_position_id or invoice.invoice_cash_rounding_id or adjustments
        ):
            return (), {}, ()
        snapshot = {
            "document_id": invoice.id, "document": invoice.display_name,
            "currency": invoice.currency_id.name, "currency_rounding": str(invoice.currency_id.rounding),
            "tax_rounding": self.company.tax_calculation_rounding_method,
            "tax_journal_line_ids": posted_taxes.ids, "lines": [],
        }
        posted_taxes.tax_repartition_line_id.check_access("read")
        self._read_taxes(posted_taxes.tax_line_id)
        if invoice.invoice_cash_rounding_id or adjustments:
            return (), snapshot, ("unsupported_fiscal_adjustment",)
        purchases = commercial.purchase_line_id
        self.audit._check_evidence_company(purchases.order_id)
        purchases.check_access("read")
        pending, checks, bases = [], [], []
        for item in commercial.sorted(lambda line: (line.sequence, line.id)):
            if not item.purchase_line_id:
                pending.append("incomplete_tax_allocation")
                continue
            reason, details, base = self.line(item)
            snapshot["lines"].append(details)
            if reason:
                pending.append(reason)
                continue
            bases.append(dict(base))
            if set(details["expected_tax_ids"]) != set(details["applied_tax_ids"]):
                checks.append(Comparison("tax_configuration", str(item.id), ZERO, Decimal(1)))
        if pending:
            return checks, snapshot, tuple(dict.fromkeys(pending))

        self.tax._add_tax_details_in_base_lines(bases, self.company)
        self.tax._round_base_lines_tax_details(bases, self.company)
        self.tax._add_accounting_data_in_base_lines_tax_details(bases, self.company)
        generated = self.tax._prepare_tax_lines(bases, self.company)
        expected, observed = defaultdict(Decimal), defaultdict(Decimal)
        for line in generated["tax_lines_to_add"]:
            expected[line["tax_repartition_line_id"]] += decimal(line["amount_currency"]) * invoice.direction_sign
        for line in posted_taxes:
            observed[line.tax_repartition_line_id.id] += decimal(line.amount_currency) * invoice.direction_sign
        repartitions = []
        for key in sorted(expected.keys() | observed.keys()):
            exp = decimal(invoice.currency_id.round(float(expected[key])))
            obs = decimal(invoice.currency_id.round(float(observed[key])))
            repartitions.append({"id": key, "expected": str(exp), "posted": str(obs)})
            checks.append(Comparison("tax_amount", str(key), exp, obs))
        snapshot["tax_repartitions"] = repartitions
        return checks, snapshot, ()
