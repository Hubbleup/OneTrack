import pandas as pd


def calculate_super_balance_metrics(super_data):
    """Return the latest combined balance and a comparable prior balance."""
    if super_data is None or super_data.empty:
        return None, None

    history = super_data[['super_name', 'recorded_date', 'value_aud']].copy()
    history['recorded_date'] = pd.to_datetime(history['recorded_date'], errors='coerce')
    history['value_aud'] = pd.to_numeric(history['value_aud'], errors='coerce')
    history = history.dropna(subset=['super_name', 'recorded_date', 'value_aud'])
    if history.empty:
        return None, None

    history = history.sort_values('recorded_date')
    latest_date = history['recorded_date'].max()
    latest_by_fund = history[history['recorded_date'] <= latest_date].drop_duplicates(
        'super_name', keep='last'
    )
    latest_balance = latest_by_fund['value_aud'].sum()

    prior_dates = history.loc[history['recorded_date'] < latest_date, 'recorded_date']
    if prior_dates.empty:
        return latest_balance, None

    prior_date = prior_dates.max()
    prior_by_fund = history[history['recorded_date'] <= prior_date].drop_duplicates(
        'super_name', keep='last'
    )
    if set(prior_by_fund['super_name']) != set(latest_by_fund['super_name']):
        return latest_balance, None

    return latest_balance, prior_by_fund['value_aud'].sum()
