import streamlit as st
import pandas as pd
import psycopg2
import pdfplumber
import re
from datetime import datetime
import io
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError
from pdf2image import convert_from_bytes
import plotly.express as px
import pytesseract
import logging
import sys
import os
import urllib.parse

current_dir = os.path.dirname(os.path.abspath(__file__))
parent_dir = os.path.dirname(current_dir)
if parent_dir not in sys.path:
    sys.path.append(parent_dir)

from auth import check_auth, display_logout
from expense_dates import apply_statement_year, parse_expense_date
from credit_tracking import CREDIT_TYPES, save_reviewed_credits, statement_id

# --- 1. DATABASE SETUP & UTILITIES ---

# --- Logging Setup ---
# This configures logging to output to the console (stdout), which is visible
# in the terminal locally and in the Streamlit Cloud logs when deployed.
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    stream=sys.stdout
)
logger = logging.getLogger(__name__)

def get_engine():
    """Creates a SQLAlchemy engine from Streamlit secrets."""
    try:
        user = urllib.parse.quote_plus(st.secrets['supabase']['user'])
        password = urllib.parse.quote_plus(st.secrets['supabase']['password'])
        host = st.secrets['supabase']['host']
        port = st.secrets['supabase']['port']
        database = st.secrets['supabase']['database']
        db_url = f"postgresql+psycopg2://{user}:{password}@{host}:{port}/{database}"
        return create_engine(db_url)
    except Exception as e:
        st.error(f"DB Connection Error: {e}")
        return None

def init_db_tables():
    """Initializes the Liabilities and Expenses tables if they don't exist."""
    engine = get_engine()
    if not engine: return

    with engine.connect() as conn:
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS "Expenses" (
                "id" SERIAL PRIMARY KEY,
                "expense_date" DATE NOT NULL,
                "vendor" TEXT,
                "category" TEXT,
                "amount" REAL NOT NULL,
                "description" TEXT,
                "created_at" TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """))
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS "CashCredits" (
                id SERIAL PRIMARY KEY,
                source_id TEXT NOT NULL,
                source_row INTEGER NOT NULL,
                credit_date DATE NOT NULL,
                description TEXT NOT NULL,
                credit_type TEXT NOT NULL CHECK (credit_type IN ('Income', 'Refund', 'Transfer')),
                amount REAL NOT NULL CHECK (amount > 0),
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE (source_id, source_row)
            );
        """))
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS "VendorCategoryMapping" (
                "id" SERIAL PRIMARY KEY,
                "vendor_keyword" TEXT NOT NULL UNIQUE,
                "category" TEXT NOT NULL,
                "created_at" TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """))
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS "ExpenseCategories" (
                "id" SERIAL PRIMARY KEY,
                "main_category" TEXT NOT NULL,
                "sub_category" TEXT NOT NULL,
                UNIQUE(main_category, sub_category)
            );
        """))

        # Check if the categories table is empty before populating
        count_result = conn.execute(text('SELECT COUNT(*) FROM "ExpenseCategories"')).scalar()
        if count_result == 0:
            logger.info("ExpenseCategories table is empty. Populating with default categories.")
            # The original hardcoded dictionary, used here for one-time setup
            default_categories = {
                "Housing": ["Rent", "Mortgage", "Repairs", "Council Rates", "Furniture"],
                "Food": ["Groceries", "Dining Out", "Coffee", "Takeaway"],
                "Utilities": ["Electricity", "Gas", "Water", "Phone", "Internet"],
                "Transportation": ["Fuel", "Public Transport", "Rideshare", "Vehicle Maintenance"],
                "Health & Personal Care": ["Doctor", "Medication", "Gym", "Haircut", "Cosmetics"],
                "Shopping": ["Clothing", "Electronics", "Gifts", "Hobbies"],
                "Entertainment & Leisure": ["Streaming", "Movies", "Vacations", "Events"],
                "Financial & Debt": ["Credit Card Fees", "Loan Repayments", "Bank Fees", "Insurance"],
                "Other": ["Donations", "Education", "Miscellaneous"]
            }
            for main, subs in default_categories.items():
                for sub in subs:
                    conn.execute(text("""
                        INSERT INTO "ExpenseCategories" (main_category, sub_category) VALUES (:main, :sub)
                    """), {'main': main, 'sub': sub})
        
        conn.execute(text("""
            SELECT setval(pg_get_serial_sequence('public."ExpenseCategories"', 'id'), COALESCE((SELECT MAX("id") FROM "ExpenseCategories"), 0) + 1, false);"""))
        conn.execute(text("""
            SELECT setval(pg_get_serial_sequence('public."VendorCategoryMapping"', 'id'), COALESCE((SELECT MAX("id") FROM "VendorCategoryMapping"), 0) + 1, false);
        """))
        # Sync sequences
        conn.execute(text("""
            SELECT setval(pg_get_serial_sequence('public."Expenses"', 'id'), 
                          COALESCE((SELECT MAX("id") FROM "Expenses"), 0) + 1, false);
        """))
        conn.commit()

def save_expense(expense_date, vendor, category, amount, description):
    """Saves a new expense record to the database."""
    engine = get_engine()
    if not engine: return False
    try:
        with engine.connect() as conn:
            conn.execute(text("""
                INSERT INTO "Expenses" (expense_date, vendor, category, amount, description)
                VALUES (:date, :vendor, :category, :amount, :desc)
            """), {'date': expense_date, 'vendor': vendor, 'category': category, 'amount': amount, 'desc': description})
            conn.commit()
        return True
    except Exception as e:
        st.error(f"Error saving expense: {e}")
        return False

