import re
from datetime import date, datetime

import pandas as pd


_YEAR_PATTERNS = (
    re.compile(r'(?<!\d)(?P<year>20\d{2}|19\d{2})[-/]\d{1,2}[-/]\d{1,2}(?!\d)'),
    re.compile(r'(?<!\d)\d{1,2}[-/]\d{1,2}[-/](?P<year>\d{2,4})(?!\d)'),
    re.compile(r'(?<!\d)\d{1,2}\s+[A-Za-z]{3,9}\s+(?P<year>\d{2,4})(?!\d)'),
    re.compile(r'(?<!\d)\d{1,2}[A-Za-z]{3}(?P<year>\d{2,4})(?!\d)'),
)


def _expand_year(year_text):
    year = int(year_text)
    if len(year_text) == 2:
        return datetime.strptime(year_text, '%y').year
    return year


def infer_statement_year(statement_text):
    """Return a year only when explicit transaction-date evidence has one unique year."""
    years = set()
    for pattern in _YEAR_PATTERNS:
        for match in pattern.finditer(statement_text or ''):
            year_text = match.groupdict().get('year')
            if year_text:
                years.add(_expand_year(year_text))
    return years.pop() if len(years) == 1 else None


def parse_expense_date(value, statement_year=None):
    """Parse an explicit date; never fill a missing year from the current date."""
    if value is None or (not isinstance(value, (str, date, datetime)) and pd.isna(value)):
        return pd.NaT
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime.combine(value, datetime.min.time())

    text = str(value).strip()
    if not text:
        return pd.NaT
    if statement_year is not None:
        for pattern, fmt in (
            (r'\d{1,2}/\d{1,2}', '%d/%m %Y'),
            (r'\d{1,2}-\d{1,2}', '%d-%m %Y'),
        ):
            if re.fullmatch(pattern, text):
                try:
                    return datetime.strptime(f'{text} {statement_year}', fmt)
                except ValueError:
                    return pd.NaT
        if re.fullmatch(r'\d{1,2}\s+[A-Za-z]{3,9}', text):
            for fmt in ('%d %b %Y', '%d %B %Y'):
                try:
                    return datetime.strptime(f'{text} {statement_year}', fmt)
                except ValueError:
                    continue
            return pd.NaT

    for fmt in (
        '%Y-%m-%d',
        '%d/%m/%Y',
        '%d/%m/%y',
        '%d/%b/%Y',
        '%d/%b/%y',
        '%d-%m-%Y',
        '%d-%m-%y',
        '%d %b %Y',
        '%d %b %y',
        '%d %B %Y',
        '%d %B %y',
        '%d-%b-%Y',
        '%d-%b-%y',
        '%d%b%Y',
        '%d%b%y',
    ):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return pd.NaT


def apply_statement_year(transactions, statement_text):
    """Apply one unambiguous explicit statement year to transactions lacking a year."""
    if transactions.empty or 'Date' not in transactions:
        return transactions
    year = infer_statement_year(statement_text)
    result = transactions.copy()
    months = {
        parsed.month
        for value in result['Date']
        if not pd.isna(parsed := parse_expense_date(value, 2000))
    }
    for match in re.finditer(r'(?<!\w)(\d{1,2})\s*([A-Za-z]{3,9})(?=\s|\d|[^\w]|$)', statement_text or ''):
        parsed = parse_expense_date(f'{match.group(1)} {match.group(2)}', 2000)
        if not pd.isna(parsed):
            months.add(parsed.month)
    for match in re.finditer(r'(?<![\d/])\d{1,2}[/\-](\d{1,2})(?:[/\-]\d{2,4})?(?![\d/])', statement_text or ''):
        month = int(match.group(1))
        if 1 <= month <= 12:
            months.add(month)
    if 1 in months and 12 in months:
        year = None
    result['Date'] = result['Date'].map(lambda value: parse_expense_date(value, year))
    return result
