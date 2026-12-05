import sys
import unittest
from dataclasses import replace
from decimal import Decimal as D, localcontext
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "addons"))
from odoo_invoice_matcher.engine import Comparison, Evidence, Policy, evaluate


class EngineTest(unittest.TestCase):
    def setUp(self):
        self.policy = Policy(D("0"), D("0"))
        self.partial = Evidence("PO/1", D("10"), D("6"), D("4"), D("2"), D("9"))

    def codes(self, evidence, policy=None):
        return [finding.code for finding in evaluate(evidence, policy or self.policy)]

    def test_partial_and_complete(self):
        self.assertEqual(self.codes(self.partial), [])
        self.assertEqual(self.codes(replace(self.partial, received=D("10"), billed=D("10"))), [])

    def test_cumulative_overbilling(self):
        self.assertEqual(self.codes(replace(self.partial, billed=D("7"))), ["over_received"])
        self.assertEqual(self.codes(replace(self.partial, billed=D("11"))), ["over_ordered", "over_received"])

    def test_return_and_credit(self):
        returned = replace(self.partial, received=D("3"))
        self.assertEqual(self.codes(returned), ["over_received"])
        self.assertEqual(self.codes(replace(returned, billed=D("3"))), [])
        self.assertEqual(self.codes(replace(returned, billed=D("-1"))), ["excess_credit"])

    def test_net_price_and_inclusive_tolerances(self):
        evidence = replace(self.partial, billed=D("6.1"), billed_prices=(("bill/1", D("9.25")),))
        self.assertEqual(self.codes(evidence), ["over_received", "net_price"])
        self.assertEqual(self.codes(evidence, Policy(D("0.1"), D("0.25"))), [])

    def test_missing_and_unsupported_evidence(self):
        for code in ("missing_purchase_line", "currency_mismatch", "unsupported_taxes"):
            with self.subTest(code=code):
                self.assertEqual(self.codes(Evidence("bill/1", pending=(code,))), [code])

    def test_invalid_tolerance(self):
        with self.assertRaises(ValueError):
            evaluate(self.partial, Policy(D("-1"), D(0)))

    def test_evaluation_ignores_callers_decimal_context(self):
        evidence = replace(self.partial, billed=D("6.10000001"))
        with localcontext() as context:
            context.prec = 2
            self.assertEqual(self.codes(evidence, Policy(D("0.1"), D("0"))), ["over_received"])

    def test_rounding_noise_and_boundary(self):
        tiny = replace(self.partial, billed=D("6.000000000000001"))
        self.assertEqual(self.codes(tiny), [])
        half = replace(self.partial, billed=D("6.000000005"))
        self.assertEqual(self.codes(half), ["over_received"])

    def test_percentage_uses_expected_and_absolute_floor(self):
        evidence = replace(
            self.partial, received=D("6"), billed=D("6.3"),
            checks=(
                Comparison("net_price", "bill", D("20"), D("21")),
                Comparison("tax_amount", "tax", D("0"), D("0.02")),
            ),
        )
        policy = Policy(D("0.1"), D("0.1"), quantity_percent=D("5"), price_percent=D("5"), tax_percent=D("99"))
        self.assertEqual(self.codes(evidence, policy), ["tax_amount"])
        self.assertEqual(self.codes(evidence, replace(policy, tax=D("0.02"))), [])

    def test_pending_evidence_can_coexist_with_a_proven_quantity_issue(self):
        evidence = replace(self.partial, billed=D("7"), pending=("missing_exchange_rate",))
        self.assertEqual(self.codes(evidence), ["missing_exchange_rate", "over_received"])

    def test_import_uses_only_standard_library(self):
        import subprocess

        addons = Path(__file__).resolve().parents[1] / "addons"
        subprocess.run(
            [sys.executable, "-I", "-c",
             "import sys; sys.path.insert(0, sys.argv[1]); "
             "from odoo_invoice_matcher.engine import evaluate; "
             "assert not any(name == 'odoo' or name.startswith('odoo.') for name in sys.modules)",
             str(addons)],
            check=True,
        )

    def test_non_finite_evidence_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "evidence must be finite"):
            self.codes(replace(self.partial, billed=D("NaN")))
