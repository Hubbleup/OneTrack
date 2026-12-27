import unittest

from portfolio_metrics import (
    calculate_cagr,
    calculate_cost_aud,
    calculate_return_percentage,
    get_aud_exchange_rate,
)


class PortfolioMetricsTests(unittest.TestCase):
    def test_cost_basis_uses_transaction_rate(self):
        self.assertEqual(calculate_cost_aud(100, "USA", 1.5, {"USA": 1.6}), 150)

    def test_legacy_cost_basis_uses_live_rate(self):
        self.assertEqual(calculate_cost_aud(100, "USA", None, {"USA": 1.6}), 160)

    def test_cost_basis_requires_a_valid_rate(self):
        with self.assertRaises(ValueError):
            calculate_cost_aud(100, "USA", None, {})

    def test_indian_one_rate_uses_fallback_rate(self):
        self.assertEqual(get_aud_exchange_rate("IND", 1, {"IND": 0.018}), 0.018)

    def test_return_percentage_and_cagr_guard_invalid_inputs(self):
        self.assertIsNone(calculate_return_percentage(120, 0))
        self.assertIsNone(calculate_cagr(120, 100, 0))
        self.assertIsNone(calculate_cagr(None, 100, 1))
        self.assertIsNone(calculate_cost_aud(float("nan"), "USA", 1.5, {"USA": 1.6}))

    def test_return_percentage_and_cagr_for_valid_inputs(self):
        self.assertEqual(calculate_return_percentage(120, 100), 20)
        self.assertAlmostEqual(calculate_cagr(121, 100, 2), 10)


if __name__ == "__main__":
    unittest.main()