def update_vendor_mapping(vendor_keyword, category):
    """Saves or updates a vendor-to-category mapping."""
    engine = get_engine()
    if not engine: return
    try:
        with engine.connect() as conn:
            # Use ON CONFLICT to either insert a new mapping or update an existing one
            query = text("""
                INSERT INTO "VendorCategoryMapping" (vendor_keyword, category)
                VALUES (:vendor, :category)
                ON CONFLICT (vendor_keyword) DO UPDATE SET category = :category;
            """)
            conn.execute(query, {'vendor': vendor_keyword.upper(), 'category': category})
            conn.commit()
    except Exception as e:
        logger.error(f"Failed to update vendor mapping: {e}")

def extract_expense_from_pdf(file):
    """Extracts total amount and vendor from a PDF receipt, with OCR fallback."""
    extracted_data = {'amount': 0.0, 'vendor': None, 'date': None}
    text = ""
    pdf_bytes = file.getvalue()

    try:
        # --- Step 1: Attempt text extraction with pdfplumber ---
        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            for page in pdf.pages:
                page_text = page.extract_text()
                if page_text:
                    text += page_text + "\n"
        
        # --- Step 2: Fallback to OCR if text is minimal or looks garbled ---
        # Skip OCR for large PDFs to avoid timeout
        if len(text.strip()) < 50 and len(pdf_bytes) < 5 * 1024 * 1024:  # 5MB limit
            logger.info("Minimal text found. Falling back to OCR.")
            try:
                images = convert_from_bytes(pdf_bytes, first_page=1, last_page=1)
                ocr_text = ""
                for img in images:
                    ocr_text += pytesseract.image_to_string(img) + "\n"
                text = ocr_text
            except Exception as e:
                logger.warning(f"OCR failed: {e}")

        # --- Step 3: Use improved Regex to find key details ---
        
        # Amount Extraction (more robust)
        # Looks for keywords like TOTAL, PAID, etc., followed by a clear dollar amount.
        amount_patterns = [
            r'(?:Total|Amount Paid|TOTAL DUE)\s*[:\s]*\$?([\d,]+\.\d{2})',
            r'Total\s+\$([\d,]+\.\d{2})'
        ]
        for pattern in amount_patterns:
            match = re.search(pattern, text, re.IGNORECASE)
            if match:
                extracted_data['amount'] = float(match.group(1).replace(',', ''))
                break

        # Date Extraction
        # Looks for various common date formats like dd/mm/yyyy, dd-mon-yy, etc.
        date_patterns = [
            r'(\d{2}/\d{2}/\d{4})', r'(\d{2}-\w{3}-\d{2,4})', r'(\d{1,2}\s\w+\s\d{4})'
        ]
        for pattern in date_patterns:
            match = re.search(pattern, text)
            if match:
                try:
                    extracted_data['date'] = pd.to_datetime(match.group(1), dayfirst=True).date()
                    break
                except (ValueError, pd.errors.ParserError):
                    continue

        # Vendor Extraction
        # Tries to find a business name, often at the top of the receipt or near an ABN.
        vendor_match = re.search(r'ABN\s*\d{2}\s*\d{3}\s*\d{3}\s*\d{3}\s*(.+)', text, re.IGNORECASE)
        if vendor_match:
            extracted_data['vendor'] = vendor_match.group(1).strip()
        elif text.strip():
            # As a fallback, assume the first non-empty line is the vendor.
            extracted_data['vendor'] = text.strip().split('\n')[0].strip()

        logger.info(f"Extraction result: {extracted_data}")

    except Exception as e:
        logger.error(f"PDF parsing failed with an exception: {e}", exc_info=True)
    
    return extracted_data

def extract_pdf_text(pdf_bytes, use_ocr=True):
    """Extract text from a PDF, with OCR fallback for image-based statements."""
    text = ""
    
    # Skip OCR for very large files (>10MB) to avoid timeout
    max_size_bytes = 10 * 1024 * 1024  # 10MB
    if len(pdf_bytes) > max_size_bytes:
        logger.warning(f"PDF too large ({len(pdf_bytes)/1024/1024:.1f}MB), skipping OCR to prevent timeout.")
        use_ocr = False

    try:
        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            # Limit pages to avoid slow processing
            max_pages = min(20, len(pdf.pages))
            for i, page in enumerate(pdf.pages):
                if i >= max_pages:
                    break
                try:
                    page_text = page.extract_text() or ""
                    if page_text.strip():
                        text += page_text + "\n"
                except Exception as e:
                    logger.warning(f"Failed to extract text from page {i}: {e}")
    except Exception as e:
        logger.warning(f"Direct PDF text extraction failed: {e}")

    if len(text.strip()) >= 50:
        return text

    if not use_ocr:
        return text

    try:
        logger.info("Starting OCR fallback...")
        # Only convert first 5 pages to avoid timeout
        images = convert_from_bytes(pdf_bytes, first_page=1, last_page=5)
        ocr_text = ""
        for idx, img in enumerate(images):
            logger.info(f"OCR processing image {idx+1}/{len(images)}...")
            ocr_text += pytesseract.image_to_string(img) + "\n"
        if ocr_text.strip():
            logger.info("OCR fallback used for PDF text extraction.")
            return ocr_text
    except Exception as e:
        logger.warning(f"OCR fallback failed: {e}")

    return text


