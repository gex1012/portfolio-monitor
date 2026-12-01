from __future__ import annotations

import datetime as dt
import html
import json
import os
import re
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import altair as alt
import numpy as np
import pandas as pd
import streamlit as st


from industry_allocation import build_industry_allocation, classify_security
from core_loader import load_core
from corporate_actions import SplitQuotePending


ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
LOCAL_TRADES_PATH = DATA_DIR / "streamlit_trades.json"
LOCAL_TRADE_DELETED_PATH = DATA_DIR / "streamlit_deleted_trade_ids.json"
LOCAL_OPTION_OI_PATH = DATA_DIR / "option_oi_history.json"
LOCAL_DIVIDEND_PATH = DATA_DIR / "dividend_records.json"
LOCAL_DIVIDEND_DELETED_PATH = DATA_DIR / "dividend_deleted_ids.json"
BROKERS = ["国投", "浙商"]
DEFAULT_BROKER = "国投"
# Initial equity per broker, in the currency the money actually sits in.
# Guotou HKD: opening cash 955,878.08 + legacy net sales 1,571,809.42 (0836.HK)
# and 1,769,329.09 (9618.HK) + legacy 0836.HK net dividend 9,185.74.
# Guotou USD: the legacy 9618.HK net dividend arrived, and stayed, in USD, so it
# is translated at the live rate like every other USD amount. Fixing it in HKD
# would book its exchange-rate movement as trading PnL.
BROKER_BASE = {
    "国投": {"HKD": 4_306_202.33, "USD": 7_366.50},
    "浙商": {"HKD": 2_000_000.0},
}


def broker_base_usd(broker: str, fx: dict[str, float]) -> float:
    return sum(
        amount * (1.0 if currency == "USD" else fx.get(currency, 1 / 7.8))
        for currency, amount in BROKER_BASE.get(broker, {}).items()
    )


def broker_base_hkd(broker: str, fx: dict[str, float]) -> float:
    return broker_base_usd(broker, fx) / fx.get("HKD", 1 / 7.8)


# Currency conversions from broker statements: (date, HKD paid, USD received).
# Trades and dividends are translated at the live rate, so without these the
# dashboard ignores what the HKD actually bought and equity sits above the
# statement. FX PnL of a conversion = USD received * live rate - HKD paid.
BROKER_FX_CONVERSIONS: dict[str, list[tuple[str, float, float]]] = {
    "国投": [
        ("2026-04-15", 183_952.61, 23_386.68), ("2026-04-17", 388_503.19, 49_458.72),
        ("2026-04-20", 172_725.53, 21_973.86), ("2026-04-22", 155_913.46, 19_839.60),
        ("2026-04-23", 179_584.69, 22_845.60), ("2026-04-27", 198_112.43, 25_188.48),
        ("2026-04-29", 157_937.86, 20_080.08), ("2026-04-30", 211_942.90, 26_954.80),
        ("2026-05-04", 237_217.59, 30_174.98), ("2026-05-06", 93_384.43, 11_875.23),
        ("2026-05-07", 162_078.29, 20_621.96), ("2026-05-13", 140_681.98, 17_905.76),
        ("2026-05-22", 287_431.84, 36_551.73), ("2026-05-26", 138_135.14, 17_565.06),
        ("2026-05-29", 177_413.44, 22_563.36), ("2026-06-11", 235_536.54, 29_951.62),
        ("2026-06-23", 124_821.91, 15_864.10), ("2026-07-03", 52_794.93, 6_707.44),
    ],
    # Zheshang's statements open on 2026-08-03 with USD 255,000.00 and no HKD.
    # The funding conversion itself is not on any statement supplied; this row
    # bridges the HKD 2,000,000 initial equity to that opening USD balance.
    "浙商": [("2026-07-31", 2_000_000.00, 255_000.00)],
}
# Interest charged by the broker: (date, currency, amount).
BROKER_INTEREST: dict[str, list[tuple[str, str, float]]] = {
    "国投": [("2026-05-29", "HKD", -207.81)],
}


def broker_fx_pnl_usd(broker: str, fx: dict[str, float]) -> float:
    hkd_rate = fx.get("HKD", 1 / 7.8)
    return sum(usd - hkd * hkd_rate for _, hkd, usd in BROKER_FX_CONVERSIONS.get(broker, []))


def broker_interest_usd(broker: str, fx: dict[str, float]) -> float:
    return sum(
        amount * (1.0 if currency == "USD" else fx.get(currency, 1 / 7.8))
        for _, currency, amount in BROKER_INTEREST.get(broker, [])
    )


def dividend_net_usd(row: dict[str, Any], fx: dict[str, float]) -> float:
    """Net dividend in USD at the live rate, like trades. The stored net_usd was
    fixed at the rate on the day it was entered, which leaves HKD dividends a
    few dollars away from the cash that is really in the account."""
    currency = clean_text(row.get("currency")).upper()
    if currency and currency != "USD" and currency in fx and clean_text(row.get("net_amount")):
        return to_float(row.get("net_amount")) * fx[currency]
    return to_float(row.get("net_usd"))
TRADE_HEADERS = [
    "id",
    "date",
    "side",
    "symbol",
    "fmp_symbol",
    "name",
    "quantity",
    "price",
    "currency",
    "fee",
    "note",
    "source",
    "created_by",
    "created_at",
    "broker",
]
AUDIT_HEADERS = ["timestamp", "user", "action", "symbol", "side", "quantity", "price", "note"]
OPTION_OI_HEADERS = [
    "date",
    "symbol",
    "total_call_oi",
    "total_put_oi",
    "put_call_oi_ratio",
    "call_put_oi_ratio",
    "nearest_expiry",
    "nearest_max_call_oi_strike",
    "nearest_max_call_oi",
    "nearest_max_put_oi_strike",
    "nearest_max_put_oi",
    "source",
    "timestamp",
]
DIVIDEND_HEADERS = [
    "id",
    "date",
    "symbol",
    "shares",
    "dividend_per_share",
    "currency",
    "gross_amount",
    "tax_rate",
    "tax_amount",
    "fee",
    "net_amount",
    "fx_to_usd",
    "net_usd",
    "announcement_ex_date",
    "announcement_record_date",
    "announcement_payment_date",
    "announcement_note",
    "source",
    "created_by",
    "created_at",
    "broker",
]


st.set_page_config(page_title="Equity PnL Monitor", page_icon="📈", layout="wide")


def secret_value(*path: str, default: Any = None) -> Any:
    cur: Any = st.secrets
    try:
        for key in path:
            cur = cur[key]
        return cur
    except Exception:
        return default


def configure_core() -> Any:
    api_key = secret_value("fmp", "api_key", default=os.environ.get("FMP_API_KEY", ""))
    if api_key:
        os.environ["FMP_API_KEY"] = str(api_key)
    core = load_core(ROOT / "app.py")
    core.CONFIG["api_key"] = str(api_key or core.CONFIG.get("api_key", ""))
    core.CONFIG["account_base_hkd"] = float(secret_value("account", "base_hkd", default=core.CONFIG.get("account_base_hkd", 4_000_000)))
    core.CONFIG["share_password"] = str(secret_value("auth", "viewer_password", default=core.CONFIG.get("share_password", "")))
    return core


core = configure_core()


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def to_float(value: Any) -> float:
    try:
        return core.to_number(value)
    except Exception:
        try:
            return float(str(value).replace(",", ""))
        except Exception:
            return 0.0


def clean_text(value: Any) -> str:
    text = "" if value is None else str(value)
    if text.lower() in {"nan", "none"}:
        return ""
    return text.strip()


LEDGER_TIMEZONE = "Asia/Hong_Kong"


def local_date(value: Any) -> dt.date | None:
    """Calendar date (UTC+8) of a stored trade or dividend date.

    The cloud ledger returns a date as the UTC instant of midnight UTC+8, so
    2026-06-29 comes back as 2026-06-28T16:00:00.000Z. Taking the first ten
    characters gives the previous day; convert to UTC+8 first.
    """
    text = clean_text(value)
    if not text:
        return None
    timestamp = pd.to_datetime(text, errors="coerce")
    if pd.isna(timestamp):
        return None
    if timestamp.tzinfo is not None:
        timestamp = timestamp.tz_convert(LEDGER_TIMEZONE)
    return timestamp.date()


def local_date_text(value: Any) -> str:
    day = local_date(value)
    return day.isoformat() if day else clean_text(value)[:10]


def with_local_dates(frame: pd.DataFrame, column: str = "date") -> pd.DataFrame:
    """Copy of a table with its date column shown as UTC+8 calendar dates."""
    if frame.empty or column not in frame.columns:
        return frame
    shown = frame.copy()
    shown[column] = shown[column].map(local_date_text)
    return shown


def google_sheet_enabled() -> bool:
    return bool(secret_value("google_sheets", "sheet_id", default="") and secret_value("gcp_service_account", "client_email", default=""))


def apps_script_enabled() -> bool:
    return bool(secret_value("apps_script", "url", default=""))


def cloud_ledger_enabled() -> bool:
    return apps_script_enabled() or google_sheet_enabled()


def apps_script_call(action: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    url = str(secret_value("apps_script", "url", default="")).strip()
    if not url:
        raise RuntimeError("Apps Script URL is not configured.")
    body = {
        "token": str(secret_value("apps_script", "token", default="")),
        "action": action,
        **(payload or {}),
    }
    raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=raw,
        headers={"Content-Type": "application/json; charset=utf-8", "User-Agent": "EquityPnLMonitor/1.0"},
        method="POST",
    )
    last_error: Exception | None = None
    attempts = 2 if action.startswith("read_") else 1
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(req, timeout=60) as response:
                data = json.loads(response.read().decode("utf-8"))
            break
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8")[:500]
            except Exception:
                detail = ""
            raise RuntimeError(f"Apps Script HTTP {exc.code} while running {action}. {detail}") from exc
        except TimeoutError as exc:
            last_error = exc
            if attempt + 1 < attempts:
                time.sleep(1.0)
                continue
            raise RuntimeError(f"Apps Script request timed out while running {action}.") from exc
        except urllib.error.URLError as exc:
            last_error = exc
            if attempt + 1 < attempts and "timed out" in str(exc).lower():
                time.sleep(1.0)
                continue
            raise
    else:
        raise RuntimeError(f"Apps Script request failed: {last_error}")
    if not data.get("ok"):
        raise RuntimeError(str(data.get("error") or f"Apps Script action failed: {action}"))
    return data


def service_account_info() -> dict[str, Any]:
    info = secret_value("gcp_service_account", default={})
    if isinstance(info, str):
        return json.loads(info)
    return dict(info)


@st.cache_resource(show_spinner=False)
def get_spreadsheet() -> Any:
    import gspread
    from google.oauth2.service_account import Credentials

    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
    ]
    creds = Credentials.from_service_account_info(service_account_info(), scopes=scopes)
    client = gspread.authorize(creds)
    return client.open_by_key(str(secret_value("google_sheets", "sheet_id")))


def get_worksheet(name: str, headers: list[str]) -> Any | None:
    if not google_sheet_enabled():
        return None
    spreadsheet = get_spreadsheet()
    try:
        worksheet = spreadsheet.worksheet(name)
    except Exception:
        worksheet = spreadsheet.add_worksheet(title=name, rows=1000, cols=max(20, len(headers)))
    existing = worksheet.row_values(1)
    if not existing:
        worksheet.update([headers], "A1")
    return worksheet


def read_sheet_rows(name: str, headers: list[str]) -> list[dict[str, Any]]:
    worksheet = get_worksheet(name, headers)
    if worksheet is None:
        return []
    rows = worksheet.get_all_records()
    return [dict(row) for row in rows]


def append_sheet_row(name: str, headers: list[str], row: dict[str, Any]) -> None:
    worksheet = get_worksheet(name, headers)
    if worksheet is None:
        raise RuntimeError("Google Sheets is not configured.")
    worksheet.append_row([row.get(col, "") for col in headers], value_input_option="USER_ENTERED")


