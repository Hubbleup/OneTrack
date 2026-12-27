from datetime import date, datetime
from numbers import Number

import pandas as pd


YIELD_ANNOUNCEMENT_QUERY = '''
SELECT "Ticker", "Dividend_Yield" as "Yield %",
       "Annual_Dividend" as "Div/Share", "Last_Ex_Date" as "Last Ex-Date"
FROM "Investment"
WHERE "Annual_Dividend" > 0
'''

DIVIDEND_PER_SHARE_NUMBER_FORMAT = '$%.4f'


def format_dividend_per_share(value):
    if pd.isna(value):
        return '—'
    return f'${value:,.4f}'


def _normalize_ex_date(value):
    if value is None:
        return None
    if isinstance(value, (datetime, date)):
        return value.date() if isinstance(value, datetime) else value
    if isinstance(value, Number):
        if value == 0:
            return None
        parsed = pd.to_datetime(value, unit='s', errors='coerce', utc=True)
    else:
        text = str(value).strip()
        if not text or text == '0':
            return None
        parsed = pd.to_datetime(text, errors='coerce', dayfirst=True)
    if pd.isna(parsed):
        return None
    return parsed.date()


def load_yield_announcement_data(engine, read_sql_query=pd.read_sql_query):
    """Load dividend values and normalize the date in Python, independent of DB type."""
    result = read_sql_query(YIELD_ANNOUNCEMENT_QUERY, engine)
    result['Last Ex-Date'] = result['Last Ex-Date'].map(_normalize_ex_date)
    return result