def _parse_hsbc_statement(pdf_bytes):
    """
    A dedicated parser for HSBC statements that uses pdfplumber's table extraction
    to build a structured DataFrame before processing transactions.
    """
    transactions = []
    table_settings = {
        "vertical_strategy": "text",
        "horizontal_strategy": "text",
        "snap_tolerance": 3,
        "join_tolerance": 3,
    }

    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        all_rows = []
        for page in pdf.pages:
            tables = page.extract_tables(table_settings=table_settings)
            for table in tables:
                for row in table:
                    cleaned_row = [cell.strip() if cell else "" for cell in row]
                    if any(cleaned_row):
                        all_rows.append(cleaned_row)

    if not all_rows:
        return []

    df = pd.DataFrame(all_rows)

    # Find the header row and set it as columns
    for idx, row in df.iterrows():
        if any("date" in str(cell).lower() for cell in row if cell):
            df.columns = [str(c).lower() for c in df.iloc[idx]]
            df = df.iloc[idx + 1:].reset_index(drop=True)
            break

    # Identify debit and credit columns
    debit_col = next((c for c in df.columns if 'debit' in c), None)
    credit_col = next((c for c in df.columns if 'credit' in c), None)
    date_col = next((c for c in df.columns if 'date' in c), None)
    desc_col = next((c for c in df.columns if 'description' in c), None)

    if not all([date_col, desc_col]):
        return [] # Not a valid transaction table

    for _, row in df.iterrows():
        try:
            date_str = row[date_col]
            desc = row[desc_col]
            debit = float(str(row.get(debit_col, '0')).replace(',', '')) if debit_col else 0.0
            credit = float(str(row.get(credit_col, '0')).replace(',', '')) if credit_col else 0.0

            if credit > 0:
                category = "RTP Cashback" if "cashback" in desc.lower() else "Bank Transfer"
                transactions.append({"Date": date_str, "Description": category, "Category": "Income", "Amount": credit})
            else:
                transactions.append({"Date": date_str, "Description": desc, "Category": "Expense", "Amount": -debit})
        except (ValueError, TypeError):
            continue
    return transactions

def _normalize_amount(value):
    """Convert statement amounts like $1,234.50 or (45.00) into floats."""
    if value is None:
        return 0.0
    text = str(value).strip().replace('$', '').replace(',', '')
    if not text:
        return 0.0
    if text.startswith('(') and text.endswith(')'):
        text = f'-{text[1:-1]}'
    if text.startswith('+'):
        text = text[1:]
    try:
        return float(text)
    except ValueError:
        return 0.0


