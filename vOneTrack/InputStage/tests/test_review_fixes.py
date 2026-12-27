import unittest
from datetime import date
from unittest.mock import Mock

import pandas as pd

from dividend_display import format_dividend_per_share, load_yield_announcement_data
from expense_dates import apply_statement_year, infer_statement_year, parse_expense_date
from liability_amortization import calculate_amortization, get_payoff_periods
from super_metrics import calculate_super_balance_metrics


class SuperBalanceMetricsTests(unittest.TestCase):
    def test_growth_compares_combined_balances_for_same_funds(self):
        data = pd.DataFrame([
            {'super_name': 'Fund A', 'recorded_date': '2025-01-01', 'value_aud': 100},
            {'super_name': 'Fund B', 'recorded_date': '2025-01-01', 'value_aud': 200},
            {'super_name': 'Fund A', 'recorded_date': '2025-02-01', 'value_aud': 110},
            {'super_name': 'Fund B', 'recorded_date': '2025-01-15', 'value_aud': 210},
        ])

        latest, previous = calculate_super_balance_metrics(data)

        self.assertEqual(latest, 320)
        self.assertEqual(previous, 310)

    def test_growth_unavailable_when_a_fund_has_no_prior_balance(self):
        data = pd.DataFrame([
            {'super_name': 'Fund A', 'recorded_date': '2025-01-01', 'value_aud': 100},
            {'super_name': 'Fund A', 'recorded_date': '2025-02-01', 'value_aud': 110},
            {'super_name': 'Fund B', 'recorded_date': '2025-02-01', 'value_aud': 50},
        ])

        self.assertEqual(calculate_super_balance_metrics(data), (160, None))

    def test_growth_unavailable_with_only_one_snapshot_date(self):
        data = pd.DataFrame([
            {'super_name': 'Fund A', 'recorded_date': '2025-01-01', 'value_aud': 100},
            {'super_name': 'Fund B', 'recorded_date': '2025-01-01', 'value_aud': 200},
        ])

        self.assertEqual(calculate_super_balance_metrics(data), (300, None))


class DividendDisplayTests(unittest.TestCase):
    def test_announcement_loading_avoids_sql_epoch_cast_and_preserves_precision(self):
        engine = object()
        reader = Mock(return_value=pd.DataFrame({
            'Ticker': ['ABC', 'XYZ'],
            'Yield %': [4.25, 2.5],
            'Div/Share': [0.125, 1.23456],
            'Last Ex-Date': [0, date(2026, 6, 12)],
        }))

        result = load_yield_announcement_data(engine, reader)

        self.assertNotIn('TO_TIMESTAMP', reader.call_args.args[0])
        self.assertEqual(result['Div/Share'].tolist(), [0.125, 1.23456])
        self.assertEqual(result['Last Ex-Date'].tolist(), [None, date(2026, 6, 12)])

    def test_announcement_loading_normalizes_unix_timestamp(self):
        reader = Mock(return_value=pd.DataFrame({
            'Last Ex-Date': [1781222400],
        }))

        result = load_yield_announcement_data(object(), reader)

        self.assertEqual(result.loc[0, 'Last Ex-Date'], date(2026, 6, 12))

    def test_per_share_values_are_formatted_with_four_decimal_places(self):
        self.assertEqual(format_dividend_per_share(0.125), '$0.1250')


class LiabilityAmortizationTests(unittest.TestCase):
    def test_offset_reduces_interest_but_not_loan_principal(self):
        schedule = calculate_amortization(
            principal=1000,
            annual_rate=12,
            term_months=1,
            frequency='Monthly',
            regular_payment=110,
            offset_balance=500,
        )

        self.assertAlmostEqual(schedule.loc[0, 'Interest Paid'], 5)
        self.assertAlmostEqual(schedule.loc[0, 'Principal Paid'], 105)
        self.assertAlmostEqual(schedule.loc[0, 'Remaining Balance'], 895)

    def test_offset_cannot_pay_off_loan_and_payment_continues_against_principal(self):
        schedule = calculate_amortization(
            principal=1000,
            annual_rate=12,
            term_months=12,
            frequency='Monthly',
            regular_payment=1,
            offset_balance=1500,
        )

        self.assertEqual(len(schedule), 600)
        self.assertAlmostEqual(schedule.iloc[-1]['Remaining Balance'], 400)
        self.assertIsNone(get_payoff_periods(schedule))

    def test_underpayment_capitalizes_unpaid_interest_and_zero_payment_does_not_loop(self):
        underpaid = calculate_amortization(1000, 12, 12, 'Monthly', 5)
        no_payment = calculate_amortization(1000, 0, 12, 'Monthly', 0)

        self.assertGreater(underpaid.iloc[0]['Remaining Balance'], 1000)
        self.assertEqual(len(no_payment), 1)
        self.assertEqual(no_payment.iloc[0]['Principal Paid'], 0)
        self.assertIsNone(get_payoff_periods(underpaid))

    def test_payoff_period_count_requires_zero_remaining_balance(self):
        paid = calculate_amortization(100, 0, 1, 'Monthly', 100)

        self.assertEqual(get_payoff_periods(paid), 1)

    def test_invalid_non_finite_inputs_do_not_produce_nan_balances(self):
        schedule = calculate_amortization(float('nan'), 12, 12, 'Monthly', 100)

        self.assertTrue(schedule.empty)


class ExpenseDateTests(unittest.TestCase):
    def test_explicit_year_is_preserved_and_yearless_date_is_unresolved(self):
        self.assertEqual(parse_expense_date('12 Jun 2024').date(), date(2024, 6, 12))
        self.assertEqual(parse_expense_date('12/Jun/26').date(), date(2026, 6, 12))
        self.assertTrue(pd.isna(parse_expense_date('12 Jun')))

    def test_single_explicit_statement_year_resolves_yearless_dates(self):
        data = pd.DataFrame({'Date': ['12 Jun', '13 Jun 2026', '14/06', '15-06']})

        result = apply_statement_year(data, 'Statement details: 12JUN26')

        self.assertEqual(result['Date'].dt.year.tolist(), [2026, 2026, 2026, 2026])
        self.assertEqual(result['Date'].dt.day.tolist(), [12, 13, 14, 15])

    def test_ambiguous_statement_year_does_not_guess(self):
        statement_text = 'Transaction 12JUN25 and transaction 13JUN26'

        self.assertIsNone(infer_statement_year(statement_text))
        self.assertTrue(pd.isna(parse_expense_date('12 Jun', infer_statement_year(statement_text))))

    def test_cross_year_statement_does_not_guess_yearless_dates(self):
        data = pd.DataFrame({'Date': ['31 Dec', '1 Jan', '2 Jan 2026']})

        result = apply_statement_year(data, 'Statement ending 2 Jan 2026')

        self.assertTrue(pd.isna(result.loc[0, 'Date']))
        self.assertTrue(pd.isna(result.loc[1, 'Date']))
        self.assertEqual(result.loc[2, 'Date'].date(), date(2026, 1, 2))

    def test_statement_end_date_can_reveal_a_cross_year_boundary(self):
        data = pd.DataFrame({'Date': ['31 Dec']})

        result = apply_statement_year(data, 'Statement ending 2 Jan 2026')

        self.assertTrue(pd.isna(result.loc[0, 'Date']))


if __name__ == '__main__':
    unittest.main()