def load_local_rows() -> list[dict[str, Any]]:
    if not LOCAL_TRADES_PATH.exists():
        return []
    try:
        data = json.loads(LOCAL_TRADES_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def load_local_trade_deleted_ids() -> set[str]:
    if not LOCAL_TRADE_DELETED_PATH.exists():
        return set()
    try:
        data = json.loads(LOCAL_TRADE_DELETED_PATH.read_text(encoding="utf-8"))
        return {clean_text(x) for x in data if clean_text(x)} if isinstance(data, list) else set()
    except Exception:
        return set()


def save_local_trade_deleted_ids(ids: set[str]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    LOCAL_TRADE_DELETED_PATH.write_text(json.dumps(sorted(ids), ensure_ascii=False, indent=2), encoding="utf-8")


def append_local_row(row: dict[str, Any]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    rows = load_local_rows()
    rows.append(row)
    LOCAL_TRADES_PATH.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")


def upsert_local_trade(row: dict[str, Any]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    trade = normalize_trade(row)
    rows = load_local_rows()
    found = False
    for idx, existing in enumerate(rows):
        if clean_text(existing.get("id")) == clean_text(trade.get("id")):
            rows[idx] = trade
            found = True
            break
    if not found:
        rows.append(trade)
    LOCAL_TRADES_PATH.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")


def delete_local_trade(trade_id: str) -> None:
    target = clean_text(trade_id)
    rows = [row for row in load_local_rows() if clean_text(row.get("id")) != target]
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    LOCAL_TRADES_PATH.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    deleted_ids = load_local_trade_deleted_ids()
    deleted_ids.add(target)
    save_local_trade_deleted_ids(deleted_ids)


def normalize_trade(row: dict[str, Any]) -> dict[str, Any]:
    date = clean_text(row.get("date"))
    is_imported = clean_text(row.get("source")) == "initial_excel" or clean_text(row.get("id")).startswith("excel-")
    # Undated initial imports precede subsequent trades; never turn them into today's buys.
    if not date and not is_imported:
        date = dt.date.today().isoformat()
    symbol = clean_text(row.get("symbol"))
    if symbol.upper() in {"LOT", "LOTS", "SHARE", "SHARES"}:
        note_symbols = re.findall(r"\b(\d{3,5})(?:\.HK)?\b", clean_text(row.get("note")), flags=re.I)
        if note_symbols:
            symbol = note_symbols[-1].upper()
    raw_fmp_symbol = clean_text(row.get("fmp_symbol"))
    if raw_fmp_symbol.upper() in {"LOT", "LOTS", "SHARE", "SHARES"}:
        raw_fmp_symbol = ""
    fmp_symbol = core.fmp_symbol(raw_fmp_symbol or symbol)
    broker = clean_text(row.get("broker")) or DEFAULT_BROKER
    if broker not in BROKERS:
        broker = DEFAULT_BROKER
    currency = clean_text(row.get("currency")) or core.infer_currency(symbol)
    side = clean_text(row.get("side")).upper() or "BUY"
    qty = abs(to_float(row.get("quantity")))
    price = to_float(row.get("price"))
    fee = abs(to_float(row.get("fee"))) or core.calculated_fee(
        fmp_symbol, qty, price, currency, broker=broker, side=side,
        trade_date=clean_text(row.get("date")) or dt.date.today().isoformat(),
    )
    return {
        "id": clean_text(row.get("id")) or f"trade-{int(time.time() * 1000)}",
        "date": date,
        "side": "SELL" if side.startswith("S") else "BUY",
        "symbol": symbol,
        "fmp_symbol": fmp_symbol,
        "name": clean_text(row.get("name")) or symbol,
        "broker": broker,
        "quantity": qty,
        "price": price,
        "currency": currency,
        "fee": fee,
        "note": clean_text(row.get("note")),
        "source": clean_text(row.get("source")) or "streamlit",
        "created_by": clean_text(row.get("created_by")) or "unknown",
        "created_at": clean_text(row.get("created_at")) or now_iso(),
    }


def merge_trade_rows(base_rows: list[dict[str, Any]], local_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    deleted_ids = load_local_trade_deleted_ids()
    merged: dict[str, dict[str, Any]] = {}
    for row in base_rows + local_rows:
        trade = normalize_trade(row)
        trade_id = clean_text(trade.get("id"))
        if trade_id and trade_id not in deleted_ids:
            merged[trade_id] = trade
    return list(merged.values())


@st.cache_data(ttl=30, show_spinner=False)
def load_trades_cached(cache_key: str) -> list[dict[str, Any]]:
    if apps_script_enabled():
        rows = apps_script_call("read_trades").get("rows", [])
        return [normalize_trade(row) for row in rows if clean_text(row.get("symbol"))]
    if google_sheet_enabled():
        rows = read_sheet_rows(str(secret_value("google_sheets", "trades_worksheet", default="Trades")), TRADE_HEADERS)
        return [normalize_trade(row) for row in rows if clean_text(row.get("symbol"))]
    initial = core.excel_transactions()
    rows = initial.get("transactions", []) if initial.get("ok") else []
    return merge_trade_rows([row for row in rows if clean_text(row.get("symbol"))], load_local_rows())


def load_trades() -> list[dict[str, Any]]:
    key = "cloud" if cloud_ledger_enabled() else str(LOCAL_TRADES_PATH.stat().st_mtime if LOCAL_TRADES_PATH.exists() else 0)
    try:
        return load_trades_cached(key)
    except Exception as exc:
        st.warning(f"Cloud trade ledger unavailable. Using local fallback for this run. Detail: {exc}")
        initial = core.excel_transactions()
        rows = initial.get("transactions", []) if initial.get("ok") else []
        rows.extend(load_local_rows())
        return [normalize_trade(row) for row in rows if clean_text(row.get("symbol"))]


def append_trade(row: dict[str, Any]) -> None:
    trade = normalize_trade(row)
    audit = {
        "timestamp": now_iso(),
        "user": trade["created_by"],
        "action": "ADD_TRADE",
        "symbol": trade["fmp_symbol"],
        "side": trade["side"],
        "quantity": trade["quantity"],
        "price": trade["price"],
        "note": trade["note"],
    }
    if apps_script_enabled():
        # A retry after a lost response must not append the same confirmed trade twice.
        existing = apps_script_call("read_trades").get("rows", [])
        for row in existing:
            if clean_text(row.get("id")) == trade["id"]:
                saved = normalize_trade(row)
                fields = ["side", "fmp_symbol", "broker", "quantity", "price", "currency", "fee"]
                if any(saved[key] != trade[key] for key in fields):
                    raise ValueError("Trade ID already exists with different details. Refresh records before saving.")
                load_trades_cached.clear()
                return
        apps_script_call("append_trade", {"trade": trade, "audit": audit})
    elif google_sheet_enabled():
        append_sheet_row(str(secret_value("google_sheets", "trades_worksheet", default="Trades")), TRADE_HEADERS, trade)
        append_sheet_row(str(secret_value("google_sheets", "audit_worksheet", default="Audit Log")), AUDIT_HEADERS, audit)
    else:
        append_local_row(trade)
    load_trades_cached.clear()


def update_trade_record(row: dict[str, Any], user: str) -> str:
    trade = normalize_trade(row)
    audit = {
        "timestamp": now_iso(),
        "user": user,
        "action": "UPDATE_TRADE",
        "symbol": trade["fmp_symbol"],
        "side": trade["side"],
        "quantity": trade["quantity"],
        "price": trade["price"],
        "note": f"Updated trade {trade['id']}: {trade['note']}",
    }
    if apps_script_enabled():
        try:
            apps_script_call("update_trade", {"trade": trade, "audit": audit})
            load_trades_cached.clear()
            return "cloud"
        except Exception as exc:
            upsert_local_trade(trade)
            load_trades_cached.clear()
            return f"local_fallback:{exc}"
    if google_sheet_enabled():
        try:
            raise RuntimeError("Direct Google Sheets update is not enabled in this local mode.")
        except Exception as exc:
            upsert_local_trade(trade)
            load_trades_cached.clear()
            return f"local_fallback:{exc}"
    upsert_local_trade(trade)
    load_trades_cached.clear()
    return "local"


def delete_trade_record(trade_id: str, trade: dict[str, Any], user: str) -> str:
    target = clean_text(trade_id)
    audit = {
        "timestamp": now_iso(),
        "user": user,
        "action": "DELETE_TRADE",
        "symbol": clean_text(trade.get("fmp_symbol") or trade.get("symbol")),
        "side": clean_text(trade.get("side")),
        "quantity": to_float(trade.get("quantity")),
        "price": to_float(trade.get("price")),
        "note": f"Deleted trade {target}: {clean_text(trade.get('note'))}",
    }
    if apps_script_enabled():
        try:
            apps_script_call("delete_trade", {"id": target, "audit": audit})
            load_trades_cached.clear()
            return "cloud"
        except Exception as exc:
            delete_local_trade(target)
            load_trades_cached.clear()
            return f"local_fallback:{exc}"
    if google_sheet_enabled():
        try:
            raise RuntimeError("Direct Google Sheets delete is not enabled in this local mode.")
        except Exception as exc:
            delete_local_trade(target)
            load_trades_cached.clear()
            return f"local_fallback:{exc}"
    delete_local_trade(target)
    load_trades_cached.clear()
    return "local"


def load_audit() -> list[dict[str, Any]]:
    if apps_script_enabled():
        return list(apps_script_call("read_audit").get("rows", []))
    if not google_sheet_enabled():
        return []
    return read_sheet_rows(str(secret_value("google_sheets", "audit_worksheet", default="Audit Log")), AUDIT_HEADERS)


CURRENCY_SYMBOLS = {"USD": "$", "HKD": "HK$", "CNY": "¥", "EUR": "€", "GBP": "£", "JPY": "¥", "SGD": "S$"}


def currency_amount(value: Any, currency: str) -> str:
    symbol = CURRENCY_SYMBOLS.get(clean_text(currency).upper(), clean_text(currency).upper() + " ")
    num = to_float(value)
    return f"{symbol}{num:,.2f}" if num >= 0 else f"-{symbol}{abs(num):,.2f}"


def normalize_dividend_row(row: dict[str, Any]) -> dict[str, Any]:
    clean = {key: row.get(key, "") for key in DIVIDEND_HEADERS}
    clean["id"] = clean_text(clean.get("id")) or f"div-{int(time.time() * 1000)}"
    clean["date"] = clean_text(clean.get("date")) or dt.date.today().isoformat()
    clean["symbol"] = clean_text(clean.get("symbol")).upper()
    # Older Apps Script deployments omit the broker column; retain it in source too.
    source_broker = re.search(r"(?:^|\|)broker=([^|]+)", clean_text(clean.get("source")))
    clean["broker"] = clean_text(clean.get("broker")) or (source_broker.group(1) if source_broker else DEFAULT_BROKER)
    if clean["broker"] not in BROKERS:
        clean["broker"] = DEFAULT_BROKER
    clean["currency"] = clean_text(clean.get("currency")).upper() or "USD"
    source = clean_text(clean.get("source")).split("|broker=", 1)[0] or "manual"
    clean["source"] = f"{source}|broker={clean['broker']}"
    clean["created_by"] = clean_text(clean.get("created_by")) or "unknown"
    clean["created_at"] = clean_text(clean.get("created_at")) or now_iso()
    for key in ["shares", "dividend_per_share", "gross_amount", "tax_rate", "tax_amount", "fee", "net_amount", "fx_to_usd", "net_usd"]:
        clean[key] = to_float(clean.get(key))
    return clean


def load_local_dividend_records() -> list[dict[str, Any]]:
    if not LOCAL_DIVIDEND_PATH.exists():
        return []
    try:
        data = json.loads(LOCAL_DIVIDEND_PATH.read_text(encoding="utf-8"))
        return [normalize_dividend_row(row) for row in data] if isinstance(data, list) else []
    except Exception:
        return []


def load_local_dividend_deleted_ids() -> set[str]:
    if not LOCAL_DIVIDEND_DELETED_PATH.exists():
        return set()
    try:
        data = json.loads(LOCAL_DIVIDEND_DELETED_PATH.read_text(encoding="utf-8"))
        return {clean_text(x) for x in data if clean_text(x)} if isinstance(data, list) else set()
    except Exception:
        return set()


def save_local_dividend_deleted_ids(ids: set[str]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    LOCAL_DIVIDEND_DELETED_PATH.write_text(json.dumps(sorted(ids), ensure_ascii=False, indent=2), encoding="utf-8")


def merge_dividend_records(cloud_rows: list[dict[str, Any]], local_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    deleted_ids = load_local_dividend_deleted_ids()
    merged: dict[str, dict[str, Any]] = {}
    for row in cloud_rows + local_rows:
        record = normalize_dividend_row(row)
        record_id = clean_text(record.get("id"))
        if record_id and record_id not in deleted_ids:
            merged[record_id] = record
    return list(merged.values())


def append_local_dividend_record(row: dict[str, Any]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    rows = load_local_dividend_records()
    rows.append(normalize_dividend_row(row))
    LOCAL_DIVIDEND_PATH.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")


def upsert_local_dividend_record(row: dict[str, Any]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    record = normalize_dividend_row(row)
    rows = load_local_dividend_records()
    found = False
    for idx, existing in enumerate(rows):
        if clean_text(existing.get("id")) == clean_text(record.get("id")):
            rows[idx] = record
            found = True
            break
    if not found:
        rows.append(record)
    LOCAL_DIVIDEND_PATH.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")


def delete_local_dividend_record(record_id: str) -> None:
    target = clean_text(record_id)
    rows = [row for row in load_local_dividend_records() if clean_text(row.get("id")) != target]
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    LOCAL_DIVIDEND_PATH.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    deleted_ids = load_local_dividend_deleted_ids()
    deleted_ids.add(target)
    save_local_dividend_deleted_ids(deleted_ids)


@st.cache_data(ttl=60, show_spinner=False)
def load_dividend_records_cached(cache_key: str) -> list[dict[str, Any]]:
    if apps_script_enabled():
        rows = apps_script_call("read_dividend_records").get("rows", [])
        cloud_rows = [normalize_dividend_row(row) for row in rows if clean_text(row.get("symbol"))]
        return merge_dividend_records(cloud_rows, load_local_dividend_records())
    return merge_dividend_records([], load_local_dividend_records())


def load_dividend_records() -> list[dict[str, Any]]:
    key = "cloud" if apps_script_enabled() else str(LOCAL_DIVIDEND_PATH.stat().st_mtime if LOCAL_DIVIDEND_PATH.exists() else 0)
    try:
        return load_dividend_records_cached(key)
    except Exception:
        return load_local_dividend_records()


def is_duplicate_dividend(record: dict[str, Any], rows: list[dict[str, Any]]) -> bool:
    for row in rows:
        if clean_text(row.get("date")) != clean_text(record.get("date")):
            continue
        if clean_text(row.get("symbol")).upper() != clean_text(record.get("symbol")).upper():
            continue
        row_broker = clean_text(row.get("broker")) or DEFAULT_BROKER
        record_broker = clean_text(record.get("broker")) or DEFAULT_BROKER
        if row_broker != record_broker:
            continue
        if clean_text(row.get("currency")).upper() != clean_text(record.get("currency")).upper():
            continue
        if abs(to_float(row.get("shares")) - to_float(record.get("shares"))) > 0.0001:
            continue
        if abs(to_float(row.get("dividend_per_share")) - to_float(record.get("dividend_per_share"))) > 0.000001:
            continue
        if abs(to_float(row.get("gross_amount")) - to_float(record.get("gross_amount"))) > 0.01:
            continue
        return True
    return False


def append_dividend_record(row: dict[str, Any]) -> str:
    record = normalize_dividend_row(row)
    existing_records = load_dividend_records()
    if apps_script_enabled():
        existing_records = existing_records + load_local_dividend_records()
    if is_duplicate_dividend(record, existing_records):
        return "duplicate"
    if apps_script_enabled():
        try:
            apps_script_call("append_dividend_record", {"record": record})
            load_dividend_records_cached.clear()
            return "cloud"
        except Exception as exc:
            append_local_dividend_record(record)
            load_dividend_records_cached.clear()
            return f"local_fallback:{exc}"
    append_local_dividend_record(record)
    load_dividend_records_cached.clear()
    return "local"


def update_dividend_record(row: dict[str, Any]) -> str:
    record = normalize_dividend_row(row)
    if apps_script_enabled():
        try:
            apps_script_call("update_dividend_record", {"record": record})
            load_dividend_records_cached.clear()
            return "cloud"
        except Exception as exc:
            upsert_local_dividend_record(record)
            load_dividend_records_cached.clear()
            return f"local_fallback:{exc}"
    upsert_local_dividend_record(record)
    load_dividend_records_cached.clear()
    return "local"


def delete_dividend_record(record_id: str) -> str:
    target = clean_text(record_id)
    if apps_script_enabled():
        try:
            apps_script_call("delete_dividend_record", {"id": target})
            load_dividend_records_cached.clear()
            return "cloud"
        except Exception as exc:
            delete_local_dividend_record(target)
            load_dividend_records_cached.clear()
            return f"local_fallback:{exc}"
    delete_local_dividend_record(target)
    load_dividend_records_cached.clear()
    return "local"


@st.cache_data(ttl=3600, show_spinner=False)
def dividend_announcements_cached(cache_key: str, start: str, end: str) -> list[dict[str, Any]]:
    data = core.fmp_get("/stable/dividends-calendar", {"from": start, "to": end}, ttl=3600)
    return data if isinstance(data, list) else []


def dividend_announcement_for_symbol(symbol: str) -> dict[str, Any] | None:
    today = dt.date.today()
    start = (today - dt.timedelta(days=45)).isoformat()
    end = (today + dt.timedelta(days=365)).isoformat()
    wanted = clean_text(symbol).upper()
    rows = dividend_announcements_cached("calendar", start, end)
    candidates = []
    for row in rows:
        row_symbol = clean_text(row.get("symbol") or row.get("ticker")).upper()
        if row_symbol != wanted:
            continue
        raw_date = clean_text(row.get("date") or row.get("exDividendDate"))
        try:
            event_date = dt.date.fromisoformat(raw_date[:10])
        except Exception:
            event_date = today
        candidates.append((abs((event_date - today).days), row))
    if not candidates:
        return None
    return sorted(candidates, key=lambda x: x[0])[0][1]


def normalize_option_oi_row(row: dict[str, Any]) -> dict[str, Any]:
    clean = {key: row.get(key, "") for key in OPTION_OI_HEADERS}
    clean["date"] = clean_text(clean.get("date")) or dt.date.today().isoformat()
    clean["symbol"] = clean_text(clean.get("symbol")).upper()
    clean["source"] = clean_text(clean.get("source")) or "Cboe delayed quotes"
    clean["timestamp"] = clean_text(clean.get("timestamp")) or now_iso()
    for key in [
        "total_call_oi",
        "total_put_oi",
        "put_call_oi_ratio",
        "call_put_oi_ratio",
        "nearest_max_call_oi_strike",
        "nearest_max_call_oi",
        "nearest_max_put_oi_strike",
        "nearest_max_put_oi",
    ]:
        clean[key] = to_float(clean.get(key))
    return clean


def option_oi_row(symbol: str, options: dict[str, Any]) -> dict[str, Any] | None:
    if not options.get("available"):
        return None
    summary = options.get("summary", {})
    total_call = to_float(summary.get("total_call_oi"))
    total_put = to_float(summary.get("total_put_oi"))
    if total_call <= 0 and total_put <= 0:
        return None
    return normalize_option_oi_row(
        {
            "date": dt.date.today().isoformat(),
            "symbol": clean_text(symbol).upper(),
            "total_call_oi": total_call,
            "total_put_oi": total_put,
            "put_call_oi_ratio": summary.get("put_call_oi_ratio"),
            "call_put_oi_ratio": summary.get("call_put_oi_ratio"),
            "nearest_expiry": summary.get("nearest_expiry") or "",
            "nearest_max_call_oi_strike": summary.get("nearest_max_call_oi_strike"),
            "nearest_max_call_oi": summary.get("nearest_max_call_oi"),
            "nearest_max_put_oi_strike": summary.get("nearest_max_put_oi_strike"),
            "nearest_max_put_oi": summary.get("nearest_max_put_oi"),
            "source": options.get("source") or "Cboe delayed quotes",
            "timestamp": now_iso(),
        }
    )


def load_local_option_oi_history() -> list[dict[str, Any]]:
    if not LOCAL_OPTION_OI_PATH.exists():
        return []
    try:
        data = json.loads(LOCAL_OPTION_OI_PATH.read_text(encoding="utf-8"))
        return [normalize_option_oi_row(row) for row in data] if isinstance(data, list) else []
    except Exception:
        return []


def upsert_local_option_oi_history(row: dict[str, Any]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    rows = load_local_option_oi_history()
    key = (row["date"], row["symbol"])
    kept = [item for item in rows if (item.get("date"), item.get("symbol")) != key]
    kept.append(row)
    kept.sort(key=lambda x: (x.get("symbol", ""), x.get("date", "")))
    LOCAL_OPTION_OI_PATH.write_text(json.dumps(kept, ensure_ascii=False, indent=2), encoding="utf-8")


def record_option_oi_history(symbol: str, options: dict[str, Any]) -> tuple[bool, str]:
    row = option_oi_row(symbol, options)
    if not row:
        return False, "No live option OI snapshot to record."
    try:
        if apps_script_enabled():
            apps_script_call("upsert_option_oi_history", {"row": row})
            return True, "Option OI snapshot recorded to Google Sheet."
        upsert_local_option_oi_history(row)
        return True, "Option OI snapshot recorded locally."
    except Exception as exc:
        return False, f"Option OI history not recorded: {exc}"


@st.cache_data(ttl=300, show_spinner=False)
def load_option_oi_history_cached(cache_key: str) -> list[dict[str, Any]]:
    if apps_script_enabled():
        rows = apps_script_call("read_option_oi_history").get("rows", [])
        return [normalize_option_oi_row(row) for row in rows if clean_text(row.get("symbol"))]
    return load_local_option_oi_history()


def load_option_oi_history() -> list[dict[str, Any]]:
    key = "cloud" if apps_script_enabled() else str(LOCAL_OPTION_OI_PATH.stat().st_mtime if LOCAL_OPTION_OI_PATH.exists() else 0)
    try:
        return load_option_oi_history_cached(key)
    except Exception:
        return load_local_option_oi_history()


def compute_portfolio_from_trades(txs: list[dict[str, Any]]) -> dict[str, Any]:
    txs = sorted([normalize_trade(t) for t in txs], key=lambda x: (x.get("date") or "", x.get("id") or ""))
    split_bundle = core.stock_split_events([t["fmp_symbol"] for t in txs])
    split_adjustments = []
    quotes = core.quote_for_symbols([t["fmp_symbol"] for t in txs])
    fx_bundle = core.fx_rates_to_usd()
    fx = fx_bundle["to_usd"]
    positions: dict[str, dict[str, Any]] = {}
    realized_rows: list[dict[str, Any]] = []
    realized_total_usd = 0.0
    broker_stats: dict[str, dict[str, float]] = {
        broker: {
            "base_hkd": broker_base_hkd(broker, fx),
            "base_usd": broker_base_usd(broker, fx),
            "market_value_usd": 0.0,
            "realized_pnl_usd": 0.0,
            "unrealized_pnl_usd": 0.0,
            "total_pnl_usd": 0.0,
            "equity_usd": broker_base_usd(broker, fx),
            "active_project_count": 0.0,
        }
        for broker in BROKERS
    }

    for t in core.portfolio_timeline(txs, split_bundle["events"]):
        if t.get("event_type") == "split":
            split_adjustments.extend(core.apply_split(positions, t))
            continue
        symbol = t["fmp_symbol"]
        broker = t.get("broker") if t.get("broker") in BROKERS else DEFAULT_BROKER
        position_key = f"{broker}|{symbol}"
        pos = positions.setdefault(
            position_key,
            {
                "symbol": symbol,
                "raw_symbol": t["symbol"],
                "name": t.get("name") or symbol,
                "broker": broker,
                "currency": t["currency"],
                "quantity": 0.0,
                "cost": 0.0,
                "realized_pnl": 0.0,
                "fees": 0.0,
                "last_trade_date": None,
            },
        )
        qty = float(t["quantity"])
        price = float(t["price"])
        fee = float(t.get("fee") or 0)
        pos["fees"] += fee
        pos["last_trade_date"] = t.get("date") or pos["last_trade_date"]
        if t["side"] == "BUY":
            pos["quantity"] += qty
            pos["cost"] += qty * price + fee
        else:
            avg_cost = pos["cost"] / pos["quantity"] if pos["quantity"] else 0.0
            sell_qty = min(qty, pos["quantity"]) if pos["quantity"] > 0 else qty
            pnl = (price - avg_cost) * sell_qty - fee
            pos["realized_pnl"] += pnl
            if pos["quantity"] > 0:
                pos["quantity"] -= sell_qty
                pos["cost"] -= avg_cost * sell_qty
            realized_usd = pnl * fx.get(pos["currency"], 1.0)
            realized_total_usd += realized_usd
            broker_stats.setdefault(broker, {}).setdefault("realized_pnl_usd", 0.0)
            broker_stats[broker]["realized_pnl_usd"] += realized_usd
            realized_rows.append(
                {
                    "date": t.get("date"),
                    "symbol": symbol,
                    "broker": broker,
                    "quantity": qty,
                    "price": price,
                    "avg_cost": avg_cost,
                    "realized_pnl_usd": realized_usd,
                    "source": t.get("source"),
                    "created_by": t.get("created_by"),
                }
            )

    core.validate_split_quotes(split_adjustments, quotes)
    projects = []
    unrealized_total_usd = 0.0
    market_value_total_usd = 0.0
    nq_ret = core.period_return("^NDX", 20)
    sp_ret = core.period_return("^GSPC", 20)
    nq_ytd = period_return_ytd("^NDX")
    sp_ytd = period_return_ytd("^GSPC")
    for symbol, pos in positions.items():
        display_symbol = pos["symbol"]
        broker = pos.get("broker") if pos.get("broker") in BROKERS else DEFAULT_BROKER
        qty = pos["quantity"]
        quote = quotes.get(display_symbol.upper(), {})
        last = to_float(quote.get("price")) or to_float(quote.get("previousClose")) or (pos["cost"] / qty if qty else 0)
        avg_cost = pos["cost"] / qty if qty else 0.0
        rate = fx.get(pos["currency"], 1.0)
        stock_ret = core.period_return(display_symbol, 20)
        stock_ytd = period_return_ytd(display_symbol)
        market_value_usd = qty * last * rate
        unrealized_usd = ((last - avg_cost) * qty if qty else 0.0) * rate
        market_value_total_usd += market_value_usd
        unrealized_total_usd += unrealized_usd
        broker_stats[broker]["market_value_usd"] += market_value_usd
        broker_stats[broker]["unrealized_pnl_usd"] += unrealized_usd
        projects.append(
            {
                **pos,
                "status": "active" if abs(qty) > 1e-9 else "closed",
                "avg_cost": avg_cost,
                "last_price": last,
                "changes_percentage": to_float(quote.get("changesPercentage") or quote.get("changePercentage")),
                "market_value_usd": market_value_usd,
                "unrealized_pnl_usd": unrealized_usd,
                "unrealized_pct": (last / avg_cost - 1) if avg_cost else 0,
                "return_20d": stock_ret,
                "return_ytd": stock_ytd,
                "rs_vs_nq_20d": (stock_ret - nq_ret) if stock_ret is not None and nq_ret is not None else None,
                "rs_vs_sp_20d": (stock_ret - sp_ret) if stock_ret is not None and sp_ret is not None else None,
                "rs_vs_nq_ytd": (stock_ytd - nq_ytd) if stock_ytd is not None and nq_ytd is not None else None,
                "rs_vs_sp_ytd": (stock_ytd - sp_ytd) if stock_ytd is not None and sp_ytd is not None else None,
                "fx_to_usd": rate,
            }
        )
    projects.sort(key=lambda x: (x["status"] != "active", -abs(x["market_value_usd"]), x["symbol"]))
    holdings = [p for p in projects if p["status"] == "active"]
    for holding in holdings:
        broker = holding.get("broker") if holding.get("broker") in BROKERS else DEFAULT_BROKER
        broker_stats[broker]["active_project_count"] += 1
    base_usd = sum(broker_base_usd(broker, fx) for broker in BROKERS)
    base_hkd = base_usd / fx.get("HKD", 1 / 7.8)
    dividend_rows = load_dividend_records()
    dividend_total_usd = sum(dividend_net_usd(row, fx) for row in dividend_rows)
    for row in dividend_rows:
        broker = clean_text(row.get("broker")) or DEFAULT_BROKER
        if broker not in BROKERS:
            broker = DEFAULT_BROKER
        broker_stats.setdefault(broker, {}).setdefault("dividend_pnl_usd", 0.0)
        broker_stats[broker]["dividend_pnl_usd"] += dividend_net_usd(row, fx)
    fx_pnl_total_usd = 0.0
    interest_total_usd = 0.0
    for broker, stats in broker_stats.items():
        stats["fx_pnl_usd"] = broker_fx_pnl_usd(broker, fx)
        stats["interest_usd"] = broker_interest_usd(broker, fx)
        fx_pnl_total_usd += stats["fx_pnl_usd"]
        interest_total_usd += stats["interest_usd"]
        stats["realized_with_dividend_usd"] = stats.get("realized_pnl_usd", 0.0) + stats.get("dividend_pnl_usd", 0.0)
        stats["total_pnl_usd"] = (
            stats["realized_with_dividend_usd"] + stats.get("unrealized_pnl_usd", 0.0)
            + stats["fx_pnl_usd"] + stats["interest_usd"]
        )
        stats["equity_usd"] = stats.get("base_usd", 0.0) + stats["total_pnl_usd"]
        stats["equity_hkd"] = stats["equity_usd"] / fx.get("HKD", 1 / 7.8)
        stats["total_pnl_pct"] = stats["total_pnl_usd"] / stats.get("base_usd", 1.0) if stats.get("base_usd") else 0.0
    realized_with_dividend_usd = realized_total_usd + dividend_total_usd
    total_pnl_usd = realized_with_dividend_usd + unrealized_total_usd + fx_pnl_total_usd + interest_total_usd
    return {
        "fx": fx_bundle,
        "account": {
            "base_usd": base_usd,
            "equity_usd": base_usd + total_pnl_usd,
            "equity_hkd": (base_usd + total_pnl_usd) / fx.get("HKD", 1 / 7.8),
            "market_value_usd": market_value_total_usd,
            "total_pnl_usd": total_pnl_usd,
            "total_pnl_pct": total_pnl_usd / base_usd if base_usd else 0,
            "realized_pnl_usd": realized_total_usd,
            "dividend_pnl_usd": dividend_total_usd,
            "realized_with_dividend_usd": realized_with_dividend_usd,
            "unrealized_pnl_usd": unrealized_total_usd,
            "fx_pnl_usd": fx_pnl_total_usd,
            "interest_usd": interest_total_usd,
            "active_project_count": len(holdings),
            "closed_project_count": len(projects) - len(holdings),
        },
        "broker_accounts": broker_stats,
        "split_adjustments": split_adjustments,
        "corporate_action_warnings": split_bundle["warnings"],
        "holdings": holdings,
        "projects": projects,
        "realized": realized_rows[-250:],
        "dividends": dividend_rows[-500:],
        "transactions": txs[-500:],
        "benchmarks": {"nq_return_20d": nq_ret, "sp_return_20d": sp_ret, "nq_return_ytd": nq_ytd, "sp_return_ytd": sp_ytd},
        "updated_at": now_iso(),
    }


ALIASES = {
    "英伟达": "NVDA",
    "辉达": "NVDA",
    "nvidia": "NVDA",
    "苹果": "AAPL",
    "apple": "AAPL",
    "特斯拉": "TSLA",
    "tesla": "TSLA",
    "微软": "MSFT",
    "microsoft": "MSFT",
    "谷歌": "GOOG",
    "google": "GOOG",
    "亚马逊": "AMZN",
    "amazon": "AMZN",
    "腾讯": "0700",
    "阿里": "9988",
    "美团": "3690",
    "小米": "1810",
    "中石化": "00386",
}


ALIASES.update(
    {
        "\u4e2d\u56fd\u6d77\u6d0b\u77f3\u6cb9": "0883",
        "\u4e2d\u6d77\u6cb9": "0883",
        "cnooc": "0883",
    }
)


def parse_trade_text(raw: str, user: str, broker: str = DEFAULT_BROKER) -> dict[str, Any]:
    text = raw.strip()
    if not text:
        raise ValueError("请输入交易描述")
    lower = text.lower()
    side = "SELL" if any(x in lower for x in ["sell", "sold", "卖", "减仓", "清仓"]) else "BUY"
    qty_match = re.search(r"(\d+(?:\.\d+)?)\s*(?:股|shares?|share)?", text, re.I)
    qty = to_float(qty_match.group(1)) if qty_match else 0
    if qty <= 0:
        raise ValueError("没有识别到数量，例如：买100股 英伟达")
    price_match = re.search(r"(?:@|at|价格|price)\s*([0-9]+(?:\.[0-9]+)?)", text, re.I)
    explicit_price = to_float(price_match.group(1)) if price_match else 0.0
    symbol = ""
    symbol_text = text[:qty_match.start()] + text[qty_match.end():]
    symbol_text = re.sub(r"(?:@|at|价格|price)\s*[0-9]+(?:\.[0-9]+)?", " ", symbol_text, flags=re.I)
    numeric_symbol_matches = re.findall(r"\b(\d{3,5})(?:\.HK)?\b", symbol_text, flags=re.I)
    for name, ticker in ALIASES.items():
        if name.lower() in lower:
            symbol = ticker
            break
    if not symbol and numeric_symbol_matches:
        symbol = numeric_symbol_matches[-1].upper()
    if not symbol:
        stop_words = {"BUY", "SELL", "BOUGHT", "SOLD", "SHARE", "SHARES", "LOT", "LOTS", "AT", "PRICE"}
        alpha_tokens = re.findall(r"(?<![A-Za-z])([A-Za-z][A-Za-z.]{0,7})(?![A-Za-z])", symbol_text)
        for token in alpha_tokens:
            candidate = token.upper().strip(".")
            if candidate and candidate not in stop_words:
                symbol = candidate
                break
    if not symbol:
        numeric_match = re.search(r"\b(\d{3,6})\b", symbol_text)
        if numeric_match:
            symbol = numeric_match.group(1).upper()
    if not symbol:
        raise ValueError("没有识别到股票代码或名称")
    quote = core.latest_quote(symbol) if not explicit_price else {}
    price = explicit_price or to_float(quote.get("price"))
    if price <= 0:
        raise ValueError(f"没有拿到 {symbol} 实时价格，请手动输入价格")
    currency = core.infer_currency(symbol)
    fee = core.calculated_fee(symbol, qty, price, currency, broker=broker, side=side, trade_date=dt.date.today())
    return normalize_trade(
        {
            "side": side,
            "symbol": symbol,
            "quantity": qty,
            "price": price,
            "currency": currency,
            "fee": fee,
            "broker": broker if broker in BROKERS else DEFAULT_BROKER,
            "note": f"Parsed from: {text}",
            "created_by": user,
            "source": "streamlit_natural_language",
        }
    )


def role_from_password(password: str) -> str | None:
    admin = str(secret_value("auth", "admin_password", default=""))
    editor = str(secret_value("auth", "editor_password", default=""))
    viewer = str(secret_value("auth", "viewer_password", default=core.CONFIG.get("share_password", "")))
    if admin and password == admin:
        return "admin"
    if editor and password == editor:
        return "editor"
    if viewer and password == viewer:
        return "viewer"
    return None


def money(value: Any) -> str:
    num = to_float(value)
    return f"${num:,.0f}" if num >= 0 else f"-${abs(num):,.0f}"


def pct(value: Any) -> str:
    if value is None or pd.isna(value):
        return "-"
    return f"{float(value) * 100:+.2f}%"


def compact_number(value: Any, decimals: int = 2) -> str:
    if value in (None, ""):
        return "-"
    try:
        num = float(value)
    except Exception:
        text = clean_text(value)
        return text or "-"
    if pd.isna(num):
        return "-"
    text = f"{num:,.{decimals}f}"
    return text.rstrip("0").rstrip(".")


def compact_large_number(value: Any) -> str:
    if value in (None, ""):
        return "-"
    try:
        num = float(str(value).replace(",", ""))
    except Exception:
        return clean_text(value) or "-"
    if pd.isna(num):
        return "-"
    sign = "-" if num < 0 else ""
    num = abs(num)
    units = [(1_000_000_000_000, "T"), (1_000_000_000, "B"), (1_000_000, "M"), (1_000, "K")]
    for base, suffix in units:
        if num >= base:
            text = f"{num / base:.2f}".rstrip("0").rstrip(".")
            return f"{sign}{text}{suffix}"
    return f"{sign}{compact_number(num)}"


def compact_pct(value: Any) -> str:
    if value in (None, ""):
        return "-"
    try:
        num = float(value)
    except Exception:
        return clean_text(value) or "-"
    if pd.isna(num):
        return "-"
    return f"{num * 100:+.2f}%"


def safe_html(value: Any) -> str:
    return html.escape(clean_text(value) or "-")


def period_return_ytd(symbol: str) -> float | None:
    rows = core.historical_prices(symbol)
    year = dt.date.today().year
    ytd_rows: list[dict[str, Any]] = []
    for row in rows:
        try:
            row_date = dt.date.fromisoformat(str(row.get("date", ""))[:10])
        except Exception:
            continue
        close = to_float(row.get("close"))
        if row_date.year == year and close > 0:
            ytd_rows.append(row)
    if len(ytd_rows) < 2:
        return None
    start = to_float(ytd_rows[0].get("close"))
    end = to_float(ytd_rows[-1].get("close"))
    return (end / start - 1) if start else None


def inject_styles() -> None:
    st.markdown(
        """
        <style>
        .block-container {
          padding-top: 2rem;
          padding-bottom: 2.5rem;
          max-width: 1500px;
        }
        h1 {
          letter-spacing: 0;
          margin-bottom: 0.4rem;
        }
        div[data-testid="stMetric"] {
          background: #ffffff;
          border: 1px solid #e5e7eb;
          border-radius: 8px;
          padding: 14px 16px;
          box-shadow: 0 1px 2px rgba(15, 23, 42, 0.04);
        }
        div[data-testid="stMetricLabel"] p {
          color: #64748b;
          font-size: 0.84rem;
        }
        div[data-testid="stMetricValue"] {
          color: #172033;
          font-weight: 700;
        }
        .holding-summary {
          display: grid;
          grid-template-columns: repeat(4, minmax(150px, 1fr));
          gap: 10px;
          margin: 8px 0 12px;
        }
        .holding-card {
          border: 1px solid #e5e7eb;
          border-left: 4px solid #2563eb;
          border-radius: 8px;
          background: #fff;
          padding: 10px 12px;
        }
        .holding-card span {
          display: block;
          color: #64748b;
          font-size: 12px;
          margin-bottom: 4px;
        }
        .holding-card strong {
          color: #172033;
          font-size: 18px;
        }
        .section-note {
          color: #64748b;
          font-size: 13px;
          margin-bottom: 8px;
        }
        .detail-grid {
          display: grid;
          grid-template-columns: minmax(0, 1.35fr) minmax(320px, 0.65fr);
          gap: 14px;
          align-items: start;
          margin-top: 10px;
        }
        .panel-card {
          border: 1px solid #e5e7eb;
          border-radius: 8px;
          background: #ffffff;
          padding: 12px 14px;
          box-shadow: 0 1px 2px rgba(15, 23, 42, 0.04);
          margin-bottom: 12px;
        }
        .panel-card h4 {
          margin: 0 0 8px;
          color: #172033;
          font-size: 15px;
        }
        .panel-card p,
        .panel-card li {
          color: #334155;
          line-height: 1.45;
          font-size: 13px;
        }
        .panel-card ul {
          margin: 0;
          padding-left: 18px;
        }
        .mini-bar-row {
          display: grid;
          grid-template-columns: 72px minmax(0, 1fr) 82px;
          gap: 8px;
          align-items: center;
          margin: 6px 0;
          color: #475569;
          font-size: 12px;
        }
        .mini-track {
          height: 9px;
          border-radius: 999px;
          background: #eef2f7;
          overflow: hidden;
        }
        .mini-fill {
          height: 100%;
          border-radius: 999px;
          background: #176b87;
        }
        .mini-fill.put {
          background: #a66a00;
        }
        .news-link {
          color: #176b87;
          text-decoration: none;
          font-weight: 600;
        }
        .index-strip {
          display: grid;
          grid-template-columns: repeat(3, minmax(220px, 1fr));
          gap: 10px;
          margin: 14px 0 18px;
        }
        .index-card {
          border: 1px solid #e5e7eb;
          border-left: 4px solid #176b87;
          border-radius: 8px;
          background: #fff;
          padding: 12px;
          min-height: 126px;
        }
        .index-card h4 {
          display: flex;
          justify-content: space-between;
          margin: 0 0 8px;
          color: #172033;
          font-size: 15px;
        }
        .index-card h4 span {
          color: #64748b;
          font-weight: 600;
          font-size: 12px;
        }
        .index-price {
          font-size: 20px;
          font-weight: 700;
          color: #172033;
          margin-bottom: 8px;
        }
        .index-returns {
          display: grid;
          grid-template-columns: repeat(4, auto);
          justify-content: start;
          gap: 8px;
          font-size: 12px;
          margin-bottom: 8px;
        }
        .index-comment {
          color: #475569;
          font-size: 12px;
          line-height: 1.4;
        }
        .index-returns-table {
          width: 100%;
          border-collapse: collapse;
          margin: 8px 0 8px;
          table-layout: fixed;
        }
        .index-returns-table th {
          color: #64748b;
          font-size: 11px;
          font-weight: 700;
          text-align: left;
          padding: 4px 4px 3px 0;
          border-bottom: 1px solid #e5e7eb;
        }
        .index-returns-table td {
          font-size: 13px;
          font-weight: 700;
          padding: 5px 4px 2px 0;
          white-space: nowrap;
        }
        .macro-brief-card {
          border: 1px solid #e5e7eb;
          border-radius: 8px;
          background: #ffffff;
          padding: 16px 18px 14px;
          min-height: 236px;
          box-shadow: 0 1px 2px rgba(15, 23, 42, 0.035);
        }
        .macro-brief-card h4 {
          margin: 0 0 12px;
          color: #172033;
          font-size: 17px;
          line-height: 1.25;
          font-weight: 750;
        }
        .macro-brief-card ul {
          margin: 0;
          padding: 0;
          list-style: none;
        }
        .macro-brief-card li {
          position: relative;
          margin: 0 0 12px;
          padding-left: 18px;
          color: #253247;
          font-size: 14.5px;
          line-height: 1.75;
        }
        .macro-brief-card li::before {
          content: "";
          position: absolute;
          left: 0;
          top: 0.78em;
          width: 5px;
          height: 5px;
          border-radius: 999px;
          background: #2563eb;
        }
        .macro-brief-card strong {
          color: #0f172a;
          font-weight: 750;
        }
        div[data-testid="stDataFrame"] {
          font-size: 13px;
        }
        </style>
        """,
        unsafe_allow_html=True,
    )


def color_signed(value: Any) -> str:
    try:
        num = float(value)
    except Exception:
        return ""
    if num > 0:
        return "color: #15803d; font-weight: 600"
    if num < 0:
        return "color: #b91c1c; font-weight: 600"
    return "color: #475569"


def render_candlestick_chart(rows: list[dict[str, Any]]) -> None:
    data = rows[-170:]
    if not data:
        st.info("No price history.")
        return
    chart_data = json.dumps(data, ensure_ascii=False, default=str)
    html = """
    <div id="klineWrap" style="position:relative;border:1px solid #e5e7eb;border-radius:8px;background:#fff;overflow:hidden;">
      <canvas id="klineCanvas" width="980" height="390" style="width:100%;height:390px;display:block;"></canvas>
      <div id="klineTip" style="display:none;position:absolute;z-index:5;min-width:188px;padding:9px 10px;border:1px solid #dbe3ee;border-radius:8px;background:rgba(255,255,255,0.96);box-shadow:0 8px 24px rgba(15,23,42,0.14);font:12px Arial;color:#172033;pointer-events:none;line-height:1.45;"></div>
    </div>
    <script>
    const rows = __DATA__;
    const wrap = document.getElementById("klineWrap");
    const canvas = document.getElementById("klineCanvas");
    const tip = document.getElementById("klineTip");
    const ctx = canvas.getContext("2d");
    const w = canvas.width;
    const h = canvas.height;
    const pad = { l: 54, r: 22, t: 28, b: 42 };
    ctx.clearRect(0, 0, w, h);
    ctx.fillStyle = "#ffffff";
    ctx.fillRect(0, 0, w, h);

    const vals = [];
    rows.forEach(r => {
      ["high", "low", "sma20", "sma50"].forEach(k => {
        const v = Number(r[k]);
        if (Number.isFinite(v) && v > 0) vals.push(v);
      });
    });
    const min = Math.min(...vals);
    const max = Math.max(...vals);
    const x = i => pad.l + (i / Math.max(1, rows.length - 1)) * (w - pad.l - pad.r);
    const y = v => pad.t + (max - v) / Math.max(0.0001, max - min) * (h - pad.t - pad.b);

    ctx.strokeStyle = "#e5e7eb";
    ctx.lineWidth = 1;
    ctx.font = "12px Arial";
    ctx.fillStyle = "#64748b";
    for (let i = 0; i < 5; i++) {
      const yy = pad.t + i * (h - pad.t - pad.b) / 4;
      const price = max - i * (max - min) / 4;
      ctx.beginPath();
      ctx.moveTo(pad.l, yy);
      ctx.lineTo(w - pad.r, yy);
      ctx.stroke();
      ctx.fillText(price.toFixed(2), 8, yy + 4);
    }

    rows.forEach((r, i) => {
      const xx = x(i);
      const open = Number(r.open), close = Number(r.close), high = Number(r.high), low = Number(r.low);
      if (![open, close, high, low].every(Number.isFinite)) return;
      const up = close >= open;
      const color = up ? "#2f8f6f" : "#b64242";
      ctx.strokeStyle = color;
      ctx.fillStyle = color;
      ctx.beginPath();
      ctx.moveTo(xx, y(low));
      ctx.lineTo(xx, y(high));
      ctx.stroke();
      const top = y(Math.max(open, close));
      const bot = y(Math.min(open, close));
      ctx.fillRect(xx - 2.4, top, 4.8, Math.max(1, bot - top));
    });

    function drawLine(key, color) {
      ctx.strokeStyle = color;
      ctx.lineWidth = 1.8;
      ctx.beginPath();
      let started = false;
      rows.forEach((r, i) => {
        const v = Number(r[key]);
        if (!Number.isFinite(v) || v <= 0) return;
        if (!started) {
          ctx.moveTo(x(i), y(v));
          started = true;
        } else {
          ctx.lineTo(x(i), y(v));
        }
      });
      if (started) ctx.stroke();
    }

    drawLine("sma20", "#176b87");
    drawLine("sma50", "#a66a00");

    const first = rows[0]?.date || "";
    const last = rows[rows.length - 1]?.date || "";
    ctx.fillStyle = "#64748b";
    ctx.fillText(`${first} to ${last}`, pad.l, h - 16);
    ctx.fillText(`High ${max.toFixed(2)} / Low ${min.toFixed(2)}`, pad.l, 18);

    const legendY = h - 16;
    [["K", "#2f8f6f"], ["MA20", "#176b87"], ["MA50", "#a66a00"]].forEach((item, idx) => {
      const lx = w - 210 + idx * 66;
      ctx.fillStyle = item[1];
      ctx.fillRect(lx, legendY - 8, 18, 3);
      ctx.fillStyle = "#64748b";
      ctx.fillText(item[0], lx + 24, legendY - 4);
    });

    function fmt(v, digits = 2) {
      const n = Number(v);
      if (!Number.isFinite(n)) return "-";
      return n.toLocaleString(undefined, { maximumFractionDigits: digits, minimumFractionDigits: digits });
    }
    function fmtVol(v) {
      const n = Number(v);
      if (!Number.isFinite(n)) return "-";
      if (n >= 1e9) return `${(n / 1e9).toFixed(2)}B`;
      if (n >= 1e6) return `${(n / 1e6).toFixed(2)}M`;
      if (n >= 1e3) return `${(n / 1e3).toFixed(1)}K`;
      return n.toLocaleString();
    }
    canvas.addEventListener("mousemove", event => {
      const rect = canvas.getBoundingClientRect();
      const mx = (event.clientX - rect.left) * (w / rect.width);
      const my = (event.clientY - rect.top) * (h / rect.height);
      if (mx < pad.l || mx > w - pad.r || my < pad.t || my > h - pad.b || rows.length === 0) {
        tip.style.display = "none";
        return;
      }
      const idx = Math.max(0, Math.min(rows.length - 1, Math.round((mx - pad.l) / Math.max(1, w - pad.l - pad.r) * (rows.length - 1))));
      const r = rows[idx] || {};
      const up = Number(r.close) >= Number(r.open);
      tip.innerHTML = `
        <div style="font-weight:700;margin-bottom:4px;">${r.date || "-"}</div>
        <div>Open <strong>${fmt(r.open)}</strong> &nbsp; High <strong>${fmt(r.high)}</strong></div>
        <div>Low <strong>${fmt(r.low)}</strong> &nbsp; Close <strong style="color:${up ? "#15803d" : "#b91c1c"}">${fmt(r.close)}</strong></div>
        <div>Volume <strong>${fmtVol(r.volume)}</strong></div>
        <div style="color:#64748b;">MA20 ${fmt(r.sma20)} / MA50 ${fmt(r.sma50)}</div>
      `;
      tip.style.display = "block";
      const wrapRect = wrap.getBoundingClientRect();
      const tipWidth = tip.offsetWidth || 188;
      const tipHeight = tip.offsetHeight || 92;
      let left = event.clientX - wrapRect.left + 14;
      let top = event.clientY - wrapRect.top + 14;
      if (left + tipWidth > wrapRect.width - 8) left = event.clientX - wrapRect.left - tipWidth - 14;
      if (top + tipHeight > wrapRect.height - 8) top = event.clientY - wrapRect.top - tipHeight - 14;
      tip.style.left = `${Math.max(8, left)}px`;
      tip.style.top = `${Math.max(8, top)}px`;
    });
    canvas.addEventListener("mouseleave", () => {
      tip.style.display = "none";
    });
    </script>
    """.replace("__DATA__", chart_data)
    st.iframe(html, height=410)


def render_volume_profile_html(rows: list[dict[str, Any]]) -> str:
    if not rows:
        return "<p>暂无筹码/成交密集区数据。</p>"
    max_vol = max([to_float(r.get("volume")) for r in rows] + [1])
    out = []
    for row in rows[:12]:
        price = to_float(row.get("price"))
        vol = to_float(row.get("volume"))
        width = min(100, max(1, vol / max_vol * 100))
        out.append(
            f'<div class="mini-bar-row"><span>{price:,.2f}</span><div class="mini-track"><div class="mini-fill" style="width:{width:.1f}%"></div></div><span>{vol:,.0f}</span></div>'
        )
    return "".join(out)


def render_options_html(options: dict[str, Any]) -> str:
    if not options.get("available"):
        return f"<p>{clean_text(options.get('note')) or 'No options data.'}</p>"
    summary = options.get("summary", {})
    rows = list(options.get("distribution", []))
    rows.sort(key=lambda r: to_float(r.get("call_oi")) + to_float(r.get("put_oi")), reverse=True)
    max_oi = max([max(to_float(r.get("call_oi")), to_float(r.get("put_oi"))) for r in rows] + [1])
    html = [
        f"<p><strong>Put/Call OI:</strong> {to_float(summary.get('put_call_oi_ratio')):.2f} &nbsp; <strong>Call/Put OI:</strong> {to_float(summary.get('call_put_oi_ratio')):.2f}</p>",
        f"<p><strong>最近到期:</strong> {summary.get('nearest_expiry') or '-'} / 最大 Call OI strike {summary.get('nearest_max_call_oi_strike') or '-'} / 最大 Put OI strike {summary.get('nearest_max_put_oi_strike') or '-'}</p>",
    ]
    for row in rows[:10]:
        strike = to_float(row.get("strike"))
        call_oi = to_float(row.get("call_oi"))
        put_oi = to_float(row.get("put_oi"))
        cw = min(100, max(1, call_oi / max_oi * 100))
        pw = min(100, max(1, put_oi / max_oi * 100))
        html.append(
            f'<div class="mini-bar-row"><span>{strike:,.2f}</span><div class="mini-track"><div class="mini-fill" style="width:{cw:.1f}%"></div></div><span>C {call_oi:,.0f}</span></div>'
            f'<div class="mini-bar-row"><span></span><div class="mini-track"><div class="mini-fill put" style="width:{pw:.1f}%"></div></div><span>P {put_oi:,.0f}</span></div>'
        )
    return "".join(html)


def gex_proxy_frame(options: dict[str, Any], spot: float) -> pd.DataFrame:
    if not options.get("available") or spot <= 0:
        return pd.DataFrame()
    rows = []
    for row in options.get("distribution", []):
        strike = to_float(row.get("strike"))
        if strike <= 0:
            continue
        call_oi = to_float(row.get("call_oi"))
        put_oi = to_float(row.get("put_oi"))
        distance = abs(strike - spot) / max(spot, 0.01)
        proximity_weight = 1 / (1 + (distance / 0.08) ** 2)
        net_contracts = call_oi - put_oi
        exposure_m = net_contracts * 100 * spot * proximity_weight / 1_000_000
        rows.append(
            {
                "strike": strike,
                "call_oi": call_oi,
                "put_oi": put_oi,
                "net_oi": net_contracts,
                "gex_proxy_m": exposure_m,
                "abs_gex_proxy_m": abs(exposure_m),
                "side": "Call-side GEX" if exposure_m >= 0 else "Put-side GEX",
            }
        )
    return pd.DataFrame(rows).sort_values("strike") if rows else pd.DataFrame()


def gex_proxy_comment(gex: pd.DataFrame, spot: float) -> str:
    if gex.empty:
        return "GEX proxy 暂无可用数据。"
    total = float(gex["gex_proxy_m"].sum())
    wall = gex.loc[gex["abs_gex_proxy_m"].idxmax()]
    call_wall = gex.loc[gex["call_oi"].idxmax()]
    put_wall = gex.loc[gex["put_oi"].idxmax()]
    sorted_rows = gex.sort_values("strike").copy()
    sorted_rows["cum_gex"] = sorted_rows["gex_proxy_m"].cumsum()
    zero_gamma = "-"
    signs = np.sign(sorted_rows["cum_gex"].to_numpy())
    strikes = sorted_rows["strike"].to_numpy()
    for idx in range(1, len(signs)):
        if signs[idx] == 0 or signs[idx] != signs[idx - 1]:
            zero_gamma = f"{strikes[idx]:,.2f}"
            break
    if total >= 0:
        tone = "整体偏正 GEX，按 OI 近似看，现价附近更容易出现 pin 或波动被压制。"
        action = "操作上可把最大 GEX strike 当成短线磁吸/压力参考；若放量突破 call wall，再重新评估上行动能。"
    else:
        tone = "整体偏负 GEX，按 OI 近似看，价格下跌时对冲压力和波动放大的风险更高。"
        action = "操作上优先盯 put wall；若跌破且成交放大，短线应降低仓位或收紧止损。"
    return (
        f"{tone} 当前 spot {spot:,.2f}，GEX wall 在 {to_float(wall['strike']):,.2f}，"
        f"Call wall {to_float(call_wall['strike']):,.2f}，Put wall {to_float(put_wall['strike']):,.2f}，"
        f"Zero-gamma proxy {zero_gamma}。{action}"
    )


def render_gex_proxy(options: dict[str, Any], spot: float) -> None:
    st.markdown("#### Gamma Exposure Proxy")
    gex = gex_proxy_frame(options, spot)
    if gex.empty:
        st.info("No GEX proxy data. It needs US option OI data and a valid spot price.")
        return
    total = float(gex["gex_proxy_m"].sum())
    wall = gex.loc[gex["abs_gex_proxy_m"].idxmax()]
    c1, c2, c3 = st.columns(3)
    c1.metric("Net GEX proxy", f"{total:+,.2f}m")
    c2.metric("GEX wall", f"{to_float(wall['strike']):,.2f}")
    c3.metric("Spot", f"{spot:,.2f}")
    chart = (
        alt.Chart(gex)
        .mark_bar()
        .encode(
            x=alt.X("strike:O", title="Strike", sort=list(gex["strike"])),
            y=alt.Y("gex_proxy_m:Q", title="GEX proxy, $m"),
            color=alt.Color("side:N", scale=alt.Scale(range=["#176b87", "#a66a00"]), legend=alt.Legend(title=None, orient="bottom")),
            tooltip=[
                alt.Tooltip("strike:Q", title="Strike", format=",.2f"),
                alt.Tooltip("call_oi:Q", title="Call OI", format=",.0f"),
                alt.Tooltip("put_oi:Q", title="Put OI", format=",.0f"),
                alt.Tooltip("gex_proxy_m:Q", title="GEX proxy $m", format="+,.2f"),
            ],
        )
        .properties(height=260)
    )
    st.altair_chart(chart, width="stretch")
    st.caption("GEX proxy = (Call OI - Put OI) x 100 x spot x distance weight. 这是 OI 近似，不等同于完整 dealer gamma。")
    st.info(gex_proxy_comment(gex, spot))


def gex_proxy_frame(options: dict[str, Any], spot: float) -> pd.DataFrame:
    if not options.get("available") or spot <= 0:
        return pd.DataFrame()
    rows = []
    for row in options.get("distribution", []):
        strike = to_float(row.get("strike"))
        if strike <= 0:
            continue
        call_oi = to_float(row.get("call_oi"))
        put_oi = to_float(row.get("put_oi"))
        distance = abs(strike - spot) / max(spot, 0.01)
        proximity_weight = 1 / (1 + (distance / 0.08) ** 2)
        call_exposure_m = call_oi * 100 * spot * proximity_weight / 1_000_000
        put_exposure_m = put_oi * 100 * spot * proximity_weight / 1_000_000
        exposure_m = call_exposure_m - put_exposure_m
        rows.append(
            {
                "strike": strike,
                "call_oi": call_oi,
                "put_oi": put_oi,
                "net_oi": call_oi - put_oi,
                "distance_pct": distance,
                "proximity_weight": proximity_weight,
                "call_gex_proxy_m": call_exposure_m,
                "put_gex_proxy_m": put_exposure_m,
                "gex_proxy_m": exposure_m,
                "abs_gex_proxy_m": abs(exposure_m),
                "side": "Call-side proxy" if exposure_m >= 0 else "Put-side proxy",
            }
        )
    return pd.DataFrame(rows).sort_values("strike") if rows else pd.DataFrame()


def gex_proxy_comment(gex: pd.DataFrame, spot: float) -> str:
    if gex.empty:
        return "GEX proxy 暂无可用数据。"
    total = float(gex["gex_proxy_m"].sum())
    near = gex[gex["distance_pct"] <= 0.20].copy()
    if near.empty:
        near = gex.copy()
    gex_wall = near.loc[near["abs_gex_proxy_m"].idxmax()]
    call_pressure = near.loc[near["call_gex_proxy_m"].idxmax()]
    put_pressure = near.loc[near["put_gex_proxy_m"].idxmax()]
    raw_call_wall = gex.loc[gex["call_oi"].idxmax()]
    raw_put_wall = gex.loc[gex["put_oi"].idxmax()]
    sorted_rows = gex.sort_values("strike").copy()
    sorted_rows["cum_gex"] = sorted_rows["gex_proxy_m"].cumsum()
    zero_cross = "-"
    signs = np.sign(sorted_rows["cum_gex"].to_numpy())
    strikes = sorted_rows["strike"].to_numpy()
    for idx in range(1, len(signs)):
        if signs[idx] == 0 or signs[idx] != signs[idx - 1]:
            zero_cross = f"{strikes[idx]:,.2f}"
            break
    if total >= 0:
        tone = "按 OI 近似，现价附近净值偏正，说明 call-side OI 经距离加权后占优，价格可能更容易被吸附在高 OI 区域，短线波动有被压制的倾向。"
        action = "操作上更应该盯现价附近的 GEX wall / call pressure，而不是远离现价的原始 OI wall。"
    else:
        tone = "按 OI 近似，现价附近净值偏负，说明 put-side OI 经距离加权后占优，下跌时波动放大风险更高。"
        action = "操作上优先盯现价附近的 put pressure；跌破且放量时应降低仓位或收紧止损。"
    return (
        f"{tone} 当前 spot {spot:,.2f}，near-spot GEX wall 在 {to_float(gex_wall['strike']):,.2f}，"
        f"call pressure {to_float(call_pressure['strike']):,.2f}，put pressure {to_float(put_pressure['strike']):,.2f}。"
        f"原始 OI 最大点：Call {to_float(raw_call_wall['strike']):,.2f} / Put {to_float(raw_put_wall['strike']):,.2f}；"
        f"cumulative proxy cross {zero_cross}。{action}"
    )


def render_gex_proxy(options: dict[str, Any], spot: float) -> None:
    st.markdown("#### Gamma Exposure Proxy")
    gex = gex_proxy_frame(options, spot)
    if gex.empty:
        st.info("No GEX proxy data. It needs US option OI data and a valid spot price.")
        return
    total = float(gex["gex_proxy_m"].sum())
    near = gex[gex["distance_pct"] <= 0.20].copy()
    if near.empty:
        near = gex.copy()
    wall = near.loc[near["abs_gex_proxy_m"].idxmax()]
    c1, c2, c3 = st.columns(3)
    c1.metric("Net GEX proxy", f"{total:+,.2f}m")
    c2.metric("Near-spot GEX wall", f"{to_float(wall['strike']):,.2f}")
    c3.metric("Spot", f"{spot:,.2f}")
    chart = (
        alt.Chart(gex)
        .mark_bar()
        .encode(
            x=alt.X("strike:O", title="Strike", sort=list(gex["strike"])),
            y=alt.Y("gex_proxy_m:Q", title="Near-weighted OI proxy, $m"),
            color=alt.Color("side:N", scale=alt.Scale(range=["#176b87", "#a66a00"]), legend=alt.Legend(title=None, orient="bottom")),
            tooltip=[
                alt.Tooltip("strike:Q", title="Strike", format=",.2f"),
                alt.Tooltip("call_oi:Q", title="Call OI", format=",.0f"),
                alt.Tooltip("put_oi:Q", title="Put OI", format=",.0f"),
                alt.Tooltip("proximity_weight:Q", title="Near-spot weight", format=".2f"),
                alt.Tooltip("gex_proxy_m:Q", title="GEX proxy $m", format="+,.2f"),
            ],
        )
        .properties(height=260)
    )
    st.altair_chart(chart, width="stretch")
    st.caption(
        "This is a near-spot OI proxy: (Call OI - Put OI) x 100 x spot x distance weight. "
        "It is not full dealer GEX because the free Cboe delayed feed here does not provide option gamma/IV for every contract."
    )
    st.info(gex_proxy_comment(gex, spot))


def render_option_oi_history(symbol: str) -> None:
    history = pd.DataFrame(load_option_oi_history())
    symbol = clean_text(symbol).upper()
    st.markdown("#### Option OI History")
    if history.empty:
        st.info("No option OI history yet. It will start recording from today.")
        return
    history = history[history["symbol"].astype(str).str.upper() == symbol].copy()
    if history.empty:
        st.info("No option OI history for this stock yet. It will start recording from today.")
        return
    history["date"] = pd.to_datetime(history["date"], errors="coerce")
    history = history.dropna(subset=["date"]).sort_values("date")
    for col in ["total_call_oi", "total_put_oi", "put_call_oi_ratio", "call_put_oi_ratio"]:
        history[col] = pd.to_numeric(history[col], errors="coerce")
    chart_rows = history.tail(520)
    ratio_chart = (
        alt.Chart(chart_rows)
        .mark_line(point=True, strokeWidth=2)
        .encode(
            x=alt.X("date:T", title="Date"),
            y=alt.Y("put_call_oi_ratio:Q", title="Put/Call OI", scale=alt.Scale(zero=False)),
            color=alt.value("#b45309"),
            tooltip=[
                alt.Tooltip("date:T", title="Date", format="%Y-%m-%d"),
                alt.Tooltip("put_call_oi_ratio:Q", title="Put/Call OI", format=".2f"),
                alt.Tooltip("call_put_oi_ratio:Q", title="Call/Put OI", format=".2f"),
                alt.Tooltip("total_call_oi:Q", title="Call OI", format=",.0f"),
                alt.Tooltip("total_put_oi:Q", title="Put OI", format=",.0f"),
            ],
        )
        .properties(height=260)
    )
    oi_long = chart_rows.melt(
        id_vars=["date"],
        value_vars=["total_call_oi", "total_put_oi"],
        var_name="Type",
        value_name="Open Interest",
    )
    oi_long["Type"] = oi_long["Type"].replace({"total_call_oi": "Call OI", "total_put_oi": "Put OI"})
    oi_chart = (
        alt.Chart(oi_long)
        .mark_line(point=True, strokeWidth=2)
        .encode(
            x=alt.X("date:T", title="Date"),
            y=alt.Y("Open Interest:Q", title="Open Interest"),
            color=alt.Color("Type:N", scale=alt.Scale(range=["#176b87", "#a66a00"]), legend=alt.Legend(title=None, orient="bottom")),
            tooltip=[
                alt.Tooltip("date:T", title="Date", format="%Y-%m-%d"),
                alt.Tooltip("Type:N", title="Type"),
                alt.Tooltip("Open Interest:Q", title="Open Interest", format=",.0f"),
            ],
        )
        .properties(height=260)
    )
    left, right = st.columns(2, gap="medium")
    with left:
        st.caption("Put/Call OI ratio")
        st.altair_chart(ratio_chart, width="stretch")
    with right:
        st.caption("Total Call vs Put OI")
        st.altair_chart(oi_chart, width="stretch")
    latest = history.iloc[-1]
    st.caption(
        f"Latest snapshot: {latest['date'].date()} | Call OI {latest['total_call_oi']:,.0f} | "
        f"Put OI {latest['total_put_oi']:,.0f} | Put/Call {latest['put_call_oi_ratio']:.2f}"
    )


def signed_text(value: Any, percent: bool = True) -> str:
    try:
        num = float(value)
    except Exception:
        return "-"
    return f"{num * 100:+.2f}%" if percent else f"{num:+,.2f}"


def render_index_strip() -> None:
    try:
        data = core.index_overview()
        items = data.get("items", [])
    except Exception as exc:
        st.warning(f"Index data unavailable: {exc}")
        return
    if not items:
        st.info("Index data unavailable.")
        return
    cols = st.columns(min(3, len(items)), gap="medium")
    for col, item in zip(cols, items):
        with col:
            with st.container(border=True):
                name = clean_text(item.get("name")) or "-"
                symbol = clean_text(item.get("symbol")) or "-"
                st.markdown(f"**{name}** `{symbol}`")
                if not item.get("available"):
                    st.warning(clean_text(item.get("comment")) or "No data")
                    continue
                st.metric("Last / 1D", f"{to_float(item.get('last')):,.2f}", signed_text(item.get("day_return")))
                ret_df = pd.DataFrame(
                    [
                        {
                            "5D": signed_text(item.get("return_5d")),
                            "20D": signed_text(item.get("return_20d")),
                            "60D": signed_text(item.get("return_60d")),
                        }
                    ]
                )
                st.dataframe(ret_df, width="stretch", hide_index=True, height=70)
                st.caption(f"{clean_text(item.get('trend')) or '-'} | {clean_text(item.get('comment'))}")


def login_gate() -> tuple[str, str]:
    if "role" not in st.session_state:
        st.session_state.role = None
    if "user_name" not in st.session_state:
        st.session_state.user_name = ""

    with st.sidebar:
        st.subheader("Access")
        if st.session_state.role:
            st.success(f"{st.session_state.user_name or 'User'} / {st.session_state.role}")
            if st.button("Log out"):
                st.session_state.role = None
                st.session_state.user_name = ""
                st.rerun()
        else:
            name = st.text_input("Name", placeholder="Your name")
            password = st.text_input("Password", type="password")
            if st.button("Enter", type="primary"):
                role = role_from_password(password)
                if role:
                    st.session_state.role = role
                    st.session_state.user_name = name.strip() or role
                    st.rerun()
                else:
                    st.error("Password is not correct.")
    if not st.session_state.role:
        st.title("Equity PnL Monitor")
        st.info("请输入访问密码。Viewer 只能查看，Editor/Admin 可以在网页里新增交易。")
        st.stop()
    return st.session_state.role, st.session_state.user_name or st.session_state.role


def render_overview(portfolio: dict[str, Any]) -> None:
    for adjustment in portfolio.get("split_adjustments", []):
        st.info(f"{adjustment['symbol']} · {adjustment['broker']} · {adjustment['date']} | "
                f"Split {adjustment['numerator']:g}:{adjustment['denominator']:g} | "
                f"{adjustment['before']:g} → {adjustment['after']:g} shares. Total cost unchanged.")
        if adjustment["fractional"]:
            st.warning("Fractional shares retained. Reconcile broker cash-in-lieu before recording any disposal.")
    if portfolio.get("corporate_action_warnings"):
        with st.expander("Corporate action data warnings", expanded=True):
            for warning in portfolio["corporate_action_warnings"]:
                st.warning(warning)
    account = portfolio["account"]
    fx = portfolio["fx"]
    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric("Account Equity (USD)", money(account["equity_usd"]))
    c1.caption(f"HKD Equity: {currency_amount(account['equity_hkd'], 'HKD')}")
    to_usd_rates = fx.get("to_usd", {})
    initial_hkd = {broker: broker_base_hkd(broker, to_usd_rates) for broker in BROKERS}
    usd_parts = [
        f"{broker} {currency_amount(BROKER_BASE[broker]['USD'], 'USD')}"
        for broker in BROKERS if BROKER_BASE[broker].get("USD")
    ]
    st.caption(
        f"Initial Equity: {currency_amount(sum(initial_hkd.values()), 'HKD')} ("
        + " + ".join(f"{broker} {currency_amount(initial_hkd[broker], 'HKD')}" for broker in BROKERS)
        + ")"
        + (f" · held in USD and translated at spot: {', '.join(usd_parts)}" if usd_parts else "")
    )
    c2.metric("Total PnL", money(account["total_pnl_usd"]), pct(account["total_pnl_pct"]))
    c3.metric("Trading Realized", money(account["realized_pnl_usd"]))
    c4.metric("Dividend PnL", money(account.get("dividend_pnl_usd", 0)))
    c5.metric("Unrealized PnL", money(account["unrealized_pnl_usd"]))
    st.caption(f"Realized incl. dividends: {money(account.get('realized_with_dividend_usd', account['realized_pnl_usd']))}")
    st.caption(
        f"FX PnL: {money(account.get('fx_pnl_usd', 0))} | Interest: {money(account.get('interest_usd', 0))}"
        " (both included in Total PnL and equity)"
    )
    spot = fx.get("spot", {})
    to_usd = fx.get("to_usd", {})
    st.caption(
        f"Spot FX used: USD/HKD {to_float(spot.get('USDHKD')):.4f} | "
        f"HKD/USD {to_float(to_usd.get('HKD')):.5f} | CNY/USD {to_float(to_usd.get('CNY')):.5f}"
    )
    broker_accounts = portfolio.get("broker_accounts", {})
    if broker_accounts:
        st.markdown("#### Broker PnL")
        broker_rows = []
        for broker in BROKERS:
            item = broker_accounts.get(broker, {})
            broker_rows.append(
                {
                    "Broker": broker,
                    "Initial Equity (HKD)": item.get("base_hkd", 0),
                    "Initial Equity (USD)": item.get("base_usd", 0),
                    "Equity (USD)": item.get("equity_usd", 0),
                    "Equity (HKD)": item.get("equity_hkd", 0),
                    "Market Value": item.get("market_value_usd", 0),
                    "Trading Realized": item.get("realized_pnl_usd", 0),
                    "Dividend PnL": item.get("dividend_pnl_usd", 0),
                    "Unrealized": item.get("unrealized_pnl_usd", 0),
                    "FX PnL": item.get("fx_pnl_usd", 0),
                    "Interest": item.get("interest_usd", 0),
                    "Total PnL": item.get("total_pnl_usd", 0),
                    "PnL %": item.get("total_pnl_pct", 0),
                    "Active Names": int(item.get("active_project_count", 0)),
                }
            )
        broker_view = pd.DataFrame(broker_rows)
        broker_styled = broker_view.style.format(
            {
                "Initial Equity (HKD)": "HK${:,.2f}",
                "Initial Equity (USD)": "${:,.0f}",
                "Equity (USD)": "${:,.0f}",
                "Equity (HKD)": "HK${:,.2f}",
                "Market Value": "${:,.0f}",
                "Trading Realized": "${:,.0f}",
                "Dividend PnL": "${:,.0f}",
                "Unrealized": "${:,.0f}",
                "FX PnL": "${:,.0f}",
                "Interest": "${:,.0f}",
                "Total PnL": "${:,.0f}",
                "PnL %": "{:+.2%}",
                "Active Names": "{:,.0f}",
            }
        )
        signed_broker_cols = ["Trading Realized", "Dividend PnL", "Unrealized", "FX PnL", "Interest", "Total PnL", "PnL %"]
        if hasattr(broker_styled, "map"):
            broker_styled = broker_styled.map(color_signed, subset=signed_broker_cols)
        else:
            broker_styled = broker_styled.applymap(color_signed, subset=signed_broker_cols)
        st.dataframe(broker_styled, width="stretch", hide_index=True, height=112)
    st.subheader("Index Tape")
    render_index_strip()
    render_holding_date_alerts(portfolio)

    holdings = pd.DataFrame(portfolio["holdings"])
    if holdings.empty:
        st.warning("No active holdings.")
        return
    st.subheader("Active Holdings")
    holdings = holdings.sort_values("market_value_usd", ascending=False)
    biggest = holdings.iloc[0]
    positive_count = int((holdings["unrealized_pnl_usd"] > 0).sum())
    st.markdown(
        f"""
        <div class="holding-summary">
          <div class="holding-card"><span>Active names</span><strong>{len(holdings)}</strong></div>
          <div class="holding-card"><span>Market value</span><strong>{money(holdings["market_value_usd"].sum())}</strong></div>
          <div class="holding-card"><span>Profitable names</span><strong>{positive_count} / {len(holdings)}</strong></div>
          <div class="holding-card"><span>Largest position</span><strong>{biggest["symbol"]} · {money(biggest["market_value_usd"])}</strong></div>
        </div>
        <div class="section-note">Sorted by market value. RS columns show YTD relative strength versus Nasdaq 100 and S&P 500.</div>
        """,
        unsafe_allow_html=True,
    )
    view = holdings[
        [
            "broker",
            "symbol",
            "quantity",
            "avg_cost",
            "last_price",
            "market_value_usd",
            "unrealized_pnl_usd",
            "unrealized_pct",
            "changes_percentage",
            "return_ytd",
            "rs_vs_nq_ytd",
            "rs_vs_sp_ytd",
        ]
    ].rename(
        columns={
            "broker": "Broker",
            "symbol": "Symbol",
            "quantity": "Qty",
            "avg_cost": "Avg Cost",
            "last_price": "Last",
            "market_value_usd": "Market Value",
            "unrealized_pnl_usd": "Unrealized",
            "unrealized_pct": "PnL %",
            "changes_percentage": "Day",
            "return_ytd": "YTD",
            "rs_vs_nq_ytd": "RS NQ YTD",
            "rs_vs_sp_ytd": "RS SP YTD",
        }
    )
    styled = view.style.format(
        {
            "Broker": "{}",
            "Qty": "{:,.0f}",
            "Avg Cost": "{:,.2f}",
            "Last": "{:,.2f}",
            "Market Value": "${:,.0f}",
            "Unrealized": "${:,.0f}",
            "PnL %": "{:+.2%}",
            "Day": "{:+.2f}%",
            "YTD": "{:+.2%}",
            "RS NQ YTD": "{:+.2%}",
            "RS SP YTD": "{:+.2%}",
        },
        na_rep="-",
    )
    signed_cols = ["Unrealized", "PnL %", "Day", "YTD", "RS NQ YTD", "RS SP YTD"]
    if hasattr(styled, "map"):
        styled = styled.map(color_signed, subset=signed_cols)
    else:
        styled = styled.applymap(color_signed, subset=signed_cols)
    styled = (
        styled.set_properties(subset=["Symbol"], **{"font-weight": "700", "color": "#1d4ed8"})
        .set_table_styles(
            [
                {"selector": "th", "props": [("background-color", "#f8fafc"), ("color", "#475569"), ("font-weight", "700")]},
                {"selector": "td", "props": [("border-color", "#e5e7eb")]},
            ]
        )
    )
    st.dataframe(styled, width="stretch", hide_index=True, height=min(560, 42 + 36 * len(view)))


def render_trade_record_manager(role: str, user: str) -> None:
    if role not in {"editor", "admin"}:
        return
    st.markdown("#### Edit / Delete Existing Trade")
    trades = pd.DataFrame(load_trades())
    if trades.empty:
        st.info("No trade records available.")
        return
    trades["date_dt"] = pd.to_datetime(trades["date"].map(local_date_text), errors="coerce")
    today = dt.date.today()
    min_date = trades["date_dt"].dropna().dt.date.min() if trades["date_dt"].notna().any() else today
    max_date = trades["date_dt"].dropna().dt.date.max() if trades["date_dt"].notna().any() else today
    f1, f2, f3 = st.columns([1, 1, 1.2])
    start_date = f1.date_input("From date", value=min_date, key="trade_edit_start")
    end_date = f2.date_input("To date", value=max_date, key="trade_edit_end")
    symbol_query = f3.text_input("Stock filter", placeholder="AMAT / 0650.HK", key="trade_edit_symbol").strip().upper()

    filtered = trades.copy()
    if start_date:
        filtered = filtered[filtered["date_dt"].isna() | (filtered["date_dt"].dt.date >= start_date)]
    if end_date:
        filtered = filtered[filtered["date_dt"].isna() | (filtered["date_dt"].dt.date <= end_date)]
    if symbol_query:
        filtered = filtered[
            filtered["symbol"].astype(str).str.upper().str.contains(symbol_query, regex=False)
            | filtered["fmp_symbol"].astype(str).str.upper().str.contains(symbol_query, regex=False)
        ]
    filtered = filtered.sort_values(["date_dt", "created_at"], ascending=[False, False]).head(200)
    if filtered.empty:
        st.info("No matching trades.")
        return

    records = filtered.to_dict("records")
    labels = [
        f"{local_date_text(row.get('date')) or '-'} | {clean_text(row.get('side'))} | "
        f"{clean_text(row.get('broker')) or DEFAULT_BROKER} | {clean_text(row.get('fmp_symbol'))} | {to_float(row.get('quantity')):,.0f} @ {to_float(row.get('price')):,.2f} | "
        f"{clean_text(row.get('id'))[-8:]}"
        for row in records
    ]
    selected_label = st.selectbox("Select trade", labels, key="trade_edit_select")
    edit_row = dict(records[labels.index(selected_label)])
    edit_id = clean_text(edit_row.get("id"))

    c1, c2, c3, c4 = st.columns(4)
    try:
        # UTC+8 date: the UTC date would move the trade one day earlier on every save.
        edit_date_default = local_date(edit_row.get("date"))
    except Exception:
        edit_date_default = today
    edit_date = c1.date_input("Trade date", value=edit_date_default, key=f"edit_trade_date_{edit_id}")
    side_options = ["BUY", "SELL"]
    side_value = clean_text(edit_row.get("side")).upper()
    side_idx = side_options.index(side_value) if side_value in side_options else 0
    edit_side = c2.selectbox("Side", side_options, index=side_idx, key=f"edit_trade_side_{edit_id}")
    edit_symbol = c3.text_input("Symbol", value=clean_text(edit_row.get("symbol")), key=f"edit_trade_symbol_{edit_id}")
    edit_fmp_symbol = c4.text_input("FMP symbol", value=clean_text(edit_row.get("fmp_symbol")), key=f"edit_trade_fmp_{edit_id}")

    c5, c6, c7, c8 = st.columns(4)
    edit_qty = c5.number_input("Quantity", min_value=0.0, value=float(to_float(edit_row.get("quantity"))), step=1.0, key=f"edit_trade_qty_{edit_id}")
    edit_price = c6.number_input("Price", min_value=0.0, value=float(to_float(edit_row.get("price"))), step=0.01, key=f"edit_trade_price_{edit_id}")
    currency_options = ["USD", "HKD", "CNY", "EUR", "GBP", "JPY", "SGD"]
    current_currency = clean_text(edit_row.get("currency")).upper() or core.infer_currency(edit_symbol)
    currency_idx = currency_options.index(current_currency) if current_currency in currency_options else 0
    edit_currency = c7.selectbox("Currency", currency_options, index=currency_idx, key=f"edit_trade_currency_{edit_id}")
    edit_fee = c8.number_input("Fee", min_value=0.0, value=float(to_float(edit_row.get("fee"))), step=0.01, key=f"edit_trade_fee_{edit_id}")
    current_broker = clean_text(edit_row.get("broker")) or DEFAULT_BROKER
    broker_idx = BROKERS.index(current_broker) if current_broker in BROKERS else 0
    edit_broker = st.selectbox("Broker", BROKERS, index=broker_idx, key=f"edit_trade_broker_{edit_id}")
    edit_note = st.text_input("Note", value=clean_text(edit_row.get("note")), key=f"edit_trade_note_{edit_id}")

    estimated_fee = core.calculated_fee(edit_fmp_symbol or edit_symbol, edit_qty, edit_price, edit_currency,
                                       broker=edit_broker, side=edit_side, trade_date=edit_date)
    notional = edit_qty * edit_price
    s1, s2, s3 = st.columns(3)
    s1.metric("Notional", currency_amount(notional, edit_currency))
    s2.metric("Current fee", currency_amount(edit_fee, edit_currency))
    s3.metric("Auto fee reference", currency_amount(estimated_fee, edit_currency))

    b1, b2, b3 = st.columns([1, 1, 1])
    if b1.button("Use auto fee", key=f"use_auto_fee_{edit_id}"):
        st.session_state[f"edit_trade_fee_{edit_id}"] = float(estimated_fee)
        st.rerun()
    if b2.button("Save edited trade", type="primary", key=f"save_trade_{edit_id}"):
        updated = {
            **edit_row,
            "id": edit_id,
            "date": edit_date.isoformat() if edit_date else "",
            "side": edit_side,
            "symbol": edit_symbol,
            "fmp_symbol": edit_fmp_symbol or core.fmp_symbol(edit_symbol),
            "name": edit_fmp_symbol or edit_symbol,
            "quantity": edit_qty,
            "price": edit_price,
            "currency": edit_currency,
            "fee": edit_fee,
            "broker": edit_broker,
            "note": edit_note,
            "source": "streamlit_trade_edit",
            "created_by": user,
        }
        try:
            stage_trade_confirmation(updated, user, mode="update", auto_fee=False)
        except ValueError as exc:
            st.error(str(exc))
    confirm_delete = b3.checkbox("Confirm delete", key=f"confirm_delete_trade_{edit_id}")
    if b3.button("Delete trade", disabled=not confirm_delete, key=f"delete_trade_{edit_id}"):
        result = delete_trade_record(edit_id, edit_row, user)
        if result.startswith("local_fallback:"):
            st.warning("Trade hidden locally. Cloud delete needs the latest Apps Script deployment.")
        else:
            st.success("Trade deleted.")
        st.rerun()


def stage_trade_confirmation(row: dict[str, Any], user: str, *, mode: str = "append", auto_fee: bool = True) -> None:
    trade = normalize_trade(row)
    if not np.isfinite(trade["quantity"]) or trade["quantity"] <= 0:
        raise ValueError("Quantity must be greater than zero.")
    if not np.isfinite(trade["price"]) or trade["price"] <= 0 or not trade["symbol"]:
        raise ValueError("A stock and a positive price are required.")
    st.session_state.pending_trade_confirmation = {
        "trade": trade, "user": user, "mode": mode, "auto_fee": auto_fee,
    }


@st.dialog("确认交易与券商", width="large", dismissible=False)
def confirm_trade_dialog(role: str, user: str) -> None:
    pending = st.session_state.get("pending_trade_confirmation")
    if not pending:
        return
    if role not in {"editor", "admin"} or pending["user"] != user:
        st.session_state.pop("pending_trade_confirmation", None)
        st.error("Please sign in again before saving this trade.")
        return
    trade = dict(pending["trade"])
    trade_id = trade["id"]
    broker = st.selectbox("确认券商", BROKERS, index=BROKERS.index(trade["broker"]), key=f"confirm_broker_{trade_id}")
    st.write(f"**{broker} · {trade['fmp_symbol']} · {'卖出' if trade['side'] == 'SELL' else '买入'}**")
    st.write(f"{trade['date']} · {trade['quantity']:,.0f} 股 × {currency_amount(trade['price'], trade['currency'])}")
    auto_fee = core.calculated_fee(
        trade["fmp_symbol"], trade["quantity"], trade["price"], trade["currency"],
        broker=broker, side=trade["side"], trade_date=trade["date"],
    )
    if broker == "浙商" and trade["currency"] == "USD" and not core.is_hk_symbol(trade["fmp_symbol"]):
        fees = core.zheshang_us_fee(trade["quantity"], trade["price"], trade["side"], trade["date"])
        a, b, c = st.columns(3)
        a.metric("佣金", currency_amount(fees["commission"], "USD"))
        b.metric("SEC 监管费（卖出）", currency_amount(fees["sec"], "USD"))
        c.metric("TAF 交易活动费（卖出）", currency_amount(fees["taf"], "USD"))
        with st.expander("浙商美股收费规则"):
            st.write("佣金：每股 US$0.008，每单最低 US$2，同一成交单合并计算。")
            st.write("卖出 SEC 监管费：成交金额 × 0.0000206，向上取至美分；该费率自 2026-04-04 起适用。")
            st.write("卖出 TAF：2026 年每股 US$0.000195，最低 US$0.01、最高 US$9.79，向上取至美分；2026-10-01 至 2026-12-31 暂停收取。买入无 SEC/TAF。")
    if broker == "浙商" and trade["currency"] == "HKD":
        st.caption("浙商港股：成交金额 × 0.02%（万二），每单最低 HK$5。未提供的印花税等代收费未另加，可按结单手动指定总费用。")
    if broker == "国投" and trade["currency"] == "USD" and not core.is_hk_symbol(trade["fmp_symbol"]):
        fees = core.guotou_us_fee(trade["quantity"], trade["price"], trade["side"], trade["date"])
        a, b = st.columns(2)
        a.metric("佣金", currency_amount(fees["commission"], "USD"))
        b.metric("SEC 监管费（卖出）", currency_amount(fees["sec"], "USD"))
        st.caption("国投美股：佣金为成交金额的 0.2%，每单最低 US$20；卖出另加按日期适用的 SEC 费，向上取至美分。买入不收 SEC 费。同一成交单的分笔成交请合并录入，否则最低佣金会被重复计算。")
    if broker == "国投" and (trade["currency"] == "HKD" or core.is_hk_symbol(trade["fmp_symbol"])):
        fees = core.guotou_hk_fee(trade["quantity"], trade["price"])
        a, b, c = st.columns(3)
        a.metric("佣金", currency_amount(fees["commission"], "HKD"))
        b.metric("印花税", currency_amount(fees["stamp"], "HKD"))
        c.metric("交收费", currency_amount(fees["settlement"], "HKD"))
        d, e, f = st.columns(3)
        d.metric("交易征费", currency_amount(fees["trans_levy"], "HKD"))
        e.metric("会财局征费", currency_amount(fees["afrc_levy"], "HKD"))
        f.metric("交易费", currency_amount(fees["trading_fee"], "HKD"))
        st.caption("国投港股：佣金 0.1%（每单最低 HK$100）、印花税 0.1%（向上取整到元）、交收费 0.0042%、交易征费 0.0027%、会财局征费 0.00015%、交易费 0.00565%，各项分别四舍五入到分。同一成交单的分笔成交请合并录入；免印花税的品种（如部分 ETF）或与结单不符时请手动指定总费用。")
    manual = st.checkbox("手动指定总手续费", value=not pending["auto_fee"], key=f"confirm_manual_fee_{trade_id}")
    fee = st.number_input("总手续费", min_value=0.0, value=float(trade["fee"]), step=0.01,
                          key=f"confirm_fee_{trade_id}") if manual else auto_fee
    st.metric("本次记录手续费", currency_amount(fee, trade["currency"]))
    confirmed = st.checkbox(f"确认本笔交易属于「{broker}」账户", key=f"confirm_account_{trade_id}_{broker}")
    save, cancel = st.columns(2)
    if cancel.button("返回修改", key=f"cancel_confirm_{trade_id}"):
        st.session_state.pop("pending_trade_confirmation", None)
        st.rerun()
    if save.button("确认并保存", type="primary", disabled=not confirmed, key=f"save_confirm_{trade_id}"):
        try:
            trade.update(broker=broker, fee=fee)
            if pending["mode"] == "update":
                result = update_trade_record(trade, user)
                if result.startswith("local_fallback:"):
                    st.warning("Cloud update was not confirmed. The edit was saved locally; refresh records before retrying.")
                    return
            else:
                append_trade(trade)
            st.session_state.pop("pending_trade_confirmation", None)
            st.session_state.trade_save_message = f"已保存：{broker} {trade['side']} {trade['quantity']:,.0f} {trade['fmp_symbol']}；手续费 {currency_amount(fee, trade['currency'])}"
            st.rerun()
        except Exception as exc:
            st.error(str(exc))


def render_trade_entry(role: str, user: str) -> None:
    st.subheader("Trade Entry")
    if role not in {"editor", "admin"}:
        st.info("Viewer 权限只能查看，不能新增交易。")
        return
    saved_message = st.session_state.pop("trade_save_message", None)
    if saved_message:
        st.success(saved_message)
    with st.form("natural_trade"):
        text = st.text_input("Natural language", placeholder="例：买100股 英伟达 / sell 20 NVDA @ 150")
        natural_broker = st.selectbox("Broker", BROKERS, index=0, key="natural_trade_broker")
        submitted = st.form_submit_button("预览并确认", type="primary")
    if submitted:
        try:
            trade = parse_trade_text(text, user, natural_broker)
            stage_trade_confirmation(trade, user)
        except Exception as exc:
            st.error(str(exc))

    with st.expander("Manual entry"):
        with st.form("manual_trade"):
            c1, c2, c3, c4 = st.columns(4)
            side = c1.selectbox("Side", ["BUY", "SELL"])
            symbol = c2.text_input("Symbol", placeholder="NVDA / 0700")
            qty = c3.number_input("Qty", min_value=0.0, step=1.0)
            price = c4.number_input("Price", min_value=0.0, step=0.01)
            c5, c6, c7, c8 = st.columns(4)
            currency = c5.selectbox("Currency", ["", "USD", "HKD", "CNY"])
            fee = c6.number_input("Fee, blank/0 = auto", min_value=0.0, step=0.01)
            date = c7.date_input("Date", value=dt.date.today())
            broker = c8.selectbox("Broker", BROKERS, index=0, key="manual_trade_broker")
            note = st.text_input("Note")
            ok = st.form_submit_button("预览并确认手动交易")
        if ok:
            try:
                stage_trade_confirmation(
                    {
                        "side": side,
                        "symbol": symbol,
                        "quantity": qty,
                        "price": price,
                        "currency": currency or core.infer_currency(symbol),
                        "fee": fee,
                        "broker": broker,
                        "date": date.isoformat(),
                        "note": note,
                        "created_by": user,
                        "source": "streamlit_manual",
                    }, user, auto_fee=fee == 0,
                )
            except Exception as exc:
                st.error(str(exc))
    render_trade_record_manager(role, user)
    if st.session_state.get("pending_trade_confirmation"):
        confirm_trade_dialog(role, user)


def render_dividends(portfolio: dict[str, Any], role: str, user: str) -> None:
    st.subheader("Dividends")
    projects = pd.DataFrame(portfolio.get("projects", []))
    if projects.empty:
        st.info("No trade history yet. Dividend input needs at least one traded stock.")
        return
    projects = projects.copy()
    projects["broker"] = projects.get("broker", DEFAULT_BROKER)
    projects["broker"] = projects["broker"].apply(lambda x: x if x in BROKERS else DEFAULT_BROKER)
    targets = (
        projects.sort_values(["broker", "symbol", "status"])
        .drop_duplicates(["broker", "symbol"], keep="first")
        .copy()
    )
    targets["label"] = targets.apply(
        lambda row: (
            f"{clean_text(row.get('broker'))} | {clean_text(row.get('symbol'))}"
            f" | {clean_text(row.get('status')) or '-'}"
            f" | qty {to_float(row.get('quantity')):,.0f}"
        ),
        axis=1,
    )
    selected_label = st.selectbox("Dividend stock / account", targets["label"].astype(str).tolist())
    target = targets[targets["label"] == selected_label].iloc[0]
    selected = clean_text(target.get("symbol"))
    selected_broker = clean_text(target.get("broker")) or DEFAULT_BROKER
    if selected_broker not in BROKERS:
        selected_broker = DEFAULT_BROKER
    default_currency = clean_text(target.get("currency")) or core.infer_currency(selected)
    announcement = dividend_announcement_for_symbol(selected)
    fx = portfolio.get("fx", {}).get("to_usd", {})

    announced_dps = 0.0
    announcement_note = "-"
    ex_date = ""
    record_date = ""
    payment_date = ""
    if announcement:
        announced_dps = to_float(announcement.get("dividend") or announcement.get("adjDividend"))
        ex_date = clean_text(announcement.get("date") or announcement.get("exDividendDate"))
        record_date = clean_text(announcement.get("recordDate"))
        payment_date = clean_text(announcement.get("paymentDate"))
        announcement_note = (
            f"Announcement: DPS {announced_dps:.4f} | Ex {ex_date or '-'} | "
            f"Record {record_date or '-'} | Pay {payment_date or '-'}"
        )

    st.info(announcement_note)
    if role not in {"editor", "admin"}:
        st.caption("Viewer can review dividend calculations and records. Editor/Admin can save new dividend records.")

    c1, c2, c3, c4 = st.columns(4)
    pay_date = c1.date_input("Dividend date", value=dt.date.today())
    shares = c2.number_input("Shares", min_value=0.0, value=float(max(0.0, to_float(target.get("quantity")))), step=1.0)
    dps = c3.number_input("Dividend / share", min_value=0.0, value=float(announced_dps), step=0.0001, format="%.4f")
    currency_options = ["USD", "HKD", "CNY", "EUR", "GBP", "JPY", "SGD"]
    default_idx = currency_options.index(default_currency) if default_currency in currency_options else 0
    currency = c4.selectbox("Currency symbol", currency_options, index=default_idx)

    gross = shares * dps
    broker_idx = BROKERS.index(selected_broker) if selected_broker in BROKERS else 0
    c5, c6, c7, c8, c9 = st.columns(5)
    default_tax_rate = 0.30 if currency == "USD" and not selected.endswith(".HK") else 0.0
    tax_rate = c5.number_input("Tax rate", min_value=0.0, max_value=1.0, value=float(default_tax_rate), step=0.01, format="%.2f")
    tax_amount = c6.number_input("Tax amount", min_value=0.0, value=float(gross * tax_rate), step=0.01)
    fee = c7.number_input("Dividend fee", min_value=0.0, value=0.0, step=0.01)
    fx_to_usd = c8.number_input("FX to USD", min_value=0.0, value=float(fx.get(currency, 1.0)), step=0.0001, format="%.5f")
    dividend_broker = c9.selectbox("Broker", BROKERS, index=broker_idx, key="dividend_input_broker")
    net = max(0.0, gross - tax_amount - fee)
    net_usd = net * fx_to_usd

    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Gross", currency_amount(gross, currency))
    m2.metric("Tax", currency_amount(tax_amount, currency))
    m3.metric("Fee", currency_amount(fee, currency))
    m4.metric("Net USD", money(net_usd))
    st.caption(
        f"Formula: {shares:,.0f} shares x {currency_amount(dps, currency)} - "
        f"{currency_amount(tax_amount, currency)} tax - {currency_amount(fee, currency)} fee = "
        f"{currency_amount(net, currency)} / {money(net_usd)}"
    )
    note = st.text_input("Manual note / source", value=announcement_note if announcement else "")
    submitted = st.button("Save dividend record", type="primary", disabled=role not in {"editor", "admin"})

    if submitted:
        try:
            save_result = append_dividend_record(
                {
                    "date": pay_date.isoformat(),
                    "symbol": selected,
                    "broker": dividend_broker,
                    "shares": shares,
                    "dividend_per_share": dps,
                    "currency": currency,
                    "gross_amount": gross,
                    "tax_rate": tax_rate,
                    "tax_amount": tax_amount,
                    "fee": fee,
                    "net_amount": net,
                    "fx_to_usd": fx_to_usd,
                    "net_usd": net_usd,
                    "announcement_ex_date": ex_date,
                    "announcement_record_date": record_date,
                    "announcement_payment_date": payment_date,
                    "announcement_note": note,
                    "source": "streamlit_dividend",
                    "created_by": user,
                    "created_at": now_iso(),
                }
            )
            if save_result == "duplicate":
                st.warning("Duplicate dividend record detected. It was not saved again.")
            elif save_result.startswith("local_fallback:"):
                st.warning("Dividend record saved locally. Cloud save failed because Apps Script needs the latest deployment.")
            else:
                st.success("Dividend record saved.")
        except Exception as exc:
            st.error(str(exc))

    records = pd.DataFrame(load_dividend_records())
    st.markdown("#### Dividend Records")
    if records.empty:
        st.info("No dividend records yet.")
        return
    records = records.sort_values("date", ascending=False)
    total_net_usd = records["net_usd"].apply(to_float).sum()
    st.metric("Total dividend received / recorded", money(total_net_usd))
    view = records[
        [
            "date",
            "broker",
            "symbol",
            "shares",
            "dividend_per_share",
            "currency",
            "gross_amount",
            "tax_amount",
            "fee",
            "net_amount",
            "net_usd",
            "announcement_payment_date",
            "created_by",
        ]
    ].rename(
        columns={
            "date": "Date",
            "broker": "Broker",
            "symbol": "Symbol",
            "shares": "Shares",
            "dividend_per_share": "DPS",
            "currency": "Ccy",
            "gross_amount": "Gross",
            "tax_amount": "Tax",
            "fee": "Fee",
            "net_amount": "Net",
            "net_usd": "Net USD",
            "announcement_payment_date": "Pay Date",
            "created_by": "By",
        }
    )
    view = with_local_dates(view, "Date")
    styled = view.style.format(
        {
            "Shares": "{:,.0f}",
            "DPS": "{:,.4f}",
            "Gross": "{:,.2f}",
            "Tax": "{:,.2f}",
            "Fee": "{:,.2f}",
            "Net": "{:,.2f}",
            "Net USD": "${:,.2f}",
        },
        na_rep="-",
    )
    st.dataframe(styled, width="stretch", hide_index=True, height=min(520, 42 + 34 * len(view)))
    if role not in {"editor", "admin"}:
        return

    st.markdown("#### Edit / Delete Dividend Record")
    editable_records = records.to_dict("records")
    labels = [
        f"{local_date_text(row.get('date'))} | {clean_text(row.get('broker')) or DEFAULT_BROKER} | {clean_text(row.get('symbol'))} | "
        f"{currency_amount(row.get('net_amount'), clean_text(row.get('currency')))} | {clean_text(row.get('id'))[-8:]}"
        for row in editable_records
    ]
    selected_label = st.selectbox("Select record", labels, key="dividend_edit_select")
    edit_row = dict(editable_records[labels.index(selected_label)])
    edit_id = clean_text(edit_row.get("id"))

    e1, e2, e3, e4 = st.columns(4)
    # UTC+8 date: the UTC date would move the dividend one day earlier on every save.
    edit_date_default = local_date(edit_row.get("date")) or dt.date.today()
    edit_date = e1.date_input("Edit date", value=edit_date_default, key=f"edit_div_date_{edit_id}")
    edit_broker_default = clean_text(edit_row.get("broker")) or DEFAULT_BROKER
    edit_broker_idx = BROKERS.index(edit_broker_default) if edit_broker_default in BROKERS else 0
    edit_broker = e2.selectbox("Broker", BROKERS, index=edit_broker_idx, key=f"edit_div_broker_{edit_id}")
    edit_symbol = e2.text_input("Symbol", value=clean_text(edit_row.get("symbol")), disabled=True, key=f"edit_div_symbol_{edit_id}")
    edit_shares = e3.number_input("Shares", min_value=0.0, value=float(to_float(edit_row.get("shares"))), step=1.0, key=f"edit_div_shares_{edit_id}")
    edit_dps = e4.number_input(
        "Dividend / share",
        min_value=0.0,
        value=float(to_float(edit_row.get("dividend_per_share"))),
        step=0.0001,
        format="%.4f",
        key=f"edit_div_dps_{edit_id}",
    )

    e5, e6, e7, e8 = st.columns(4)
    currency_options = ["USD", "HKD", "CNY", "EUR", "GBP", "JPY", "SGD"]
    edit_currency_default = clean_text(edit_row.get("currency")).upper() or "USD"
    edit_currency_idx = currency_options.index(edit_currency_default) if edit_currency_default in currency_options else 0
    edit_currency = e5.selectbox("Currency", currency_options, index=edit_currency_idx, key=f"edit_div_currency_{edit_id}")
    edit_gross = edit_shares * edit_dps
    edit_tax_rate = e6.number_input(
        "Tax rate",
        min_value=0.0,
        max_value=1.0,
        value=float(to_float(edit_row.get("tax_rate"))),
        step=0.01,
        format="%.2f",
        key=f"edit_div_tax_rate_{edit_id}",
    )
    edit_tax_amount = e7.number_input(
        "Tax amount",
        min_value=0.0,
        value=float(to_float(edit_row.get("tax_amount")) or edit_gross * edit_tax_rate),
        step=0.01,
        key=f"edit_div_tax_amount_{edit_id}",
    )
    edit_fee = e8.number_input("Dividend fee", min_value=0.0, value=float(to_float(edit_row.get("fee"))), step=0.01, key=f"edit_div_fee_{edit_id}")

    e9, e10 = st.columns([1, 3])
    edit_fx = e9.number_input(
        "FX to USD",
        min_value=0.0,
        value=float(to_float(edit_row.get("fx_to_usd")) or portfolio.get("fx", {}).get("to_usd", {}).get(edit_currency, 1.0)),
        step=0.0001,
        format="%.5f",
        key=f"edit_div_fx_{edit_id}",
    )
    edit_note = e10.text_input("Note / source", value=clean_text(edit_row.get("announcement_note")), key=f"edit_div_note_{edit_id}")
    edit_net = max(0.0, edit_gross - edit_tax_amount - edit_fee)
    edit_net_usd = edit_net * edit_fx
    s1, s2, s3, s4 = st.columns(4)
    s1.metric("Edited Gross", currency_amount(edit_gross, edit_currency))
    s2.metric("Edited Tax", currency_amount(edit_tax_amount, edit_currency))
    s3.metric("Edited Net", currency_amount(edit_net, edit_currency))
    s4.metric("Edited Net USD", money(edit_net_usd))

    b1, b2 = st.columns([1, 1])
    if b1.button("Save edited dividend", type="primary", key=f"save_div_{edit_id}"):
        updated = {
            **edit_row,
            "id": edit_id,
            "date": edit_date.isoformat(),
            "symbol": edit_symbol,
            "broker": edit_broker,
            "shares": edit_shares,
            "dividend_per_share": edit_dps,
            "currency": edit_currency,
            "gross_amount": edit_gross,
            "tax_rate": edit_tax_rate,
            "tax_amount": edit_tax_amount,
            "fee": edit_fee,
            "net_amount": edit_net,
            "fx_to_usd": edit_fx,
            "net_usd": edit_net_usd,
            "announcement_note": edit_note,
            "source": "streamlit_dividend_edit",
            "created_by": user,
        }
        result = update_dividend_record(updated)
        if result.startswith("local_fallback:"):
            st.warning("Edited dividend saved locally. Cloud update needs the latest Apps Script deployment.")
        else:
            st.success("Dividend record updated.")
        st.rerun()
    confirm_delete = b2.checkbox("Confirm delete", key=f"confirm_delete_div_{edit_id}")
    if b2.button("Delete dividend record", disabled=not confirm_delete, key=f"delete_div_{edit_id}"):
        result = delete_dividend_record(edit_id)
        if result.startswith("local_fallback:"):
            st.warning("Dividend record hidden locally. Cloud delete needs the latest Apps Script deployment.")
        else:
            st.success("Dividend record deleted.")
        st.rerun()


def render_stock_detail(portfolio: dict[str, Any]) -> None:
    symbols = [p["symbol"] for p in portfolio["projects"]]
    if not symbols:
        st.info("No stock projects yet.")
        return
    symbol = st.selectbox("Stock", symbols)
    with st.spinner("Loading stock detail..."):
        detail = core.stock_detail(symbol)
    tech = detail.get("technical", {})
    options = detail.get("options", {})
    recorded, record_msg = record_option_oi_history(symbol, options)
    if recorded:
        load_option_oi_history_cached.clear()
    advice = tech.get("advice", {})
    signals = tech.get("signals", [])[:10]
    col_chart, col_side = st.columns([1.35, 0.65], gap="medium")
    with col_chart:
        render_candlestick_chart(tech.get("history", []))
    with col_side:
        st.markdown(
            f"""
            <div class="panel-card">
              <h4>技术点位与操作建议</h4>
              <p><strong>短期：</strong>{clean_text(advice.get("short_term")) or '-'}</p>
              <p><strong>中期：</strong>{clean_text(advice.get("medium_term")) or '-'}</p>
            </div>
            <div class="panel-card">
              <h4>关键技术信息</h4>
              <ul>{''.join(f'<li>{clean_text(x)}</li>' for x in signals) or '<li>-</li>'}</ul>
            </div>
            """,
            unsafe_allow_html=True,
        )

    left, right = st.columns(2, gap="medium")
    with left:
        st.markdown(
            f"""
            <div class="panel-card">
              <h4>筹码 / 成交密集区</h4>
              {render_volume_profile_html(tech.get("levels", {}).get("volume_profile", []))}
            </div>
            """,
            unsafe_allow_html=True,
        )
    with right:
        st.markdown(
            f"""
            <div class="panel-card">
              <h4>期权 OI 分布</h4>
              {render_options_html(options)}
            </div>
            """,
            unsafe_allow_html=True,
        )
        if record_msg:
            st.caption(record_msg)

    history_rows = tech.get("history", [])
    latest_close = to_float(history_rows[-1].get("close")) if history_rows else 0.0
    render_gex_proxy(options, latest_close)
    render_option_oi_history(symbol)

    news = detail.get("news", {})
    sentiment = news.get("sentiment", {})
    items = news.get("items", [])[:10]
    st.markdown(
        f"""
        <div class="panel-card">
          <h4>过去24小时新闻与热度</h4>
          <p><strong>Heat:</strong> {sentiment.get('heat', 0)}/100 &nbsp; <strong>Tone:</strong> {clean_text(sentiment.get('comment')) or 'neutral'}</p>
          <ul>
            {''.join(f'<li><a class="news-link" href="{clean_text(n.get("url"))}" target="_blank">{clean_text(n.get("title")) or "Untitled"}</a><br><span style="color:#64748b;font-size:12px;">{clean_text(n.get("site"))} / {clean_text(n.get("publishedDate"))}</span></li>' for n in items) or '<li>过去24小时没有返回相关新闻。</li>'}
          </ul>
        </div>
        """,
        unsafe_allow_html=True,
    )


MACRO_KEYWORDS = [
    "pce",
    "cpi",
    "ppi",
    "inflation",
    "pmi",
    "ism",
    "unemployment",
    "jobless",
    "claims",
    "payroll",
    "employment",
    "fomc",
    "fed",
    "gdp",
    "retail sales",
    "durable goods",
    "consumer confidence",
    "personal income",
    "personal spending",
]


def macro_priority(event: Any, impact: Any = "") -> str:
    text = f"{event or ''} {impact or ''}".lower()
    if any(word in text for word in ["pce", "cpi", "ppi", "unemployment", "payroll", "fomc", "fed"]):
        return "Hot"
    if any(word in text for word in MACRO_KEYWORDS):
        return "Watch"
    if str(impact or "").lower() == "high":
        return "Hot"
    if str(impact or "").lower() == "medium":
        return "Watch"
    return "Normal"


def macro_priority_style(value: Any) -> str:
    text = str(value).lower()
    if text == "hot":
        return "background-color:#fee2e2;color:#991b1b;font-weight:700"
    if text == "watch":
        return "background-color:#fef3c7;color:#92400e;font-weight:700"
    return "color:#475569"


def style_priority_table(df: pd.DataFrame) -> Any:
    if df.empty or "Priority" not in df.columns:
        return df
    styled = df.style
    if hasattr(styled, "map"):
        return styled.map(macro_priority_style, subset=["Priority"])
    return styled.applymap(macro_priority_style, subset=["Priority"])


def weekly_macro_calendar(days: int = 7) -> list[dict[str, Any]]:
    today = dt.date.today()
    end = today + dt.timedelta(days=days)
    data = core.fmp_get("/stable/economic-calendar", {"from": today.isoformat(), "to": end.isoformat()}, ttl=900)
    if not isinstance(data, list):
        return []
    rows: list[dict[str, Any]] = []
    for item in data:
        event = clean_text(item.get("event") or item.get("name"))
        impact = clean_text(item.get("impact") or item.get("importance"))
        priority = macro_priority(event, impact)
        text = event.lower()
        if priority == "Normal" and not any(word in text for word in MACRO_KEYWORDS):
            continue
        rows.append(
            {
                "Date": clean_text(item.get("date")),
                "Country": clean_text(item.get("country")),
                "Event": event,
                "Priority": priority,
                "Impact": impact or "-",
                "Estimate": clean_text(item.get("estimate") or item.get("consensus")) or "-",
                "Previous": clean_text(item.get("previous")) or "-",
            }
        )
    rows.sort(key=lambda x: (x["Date"], {"Hot": 0, "Watch": 1, "Normal": 2}.get(x["Priority"], 2)))
    return rows[:30]


def portfolio_event_calendar(symbols: list[str], days: int = 45) -> list[dict[str, Any]]:
    wanted = {clean_text(symbol).upper() for symbol in symbols if clean_text(symbol)}
    if not wanted:
        return []
    today = dt.date.today()
    end = today + dt.timedelta(days=days)
    rows: list[dict[str, Any]] = []

    earnings = core.fmp_get("/stable/earnings-calendar", {"from": today.isoformat(), "to": end.isoformat()}, ttl=3600)
    if isinstance(earnings, list):
        for item in earnings:
            symbol = clean_text(item.get("symbol") or item.get("ticker")).upper()
            if symbol not in wanted:
                continue
            eps = compact_number(item.get("epsEstimated") or item.get("epsEstimate"))
            revenue = compact_large_number(item.get("revenueEstimated") or item.get("revenueEstimate"))
            rows.append(
                {
                    "Date": clean_text(item.get("date")) or "-",
                    "Symbol": symbol,
                    "Type": "Earnings",
                    "Detail": f"EPS est {eps} | Revenue est {revenue}",
                }
            )

    dividends = core.fmp_get("/stable/dividends-calendar", {"from": today.isoformat(), "to": end.isoformat()}, ttl=3600)
    if isinstance(dividends, list):
        for item in dividends:
            symbol = clean_text(item.get("symbol") or item.get("ticker")).upper()
            if symbol not in wanted:
                continue
            dividend = compact_number(item.get("dividend") or item.get("adjDividend"))
            rows.append(
                {
                    "Date": clean_text(item.get("date") or item.get("exDividendDate")) or "-",
                    "Symbol": symbol,
                    "Type": "Dividend",
                    "Detail": f"Dividend {dividend} | Record {clean_text(item.get('recordDate')) or '-'} | Pay {clean_text(item.get('paymentDate')) or '-'}",
                }
            )

    rows.sort(key=lambda x: (x["Date"], x["Symbol"], x["Type"]))
    return rows[:40]


def macro_brief_lines(macro: dict[str, Any]) -> list[str]:
    lines = [clean_text(line) for line in macro.get("analysis", []) if clean_text(line)]
    if lines:
        return lines[:4]
    items = macro.get("items", [])[:4]
    out = []
    for item in items:
        actual = clean_text(item.get("actual")) or "-"
        estimate = clean_text(item.get("estimate")) or "-"
        out.append(f"{clean_text(item.get('event'))}: actual {actual}, estimate {estimate}.")
    return out or ["-"]


def operation_notes(index_items: list[dict[str, Any]], macro: dict[str, Any]) -> list[str]:
    notes: list[str] = []
    weak_indexes = [
        clean_text(item.get("name"))
        for item in index_items
        if to_float(item.get("return_20d")) < 0 and clean_text(item.get("name"))
    ]
    hot_macro = [
        item
        for item in macro.get("items", [])
        if macro_priority(item.get("event"), item.get("impact") or item.get("importance")) == "Hot"
    ]
    if weak_indexes:
        notes.append(f"指数短期仍偏谨慎：{', '.join(weak_indexes[:3])} 20D 回报为负，组合追高要更挑相对强势标的。")
    else:
        notes.append("指数短期没有明显系统性破坏，持仓可以继续按个股强弱和事件节奏管理。")
    if hot_macro:
        notes.append("本周和过去 24h 有通胀、就业或 Fed 类关键数据，建议控制高 beta 仓位的隔夜波动风险。")
    notes.append("操作上优先保留 YTD 相对 NQ/SP 仍强的持仓；跌破关键均线且相对强弱转负的名字，先降低仓位或等待确认。")
    return notes


def render_macro_indexes(portfolio: dict[str, Any]) -> None:
    st.subheader("Macro Brief")
    try:
        macro = core.macro_updates()
    except Exception as exc:
        st.error(str(exc))
        macro = {"analysis": [], "items": []}
    try:
        idx = core.index_overview()
        index_items = idx.get("items", [])
    except Exception as exc:
        st.error(str(exc))
        index_items = []

    top_left, top_right = st.columns([1.15, 0.85], gap="medium")
    with top_left:
        with st.container(border=True):
            st.markdown("**上一交易日宏观重点**")
            for line in macro_brief_lines(macro):
                st.write(f"- {line}")
    with top_right:
        with st.container(border=True):
            st.markdown("**对组合操作的含义**")
            for line in operation_notes(index_items, macro):
                st.write(f"- {line}")

    cal_left, cal_right = st.columns(2, gap="medium")
    with cal_left:
        st.markdown("#### This Week Macro Calendar")
        macro_calendar = pd.DataFrame(weekly_macro_calendar())
        if macro_calendar.empty:
            st.info("-")
        else:
            st.dataframe(style_priority_table(macro_calendar), width="stretch", hide_index=True, height=min(420, 42 + 34 * len(macro_calendar)))
    with cal_right:
        st.markdown("#### Holding Date Alerts")
        symbols = [p["symbol"] for p in portfolio.get("holdings", [])]
        events = pd.DataFrame(portfolio_event_calendar(symbols))
        if events.empty:
            st.info("-")
        else:
            st.dataframe(events, width="stretch", hide_index=True, height=min(420, 42 + 34 * len(events)))

    idx_df = pd.DataFrame(index_items)
    st.markdown("#### Index Snapshot")
    if idx_df.empty:
        st.info("-")
    else:
        cols = ["name", "last", "day_return", "return_5d", "return_20d", "return_60d", "trend", "comment"]
        existing = [col for col in cols if col in idx_df.columns]
        view = idx_df[existing].rename(
            columns={
                "name": "Index",
                "last": "Last",
                "day_return": "Day",
                "return_5d": "5D",
                "return_20d": "20D",
                "return_60d": "60D",
                "trend": "Trend",
                "comment": "Comment",
            }
        )
        st.dataframe(view, width="stretch", hide_index=True)

    st.markdown("#### 24h Macro Tape")
    rows = pd.DataFrame(macro.get("items", []))
    if rows.empty:
        st.info("-")
    else:
        rows["Priority"] = rows.apply(lambda row: macro_priority(row.get("event"), row.get("impact") or row.get("importance")), axis=1)
        cols = ["date", "country", "event", "Priority", "impact", "actual", "estimate", "previous", "category", "comment"]
        existing = [col for col in cols if col in rows.columns]
        view = rows[existing].rename(
            columns={
                "date": "Date",
                "country": "Country",
                "event": "Event",
                "impact": "Impact",
                "actual": "Actual",
                "estimate": "Estimate",
                "previous": "Previous",
                "category": "Category",
                "comment": "Comment",
            }
        )
        st.dataframe(style_priority_table(view), width="stretch", hide_index=True)


def macro_cell(value: Any) -> str:
    text = clean_text(value)
    if not text:
        return "-"
    try:
        float(text.replace(",", ""))
    except Exception:
        return text
    return compact_number(text)


def render_macro_card(title: str, lines: list[str]) -> None:
    bullets = "".join(f"<li>{safe_html(line)}</li>" for line in lines if clean_text(line)) or "<li>-</li>"
    st.markdown(
        f"""
<div class="macro-brief-card">
  <h4>{safe_html(title)}</h4>
  <ul>{bullets}</ul>
</div>
""",
        unsafe_allow_html=True,
    )


def operation_notes(index_items: list[dict[str, Any]], macro: dict[str, Any]) -> list[str]:
    weak_indexes = [
        clean_text(item.get("name"))
        for item in index_items
        if to_float(item.get("return_20d")) < 0 and clean_text(item.get("name"))
    ]
    hot_macro = [
        item
        for item in macro.get("items", [])
        if macro_priority(item.get("event"), item.get("impact") or item.get("importance")) == "Hot"
    ]
    notes: list[str] = []
    if weak_indexes:
        notes.append(f"指数短期仍偏谨慎：{', '.join(weak_indexes[:3])} 20D 回报为负，追高要更挑相对强势标的。")
    else:
        notes.append("指数短期没有明显系统性破坏，持仓可以继续按个股强弱和事件节奏管理。")
    if hot_macro:
        notes.append("本周和过去 24h 有通胀、就业或 Fed 类关键数据，建议控制高 beta 仓位的隔夜波动风险。")
    notes.append("操作上优先保留 YTD 相对 NQ/SP 仍强的持仓；相对强弱转负且跌破关键均线的名字，先降低仓位或等待确认。")
    return notes


def render_holding_date_alerts(portfolio: dict[str, Any]) -> None:
    st.subheader("Holding Date Alerts")
    symbols = [p["symbol"] for p in portfolio.get("holdings", [])]
    events = pd.DataFrame(portfolio_event_calendar(symbols))
    if events.empty:
        st.info("-")
        return
    st.dataframe(
        events,
        width="stretch",
        hide_index=True,
        height=min(260, 42 + 34 * len(events)),
        column_config={
            "Date": st.column_config.TextColumn("Date", width="small"),
            "Symbol": st.column_config.TextColumn("Symbol", width="small"),
            "Type": st.column_config.TextColumn("Type", width="small"),
            "Detail": st.column_config.TextColumn("Detail", width="large"),
        },
    )


def render_macro_indexes(portfolio: dict[str, Any]) -> None:
    st.subheader("Macro Brief")
    try:
        macro = core.macro_updates()
    except Exception as exc:
        st.error(str(exc))
        macro = {"analysis": [], "items": []}
    try:
        idx = core.index_overview()
        index_items = idx.get("items", [])
    except Exception as exc:
        st.error(str(exc))
        index_items = []

    top_left, top_right = st.columns([1.15, 0.85], gap="medium")
    with top_left:
        render_macro_card("上一交易日宏观重点", macro_brief_lines(macro))
    with top_right:
        render_macro_card("对组合操作的含义", operation_notes(index_items, macro))

    cal_left, cal_right = st.columns(2, gap="medium")
    with cal_left:
        st.markdown("#### This Week Macro Calendar")
        macro_calendar = pd.DataFrame(weekly_macro_calendar())
        if macro_calendar.empty:
            st.info("-")
        else:
            for col in ["Estimate", "Previous"]:
                if col in macro_calendar.columns:
                    macro_calendar[col] = macro_calendar[col].apply(macro_cell)
            st.dataframe(
                style_priority_table(macro_calendar),
                width="stretch",
                hide_index=True,
                height=min(420, 42 + 34 * len(macro_calendar)),
                column_config={
                    "Date": st.column_config.TextColumn("Date", width="small"),
                    "Country": st.column_config.TextColumn("Country", width="small"),
                    "Event": st.column_config.TextColumn("Event", width="large"),
                    "Priority": st.column_config.TextColumn("Priority", width="small"),
                    "Impact": st.column_config.TextColumn("Impact", width="small"),
                    "Estimate": st.column_config.TextColumn("Estimate", width="small"),
                    "Previous": st.column_config.TextColumn("Previous", width="small"),
                },
            )
    with cal_right:
        render_holding_date_alerts(portfolio)

    idx_df = pd.DataFrame(index_items)
    st.markdown("#### Index Snapshot")
    if idx_df.empty:
        st.info("-")
    else:
        cols = ["name", "last", "day_return", "return_5d", "return_20d", "return_60d", "trend", "comment"]
        existing = [col for col in cols if col in idx_df.columns]
        view = idx_df[existing].rename(
            columns={
                "name": "Index",
                "last": "Last",
                "day_return": "Day",
                "return_5d": "5D",
                "return_20d": "20D",
                "return_60d": "60D",
                "trend": "Trend",
                "comment": "Comment",
            }
        )
        for col in ["Day", "5D", "20D", "60D"]:
            if col in view.columns:
                view[col] = view[col].apply(compact_pct)
        if "Last" in view.columns:
            view["Last"] = view["Last"].apply(lambda x: compact_number(x, 2))
        st.dataframe(
            view,
            width="stretch",
            hide_index=True,
            height=150,
            column_config={
                "Index": st.column_config.TextColumn("Index", width="small"),
                "Last": st.column_config.TextColumn("Last", width="small"),
                "Day": st.column_config.TextColumn("Day", width="small"),
                "5D": st.column_config.TextColumn("5D", width="small"),
                "20D": st.column_config.TextColumn("20D", width="small"),
                "60D": st.column_config.TextColumn("60D", width="small"),
                "Trend": st.column_config.TextColumn("Trend", width="small"),
                "Comment": st.column_config.TextColumn("Comment", width="large"),
            },
        )

    st.markdown("#### 24h Macro Tape")
    rows = pd.DataFrame(macro.get("items", []))
    if rows.empty:
        st.info("-")
    else:
        rows["Priority"] = rows.apply(lambda row: macro_priority(row.get("event"), row.get("impact") or row.get("importance")), axis=1)
        cols = ["date", "country", "event", "Priority", "actual", "estimate", "previous", "category", "comment"]
        existing = [col for col in cols if col in rows.columns]
        view = rows[existing].rename(
            columns={
                "date": "Date",
                "country": "Country",
                "event": "Event",
                "actual": "Actual",
                "estimate": "Estimate",
                "previous": "Previous",
                "category": "Category",
                "comment": "Comment",
            }
        )
        for col in ["Actual", "Estimate", "Previous"]:
            if col in view.columns:
                view[col] = view[col].apply(macro_cell)
        st.dataframe(
            style_priority_table(view),
            width="stretch",
            hide_index=True,
            height=min(520, 42 + 34 * len(view)),
            column_config={
                "Date": st.column_config.TextColumn("Date", width="small"),
                "Country": st.column_config.TextColumn("Country", width="small"),
                "Event": st.column_config.TextColumn("Event", width="medium"),
                "Priority": st.column_config.TextColumn("Priority", width="small"),
                "Actual": st.column_config.TextColumn("Actual", width="small"),
                "Estimate": st.column_config.TextColumn("Estimate", width="small"),
                "Previous": st.column_config.TextColumn("Previous", width="small"),
                "Category": st.column_config.TextColumn("Category", width="small"),
                "Comment": st.column_config.TextColumn("Comment", width="large"),
            },
    )


@st.cache_data(ttl=900, show_spinner=False)
def risk_history(symbols: tuple[str, ...]) -> dict[str, list[dict[str, Any]]]:
    return {symbol: core.historical_prices(symbol) for symbol in symbols}


def returns_from_history(rows: list[dict[str, Any]], suffix: str) -> pd.DataFrame:
    if not rows:
        return pd.DataFrame({"date": pd.Series(dtype="datetime64[ns]"), suffix: pd.Series(dtype="float64")})
    frame = pd.DataFrame(rows)
    if "date" not in frame.columns or "close" not in frame.columns:
        return pd.DataFrame({"date": pd.Series(dtype="datetime64[ns]"), suffix: pd.Series(dtype="float64")})
    frame = frame[["date", "close"]].copy()
    frame["date"] = pd.to_datetime(frame["date"], errors="coerce")
    frame["close"] = pd.to_numeric(frame["close"], errors="coerce")
    frame = frame.dropna().sort_values("date")
    frame[suffix] = frame["close"].pct_change()
    return frame[["date", suffix]].dropna()


def max_drawdown(series: pd.Series) -> float:
    if series.empty:
        return 0.0
    wealth = (1 + series.fillna(0)).cumprod()
    peak = wealth.cummax()
    drawdown = wealth / peak - 1
    return float(drawdown.min()) if not drawdown.empty else 0.0


def risk_band(score: float) -> str:
    if score >= 70:
        return "High"
    if score >= 40:
        return "Medium"
    return "Low"


def percent_text(value: Any, digits: int = 1) -> str:
    try:
        num = float(value)
    except Exception:
        return "-"
    return f"{num * 100:.{digits}f}%"


def risk_bar_chart(data: pd.DataFrame, value_col: str, value_title: str) -> alt.Chart:
    frame = data.copy()
    frame["Label"] = frame[value_col].apply(lambda x: percent_text(x, 1))
    chart_height = max(360, min(680, 42 * len(frame) + 80))
    base = alt.Chart(frame).encode(
        y=alt.Y("Symbol:N", sort="-x", title=None, axis=alt.Axis(labelLimit=140, labelPadding=8)),
        tooltip=[
            alt.Tooltip("Symbol:N", title="Stock"),
            alt.Tooltip(f"{value_col}:Q", title=value_title, format=".2%"),
        ],
    )
    bars = base.mark_bar(cornerRadiusEnd=4, opacity=0.88).encode(
        x=alt.X(f"{value_col}:Q", title=value_title, axis=alt.Axis(format="%")),
        color=alt.Color("Symbol:N", legend=alt.Legend(title="Stock", orient="bottom", columns=6)),
    )
    labels = base.mark_text(align="left", dx=5, color="#334155", fontSize=11).encode(
        x=alt.X(f"{value_col}:Q"),
        text="Label:N",
    )
    return (bars + labels).properties(height=chart_height)


def risk_scatter_chart(scatter: pd.DataFrame) -> alt.Chart:
    frame = scatter.copy()
    frame["Weight Label"] = frame["Weight"].apply(lambda x: percent_text(x, 1))
    frame["Vol Label"] = frame["Annual Vol"].apply(lambda x: percent_text(x, 1))
    frame["Risk Contribution Label"] = frame["Risk Contribution"].apply(lambda x: percent_text(x, 1))
    points = alt.Chart(frame).mark_circle(opacity=0.82, stroke="#ffffff", strokeWidth=1.2).encode(
        x=alt.X("Weight:Q", title="Weight", axis=alt.Axis(format="%")),
        y=alt.Y("Annual Vol:Q", title="Annual Vol", axis=alt.Axis(format="%")),
        size=alt.Size("Risk Contribution:Q", title="Risk Contribution", scale=alt.Scale(range=[80, 850])),
        color=alt.Color("Symbol:N", legend=alt.Legend(title="Stock", orient="bottom", columns=8)),
        tooltip=[
            alt.Tooltip("Symbol:N", title="Stock"),
            alt.Tooltip("Weight:Q", title="Weight", format=".2%"),
            alt.Tooltip("Annual Vol:Q", title="Annual Vol", format=".2%"),
            alt.Tooltip("Beta:Q", title="Beta", format=".2f"),
            alt.Tooltip("Risk Contribution:Q", title="Risk Contribution", format=".2%"),
        ],
    )
    labels = alt.Chart(frame).mark_text(align="left", dx=8, dy=-6, fontSize=11, fontWeight="bold").encode(
        x=alt.X("Weight:Q"),
        y=alt.Y("Annual Vol:Q"),
        text="Symbol:N",
        color=alt.Color("Symbol:N", legend=None),
    )
    return (points + labels).properties(height=500)


def correlation_heatmap(corr: pd.DataFrame) -> alt.Chart:
    frame = corr.reset_index().melt(id_vars="index", var_name="Column", value_name="Correlation")
    frame = frame.rename(columns={"index": "Row"})
    chart_height = max(520, min(900, 42 * len(corr) + 120))
    heat = alt.Chart(frame).mark_rect(cornerRadius=2).encode(
        x=alt.X("Column:N", title=None, axis=alt.Axis(labelAngle=0, labelLimit=120, labelPadding=8)),
        y=alt.Y("Row:N", title=None, axis=alt.Axis(labelLimit=140, labelPadding=8)),
        color=alt.Color(
            "Correlation:Q",
            title="Correlation",
            scale=alt.Scale(domain=[-1, 0, 1], range=["#b91c1c", "#f8fafc", "#15803d"]),
        ),
        tooltip=[
            alt.Tooltip("Row:N", title="Stock A"),
            alt.Tooltip("Column:N", title="Stock B"),
            alt.Tooltip("Correlation:Q", title="Correlation", format=".2f"),
        ],
    )
    text = alt.Chart(frame).mark_text(fontSize=11, color="#0f172a").encode(
        x=alt.X("Column:N"),
        y=alt.Y("Row:N"),
        text=alt.Text("Correlation:Q", format=".2f"),
    )
    return (heat + text).properties(height=chart_height)


def build_risk_assessment(portfolio: dict[str, Any]) -> dict[str, Any]:
    holdings = pd.DataFrame(portfolio.get("holdings", []))
    if holdings.empty:
        return {"ok": False, "note": "No active holdings."}
    holdings = holdings.copy()
    for col in ["market_value_usd", "unrealized_pnl_usd"]:
        if col not in holdings.columns:
            holdings[col] = 0.0
        holdings[col] = pd.to_numeric(holdings[col], errors="coerce").fillna(0.0)
    # Risk is measured at ticker exposure level. The same stock can now appear
    # in multiple broker accounts, so aggregate before using symbols as labels.
    holdings = (
        holdings.groupby("symbol", as_index=False)
        .agg(
            market_value_usd=("market_value_usd", "sum"),
            unrealized_pnl_usd=("unrealized_pnl_usd", "sum"),
        )
    )
    holdings = holdings[holdings["market_value_usd"] > 0].copy()
    if holdings.empty:
        return {"ok": False, "note": "No positive active holdings."}
    holdings["weight"] = holdings["market_value_usd"] / max(1, holdings["market_value_usd"].sum())
    symbols = tuple(sorted(holdings["symbol"].astype(str).unique()))
    histories = risk_history(symbols + ("^GSPC", "^NDX"))

    merged: pd.DataFrame | None = None
    for symbol in symbols:
        ret = returns_from_history(histories.get(symbol, []), symbol)
        merged = ret if merged is None else merged.merge(ret, on="date", how="inner")
    if merged is None or merged.empty:
        return {"ok": False, "note": "Not enough price history for risk calculation."}
    returns = merged.set_index("date").tail(180)
    available_symbols = [symbol for symbol in symbols if symbol in returns.columns]
    holdings = holdings[holdings["symbol"].isin(available_symbols)].copy()
    if holdings.empty:
        return {"ok": False, "note": "Not enough live holdings with price history."}
    holdings["weight"] = holdings["market_value_usd"] / max(1, holdings["market_value_usd"].sum())
    weight_series = holdings.set_index("symbol")["weight"].reindex(available_symbols).fillna(0)
    weights = weight_series.to_numpy(dtype=float)
    returns = returns[available_symbols].dropna()
    if returns.empty:
        return {"ok": False, "note": "Not enough overlapping price history for risk calculation."}

    portfolio_returns = returns.dot(weights)
    nav = float(portfolio["account"].get("equity_usd") or holdings["market_value_usd"].sum())
    mv = float(holdings["market_value_usd"].sum())
    daily_vol = float(portfolio_returns.std(ddof=1) or 0)
    daily_vol = 0.0 if pd.isna(daily_vol) else daily_vol
    annual_vol = daily_vol * np.sqrt(252)
    var_95 = max(0.0, -float(portfolio_returns.quantile(0.05)))
    tail = portfolio_returns[portfolio_returns <= portfolio_returns.quantile(0.05)]
    cvar_95 = max(0.0, -float(tail.mean())) if not tail.empty else var_95
    mdd = max_drawdown(portfolio_returns)

    sp = returns_from_history(histories.get("^GSPC", []), "SPX")
    nq = returns_from_history(histories.get("^NDX", []), "NDX")
    returns_for_merge = returns.reset_index()
    returns_for_merge["date"] = pd.to_datetime(returns_for_merge["date"], errors="coerce")
    if sp.empty or nq.empty:
        benchmark = pd.DataFrame()
    else:
        benchmark = returns_for_merge.merge(sp, on="date", how="inner").merge(nq, on="date", how="inner")
    betas: dict[str, float | None] = {}
    corr_sp: dict[str, float | None] = {}
    corr_nq: dict[str, float | None] = {}
    for symbol in available_symbols:
        if benchmark.empty:
            betas[symbol] = None
            corr_sp[symbol] = None
            corr_nq[symbol] = None
            continue
        var_sp = float(benchmark["SPX"].var(ddof=1) or 0)
        betas[symbol] = float(benchmark[[symbol, "SPX"]].cov().iloc[0, 1] / var_sp) if var_sp else None
        corr_sp[symbol] = float(benchmark[symbol].corr(benchmark["SPX"]))
        corr_nq[symbol] = float(benchmark[symbol].corr(benchmark["NDX"]))
    holdings["beta_sp"] = holdings["symbol"].map(betas)
    holdings["corr_sp"] = holdings["symbol"].map(corr_sp)
    holdings["corr_nq"] = holdings["symbol"].map(corr_nq)
    holdings["ann_vol"] = holdings["symbol"].map(lambda s: float(returns[s].std(ddof=1) * np.sqrt(252)) if s in returns else np.nan)

    cov = returns.cov().to_numpy(dtype=float)
    port_var = float(weights.T @ cov @ weights) if len(weights) else 0.0
    if port_var > 0:
        marginal = cov @ weights
        contribution = weights * marginal / port_var
    else:
        contribution = np.zeros_like(weights)
    risk_contrib = pd.DataFrame({"Symbol": available_symbols, "Risk Contribution": contribution})
    holdings = holdings.merge(risk_contrib, left_on="symbol", right_on="Symbol", how="left").drop(columns=["Symbol"])

    hhi = float((holdings["weight"] ** 2).sum())
    effective_names = 1 / hhi if hhi else 0
    top1 = float(holdings["weight"].max())
    top3 = float(holdings.sort_values("weight", ascending=False)["weight"].head(3).sum())
    weighted_beta = float((holdings["weight"] * holdings["beta_sp"].fillna(1.0)).sum())
    avg_corr = float(returns.corr().where(~np.eye(len(available_symbols), dtype=bool)).stack().mean()) if len(available_symbols) > 1 else 1.0
    weighted_beta = 1.0 if pd.isna(weighted_beta) else weighted_beta
    avg_corr = 0.0 if pd.isna(avg_corr) else avg_corr

    score = 0.0
    score += min(25, annual_vol / 0.35 * 25)
    score += min(20, var_95 / 0.025 * 20)
    score += min(20, top1 / 0.30 * 20)
    score += min(15, max(0, weighted_beta - 0.8) / 0.8 * 15)
    score += min(10, max(0, avg_corr - 0.35) / 0.45 * 10)
    score += min(10, max(0, -mdd) / 0.25 * 10)

    recommendations: list[str] = []
    if top1 > 0.25:
        name = holdings.sort_values("weight", ascending=False).iloc[0]["symbol"]
        recommendations.append(f"{name} 单票权重 {top1:.1%}，已进入集中度警戒区；建议设定减仓/保护触发线，或把新增资金优先分配给低相关持仓。")
    if effective_names < 6:
        recommendations.append(f"有效持仓数只有 {effective_names:.1f}，组合看起来比名义持仓更集中；建议用单票上限和行业/主题上限约束。")
    if weighted_beta > 1.2:
        recommendations.append(f"组合对 S&P 500 的加权 beta 约 {weighted_beta:.2f}，市场回撤时组合会放大波动；建议用指数仓位/现金/低 beta 持仓降低净 beta。")
    if annual_vol > 0.30:
        recommendations.append(f"组合年化波动约 {annual_vol:.1%}，属于高波动组合；建议用 1D VaR 和最大回撤阈值作为强制复盘触发。")
    if avg_corr > 0.65:
        recommendations.append(f"持仓平均相关性约 {avg_corr:.2f}，分散化效果有限；压力情景下相关性可能进一步上升。")
    if not recommendations:
        recommendations.append("当前量化风险指标没有触发高强度警戒；建议继续监控单票权重、beta、VaR 和相关性是否恶化。")

    scenarios = pd.DataFrame(
        [
            {"Scenario": "S&P -3%", "Assumption": "Beta-adjusted market shock", "Estimated PnL": -mv * weighted_beta * 0.03, "Pct NAV": -mv * weighted_beta * 0.03 / nav},
            {"Scenario": "S&P -5%", "Assumption": "Beta-adjusted market shock", "Estimated PnL": -mv * weighted_beta * 0.05, "Pct NAV": -mv * weighted_beta * 0.05 / nav},
            {"Scenario": "S&P -10%", "Assumption": "Stress market shock", "Estimated PnL": -mv * weighted_beta * 0.10, "Pct NAV": -mv * weighted_beta * 0.10 / nav},
            {"Scenario": "Largest name -15%", "Assumption": "Single-name gap on largest position", "Estimated PnL": -mv * top1 * 0.15, "Pct NAV": -mv * top1 * 0.15 / nav},
            {"Scenario": "Historical 1D VaR 95%", "Assumption": "Past daily return distribution", "Estimated PnL": -nav * var_95, "Pct NAV": -var_95},
        ]
    )
    return {
        "ok": True,
        "holdings": holdings,
        "returns": returns,
        "portfolio_returns": portfolio_returns,
        "risk_contrib": risk_contrib,
        "scenarios": scenarios,
        "metrics": {
            "nav": nav,
            "market_value": mv,
            "risk_score": min(100, score),
            "risk_band": risk_band(score),
            "annual_vol": annual_vol,
            "var_95": var_95,
            "cvar_95": cvar_95,
            "max_drawdown": mdd,
            "top1": top1,
            "top3": top3,
            "effective_names": effective_names,
            "weighted_beta": weighted_beta,
            "avg_corr": avg_corr,
        },
        "recommendations": recommendations,
    }


@st.cache_data(ttl=86400, show_spinner=False)
def load_industry_classifications(symbols: tuple[str, ...]) -> dict[str, dict[str, str]]:
    def fetch(symbol: str) -> tuple[str, dict[str, str]]:
        try:
            data = core.fmp_get("/stable/profile", {"symbol": symbol}, ttl=86400)
            profile = next((item for item in data if isinstance(item, dict) and
                            core.fmp_symbol(str(item.get("symbol", ""))) == symbol), {}) if isinstance(data, list) else {}
        except Exception:
            profile = {}
        return symbol, classify_security(symbol, profile)
    with ThreadPoolExecutor(max_workers=4) as pool:
        return dict(pool.map(fetch, symbols))


def render_industry_allocation(portfolio: dict[str, Any]) -> None:
    st.markdown("#### 行业持仓分布")
    holdings = portfolio.get("holdings", [])
    if not holdings:
        st.info("暂无持仓。")
        return
    account_col, level_col = st.columns([1, 2])
    account = account_col.selectbox("行业统计账户", ["全部账户"] + BROKERS, key="industry_broker")
    level = level_col.radio("分类层级", ["行业大类", "细分行业"], horizontal=True, key="industry_level")
    broker = None if account == "全部账户" else account
    nav = (portfolio.get("account", {}).get("equity_usd", 0) if broker is None else
           portfolio.get("broker_accounts", {}).get(broker, {}).get("equity_usd", 0))
    symbols = tuple(sorted({core.fmp_symbol(str(row["symbol"])) for row in holdings}))
    classifications = load_industry_classifications(symbols)
    allocation = build_industry_allocation(holdings, classifications, broker=broker, nav=to_float(nav),
                                            level="industry" if level == "细分行业" else "sector")
    if not allocation.get("ok"):
        st.info("该账户暂无可统计的持仓市值。")
        return
    summary = allocation["summary"]
    top = summary.iloc[0]
    a, b, c = st.columns(3)
    a.metric("持仓市值" if not allocation["has_shorts"] else "持仓总敞口（绝对值）", money(allocation["gross_value_usd"]))
    b.metric("行业 / 类别数", str(len(summary)))
    c.metric("最大行业占比", pct(top["weight"]), str(top["category"]), delta_color="off")
    left, right = st.columns([1, 1.3], gap="medium")
    with left:
        chart = alt.Chart(summary).mark_bar(cornerRadiusEnd=3).encode(
            y=alt.Y("category:N", title=None, sort="-x", axis=alt.Axis(labelLimit=180)),
            x=alt.X("weight:Q", title="持仓市值占比", axis=alt.Axis(format=".0%")),
            color=alt.Color("category:N", legend=None, scale=alt.Scale(scheme="tableau10")),
            tooltip=[alt.Tooltip("category:N", title="行业"), alt.Tooltip("market_value_usd:Q", title="市值 USD", format=",.0f"),
                     alt.Tooltip("weight:Q", title="持仓占比", format=".2%"), alt.Tooltip("stock_count:Q", title="标的数"),
                     alt.Tooltip("symbols:N", title="持仓标的")],
        ).properties(height=max(240, 36 * len(summary)))
        st.altair_chart(chart, width="stretch")
    with right:
        view = summary[["category", "market_value_usd", "weight", "nav_weight", "stock_count", "unrealized_pnl_usd"]].rename(columns={
            "category": "行业", "market_value_usd": "市值 USD", "weight": "持仓占比", "nav_weight": "权益占比",
            "stock_count": "标的数", "unrealized_pnl_usd": "浮动盈亏 USD",
        })
        st.dataframe(view.style.format({"市值 USD": "${:,.0f}", "持仓占比": "{:.2%}", "权益占比": "{:.2%}",
                                      "标的数": "{:,.0f}", "浮动盈亏 USD": "${:,.0f}"}, na_rep="-"),
                     width="stretch", hide_index=True, height=min(540, 42 + 35 * len(view)))
    st.caption("金额以 USD 计；持仓占比以持仓市值绝对值为分母，不含现金；权益占比以所选账户权益为分母。同一股票跨券商合并。SOXX 按半导体、WEAT 按农业商品归类，ETF 不展开底层持仓，也不按杠杆倍数放大。")
    if allocation["unknown_value_usd"]:
        st.warning(f"仍有 {money(allocation['unknown_value_usd'])} 持仓尚未确认行业或基金投向，已保留在统计中。")
    selected = st.selectbox("行业明细", ["全部行业"] + summary["category"].tolist(), key="industry_detail")
    positions = allocation["positions"]
    if selected != "全部行业":
        positions = positions[positions["industry" if level == "细分行业" else "sector"] == selected]
    detail = positions[["symbol", "broker", "sector", "industry", "instrument", "quantity", "market_value_usd", "weight", "classification_source"]].rename(columns={
        "symbol": "股票", "broker": "券商", "sector": "行业大类", "industry": "细分行业", "instrument": "类型", "quantity": "股数",
        "market_value_usd": "市值 USD", "weight": "持仓占比", "classification_source": "分类来源",
    })
    st.dataframe(detail.style.format({"股数": "{:,.0f}", "市值 USD": "${:,.0f}", "持仓占比": "{:.2%}"}),
                 width="stretch", hide_index=True, height=min(550, 42 + 35 * len(detail)))


def render_risk_assessment(portfolio: dict[str, Any]) -> None:
    st.subheader("Risk Assessment")
    render_industry_allocation(portfolio)
    risk = build_risk_assessment(portfolio)
    if not risk.get("ok"):
        st.info(risk.get("note", "-"))
        return
    metrics = risk["metrics"]
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Risk Score", f"{metrics['risk_score']:.0f}/100", metrics["risk_band"])
    c2.metric("Annualized Vol", pct(metrics["annual_vol"]))
    c3.metric("1D VaR 95%", money(-metrics["nav"] * metrics["var_95"]), pct(-metrics["var_95"]))
    c4.metric("Weighted Beta", f"{metrics['weighted_beta']:.2f}")
    c5, c6, c7, c8 = st.columns(4)
    c5.metric("CVaR 95%", money(-metrics["nav"] * metrics["cvar_95"]), pct(-metrics["cvar_95"]))
    c6.metric("Max Drawdown", pct(metrics["max_drawdown"]))
    c7.metric("Top 3 Weight", pct(metrics["top3"]))
    c8.metric("Effective Names", f"{metrics['effective_names']:.1f}")

    st.markdown("#### Risk Manager View")
    for item in risk["recommendations"]:
        st.write(f"- {item}")
    st.caption("口径：基于当前持仓 market value 权重与最近约 180 个交易日历史收益。结果是风控筛查，不是正式交易指令。")

    holdings = risk["holdings"].sort_values("weight", ascending=False).copy()
    chart_left, chart_right = st.columns(2, gap="medium")
    with chart_left:
        st.markdown("#### Position Weight")
        alloc = holdings[["symbol", "weight"]].rename(columns={"symbol": "Symbol", "weight": "Weight"})
        st.altair_chart(risk_bar_chart(alloc, "Weight", "Position Weight"), width="stretch")
    with chart_right:
        st.markdown("#### Risk Contribution")
        rc = holdings[["symbol", "Risk Contribution"]].rename(columns={"symbol": "Symbol"})
        rc["Risk Contribution"] = pd.to_numeric(rc["Risk Contribution"], errors="coerce").fillna(0)
        st.altair_chart(risk_bar_chart(rc, "Risk Contribution", "Risk Contribution"), width="stretch")

    scatter = holdings[["symbol", "weight", "ann_vol", "beta_sp", "Risk Contribution"]].rename(
        columns={"symbol": "Symbol", "weight": "Weight", "ann_vol": "Annual Vol", "beta_sp": "Beta", "Risk Contribution": "Risk Contribution"}
    )
    scatter["Risk Contribution"] = pd.to_numeric(scatter["Risk Contribution"], errors="coerce").abs().fillna(0.001).clip(lower=0.001)
    scatter["Annual Vol"] = pd.to_numeric(scatter["Annual Vol"], errors="coerce").fillna(0)
    scatter["Beta"] = pd.to_numeric(scatter["Beta"], errors="coerce").fillna(1)
    st.markdown("#### Weight vs Volatility")
    st.altair_chart(risk_scatter_chart(scatter), width="stretch")

    detail = holdings[
        ["symbol", "market_value_usd", "weight", "ann_vol", "beta_sp", "corr_sp", "corr_nq", "Risk Contribution", "unrealized_pnl_usd"]
    ].rename(
        columns={
            "symbol": "Symbol",
            "market_value_usd": "Market Value",
            "weight": "Weight",
            "ann_vol": "Annual Vol",
            "beta_sp": "Beta SPX",
            "corr_sp": "Corr SPX",
            "corr_nq": "Corr NDX",
            "Risk Contribution": "Risk Contribution",
            "unrealized_pnl_usd": "Unrealized",
        }
    )
    styled = detail.style.format(
        {
            "Market Value": "${:,.0f}",
            "Weight": "{:.2%}",
            "Annual Vol": "{:.2%}",
            "Beta SPX": "{:.2f}",
            "Corr SPX": "{:.2f}",
            "Corr NDX": "{:.2f}",
            "Risk Contribution": "{:.2%}",
            "Unrealized": "${:,.0f}",
        },
        na_rep="-",
    )
    if hasattr(styled, "map"):
        styled = styled.map(color_signed, subset=["Unrealized"])
    else:
        styled = styled.applymap(color_signed, subset=["Unrealized"])
    st.markdown("#### Position Risk Table")
    st.dataframe(styled, width="stretch", hide_index=True, height=min(520, 42 + 34 * len(detail)))

    scenario = risk["scenarios"].copy()
    scenario_view = scenario.style.format({"Estimated PnL": "${:,.0f}", "Pct NAV": "{:+.2%}"})
    if hasattr(scenario_view, "map"):
        scenario_view = scenario_view.map(color_signed, subset=["Estimated PnL", "Pct NAV"])
    else:
        scenario_view = scenario_view.applymap(color_signed, subset=["Estimated PnL", "Pct NAV"])
    st.markdown("#### Stress Scenarios")
    st.dataframe(scenario_view, width="stretch", hide_index=True, height=245)

    if len(risk["returns"].columns) > 1:
        st.markdown("#### Correlation Matrix")
        corr = risk["returns"].corr().round(2)
        st.altair_chart(correlation_heatmap(corr), width="stretch")


def render_admin(role: str, portfolio: dict[str, Any]) -> None:
    account = portfolio["account"]
    c1, c2, c3 = st.columns(3)
    c1.metric("Trading Realized", money(account.get("realized_pnl_usd", 0)))
    c2.metric("Dividend PnL", money(account.get("dividend_pnl_usd", 0)))
    c3.metric("Realized incl. Dividends", money(account.get("realized_with_dividend_usd", 0)))
    st.subheader("Transactions")
    st.dataframe(with_local_dates(pd.DataFrame(portfolio["transactions"])), width="stretch", hide_index=True)
    st.subheader("Trading Realized PnL")
    st.dataframe(with_local_dates(pd.DataFrame(portfolio["realized"])), width="stretch", hide_index=True)
    st.subheader("Dividend PnL")
    dividend_records = pd.DataFrame(portfolio.get("dividends", []))
    if dividend_records.empty:
        st.info("No dividend PnL records yet.")
    else:
        dividend_records = dividend_records.sort_values("date", ascending=False)
        st.dataframe(with_local_dates(dividend_records), width="stretch", hide_index=True)
    if role == "admin":
        st.subheader("Audit Log")
        audit = pd.DataFrame(load_audit())
        if audit.empty:
            st.info("Audit log is empty or Google Sheets is not configured.")
        else:
            st.dataframe(audit.sort_values("timestamp", ascending=False), width="stretch", hide_index=True)


def clear_data_caches() -> None:
    core.CACHE.clear()
    for cached_func in [
        load_trades_cached,
        load_dividend_records_cached,
        load_option_oi_history_cached,
        load_industry_classifications,
        risk_history,
    ]:
        try:
            cached_func.clear()
        except Exception:
            pass


def main() -> None:
    inject_styles()
    role, user = login_gate()
    st.title("Equity PnL Monitor")
    if not cloud_ledger_enabled():
        st.warning("Cloud ledger is not configured. This run uses local fallback data; sharing needs Apps Script or Google Sheets secrets.")
    if role in {"editor", "admin"}:
        c1, c2 = st.columns([1, 5])
        if c1.button("Refresh data", help="Clear cached cloud ledger data and reload Google Sheet / Apps Script rows."):
            clear_data_caches()
            st.toast("Cloud data cache cleared. Reloading latest rows.")
            st.rerun()
        c2.caption("If you edited Google Sheet directly, click Refresh data to reload trades immediately.")
    trades = load_trades()
    try:
        portfolio = compute_portfolio_from_trades(trades)
    except SplitQuotePending as exc:
        st.warning(str(exc))
        st.stop()
    tabs = st.tabs(["Overview", "Trade Entry", "Dividends", "Stock Detail", "Risk Assessment", "Indexes & Macro", "Records"])
    with tabs[0]:
        render_overview(portfolio)
    with tabs[1]:
        render_trade_entry(role, user)
    with tabs[2]:
        render_dividends(portfolio, role, user)
    with tabs[3]:
        render_stock_detail(portfolio)
    with tabs[4]:
        render_risk_assessment(portfolio)
    with tabs[5]:
        render_macro_indexes(portfolio)
    with tabs[6]:
        render_admin(role, portfolio)


if __name__ == "__main__":
    main()
