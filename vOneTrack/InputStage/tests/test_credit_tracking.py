import unittest
import types
from pathlib import Path
from unittest.mock import patch

import pandas as pd
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.pool import StaticPool
from streamlit.testing.v1 import AppTest

from credit_tracking import save_reviewed_credits, statement_id


class CreditTrackingTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine(
            "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
        )
        with self.engine.begin() as conn:
            conn.execute(text("""
                CREATE TABLE "CashCredits" (
                    id INTEGER PRIMARY KEY,
                    source_id TEXT NOT NULL,
                    source_row INTEGER NOT NULL,
                    credit_date DATE NOT NULL,
                    description TEXT NOT NULL,
                    credit_type TEXT NOT NULL,
                    amount REAL NOT NULL,
                    UNIQUE(source_id, source_row)
                )
            """))

    def tearDown(self):
        self.engine.dispose()

    def rows(self):
        return pd.DataFrame([
            {"Source row": 0, "Date": "2025-01-03", "Description": "Salary",
             "Amount": 1000, "Type": "Income", "Approve": True},
            {"Source row": 1, "Date": "2025-01-04", "Description": "Transfer",
             "Amount": 50, "Type": "Transfer", "Approve": True},
            {"Source row": 2, "Date": "2025-01-05", "Description": "Refund",
             "Amount": 20, "Type": "Refund", "Approve": False},
        ])

    def test_saves_approved_classifications_and_skips_reimport(self):
        rows = self.rows()
        source_id = statement_id(b"synthetic pdf")
        self.assertEqual(save_reviewed_credits(self.engine, source_id, rows), (2, 0))
        self.assertEqual(save_reviewed_credits(self.engine, source_id, rows), (0, 2))
        with self.engine.connect() as conn:
            types = conn.execute(text('SELECT credit_type FROM "CashCredits" ORDER BY id')).scalars().all()
        self.assertEqual(types, ["Income", "Transfer"])

    def test_invalid_approved_row_rejects_entire_batch(self):
        rows = self.rows()
        rows.loc[1, "Type"] = "Unclassified"
        with self.assertRaisesRegex(ValueError, "Choose"):
            save_reviewed_credits(self.engine, statement_id(b"pdf"), rows)
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text('SELECT COUNT(*) FROM "CashCredits"')).scalar(), 0)

    def test_requires_full_dates_and_positive_finite_amounts(self):
        rows = self.rows()
        rows.loc[0, "Date"] = None
        with self.assertRaisesRegex(ValueError, "complete date"):
            save_reviewed_credits(self.engine, statement_id(b"pdf"), rows)
        rows = self.rows()
        rows.loc[0, "Amount"] = float("nan")
        with self.assertRaisesRegex(ValueError, "positive amount"):
            save_reviewed_credits(self.engine, statement_id(b"pdf"), rows)

    def test_database_failure_rolls_back_the_whole_batch(self):
        with self.engine.begin() as conn:
            conn.execute(text("""
                CREATE TRIGGER reject_transfer BEFORE INSERT ON "CashCredits"
                WHEN NEW.credit_type = 'Transfer'
                BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END
            """))
        with self.assertRaises(SQLAlchemyError):
            save_reviewed_credits(self.engine, statement_id(b"pdf"), self.rows())
        with self.engine.connect() as conn:
            self.assertEqual(conn.execute(text('SELECT COUNT(*) FROM "CashCredits"')).scalar(), 0)

    def test_expense_page_saves_only_reviewed_credit_types(self):
        raw = self.engine.raw_connection()
        try:
            raw.create_function("setval", 3, lambda _name, value, _called: value)
            raw.create_function("pg_get_serial_sequence", 2, lambda _table, column: column)
        finally:
            raw.close()
        with self.engine.begin() as conn:
            conn.execute(text('CREATE TABLE "Expenses" (id INTEGER PRIMARY KEY, expense_date DATE, vendor TEXT, category TEXT, amount REAL, description TEXT)'))
            conn.execute(text('CREATE TABLE "ExpenseCategories" (id INTEGER PRIMARY KEY, main_category TEXT, sub_category TEXT, UNIQUE(main_category, sub_category))'))
            conn.execute(text('CREATE TABLE "VendorCategoryMapping" (id INTEGER PRIMARY KEY, vendor_keyword TEXT UNIQUE, category TEXT)'))

        auth = types.ModuleType("auth")
        auth.check_auth = lambda: None
        auth.display_logout = lambda: None
        secrets = {"supabase": {
            "user": "test", "password": "test", "host": "test", "port": "1234", "database": "test"
        }}
        page = Path(__file__).resolve().parents[1] / "pages" / "4_Expense_Tracker.py"
        with patch.dict("sys.modules", {"auth": auth}), \
             patch("sqlalchemy.create_engine", return_value=self.engine), \
             patch("streamlit.secrets", secrets), \
             patch("psycopg2.connect", side_effect=AssertionError("External DB access blocked")):
            app = AppTest.from_file(str(page), default_timeout=30)
            app.session_state["processed_statement_id"] = "synthetic"
            app.session_state["processed_transactions"] = pd.DataFrame([
                {"Date": "2025-01-03", "Description": "Salary", "Category": "Income", "Amount": 1000},
                {"Date": "2025-01-04", "Description": "Transfer", "Category": "Income", "Amount": 50},
                {"Date": "2025-01-05", "Description": "Refund", "Category": "Income", "Amount": 20},
            ])
            app.run()
            self.assertFalse(app.exception)
            app.session_state["reviewed_credits_synthetic"] = {
                "edited_rows": {0: {"Approve": True}},
                "added_rows": [],
                "deleted_rows": [],
            }
            app.button(key="save_credits").click().run()
            self.assertTrue(any("Choose Income, Refund, or Transfer" in item.value for item in app.error))
            with self.engine.connect() as conn:
                self.assertEqual(conn.execute(text('SELECT COUNT(*) FROM "CashCredits"')).scalar(), 0)
            app.session_state["reviewed_credits_synthetic"] = {
                "edited_rows": {0: {"Type": "Income", "Approve": True},
                                1: {"Type": "Transfer", "Approve": True}},
                "added_rows": [],
                "deleted_rows": [],
            }
            app.button(key="save_credits").click().run()
            self.assertFalse(app.exception)
            self.assertFalse(app.error)
            self.assertTrue(any("Saved 2 credits" in item.value for item in app.success))
            app.session_state["reviewed_credits_synthetic"] = {
                "edited_rows": {0: {"Type": "Income", "Approve": True},
                                1: {"Type": "Transfer", "Approve": True}},
                "added_rows": [],
                "deleted_rows": [],
            }
            app.button(key="save_credits").click().run()
            self.assertTrue(
                any("2 already saved" in item.value for item in app.success),
                ([item.value for item in app.success], [item.value for item in app.error]),
            )
        with self.engine.connect() as conn:
            rows = conn.execute(text('SELECT credit_type, amount FROM "CashCredits" ORDER BY id')).all()
        self.assertEqual(rows, [("Income", 1000), ("Transfer", 50)])


if __name__ == "__main__":
    unittest.main()
