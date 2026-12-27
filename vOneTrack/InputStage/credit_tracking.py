"""Persistence for reviewed credits from uploaded statements."""

import hashlib
import math

import pandas as pd
from sqlalchemy import text

from expense_dates import parse_expense_date


CREDIT_TYPES = ("Income", "Refund", "Transfer")


def statement_id(pdf_bytes):
    return hashlib.sha256(pdf_bytes).hexdigest()


def save_reviewed_credits(engine, source_id, credits):
    """Atomically save approved credits, skipping rows already saved from this PDF."""
    if not source_id:
        raise ValueError("Re-upload the statement before saving credits.")

    approved = credits[credits["Approve"]]
    if approved.empty:
        raise ValueError("Approve at least one credit before saving.")

    rows = []
    for row in approved.to_dict("records"):
        parsed_date = parse_expense_date(row["Date"])
        if pd.isna(parsed_date):
            raise ValueError("Every approved credit needs a complete date.")
        if row["Type"] not in CREDIT_TYPES:
            raise ValueError("Choose Income, Refund, or Transfer for every approved credit.")
        description = str(row["Description"]).strip() if pd.notna(row["Description"]) else ""
        if not description:
            raise ValueError("Every approved credit needs a description.")
        try:
            amount = float(row["Amount"])
        except (TypeError, ValueError):
            raise ValueError("Every approved credit needs a positive amount.") from None
        if not math.isfinite(amount) or amount <= 0:
            raise ValueError("Every approved credit needs a positive amount.")
        rows.append({
            "source_id": source_id,
            "source_row": int(row["Source row"]),
            "date": parsed_date.date(),
            "description": description,
            "type": row["Type"],
            "amount": amount,
        })

    saved = 0
    with engine.begin() as conn:
        for row in rows:
            result = conn.execute(text("""
                INSERT INTO "CashCredits"
                    (source_id, source_row, credit_date, description, credit_type, amount)
                VALUES (:source_id, :source_row, :date, :description, :type, :amount)
                ON CONFLICT (source_id, source_row) DO NOTHING
                RETURNING id
            """), row)
            saved += result.scalar() is not None
    return saved, len(rows) - saved