def _parse_hsbc_text_statement(lines):
    """Parse HSBC bank statements with multi-line format.
    
    Handles multiple transactions per date by:
    1. Detecting date headers (e.g., "13 Jul")
    2. Processing all transactions under that date until the next date header
    3. Extracting amount from end of transaction line
    4. Pairing with merchant description from next line
    """
    transactions = []
    seen_rtp_keys = set()
    i = 0
    max_iterations = len(lines) * 2  # Safety limit to prevent infinite loops
    iterations = 0

    # Pattern for date header: "13 Jul" at start of line
    date_header_pattern = re.compile(r"^(\d{1,2}\s+[A-Za-z]{3})\b")
    
    # Pattern for RTP NOTPROVIDED with amount on same line
    rtp_pattern_with_amount = re.compile(r"RTP\s+NOTPROVIDED.*?([-+]?\d+(?:\.\d{2})?)\s*$", re.I)
    
    # Pattern for RTP NOTPROVIDED without amount (amount on separate line)
    rtp_pattern_without_amount = re.compile(r"RTP\s+NOTPROVIDED\s*$", re.I)
    
    # Pattern for transaction detail line with amount (e.g., "12JUL26 ATMA896 15:59:54 0345 VISA AUD 123.12")
    # Simplified to avoid catastrophic backtracking - look for decimals at end only
    detail_line_pattern = re.compile(r"\d+\.\d{2}\s*$")
    
    # Pattern for EFTPOS lines
    eftpos_pattern = re.compile(r"^EFTPOS.*?([-+]?\d+(?:\.\d{2})?)\s*$", re.I)
    
    five_column_header_pattern = re.compile(r"date|description|debit|credit|balance", re.I)
    income_keywords = ["rtp", "transfer", "deposit", "credit", "refund", "salary", "payroll"]

    def add_income_row(date_value, amount_value):
        normalized = abs(_normalize_amount(amount_value))
        key = (str(date_value).strip(), round(normalized, 2))
        if key in seen_rtp_keys:
            return
        seen_rtp_keys.add(key)
        transactions.append({
            "Date": date_value,
            "Description": "Transfer In",
            "Category": "Income",
            "Amount": normalized,
        })

    while i < len(lines):
        iterations += 1
        if iterations > max_iterations:
            logger.warning(f"HSBC parser reached iteration limit ({max_iterations}). Stopping to prevent hang.")
            break
        
        line = lines[i].strip()
        i += 1

        # Skip empty lines, headers, and special markers
        if not line or any(h in line.lower() for h in ['date', 'transaction', 'balance', 'total', 'closing']):
            continue

        if five_column_header_pattern.search(line):
            continue

        # Handle RTP/income transfers (before date header detection)
        lower_line = line.lower()
        rtp_match = rtp_pattern_with_amount.search(line)
        if rtp_match:
            amount = rtp_match.group(1)
            # Try to find a date on this line or look backwards
            date_in_line = re.search(r"(\d{1,2}\s+[A-Za-z]{3})", line)
            if date_in_line:
                add_income_row(date_in_line.group(1), amount)
                continue
            # Look backwards for a date header
            for idx in range(i - 2, max(-1, i - 10), -1):
                if idx >= 0:
                    prev_match = date_header_pattern.search(lines[idx])
                    if prev_match:
                        add_income_row(prev_match.group(1), amount)
                        break
            continue
        
        # Handle RTP without amount on same line (amount on separate line)
        rtp_match_no_amt = rtp_pattern_without_amount.search(line)
        if rtp_match_no_amt:
            # Try to find a date on this line
            date_in_line = re.search(r"(\d{1,2}\s+[A-Za-z]{3})", line)
            current_rtp_date = date_in_line.group(1) if date_in_line else None
            
            # Look ahead for amount line
            for look_ahead_idx in range(i, min(i + 10, len(lines))):
                look_ahead_line = lines[look_ahead_idx].strip()
                # Check if this is an amount line (starts with decimal number)
                amount_match = re.match(r"^([-+]?\d+(?:\.\d{2})?)\s", look_ahead_line)
                if amount_match and current_rtp_date:
                    amount = amount_match.group(1)
                    add_income_row(current_rtp_date, amount)
                    # Skip ahead past the descriptive and timestamp lines
                    i = look_ahead_idx + 1
                    break
            continue
        
        # Check if this line starts with a date header (e.g., "13 Jul")
        date_match = date_header_pattern.match(line)
        if date_match:
            current_date = date_match.group(1)
            remainder_after_date = line[date_match.end():].strip()
            
            # If there's content after the date, check if it's a transaction
            if remainder_after_date:
                amount_match = re.search(r"([-+]?\d+(?:\.\d{2})?)\s*$", remainder_after_date)
                if amount_match:
                    amount = amount_match.group(1)
                    desc = remainder_after_date[:amount_match.start()].strip()
                    
                    # Try to get merchant from next line
                    merchant = ""
                    if i < len(lines):
                        next_potential_merchant = lines[i].strip()
                        if next_potential_merchant and not date_header_pattern.match(next_potential_merchant):
                            merchant = next_potential_merchant
                            i += 1
                    
                    full_desc = (desc + " " + merchant).strip()[:100]
                    is_income = any(kw in full_desc.lower() for kw in income_keywords)
                    
                    transactions.append({
                        "Date": current_date,
                        "Description": full_desc or "Bank Transaction",
                        "Category": "Income" if is_income else "Expense",
                        "Amount": abs(_normalize_amount(amount)) if is_income else -abs(_normalize_amount(amount))
                    })
            
            # Process all subsequent transaction lines under this date
            while i < len(lines):
                iterations += 1
                if iterations > max_iterations:
                    logger.warning(f"HSBC parser reached iteration limit ({max_iterations}). Stopping to prevent hang.")
                    break
                next_line = lines[i].strip()
                
                # Stop if we hit the next date header
                if date_header_pattern.match(next_line):
                    break
                
                # Skip empty lines
                if not next_line:
                    i += 1
                    continue
                
                # Stop on headers/section markers
                if five_column_header_pattern.search(next_line):
                    i += 1
                    break
                
                # Handle RTP/income transfers
                rtp_match = rtp_pattern_with_amount.match(next_line)
                if rtp_match:
                    amount = rtp_match.group(1)
                    add_income_row(current_date, amount)
                    
                    # Skip the description lines that follow (ANZBAU3..., timestamp, etc)
                    # Start at i + 1 since lines[i] is the RTP line itself, and would
                    # otherwise re-match rtp_pattern_with_amount and stall the scan.
                    j = i + 1
                    while j < len(lines):
                        skip_line = lines[j].strip()
                        if not skip_line:
                            j += 1
                            continue
                        # Stop when we hit another transaction line or date
                        if date_header_pattern.match(skip_line) or eftpos_pattern.match(skip_line) or rtp_pattern_with_amount.match(skip_line):
                            break
                        # Skip timestamp lines like "23JUL2026 18:35:44"
                        if re.match(r"^\d{1,2}[A-Z]{3}\d{2,4}\s+\d{1,2}:\d{2}:\d{2}", skip_line):
                            j += 1
                            break
                        j += 1
                    i = j
                    continue
                
                # Handle RTP without amount (amount on next lines)
                rtp_match_no_amt = rtp_pattern_without_amount.match(next_line)
                if rtp_match_no_amt:
                    found_amount = False
                    # Look ahead for amount line
                    for look_ahead_idx in range(i, min(i + 10, len(lines))):
                        look_ahead_line = lines[look_ahead_idx].strip()
                        # Check if this is an amount line (starts with decimal number)
                        amount_match = re.match(r"^([-+]?\d+(?:\.\d{2})?)\s", look_ahead_line)
                        if amount_match:
                            amount = amount_match.group(1)
                            add_income_row(current_date, amount)
                            # Skip to after the amount line
                            i = look_ahead_idx + 1
                            found_amount = True
                            break
                    if not found_amount:
                        # Skip this line if we couldn't find amount
                        i += 1
                    continue
                
                # Handle EFTPOS transactions
                lower_next = next_line.lower()
                if "rtp" in lower_next or any(kw in lower_next for kw in ["transfer in", "deposit", "refund", "salary", "payroll"]):
                    decimal_amounts = re.findall(r"[-+]?\$?\d[\d,]*\.\d{2}", next_line)
                    if decimal_amounts:
                        add_income_row(current_date, decimal_amounts[0])
                    i += 1
                    continue
                
                # Handle EFTPOS transactions
                eftpos_match = eftpos_pattern.match(next_line)
                if eftpos_match:
                    amount = eftpos_match.group(1)
                    desc = next_line[:eftpos_match.start(1)].strip()
                    
                    # Get merchant from next line if available
                    merchant = ""
                    if i + 1 < len(lines):
                        potential_merchant = lines[i + 1].strip()
                        if potential_merchant and not date_header_pattern.match(potential_merchant) and not eftpos_pattern.match(potential_merchant):
                            merchant = potential_merchant
                            i += 2
                        else:
                            i += 1
                    else:
                        i += 1
                    
                    full_desc = (desc + " " + merchant).strip()[:100]
                    transactions.append({
                        "Date": current_date,
                        "Description": full_desc or "EFTPOS Transaction",
                        "Category": "Expense",
                        "Amount": -abs(_normalize_amount(amount))
                    })
                    continue
                
                # Handle detail lines with timestamp (e.g., "12JUL26 ATMA896 15:59:54 0345 VISA AUD 123.12")
                detail_match = detail_line_pattern.search(next_line)
                if detail_match:
                    # Extract the amount from the end of the line
                    amount_str = detail_match.group(0).strip()
                    amount = amount_str
                    desc = next_line[:detail_match.start()].strip()
                    
                    # Try to get merchant from next line
                    merchant = ""
                    if i < len(lines):
                        potential_merchant = lines[i].strip()
                        if potential_merchant and not date_header_pattern.match(potential_merchant) and not detail_line_pattern.search(potential_merchant):
                            merchant = potential_merchant
                            i += 1
                    
                    full_desc = (desc + " " + merchant).strip()[:100]
                    is_income = any(kw in full_desc.lower() for kw in income_keywords)
                    
                    transactions.append({
                        "Date": current_date,
                        "Description": full_desc or "Bank Transaction",
                        "Category": "Income" if is_income else "Expense",
                        "Amount": abs(_normalize_amount(amount)) if is_income else -abs(_normalize_amount(amount))
                    })
                    i += 1
                    continue
                
                # If line doesn't match any pattern, skip it
                i += 1

    return transactions


