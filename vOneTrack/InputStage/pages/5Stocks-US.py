import streamlit as st
import psycopg2
import pandas as pd
import yfinance as yf
from datetime import datetime
from sqlalchemy import create_engine
import urllib.parse
import os
import sys

# --- 1. PATH SETUP ---
current_dir = os.path.dirname(os.path.abspath(__file__))
if current_dir not in sys.path:
    sys.path.insert(0, current_dir)

from auth import check_auth, logout
check_auth()
logout()
from utils import show_sync_status
from Portfolio_updater import PortfolioUpdater
from portfolio_metrics import calculate_cagr, calculate_cost_aud, calculate_return_percentage

# --- 2. CONFIGURATION ---

# --- 3. DATA FETCHING (Defined BEFORE calling) ---
def get_engine():
    """Utility to create a SQLAlchemy engine to resolve Pandas UserWarnings."""
    user = urllib.parse.quote_plus(st.secrets['supabase']['user'])
    password = urllib.parse.quote_plus(st.secrets['supabase']['password'])
    host = st.secrets['supabase']['host']
    port = st.secrets['supabase']['port']
    database = st.secrets['supabase']['database']
    db_url = f"postgresql+psycopg2://{user}:{password}@{host}:{port}/{database}"
    return create_engine(db_url)

def get_us_stock_data():
    engine = get_engine()
    query = """
    SELECT "Ticker", 'USA' as "Country", "Units", "Purchase_Value",
           "Exchange_Rate", "Live_Price", "Purchase_Date" as "First_Buy_Date"
    FROM "Investment" 
    WHERE "Country" = 'USA' AND "Investment_Type" <> 'ETF'
    """
    df = pd.read_sql_query(query, engine)
    return df

@st.cache_data(ttl=3600)
def fetch_us_sparklines(df):
    histories = []
    for ticker in df['Ticker']:
        try:
            h = yf.download(ticker, period="7d", interval="1d", progress=False)['Close']
            histories.append(h.tolist())
        except:
            histories.append([])
    df['7D Trend'] = histories
    return df

def color_metric(val):
    if isinstance(val, (int, float)):
        return f'color: {"#d62728" if val < 0 else "#2ca02c"}; font-weight: bold;'
    return ''

def get_detailed_us_stock_rows():
    engine = get_engine() # Initialize engine here
    # Filters for US stocks that are NOT ETFs
    query = """
    SELECT "Ticker", "Purchase_Date", "Units", 
           "Purchase_Price", "Purchase_Value", "Exchange_Rate",
           "Live_Price", "Account_Platform"
    FROM "Investment" 
    WHERE "Country" = 'USA' AND "Investment_Type" <> 'ETF'
    ORDER BY "Purchase_Date" DESC
    """
    df = pd.read_sql_query(query, engine)
    return df

# --- 4. PAGE UI SETUP ---
st.set_page_config(page_title="US Stocks", layout="wide")
show_sync_status() # Sidebar Green Dot

st.title("🇺🇸 US Equity Analytics")
st.caption("Individual US Holdings with Live AUD Conversion")

# --- 5. EXECUTION & MATH ENGINE ---
df_raw = get_us_stock_data()
updater = PortfolioUpdater()
rates = updater.get_live_exchange_rates()
usd_aud_rate = rates.get('USA')

