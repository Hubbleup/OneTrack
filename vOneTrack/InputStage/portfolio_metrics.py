"""Currency conversion and guarded portfolio return calculations."""

from collections.abc import Mapping
from math import isfinite
from typing import Optional


def _finite_number(value: object) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if isfinite(number) else None


def get_aud_exchange_rate(
    country: str,
    transaction_rate: object,
    fallback_rates: Mapping[str, float],
) -> float:
    """Return the transaction's local-to-AUD rate, falling back for legacy rows."""
    normalized_country = str(country).strip().upper()
    rate = _finite_number(transaction_rate)
    if rate is not None and rate > 0 and not (normalized_country == "IND" and rate == 1):
        return rate

    fallback_rate = _finite_number(fallback_rates.get(normalized_country))
    if fallback_rate is None or fallback_rate <= 0:
        raise ValueError(f"No valid AUD exchange rate is available for {normalized_country}.")
    return fallback_rate


def calculate_cost_aud(
    purchase_value: object,
    country: str,
    transaction_rate: object,
    fallback_rates: Mapping[str, float],
) -> Optional[float]:
    """Convert a local-currency purchase value to AUD."""
    value = _finite_number(purchase_value)
    if value is None:
        return None
    return value * get_aud_exchange_rate(country, transaction_rate, fallback_rates)


def calculate_return_percentage(value_aud: object, cost_aud: object) -> Optional[float]:
    """Return percentage gain, or None when a valid denominator is unavailable."""
    value = _finite_number(value_aud)
    cost = _finite_number(cost_aud)
    if value is None or cost is None or cost <= 0:
        return None
    return ((value - cost) / cost) * 100


def calculate_cagr(
    value_aud: object,
    cost_aud: object,
    years_held: object,
) -> Optional[float]:
    """Return annualized percentage growth when value, cost, and age are valid."""
    value = _finite_number(value_aud)
    cost = _finite_number(cost_aud)
    years = _finite_number(years_held)
    if value is None or cost is None or years is None or cost <= 0 or years <= 0 or value < 0:
        return None
    return (((value / cost) ** (1 / years)) - 1) * 100