def _parse_generic_statement(lines):
    """Parse common statement row layouts without assuming one exact bank format."""
    transactions = []
    date_pattern = re.compile(
        r"^(?P<date>\d{1,2}[/-]\d{1,2}[/-]\d{2,4}|\d{1,2}\s+[A-Za-z]{3}\s+\d{4})\s+"
    )

    for line in lines:
        clean = ' '.join(line.strip().split())
        if not clean or clean.lower().startswith(('date', 'description', 'transaction', 'posted', 'details', 'transaction date')):
            continue
        if not re.search(r'\d', clean):
            continue

        if ',' in clean and clean.count(',') >= 3:
            parts = [p.strip() for p in clean.split(',')]
            if len(parts) >= 4 and re.search(r'\d{1,2}[/-]\d{1,2}[/-]\d{2,4}', parts[0]):
                date_str, desc, debit_text, credit_text = parts[:4]
                debit = _normalize_amount(debit_text)
                credit = _normalize_amount(credit_text)
                if credit > 0:
                    transactions.append({"Date": date_str, "Description": desc or "Bank Transfer", "Category": "Income", "Amount": credit})
                elif debit > 0:
                    transactions.append({"Date": date_str, "Description": desc or "Bank Debit", "Category": "Expense", "Amount": -debit})
                continue

        date_match = date_pattern.match(clean)
        if not date_match:
            continue

        date_str = date_match.group('date')
        remainder = clean[date_match.end():].strip()
        if not remainder:
            continue

        amount_matches = re.findall(r"[-+]?\$?[\d,]+(?:\.\d{2})?", remainder)
        if not amount_matches:
            continue

        desc = remainder
        for amount_text in amount_matches:
            desc = desc.replace(amount_text, '').strip()

        if not desc:
            continue

        # Handle lines with one amount or two amounts (debit and credit)
        if len(amount_matches) >= 2:
            debit = _normalize_amount(amount_matches[-2])
            credit = _normalize_amount(amount_matches[-1])
            if credit > 0:
                transactions.append({
                    "Date": date_str,
                    "Description": desc or "Bank Transfer",
                    "Category": "Income",
                    "Amount": credit
                })
            elif debit > 0:
                transactions.append({
                    "Date": date_str,
                    "Description": desc or "Bank Debit",
                    "Category": "Expense",
                    "Amount": -debit
                })
        else:
            amount = _normalize_amount(amount_matches[0])
            income_keywords = ["salary", "payroll", "deposit", "refund", "cashback", "interest", "transfer", "credit"]
            if any(keyword in desc.lower() for keyword in income_keywords):
                transactions.append({
                    "Date": date_str,
                    "Description": desc or "Statement Entry",
                    "Category": "Income",
                    "Amount": amount
                })
            else:
                transactions.append({
                    "Date": date_str,
                    "Description": desc or "Statement Entry",
                    "Category": "Expense",
                    "Amount": -abs(amount)
                })

    return transactions


def parse_bank_statement_text(statement_text):
    """Parse a scanned or text-based bank statement into a DataFrame."""
    lines = [line for line in (statement_text or '').splitlines() if line.strip()]
    
    # Check for HSBC statement format
    if any("HSBC" in line for line in lines):
        logger.info("HSBC text format detected. Using HSBC text parser.")
        transactions = _parse_hsbc_text_statement(lines)
        if transactions:
            return pd.DataFrame(transactions)
    
    logger.info("Using generic statement parser.")
    transactions = _parse_generic_statement(lines)
    return pd.DataFrame(transactions)


