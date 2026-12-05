"""Deterministic checks on normalized, signed quantities and net unit prices."""
from dataclasses import dataclass
from decimal import Context, Decimal, ROUND_HALF_UP, localcontext

ZERO = Decimal("0")
COMPARISON_PRECISION = Decimal("0.00000001")
DECIMAL_CONTEXT = Context(prec=34, rounding=ROUND_HALF_UP)


def exceeds(delta: Decimal, tolerance: Decimal) -> bool:
    """Compare at the audit's stored precision after aggregating raw values."""
    return delta.quantize(COMPARISON_PRECISION) > tolerance


@dataclass(frozen=True)
class Policy:
    quantity: Decimal
    price: Decimal
    quantity_percent: Decimal = ZERO
    price_percent: Decimal = ZERO
    tax: Decimal = ZERO
    tax_percent: Decimal = ZERO


@dataclass(frozen=True)
class Comparison:
    code: str
    reference: str
    expected: Decimal
    observed: Decimal


@dataclass(frozen=True)
class Evidence:
    reference: str
    ordered: Decimal = ZERO
    received: Decimal = ZERO
    billed: Decimal = ZERO
    odoo_billable: Decimal = ZERO
    expected_price: Decimal = ZERO
    billed_prices: tuple[tuple[str, Decimal], ...] = ()
    pending: tuple[str, ...] = ()
    checks: tuple[Comparison, ...] = ()
    check_quantities: bool = True


@dataclass(frozen=True)
class Finding:
    code: str
    reference: str
    expected: Decimal | None = None
    observed: Decimal | None = None
    tolerance: Decimal | None = None


def evaluate(evidence: Evidence, policy: Policy) -> tuple[Finding, ...]:
    if any(not value.is_finite() or value < ZERO for value in vars(policy).values()):
        raise ValueError("Tolerances must be finite and non-negative")
    if any(not value.is_finite() for value in (
        evidence.ordered, evidence.received, evidence.billed, evidence.odoo_billable, evidence.expected_price,
        *(price for _, price in evidence.billed_prices),
        *(value for check in evidence.checks for value in (check.expected, check.observed)),
    )):
        raise ValueError("Numeric evidence must be finite")
    with localcontext(DECIMAL_CONTEXT):
        return _evaluate(evidence, policy)


def _evaluate(evidence: Evidence, policy: Policy) -> tuple[Finding, ...]:
    findings = [Finding(code, evidence.reference) for code in evidence.pending]
    if evidence.check_quantities:
        for code, ceiling in (
            ("over_ordered", evidence.ordered),
            ("over_received", evidence.received),
            ("excess_credit", ZERO),
        ):
            delta = -evidence.billed if code == "excess_credit" else evidence.billed - ceiling
            if (code == "excess_credit" or evidence.billed > ZERO) and exceeds(
                delta, _tolerance(ceiling, policy.quantity, policy.quantity_percent)
            ):
                findings.append(Finding(
                    code, evidence.reference, ceiling, evidence.billed,
                    _tolerance(ceiling, policy.quantity, policy.quantity_percent),
                ))

    checks = [
        Comparison("net_price", reference, evidence.expected_price, price)
        for reference, price in evidence.billed_prices
    ]
    for check in (*checks, *evidence.checks):
        if check.code == "net_price":
            tolerance = _tolerance(check.expected, policy.price, policy.price_percent)
        elif check.code == "tax_amount":
            tolerance = _tolerance(check.expected, policy.tax, policy.tax_percent)
        else:
            tolerance = ZERO
        if exceeds(abs(check.observed - check.expected), tolerance):
            findings.append(Finding(
                check.code, check.reference, check.expected, check.observed, tolerance,
            ))
    return tuple(findings)


def _tolerance(expected, absolute, percentage):
    return max(absolute, abs(expected) * percentage / 100)
