import math

import pandas as pd


def _non_negative_number(value):
    try:
        number = float(value) if value is not None else 0.0
    except (TypeError, ValueError):
        return 0.0
    return max(number, 0.0) if math.isfinite(number) else 0.0


def calculate_amortization(
    principal,
    annual_rate,
    term_months,
    frequency,
    regular_payment,
    extra_payment=0,
    offset_balance=0,
):
    """Calculate payments against loan principal, using offset only for interest."""
    principal = _non_negative_number(principal)
    annual_rate = _non_negative_number(annual_rate)
    periods_per_year = 12 if frequency == 'Monthly' else 26
    total_payment = _non_negative_number(regular_payment) + _non_negative_number(extra_payment)
    offset_balance = _non_negative_number(offset_balance)
    rate_per_period = (annual_rate / 100) / periods_per_year
    schedule = []
    if principal <= 0:
        return pd.DataFrame(
            schedule,
            columns=['Period', 'Principal Paid', 'Interest Paid', 'Remaining Balance'],
        )
    remaining_balance = principal
    max_periods = 50 * periods_per_year

    for period in range(1, max_periods + 1):
        interest_bearing_balance = max(remaining_balance - offset_balance, 0.0)
        interest_due = interest_bearing_balance * rate_per_period
        payment = min(total_payment, remaining_balance + interest_due)
        interest_paid = min(payment, interest_due)
        principal_paid = min(remaining_balance, max(payment - interest_due, 0.0))
        unpaid_interest = max(interest_due - payment, 0.0)
        new_balance = remaining_balance - principal_paid + unpaid_interest
        new_balance = max(new_balance, 0.0)

        schedule.append({
            'Period': period,
            'Principal Paid': principal_paid,
            'Interest Paid': interest_paid,
            'Remaining Balance': new_balance,
        })
        if new_balance <= 1e-8:
            break
        if math.isclose(new_balance, remaining_balance, rel_tol=0.0, abs_tol=1e-12):
            break
        remaining_balance = new_balance

    return pd.DataFrame(
        schedule,
        columns=['Period', 'Principal Paid', 'Interest Paid', 'Remaining Balance'],
    )


def get_payoff_periods(schedule):
    """Return a payoff period count only when the simulated balance reaches zero."""
    if schedule.empty:
        return None
    remaining = schedule['Remaining Balance'].iloc[-1]
    if not math.isfinite(float(remaining)) or remaining > 1e-8:
        return None
    return len(schedule)