def parse_pdf_tables_to_dataframe(pdf_bytes):
    """Extract all transactions from downloaded bank PDF tables, even when headers vary."""
    rows = []
    try:
        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            for page in pdf.pages:
                for table in page.extract_tables() or []:
                    for row in table:
                        cleaned = [str(cell).strip() if cell is not None else '' for cell in row]
                        if any(cleaned):
                            rows.append(cleaned)
    except Exception as e:
        logger.warning(f"Table extraction failed: {e}")
        return pd.DataFrame()

    if not rows:
        return pd.DataFrame()

    df = pd.DataFrame(rows)
    if df.empty:
        return pd.DataFrame()

    header_candidates = [
        'transaction date', 'date', 'posted date', 'date posted', 'description', 'details',
        'debit', 'credit', 'withdrawal', 'deposit', 'amount', 'amount in', 'amount out'
    ]
    header_index = None
    for idx, row in df.iterrows():
        row_values = [str(cell).lower() for cell in row.tolist()]
        if any(any(candidate in value for candidate in header_candidates) for value in row_values):
            header_index = idx
            break

    if header_index is not None:
        header = [str(cell).lower() for cell in df.iloc[header_index].tolist()]
        data_df = df.iloc[header_index + 1:].reset_index(drop=True)
    else:
        header = []
        data_df = df.reset_index(drop=True)

    transactions = []
    for _, row in data_df.iterrows():
        cells = [str(cell).strip() for cell in row.tolist()]
        if not any(cells):
            continue

        date_candidates = [c for c in cells if re.search(r'\d{1,2}[/-]\d{1,2}[/-]\d{2,4}|\d{4}-\d{2}-\d{2}|\d{1,2}\s+[A-Za-z]{3}\s+\d{4}', c)]
        if not date_candidates:
            continue

        date_val = date_candidates[0]
        money_values = [c for c in cells if re.search(r'[-+]?\$?[\d,]+(?:\.\d{2})?$', c)]
        if not money_values:
            continue

        money_value = [v for v in money_values if v and v not in ('0', '0.00', '$0.00', '0.0')]
        if not money_value:
            continue

        desc_candidates = [c for c in cells if c and c not in date_candidates and c not in money_values]
        desc_val = desc_candidates[0] if desc_candidates else 'Bank Transaction'

        if len(money_values) >= 2:
            credit = next((v for v in money_values if v.startswith('+') or 'credit' in ' '.join(cells).lower()), None)
            debit = next((v for v in money_values if v.startswith('-') or ('debit' in ' '.join(cells).lower() and v == money_values[0])), None)
            if credit is not None:
                amount = _normalize_amount(credit)
                category = 'Income'
            elif debit is not None:
                amount = -abs(_normalize_amount(debit))
                category = 'Expense'
            else:
                amount = _normalize_amount(money_values[0])
                category = 'Expense' if amount < 0 else 'Income'
        else:
            amount = _normalize_amount(money_values[0])
            category = 'Expense' if amount < 0 else 'Income'
            if category == 'Income' and not any(keyword in desc_val.lower() for keyword in ['salary', 'payroll', 'deposit', 'refund', 'cashback', 'credit', 'transfer']):
                category = 'Expense'
                amount = -abs(amount)

        transactions.append({
            'Date': date_val,
            'Description': desc_val,
            'Category': category,
            'Amount': amount,
        })

    return pd.DataFrame(transactions)

def process_uploaded_pdf(file):
    """
    Intelligently processes an uploaded PDF, determines if it's a receipt or statement,
    and returns a DataFrame of found transactions.
    """
    pdf_bytes = file.getvalue()  # Read the bytes once
    logger.info("Inside process uploaded file.")
    logger.info(f"PDF file size: {len(pdf_bytes)/1024/1024:.2f}MB")
    
    text = extract_pdf_text(pdf_bytes)

    if not text.strip():
        logger.warning("No text was extracted from the uploaded PDF.")

    table_df = parse_pdf_tables_to_dataframe(pdf_bytes)
    if not table_df.empty:
        logger.info("Detected bank statement format from table extraction.")
        return apply_statement_year(table_df, text)

    if "HSBC" in text.upper():
        logger.info("HSBC statement format detected. Using text-based HSBC parser.")
        lines = [line for line in text.splitlines() if line.strip()]
        transactions = _parse_hsbc_text_statement(lines)
        if transactions:
            return apply_statement_year(pd.DataFrame(transactions), text)
        logger.warning("HSBC text parser found no transactions, falling back to generic parser.")

    statement_like = any(
        re.search(r"\d{1,2}[/-]\d{1,2}[/-]\d{2,4}", line) and re.search(r"[-+]?\$?[\d,]+(?:\.\d{2})?", line)
        for line in text.splitlines()
    ) or any(keyword in text.lower() for keyword in ["statement period", "transaction date", "debit", "credit", "eftpos", "visa", "bank account"])

    if statement_like:
        logger.info("Detected bank statement format using generic statement parser.")
        df = parse_bank_statement_text(text)
        if not df.empty:
            return apply_statement_year(df, text)

    logger.info("Detected Receipt format.")
    receipt_data = extract_expense_from_pdf(file)
    if receipt_data.get('amount') and receipt_data.get('vendor'):
        return pd.DataFrame([{
            "Date": receipt_data['date'],
            "Description": receipt_data['vendor'],
            "Category": "Expense",
            "Amount": -receipt_data['amount']
        }])
    return pd.DataFrame()

@st.cache_data(ttl=3600)
def get_flat_categories_from_db():
    """Fetches categories from the DB and formats them for selectbox use."""
    engine = get_engine()
    if not engine: return []
    try:
        df = pd.read_sql('SELECT main_category, sub_category FROM "ExpenseCategories" ORDER BY main_category, sub_category', engine)
        return [f"{row.main_category} - {row.sub_category}" for row in df.itertuples()]
    except Exception as e:
        logger.error(f"Failed to fetch categories from DB: {e}")
        return []

def get_main_category(combined_category):
    """Extracts the main category from a 'Main - Sub' string."""
    if " - " in combined_category:
        return combined_category.split(" - ")[0]
    return combined_category

def get_sub_category(combined_category):
    """Extracts the sub-category from a 'Main - Sub' string."""
    if " - " in combined_category:
        return combined_category.split(" - ")[1]
    return ""

def get_category_from_vendor(vendor_name):
    """Assigns a category based on keywords in the vendor name."""
    if not isinstance(vendor_name, str):
        return "Other"

    vendor_upper = vendor_name.upper().strip()

    # --- Step 1: Check the user's custom mapping database first ---
    engine = get_engine()
    if engine:
        try:
            # Find the best match from the user's mapping table
            mappings_df = pd.read_sql('SELECT vendor_keyword, category FROM "VendorCategoryMapping"', engine)
            for _, row in mappings_df.iterrows():
                if row['vendor_keyword'] in vendor_upper:
                    return row['category']
        except Exception as e:
            logger.error(f"Could not query vendor mappings: {e}")

    # --- Step 2: Fallback to the hardcoded keyword map ---
    # Using the new MoneySmart categories
    # This now returns the combined "Main - Sub" category string
    category_map = {
        "Housing - Repairs": ["GRG DRS", "BUNNINGS"],
        "Food - Groceries": ["ALDI", "WOOLWORTHS", "COLES", "BAZAAR", "FRUIT MARK", "BALLARAT BIG BAZZAAR"],
        "Food - Dining Out": ["HJ'S", "MCDONALDS", "SUBWAY", "CANTEEN", "PAPPARICH", "BAKERY", "AUNTY KATIE"],
        "Food - Coffee": ["CAFE", "ARRANDALE"],
        "Transportation - Public Transport": ["MYKI"],
        "Transportation - Fuel": ["TAIBA", "FUEL"],
        "Health & Personal Care - Medication": ["CHEMIST", "PHARMACY", "PRICELINE"],
        "Shopping - Clothing": ["BIG W", "TARGET", "KMART", "BT AND B", "OFFICEWORKS"],
        "Financial & Debt - Other": ["FLEXISCHOOLS", "BANK FEE"],
    }

    for category, keywords in category_map.items():
        if any(keyword in vendor_upper for keyword in keywords):
            return category
            
    return "Other - Miscellaneous" # Default category if no keyword matches