if not df_raw.empty:
    df_raw['Cost_AUD'] = df_raw.apply(
        lambda row: calculate_cost_aud(
            row['Purchase_Value'], row['Country'], row['Exchange_Rate'], rates
        ),
        axis=1,
    )
    df_raw = df_raw.groupby('Ticker').agg(
        Units=('Units', 'sum'),
        Total_Cost_AUD=('Cost_AUD', lambda values: values.sum(min_count=1)),
        Live_Price=('Live_Price', 'max'),
        First_Buy_Date=('First_Buy_Date', 'min'),
    ).reset_index()
    if usd_aud_rate is None:
        st.error("Unable to calculate US holdings: the USD-to-AUD rate is unavailable.")
        st.stop()
    
    # Value = (Units * USD_Price * USD_AUD_Rate)
    df_raw['Current Value AUD'] = (df_raw['Units'] * df_raw['Live_Price']) * usd_aud_rate
    
    # Profit = Value_AUD - Cost_AUD (DB stores cost in AUD)
    df_raw['Total Return AUD ($)'] = df_raw['Current Value AUD'] - df_raw['Total_Cost_AUD']
    df_raw['Total Return (%)'] = df_raw.apply(
        lambda row: calculate_return_percentage(row['Current Value AUD'], row['Total_Cost_AUD']),
        axis=1,
    )
    
    # CAGR Logic
    today = datetime.now()
    df_raw['First_Buy_P'] = pd.to_datetime(df_raw['First_Buy_Date'], dayfirst=True, format='mixed', errors='coerce')
    df_raw['Years_Held'] = (today - df_raw['First_Buy_P']).dt.days / 365.25
    df_raw['Est. Return/Year (%)'] = df_raw.apply(
        lambda row: calculate_cagr(
            row['Current Value AUD'], row['Total_Cost_AUD'], row['Years_Held']
        ),
        axis=1,
    )

    df = fetch_us_sparklines(df_raw)

    # --- TOP LEVEL METRICS ---
    m1, m2, m3 = st.columns(3)
    
    total_val_aud = df['Current Value AUD'].sum()
    total_cost_aud = df['Total_Cost_AUD'].sum()
    total_profit_aud = df['Total Return AUD ($)'].sum()
    
    m1.metric("Total US Value (AUD)", f"${total_val_aud:,.2f}")
    
    overall_ret_pct = calculate_return_percentage(total_val_aud, total_cost_aud)
    m2.metric(
        "Total US Profit (AUD)",
        f"${total_profit_aud:,.2f}",
        delta=f"{overall_ret_pct:.2f}%" if overall_ret_pct is not None else "N/A",
    )
    
    avg_cagr = df['Est. Return/Year (%)'].mean()
    m3.metric("Approx. Annualized Return", f"{avg_cagr:.2f}%" if pd.notna(avg_cagr) else "N/A")
    st.caption("Annualized estimates use each ticker's earliest purchase date and total cost basis.")
    st.divider()

    # --- DATA TABLE ---
    st.dataframe(
        df.style.map(color_metric, subset=['Total Return AUD ($)', 'Total Return (%)', 'Est. Return/Year (%)']),
        column_config={
            "7D Trend": st.column_config.LineChartColumn("7D History", width="medium"),
            "Units": st.column_config.NumberColumn("Units", format="%.0f"),
            "Live_Price": st.column_config.NumberColumn("Price (USD)", format="$%.2f"),
            "Current Value AUD": st.column_config.NumberColumn("Value (AUD)", format="$%.2f"),
            "Total Return AUD ($)": st.column_config.NumberColumn("Profit (AUD)", format="$%.2f"),
            "Total Return (%)": st.column_config.NumberColumn("Return %", format="%.2f%%"),
            "Est. Return/Year (%)": st.column_config.NumberColumn("Annualized Return (approx.)", format="%.2f%%"),
        },
        column_order=(
            "Ticker", "7D Trend", "Units", "Live_Price", 
            "Current Value AUD", "Total Return AUD ($)", "Total Return (%)", "Est. Return/Year (%)"
        ),
        hide_index=True,
        width='stretch'
    )
    
    st.caption(f"💱 Using Live FX Rate: 1 USD = {usd_aud_rate:.2f} AUD")

    st.divider()
st.subheader("📄 Detailed US Transaction History")
df_details = get_detailed_us_stock_rows()

if not df_details.empty:
    if usd_aud_rate is None:
        st.error("Unable to calculate US transaction values: the USD-to-AUD rate is unavailable.")
        st.stop()
    df_details['Cost_AUD'] = df_details.apply(
        lambda row: calculate_cost_aud(
            row['Purchase_Value'], 'USA', row['Exchange_Rate'], rates
        ),
        axis=1,
    )
    # Use the same FX rate from your summary logic
    df_details['Value_AUD'] = (df_details['Units'] * df_details['Live_Price']) * usd_aud_rate
    df_details['Profit_AUD'] = df_details['Value_AUD'] - df_details['Cost_AUD']
    df_details['Growth_%'] = df_details.apply(
        lambda row: calculate_return_percentage(row['Value_AUD'], row['Cost_AUD']),
        axis=1,
    )

    st.dataframe(
        df_details.style.map(color_metric, subset=['Profit_AUD', 'Growth_%']),
        column_config={
            "Purchase_Date": st.column_config.DateColumn("Date"),
            "Units": st.column_config.NumberColumn("Qty", format="%.0f"),
            "Purchase_Price": st.column_config.NumberColumn("Buy (USD)", format="$%.2f"),
            "Cost_AUD": st.column_config.NumberColumn("Cost (AUD)", format="$%.2f"),
            "Value_AUD": st.column_config.NumberColumn("Value (AUD)", format="$%.2f"),
            "Profit_AUD": st.column_config.NumberColumn("P/L", format="$%.2f"),
            "Growth_%": st.column_config.NumberColumn("%", format="%.2f%%"),
        },
        column_order=("Ticker", "Purchase_Date", "Units", "Purchase_Price", "Cost_AUD", "Value_AUD", "Profit_AUD", "Growth_%"),
        hide_index=True, width='stretch'
    )

else:
    st.info("No US Stock data found.")