# --- 2. UI & PAGE LOGIC ---

st.set_page_config(page_title="Expense Tracker", layout="wide", page_icon="💳")
check_auth()
display_logout() # Assumes main_app.py has already handled authentication

st.title("🧾 Expense Logging Console")

# Initialize database tables on first run
init_db_tables()

tab_importer, tab_history, tab_categories = st.tabs(["🤖 PDF Importer", "📜 History", "⚙️ Manage Categories"])

with tab_importer:
    st.subheader("Automated PDF Expense Importer")
    st.info("Upload a PDF of a single receipt or a multi-page bank statement.")

    uploaded_file = st.file_uploader("Upload a PDF file", type="pdf", key="expense_pdf_uploader")

    if uploaded_file:
        with st.spinner("Reading and analyzing PDF..."):
            result = process_uploaded_pdf(uploaded_file)
            st.session_state['processed_transactions'] = result
            st.session_state['processed_statement_id'] = statement_id(uploaded_file.getvalue())
            if result.empty:
                st.error(f"⚠️ Parser returned empty DataFrame. Check logs for details.")
            else:
                st.success(f"✅ Detected {len(result)} transactions")

    if 'processed_transactions' in st.session_state:
        df_processed = st.session_state['processed_transactions']
        
        if df_processed.empty:
            st.warning("Could not detect any transactions in the uploaded PDF. Please try another file.")
            del st.session_state['processed_transactions']
        else:
            income_df = df_processed[df_processed['Category'] == 'Income'].copy()
            if not income_df.empty:
                st.subheader("Review Detected Credits")
                st.caption("Approve and classify each credit. Transfers and refunds are not income; bank income may also appear in dividend records.")
                st.caption("Saving the same PDF again skips previously saved rows. Overlapping transactions from different PDFs are not automatically deduplicated.")
                income_df['Source row'] = income_df.index
                income_df['Date'] = income_df['Date'].apply(parse_expense_date)
                income_df['Type'] = 'Unclassified'
                income_df['Approve'] = False
                reviewed_credits = st.data_editor(
                    income_df[['Source row', 'Date', 'Description', 'Amount', 'Type', 'Approve']],
                    column_config={
                        "Source row": None,
                        "Date": st.column_config.DateColumn("Date", format="DD/MM/YYYY"),
                        "Amount": st.column_config.NumberColumn("Amount", format="$%.2f"),
                        "Type": st.column_config.SelectboxColumn("Type", options=['Unclassified', *CREDIT_TYPES], required=True),
                        "Approve": st.column_config.CheckboxColumn("Approve?", default=False),
                    },
                    disabled=['Source row'],
                    width='stretch', hide_index=True,
                    key=f"reviewed_credits_{st.session_state.get('processed_statement_id', 'unknown')}"
                )
                if st.button("Save Approved Credits", key='save_credits'):
                    try:
                        credit_engine = get_engine()
                        if credit_engine is None:
                            raise ValueError("Database connection is unavailable.")
                        saved, skipped = save_reviewed_credits(
                            credit_engine, st.session_state.get('processed_statement_id'), reviewed_credits
                        )
                        st.success(f"Saved {saved} credits; {skipped} already saved from this statement.")
                    except (ValueError, SQLAlchemyError) as exc:
                        st.error(f"Could not save credits: {exc}")
                st.divider()

            st.subheader("Step 1: Review Detected Transactions")
            st.caption("The system has extracted and auto-categorized the following. Please review and approve before saving.")
            
            expenses_df = df_processed[df_processed['Category'] == 'Expense'].copy()
            expenses_df['Amount'] = expenses_df['Amount'].abs()
            expenses_df.rename(columns={'Description': 'Vendor', 'Amount': 'Amount ($)'}, inplace=True)

            # Auto-categorize and store in a new 'CombinedCategory' column
            expenses_df['Category'] = expenses_df['Vendor'].apply(get_category_from_vendor)

            expenses_df['Date'] = expenses_df['Date'].apply(parse_expense_date)
            unresolved_dates = expenses_df['Date'].isna()
            expenses_df['Approve'] = ~unresolved_dates
            if unresolved_dates.any():
                st.warning(
                    f"{int(unresolved_dates.sum())} transaction date(s) are unresolved. "
                    "Enter a full date, including year, before approving them."
                )

            # Store original for comparison
            st.session_state['original_expenses'] = expenses_df.copy()

            edited_df = st.data_editor(
                expenses_df,
                column_config={
                    "Approve": st.column_config.CheckboxColumn("Approve?", default=True),
                    "Date": st.column_config.DateColumn("Date", format="DD/MM/YYYY"),
                    "Category": st.column_config.SelectboxColumn("Category", options=get_flat_categories_from_db(), required=True),
                    "Amount ($)": st.column_config.NumberColumn(format="$%.2f"),
                },
                width='stretch', hide_index=True, num_rows="dynamic"
            )

            st.subheader("Step 2: Visualize and Save")
            approved_transactions = edited_df[edited_df['Approve']]
            invalid_approved_dates = approved_transactions['Date'].isna().any()
            
            if approved_transactions.empty:
                st.warning("No transactions are approved for saving.")
            elif invalid_approved_dates:
                st.warning("Enter a full date, including year, for every approved transaction before saving.")
            else:
                col1, col2 = st.columns([2, 1])
                with col1:
                    expenses_summary = approved_transactions.copy()
                    expenses_summary['MainCategory'] = expenses_summary['Category'].apply(get_main_category)
                    expenses_by_cat = expenses_summary.groupby('MainCategory')['Amount ($)'].sum().reset_index()
                    fig = px.pie(expenses_by_cat, names='MainCategory', values='Amount ($)', title='Spending by Category', hole=0.3)
                    fig.update_traces(textposition='inside', textinfo='percent+label')
                    st.plotly_chart(fig, width='stretch')
                with col2:
                    st.write(f"You are about to save **{len(approved_transactions)}** expenses.")
                    if st.button(f"💾 Save {len(approved_transactions)} Approved Expenses", type="primary", width='stretch'):
                        saved_count = 0
                        with st.spinner("Saving to database and learning your preferences..."):
                            # Compare the final approved version with the original to find changes
                            original_df = st.session_state.get('original_expenses', pd.DataFrame())
                            
                            # --- "Apply to All" and Learning Logic ---
                            for index, approved_row in approved_transactions.iterrows():
                                # Use .get() to avoid errors if index is missing
                                original_row = original_df.loc[index] if index in original_df.index else None
                                if approved_row['Category'] != original_row['Category']:
                                    logger.info(f"Learning new mapping: Vendor '{approved_row['Vendor']}' is now category '{approved_row['Category']}'")
                                    update_vendor_mapping(approved_row['Vendor'], approved_row['Category'])

                                # --- Save to DB ---
                                # Save with the combined category as the description/note
                                main_cat = get_main_category(approved_row['Category'])
                                sub_cat = get_sub_category(approved_row['Category'])
                                if save_expense(approved_row['Date'], approved_row['Vendor'], main_cat, approved_row['Amount ($)'], sub_cat):
                                    saved_count += 1
                        st.success(f"Successfully saved {saved_count} new expenses!")
                        del st.session_state['processed_transactions']
                        # Clear all related session state keys to ensure a clean reset
                        for key in ['original_expenses', 'edited_expenses']:
                            if key in st.session_state:
                                del st.session_state[key]
                        st.rerun()

with tab_history:
    st.subheader("Reviewed Credit History")
    try:
        credit_history = pd.read_sql(
            'SELECT credit_date AS "Date", description AS "Description", credit_type AS "Type", amount AS "Amount" '
            'FROM "CashCredits" ORDER BY credit_date DESC, id DESC LIMIT 50',
            get_engine(),
        )
        if credit_history.empty:
            st.info("No reviewed credits saved yet.")
        else:
            st.caption("Income is separate from transfers and refunds. Dividend income may also be recorded in the dividend tracker.")
            st.dataframe(credit_history.style.format({"Amount": "${:,.2f}"}), width='stretch', hide_index=True)
    except Exception as exc:
        st.error(f"Could not load reviewed credits: {exc}")
    st.divider()
    st.subheader("📊 Spending Over Time")
    try:
        # Fetch all expenses for charting purposes
        all_expenses_df = pd.read_sql('SELECT expense_date, amount FROM "Expenses" ORDER BY expense_date ASC', get_engine())

        if not all_expenses_df.empty:
            all_expenses_df['expense_date'] = pd.to_datetime(all_expenses_df['expense_date'])
            # Create a 'Month' column for grouping (e.g., '2023-01')
            all_expenses_df['Month'] = all_expenses_df['expense_date'].dt.to_period('M').astype(str)
            
            monthly_spending = all_expenses_df.groupby('Month')['amount'].sum().reset_index()
            
            fig = px.bar(monthly_spending, 
                         x='Month', 
                         y='amount', 
                         title='Monthly Spending',
                         labels={'amount': 'Total Spent ($)'},
                         text_auto='.2f')
            fig.update_layout(template="plotly_white")
            st.plotly_chart(fig, width='stretch')
        else:
            st.info("No expense data available to generate charts.")
    except Exception as e:
        st.error(f"Could not generate spending chart: {e}")

    st.divider()
    st.subheader("Recent Expense History")
    try:
        df_expenses = pd.read_sql('SELECT expense_date as "Date", vendor as "Vendor", category as "Category", amount as "Amount", description as "Description" FROM "Expenses" ORDER BY expense_date DESC, id DESC LIMIT 50', get_engine())
        st.dataframe(df_expenses.style.format({"Amount": "${:,.2f}"}), width='stretch', hide_index=True)
    except Exception as e:
        st.info("No expenses logged yet.")

with tab_categories:
    st.subheader("Manage Vendor-to-Category Mappings")
    st.info("Here you can teach the app how to categorize vendors. The system will use these rules for all future imports.")
    try:
        engine = get_engine()
        mapping_df = pd.read_sql('SELECT vendor_keyword, category FROM "VendorCategoryMapping" ORDER BY vendor_keyword', engine)
        
        edited_mappings = st.data_editor(
            mapping_df,
            num_rows="dynamic",
            width='stretch',
            column_config={
                "vendor_keyword": "Vendor Keyword (must be in ALL CAPS)",
                "category": st.column_config.SelectboxColumn("Category", options=get_flat_categories_from_db(), required=True)
            }
        )

        if st.button("Save Category Mappings", type="primary"):
            with st.spinner("Saving your custom rules..."):
                for _, row in edited_mappings.iterrows():
                    if row['vendor_keyword'] and row['category']:
                        update_vendor_mapping(row['vendor_keyword'], row['category'])
            st.success("Category mappings saved!")
            st.rerun()

    except Exception as e:
        st.error(f"Could not load category mappings: {e}")