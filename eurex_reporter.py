import os
import re
import sys
import csv
import json
import math
import traceback
import requests
import numpy as np
import pandas as pd
import openpyxl
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter
import matplotlib.pyplot as plt
from datetime import datetime
from scipy.stats import norm
from scipy.optimize import brentq
from playwright.sync_api import sync_playwright

try:
    import yfinance as yf
    HAS_YF = True
except ImportError:
    HAS_YF = False

raw_token = os.environ.get("TELEGRAM_TOKEN", "").strip()
if raw_token.lower().startswith("bot"):
    raw_token = raw_token[3:].strip()

TELEGRAM_TOKEN = raw_token
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
RISK_FREE_RATE = 0.025

# ==============================================================================
# CONFIGURAZIONE PORTAFOGLIO REALE (AGGIORNATA AL 04/12/2026)
# ==============================================================================
WATCHLIST = {
    "BMW": {
        "name": "BMW AG",
        "isin": "DE0005190003",
        "yf_ticker": "BMW.DE",
        "url": "https://www.eurex.com/ex-en/markets/equ/equ-opt/options/BMW-950222",
        "shares": 100,
        "pmc": 74.00,
        "realized_prem": 480.25,
        "fair_value": 67.00,
        "open_options": [
            {"type": "P", "side": "SHORT", "strike": 56.00, "exp": "18/12/2026", "entry": 1.55},
            {"type": "C", "side": "LONG",  "strike": 100.00, "exp": "17/12/2027", "entry": 0.55},
        ]
    },
    "RWE": {
        "name": "RWE AG",
        "isin": "DE0007037129",
        "yf_ticker": "RWE.DE",
        "url": "https://www.eurex.com/ex-en/markets/equ/equ-opt/options/RWE-948150",
        "shares": 100,
        "pmc": 60.00,
        "realized_prem": 1106.00,  # 1.010 € + 96 € (chiusura P56 18DEC26 @ 0.39€)
        "fair_value": 65.00,
        "open_options": [
            {"type": "C", "side": "SHORT", "strike": 60.00, "exp": "18/12/2026", "entry": 0.55},
        ]
    },
    "DTE": {
        "name": "Deutsche Telekom AG",
        "isin": "DE0005557508",
        "yf_ticker": "DTE.DE",
        "url": "https://www.eurex.com/ex-en/markets/equ/equ-opt/options/Deutsche-Telekom-947538",
        "shares": 100,
        "pmc": 29.00,
        "realized_prem": 0.00,
        "fair_value": 38.00,
        "open_options": []
    },
    "DAI": {
        "name": "Mercedes-Benz Group AG",
        "isin": "DE0007100000",
        "yf_ticker": "MBG.DE",
        "url": "https://www.eurex.com/ex-en/markets/equ/equ-opt/options/Mercedes-Benz-Group-2884628",
        "shares": 100,
        "pmc": 46.00,
        "realized_prem": 0.00,
        "fair_value": 52.00,
        "open_options": []
    },
    "DWS": {
        "name": "DWS Group GmbH",
        "isin": "DE000DWS1007",
        "yf_ticker": "DWS.DE",
        "url": "https://www.eurex.com/ex-en/markets/equ/equ-opt/options/DWS-Group-947324",
        "shares": 100,
        "pmc": 74.00,
        "realized_prem": 0.00,
        "fair_value": 70.00,
        "open_options": []
    },
}

if not TELEGRAM_TOKEN or ":" not in TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
    print("ERRORE: Controlla TELEGRAM_TOKEN e TELEGRAM_CHAT_ID nei Secrets.")
    sys.exit(1)


def send_telegram_message(text: str):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    for i in range(0, len(text), 3800):
        chunk = text[i:i + 3800]
        resp = requests.post(
            url,
            json={
                "chat_id": TELEGRAM_CHAT_ID,
                "text": chunk,
                "parse_mode": "HTML",
                "disable_web_page_preview": True
            },
            timeout=20
        )
        if not resp.ok:
            clean_txt = re.sub(r"<[^>]+>", "", chunk)
            requests.post(
                url,
                json={"chat_id": TELEGRAM_CHAT_ID, "text": clean_txt},
                timeout=20
            )


def send_telegram_photo(photo_path: str, caption: str):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendPhoto"
    with open(photo_path, "rb") as img:
        resp = requests.post(
            url,
            data={"chat_id": TELEGRAM_CHAT_ID, "caption": caption},
            files={"photo": img},
            timeout=40
        )
    if not resp.ok:
        send_telegram_document(photo_path, caption)


def send_telegram_document(file_path: str, caption: str):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendDocument"
    with open(file_path, "rb") as doc:
        requests.post(
            url,
            data={"chat_id": TELEGRAM_CHAT_ID, "caption": caption},
            files={"document": doc},
            timeout=40
        )


def parse_num(val) -> float:
    if val is None:
        return 0.0
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip().replace(",", "")
    if s in ["-", "n/a", "", "None"]:
        return 0.0
    m = re.search(r"[-+]?\d*\.?\d+", s)
    return float(m.group(0)) if m else 0.0


def get_live_price(bid: float, ask: float, last: float, settle: float) -> float:
    """
    Se sia Bid che Ask sono presenti (> 0), restituisce il prezzo Mid Live (Bid+Ask)/2.
    Se il Bid manca ('-'), usa D. Settle o Last evitando gli Ask artificiali (es. 0.55€).
    """
    if bid > 0.0 and ask > 0.0:
        return round((bid + ask) / 2.0, 4)
    return settle or last or bid or 0.0


def select_target_expirations(exp_dates: list) -> list:
    """
    Regola 2+1: seleziona le prime 2 scadenze operative + la prima scadenza trimestrale
    (Marzo, Giugno, Settembre, Dicembre) successiva per leggere i muri OI reali.
    """
    selected = []
    for d in exp_dates[:2]:
        if d not in selected:
            selected.append(d)
    for d in exp_dates[2:]:
        try:
            dt = datetime.strptime(d, "%d/%m/%Y")
            if dt.month in (3, 6, 9, 12):
                selected.append(d)
                break
        except Exception:
            continue
    return selected


def load_previous_oi_map(csv_path: str) -> dict:
    """Legge l'Open Interest salvato nella scansione precedente per calcolare Delta OI."""
    prev_map = {}
    if not os.path.exists(csv_path):
        return prev_map
    try:
        df_old = pd.read_csv(csv_path)
        for _, r in df_old.iterrows():
            key = (str(r.get("ticker", "")), str(r.get("expiration", "")), float(r.get("strike", 0.0)))
            prev_map[key] = (int(r.get("c_oi", 0)), int(r.get("p_oi", 0)))
    except Exception:
        pass
    return prev_map


def fetch_yf_technicals(yf_symbol: str) -> dict:
    info = {"spot": 0.0, "rsi": 50.0, "hv20": 0.0, "sma50": 0.0, "atr14": 0.0}
    if not HAS_YF or not yf_symbol:
        return info
    try:
        df = yf.Ticker(yf_symbol).history(period="6mo")
        if df.empty or len(df) < 22:
            return info
        closes = df["Close"].dropna()
        info["spot"] = float(closes.iloc[-1])
        info["sma50"] = float(closes.tail(50).mean())

        delta = closes.diff()
        gain = delta.clip(lower=0).rolling(14).mean()
        loss = (-delta.clip(upper=0)).rolling(14).mean()
        rs = gain / loss.replace(0, np.nan)
        rsi_s = 100.0 - (100.0 / (1.0 + rs))
        if not np.isnan(rsi_s.iloc[-1]):
            info["rsi"] = float(rsi_s.iloc[-1])

        log_ret = np.log(closes / closes.shift(1)).dropna()
        info["hv20"] = float(log_ret.tail(20).std() * math.sqrt(252) * 100.0)

        # ATR(14) per verificare sul campo il regime Gamma (candele strette vs espansione)
        tr = pd.concat([
            df["High"] - df["Low"],
            (df["High"] - df["Close"].shift(1)).abs(),
            (df["Low"] - df["Close"].shift(1)).abs()
        ], axis=1).max(axis=1)
        atr_val = tr.rolling(14).mean().iloc[-1]
        if not np.isnan(atr_val):
            info["atr14"] = float(atr_val)
    except Exception:
        pass
    return info


def bs_put_price(S: float, K: float, T: float, r: float, sigma: float) -> float:
    if T <= 0 or sigma <= 0:
        return max(0.0, K - S)
    d1 = (math.log(S / K) + (r + 0.5 * sigma ** 2) * T) / (sigma * math.sqrt(T))
    d2 = d1 - sigma * math.sqrt(T)
    return K * math.exp(-r * T) * norm.cdf(-d2) - S * norm.cdf(-d1)


def bs_call_price(S: float, K: float, T: float, r: float, sigma: float) -> float:
    if T <= 0 or sigma <= 0:
        return max(0.0, S - K)
    d1 = (math.log(S / K) + (r + 0.5 * sigma ** 2) * T) / (sigma * math.sqrt(T))
    d2 = d1 - sigma * math.sqrt(T)
    return S * norm.cdf(d1) - K * math.exp(-r * T) * norm.cdf(d2)


def bs_gamma(S: float, K: float, T: float, r: float, sigma: float) -> float:
    if S <= 0 or K <= 0 or T <= 0 or sigma <= 0:
        return 0.0
    d1 = (math.log(S / K) + (r + 0.5 * sigma ** 2) * T) / (sigma * math.sqrt(T))
    return float(norm.pdf(d1) / (S * sigma * math.sqrt(T)))


def compute_put_greeks(S: float, K: float, T: float, r: float, price: float):
    intrinsic = max(0.0, K - S * math.exp(-r * T))
    if price <= intrinsic + 1e-4 or T <= 0:
        return 0.0, 0.0, 0.0
    try:
        iv = brentq(lambda x: bs_put_price(S, K, T, r, x) - price, 0.01, 3.0)
    except Exception:
        return 0.0, 0.0, 0.0
    d1 = (math.log(S / K) + (r + 0.5 * iv ** 2) * T) / (iv * math.sqrt(T))
    delta = norm.cdf(d1) - 1.0
    be = K - price
    d2_be = (math.log(S / be) + (r - 0.5 * iv ** 2) * T) / (iv * math.sqrt(T))
    prob_profit = norm.cdf(d2_be) * 100.0
    return iv * 100.0, delta, prob_profit


def compute_call_greeks(S: float, K: float, T: float, r: float, price: float):
    intrinsic = max(0.0, S - K * math.exp(-r * T))
    if price <= intrinsic + 1e-4 or T <= 0:
        return 0.0, 0.0, 0.0
    try:
        iv = brentq(lambda x: bs_call_price(S, K, T, r, x) - price, 0.01, 3.0)
    except Exception:
        return 0.0, 0.0, 0.0
    d1 = (math.log(S / K) + (r + 0.5 * iv ** 2) * T) / (iv * math.sqrt(T))
    delta = norm.cdf(d1)
    be = K + price
    d2_be = (math.log(S / be) + (r - 0.5 * iv ** 2) * T) / (iv * math.sqrt(T))
    prob_profit = (1.0 - norm.cdf(d2_be)) * 100.0
    return iv * 100.0, delta, prob_profit


def compute_gex_and_bands(valid_chain: list, spot: float, dte: int, r: float, iv_atm_pct: float) -> dict:
    """
    Calcola:
      - Bande 1-SD e 2-SD (Expected Move)
      - Net Dealer GEX attuale (M€ per movimento dell'1% del sottostante)
      - Zero-Gamma Flip Level (soglia tra Gamma Positivo e Gamma Negativo)
      - Forza Magnetica massima (OI * Gamma * 100 azioni/€)
    Convenzione standard GEX: Dealer +Call OI (Long Gamma), -Put OI (Short Gamma).
    """
    T = max(1, dte) / 365.0
    sigma_atm = max(0.05, iv_atm_pct / 100.0)
    em_1sd = spot * sigma_atm * math.sqrt(T)
    em_2sd = 2.0 * em_1sd

    chain_iv = []
    for row in valid_chain:
        k = row["strike"]
        if not (spot * 0.65 <= k <= spot * 1.35):
            continue
        p_px = get_live_price(row["p_bid"], row["p_ask"], row["p_last"], row["p_settle"])
        c_px = get_live_price(row["c_bid"], row["c_ask"], row["c_last"], row["c_settle"])
        iv_p, _, _ = compute_put_greeks(spot, k, T, r, p_px)
        iv_c, _, _ = compute_call_greeks(spot, k, T, r, c_px)
        sigma_k = (iv_p / 100.0) if iv_p > 5.0 else ((iv_c / 100.0) if iv_c > 5.0 else sigma_atm)
        chain_iv.append((k, row["c_oi"], row["p_oi"], sigma_k))

    def net_gex_at(S_val: float) -> float:
        tot = 0.0
        for k, c_oi, p_oi, sig in chain_iv:
            g = bs_gamma(S_val, k, T, r, sig)
            tot += (c_oi - p_oi) * g * 100.0 * (S_val ** 2) * 0.01
        return tot

    net_gex_now = net_gex_at(spot)

    # Ricerca dello Zero-Gamma Flip Level più vicino allo spot (nel range +/- 22%)
    s_grid = np.linspace(spot * 0.78, spot * 1.22, 89)
    gex_grid = [net_gex_at(float(s)) for s in s_grid]
    flip_candidates = []
    for i in range(len(s_grid) - 1):
        if gex_grid[i] * gex_grid[i + 1] <= 0 and (gex_grid[i] != 0 or gex_grid[i + 1] != 0):
            s0, g0 = float(s_grid[i]), gex_grid[i]
            s1, g1 = float(s_grid[i + 1]), gex_grid[i + 1]
            z_lvl = s0 - g0 * (s1 - s0) / (g1 - g0) if (g1 != g0) else s0
            flip_candidates.append(z_lvl)

    zero_gamma = min(flip_candidates, key=lambda x: abs(x - spot)) if flip_candidates else None

    # Strike con massima Forza Magnetica (Tot OI * Gamma * 100 azioni per 1€ di moto)
    best_pin_strike = spot
    best_pin_shares = 0
    for k, c_oi, p_oi, sig in chain_iv:
        g = bs_gamma(spot, k, T, r, sig)
        pin_sh = int((c_oi + p_oi) * 100.0 * g)
        if pin_sh > best_pin_shares:
            best_pin_shares = pin_sh
            best_pin_strike = k

    regime_label = "GAMMA POSITIVO (Stabilità / Calamita)" if net_gex_now >= 0 else "GAMMA NEGATIVO (Volatilità / Accelerazione)"
    regime_icon = "🟢" if net_gex_now >= 0 else "🔴"

    return {
        "em_1sd": em_1sd,
        "em_2sd": em_2sd,
        "low_1sd": spot - em_1sd,
        "high_1sd": spot + em_1sd,
        "low_2sd": spot - em_2sd,
        "high_2sd": spot + em_2sd,
        "net_gex_m": net_gex_now / 1e6,
        "zero_gamma": zero_gamma,
        "regime_label": regime_label,
        "regime_icon": regime_icon,
        "pin_strike": best_pin_strike,
        "pin_shares_per_eur": best_pin_shares,
    }


def dismiss_cookies(page):
    try:
        cookie_btn = page.locator(
            "button:has-text('DECLINE ALL'), button:has-text('ACCEPT ALL'), "
            "button:has-text('Accept'), button:has-text('Decline')"
        )
        if cookie_btn.count() > 0:
            cookie_btn.first.click(timeout=2000)
            page.wait_for_timeout(800)
    except Exception:
        pass


def open_eurex_option_page(page, ticker: str, cfg: dict) -> bool:
    page.goto(cfg["url"], wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(4000)
    dismiss_cookies(page)

    if page.locator("table tr").count() > 5:
        return True

    isin = cfg.get("isin", "")
    try:
        search_url = f"https://www.eurex.com/ex-en/find?q={isin}"
        page.goto(search_url, wait_until="domcontentloaded", timeout=35000)
        page.wait_for_timeout(3500)
        dismiss_cookies(page)

        opt_link = page.locator("a[href*='/markets/equ/equ-opt/options/']").first
        if opt_link.count() > 0:
            href = opt_link.get_attribute("href")
            if href:
                full_url = href if href.startswith("http") else f"https://www.eurex.com{href}"
                cfg["url"] = full_url
                page.goto(full_url, wait_until="domcontentloaded", timeout=40000)
                page.wait_for_timeout(4000)
                return page.locator("table tr").count() > 5
    except Exception:
        pass

    return False


def extract_current_view(page, ticker: str, exp_label: str) -> dict:
    raw = page.evaluate(r"""() => {
        const trs = Array.from(document.querySelectorAll('tr')).map(tr =>
            Array.from(tr.querySelectorAll('td, th')).map(c => c.innerText.trim())
        );

        const strikes = [];
        const elevenColRows = [];

        for (const r of trs) {
            const nonEmpty = r.filter(x => x !== '');
            if (nonEmpty.length === 1 && /^\d{1,3}\.\d{2}$/.test(nonEmpty[0])) {
                const v = parseFloat(nonEmpty[0]);
                if (v >= 0.01 && v <= 500.0) strikes.push(v);
                continue;
            }
            if (r.length >= 9 && r.length <= 13) {
                const joined = r.join(' ').toLowerCase();
                if (!joined.includes('settle') && !joined.includes('volume') && !joined.includes('total')) {
                    elevenColRows.push(r);
                }
            }
        }
        return { strikes: strikes, dataRows: elevenColRows };
    }""")

    strikes = raw.get("strikes", [])
    data_rows = raw.get("dataRows", [])
    n = len(strikes)
    extracted = {}
    if n == 0:
        return extracted

    call_rows = data_rows[:n] if len(data_rows) >= n else []
    put_rows = data_rows[n:2 * n] if len(data_rows) >= 2 * n else []

    for i, k in enumerate(strikes):
        if k < 2.0:
            continue

        c_r = call_rows[i] if i < len(call_rows) else []
        p_r = put_rows[i] if i < len(put_rows) else []

        c_end = len(c_r) - 1 if (c_r and c_r[-1] == "") else len(c_r)
        p_start = 1 if (p_r and p_r[0] == "") else 0

        def get_c(idx):
            return parse_num(c_r[idx]) if 0 <= idx < len(c_r) else 0.0

        def get_p(idx):
            return parse_num(p_r[idx]) if 0 <= idx < len(p_r) else 0.0

        extracted[k] = {
            "ticker": ticker,
            "expiration": exp_label,
            "strike": float(k),
            "c_settle": get_c(c_end - 6),
            "c_oi": int(get_c(c_end - 5)),
            "c_vol": int(get_c(c_end - 4)),
            "c_last": get_c(c_end - 3),
            "c_bid": get_c(c_end - 2),
            "c_ask": get_c(c_end - 1),
            "p_bid": get_p(p_start + 0),
            "p_ask": get_p(p_start + 1),
            "p_last": get_p(p_start + 2),
            "p_vol": int(get_p(p_start + 3)),
            "p_oi": int(get_p(p_start + 4)),
            "p_settle": get_p(p_start + 5),
        }

    return extracted


def click_arrow(page, direction: str) -> bool:
    """
    Individua la coordinata X esatta dell'intestazione 'Strike' e clicca
    esclusivamente le doppie frecce ^ (up) o v (down) della colonna centrale Strike.
    """
    coords = page.evaluate(r"""(dir) => {
        const allHeaders = Array.from(document.querySelectorAll('th, td'));
        const strikeHdr = allHeaders.find(el => el.innerText.trim().toLowerCase() === 'strike' && el.offsetWidth > 10);
        if (!strikeHdr) return null;
        const hRect = strikeHdr.getBoundingClientRect();
        const strikeX = hRect.left + hRect.width / 2;

        const strikeCells = Array.from(document.querySelectorAll('td, th')).filter(el => {
            if (el.offsetWidth <= 10) return false;
            const r = el.getBoundingClientRect();
            const cx = r.left + r.width / 2;
            const t = el.innerText.trim();
            return Math.abs(cx - strikeX) < 30 && /^\d{1,3}\.\d{2}$/.test(t);
        });

        if (strikeCells.length < 3) return null;

        const strikeSvgs = Array.from(document.querySelectorAll('svg')).filter(svg => {
            const r = svg.getBoundingClientRect();
            const cx = r.left + r.width / 2;
            return r.width > 4 && Math.abs(cx - strikeX) < 35 && r.top > hRect.bottom;
        });

        if (strikeSvgs.length > 0) {
            strikeSvgs.sort((a, b) => a.getBoundingClientRect().top - b.getBoundingClientRect().top);
            const firstTop = strikeCells[0].getBoundingClientRect().top;
            const lastBottom = strikeCells[strikeCells.length - 1].getBoundingClientRect().bottom;

            if (dir === 'up') {
                const upSvg = strikeSvgs.find(s => s.getBoundingClientRect().top < firstTop + 5);
                if (!upSvg) return null;
                const btn = upSvg.closest('button, td, th, tr, div') || upSvg;
                if (typeof btn.click === 'function') btn.click();
                const sr = upSvg.getBoundingClientRect();
                return { x: sr.left + sr.width / 2, y: sr.top + sr.height / 2 };
            } else {
                const downSvg = strikeSvgs.reverse().find(s => s.getBoundingClientRect().bottom > lastBottom - 5);
                if (!downSvg) return null;
                const btn = downSvg.closest('button, td, th, tr, div') || downSvg;
                if (typeof btn.click === 'function') btn.click();
                const sr = downSvg.getBoundingClientRect();
                return { x: sr.left + sr.width / 2, y: sr.top + sr.height / 2 };
            }
        }

        const targetCell = (dir === 'up') ? strikeCells[0] : strikeCells[strikeCells.length - 1];
        const r = targetCell.getBoundingClientRect();
        return { x: strikeX, y: (dir === 'up') ? (r.top - 16) : (r.bottom + 16) };
    }""", direction)

    if not coords:
        return False
    try:
        page.mouse.click(coords["x"], coords["y"])
        page.wait_for_timeout(900)
        return True
    except Exception:
        return False


def scrape_expiration(page, ticker: str, exp_label: str):
    rows_data = {}
    rows_data.update(extract_current_view(page, ticker, exp_label))

    for _ in range(8):
        prev_min = min(rows_data.keys()) if rows_data else 999
        if not click_arrow(page, "up"):
            break
        rows_data.update(extract_current_view(page, ticker, exp_label))
        if (min(rows_data.keys()) if rows_data else 999) >= prev_min:
            break

    for _ in range(10):
        prev_max = max(rows_data.keys()) if rows_data else 0
        if not click_arrow(page, "down"):
            break
        rows_data.update(extract_current_view(page, ticker, exp_label))
        if (max(rows_data.keys()) if rows_data else 0) <= prev_max:
            break

    return sorted(rows_data.values(), key=lambda x: x["strike"])


def generate_dashboard_chart(chain: list, ticker: str, exp_date_str: str, spot: float, max_pain: float, gex_info: dict, out_path: str):
    valid = [r for r in chain if r["ticker"] == ticker and r["expiration"] == exp_date_str and (spot * 0.72 <= r["strike"] <= spot * 1.28)]
    if not valid:
        valid = [r for r in chain if r["ticker"] == ticker and r["expiration"] == exp_date_str]
    if not valid:
        return False

    strikes = [r["strike"] for r in valid]
    c_oi = [r["c_oi"] for r in valid]
    p_oi = [r["p_oi"] for r in valid]

    plt.style.use("dark_background")
    fig, ax = plt.subplots(figsize=(13, 5.8), dpi=150)
    x = np.arange(len(strikes))
    width = 0.38

    ax.bar(x - width / 2, c_oi, width, label="Call OI (Resistenze)", color="#00d2ff", alpha=0.85)
    ax.bar(x + width / 2, p_oi, width, label="Put OI (Supporti)", color="#ff4b4b", alpha=0.85)

    # Linee verticali: Spot, Zero-Gamma Flip e Bande ±1SD
    if len(strikes) >= 2:
        idx_spot = float(np.interp(spot, strikes, x))
        ax.axvline(idx_spot, color="#ffd166", linestyle="--", linewidth=2.0, label=f"Spot Live ({spot:.2f}€)")

        zg = gex_info.get("zero_gamma")
        if zg and strikes[0] <= zg <= strikes[-1]:
            idx_zg = float(np.interp(zg, strikes, x))
            ax.axvline(idx_zg, color="#ffffff", linestyle=":", linewidth=1.8, label=f"Zero-Gamma Flip ({zg:.2f}€)")

        low_1sd = gex_info.get("low_1sd")
        high_1sd = gex_info.get("high_1sd")
        if low_1sd and strikes[0] <= low_1sd <= strikes[-1]:
            ax.axvline(float(np.interp(low_1sd, strikes, x)), color="#f85149", linestyle="-.", linewidth=1.3, alpha=0.8, label=f"-1σ ({low_1sd:.2f}€)")
        if high_1sd and strikes[0] <= high_1sd <= strikes[-1]:
            ax.axvline(float(np.interp(high_1sd, strikes, x)), color="#3fb950", linestyle="-.", linewidth=1.3, alpha=0.8, label=f"+1σ ({high_1sd:.2f}€)")

    ax.set_xticks(x)
    ax.set_xticklabels([f"{s:.0f}€" if s.is_integer() else f"{s:.1f}€" for s in strikes], rotation=50, fontsize=8.5)
    ax.set_ylabel("Open Interest (Contratti)", fontsize=10)

    zg_str = f"{gex_info['zero_gamma']:.2f}€" if gex_info.get("zero_gamma") else "n/d"
    ax.set_title(
        f"{ticker} ({exp_date_str}) | Spot: {spot:.2f}€ | Max Pain: {max_pain:.2f}€ | Zero-Gamma: {zg_str} | GEX: {gex_info['net_gex_m']:+.2f}M€",
        fontsize=11, fontweight="bold", pad=14
    )
    ax.grid(axis="y", linestyle="--", alpha=0.25)
    ax.legend(loc="upper right", fontsize=8.5)
    plt.tight_layout()
    plt.savefig(out_path)
    plt.close(fig)
    return True


def enrich_and_build_report(ticker: str, cfg: dict, exp_date_str: str, next_exp_str: str, chain: list, tech: dict, alerts_out: list):
    valid_chain = [r for r in chain if r["ticker"] == ticker and r["expiration"] == exp_date_str]
    next_chain = [r for r in chain if r["ticker"] == ticker and r["expiration"] == next_exp_str]

    today = datetime.utcnow()
    dte = 18
    is_quarterly = False
    try:
        exp_dt = datetime.strptime(exp_date_str, "%d/%m/%Y")
        dte = max(1, (exp_dt - today).days)
        is_quarterly = exp_dt.month in (3, 6, 9, 12)
    except Exception:
        pass
    T = dte / 365.0

    spot_mid_estimates = []
    spot_settle_estimates = []
    for row in valid_chain:
        if row["c_bid"] > 0.05 and row["c_ask"] > 0.05 and row["p_bid"] > 0.05 and row["p_ask"] > 0.05:
            c_m = 0.5 * (row["c_bid"] + row["c_ask"])
            p_m = 0.5 * (row["p_bid"] + row["p_ask"])
            spot_mid_estimates.append(row["strike"] + c_m - p_m)
        c_s = row["c_settle"] or row["c_last"]
        p_s = row["p_settle"] or row["p_last"]
        if c_s > 0.05 and p_s > 0.05:
            spot_settle_estimates.append(row["strike"] + c_s - p_s)

    if spot_mid_estimates:
        spot = float(np.median(spot_mid_estimates))
    elif tech["spot"] > 0:
        spot = tech["spot"]
    elif spot_settle_estimates:
        spot = float(np.median(spot_settle_estimates))
    else:
        spot = cfg["pmc"]

    pmc = cfg["pmc"]
    realized = cfg.get("realized_prem", 0.0)
    eff_pmc = pmc - (realized / max(1, cfg["shares"]))
    fv = cfg["fair_value"]
    stock_pl = (spot - pmc) * cfg["shares"]
    stock_pl_pct = ((spot - pmc) / pmc) * 100.0

    default_gex = {
        "em_1sd": 0.0, "em_2sd": 0.0, "low_1sd": spot, "high_1sd": spot,
        "low_2sd": spot, "high_2sd": spot, "net_gex_m": 0.0, "zero_gamma": None,
        "regime_label": "n/d", "regime_icon": "⚪", "pin_strike": spot, "pin_shares_per_eur": 0
    }

    if not valid_chain:
        msg = (
            f"📊 <b>REPORT {ticker} ({cfg['name']})</b>\n"
            f"💶 <b>Spot Xetra:</b> <code>{spot:.2f} €</code> | <b>PMC:</b> <code>{pmc:.2f} €</code> (Eff: <code>{eff_pmc:.2f} €</code>)\n"
            f"📈 <b>RSI(14):</b> <code>{tech['rsi']:.1f}</code> | <b>HV20:</b> <code>{tech['hv20']:.1f}%</code>\n"
            f"⚠️ Catena Eurex non rilevata su URL: <code>{cfg['url']}</code>"
        )
        return msg, spot, spot, stock_pl, 0.0, default_gex

    tot_c_oi = sum(r["c_oi"] for r in valid_chain)
    tot_p_oi = sum(r["p_oi"] for r in valid_chain)
    tot_c_vol = sum(r["c_vol"] for r in valid_chain)
    tot_p_vol = sum(r["p_vol"] for r in valid_chain)
    pc_oi = (tot_p_oi / tot_c_oi) if tot_c_oi > 0 else 0.0

    # Put Wall OTM (<= Spot * 1.02) e Call Wall OTM (>= Spot * 0.98) per evitare vecchi muri ITM
    otm_puts = [r for r in valid_chain if r["strike"] <= spot * 1.02] or valid_chain
    otm_calls = [r for r in valid_chain if r["strike"] >= spot * 0.98] or valid_chain
    put_wall = max(otm_puts, key=lambda r: r["p_oi"])
    call_wall = max(otm_calls, key=lambda r: r["c_oi"])

    pain_list = []
    for s_row in valid_chain:
        s = s_row["strike"]
        c_loss = sum(max(0.0, s - r["strike"]) * r["c_oi"] for r in valid_chain)
        p_loss = sum(max(0.0, r["strike"] - s) * r["p_oi"] for r in valid_chain)
        pain_list.append((s, c_loss + p_loss))
    max_pain_strike = min(pain_list, key=lambda x: x[1])[0]

    atm_row = min(valid_chain, key=lambda r: abs(r["strike"] - spot))
    atm_put_price = get_live_price(atm_row["p_bid"], atm_row["p_ask"], atm_row["p_last"], atm_row["p_settle"])
    iv_atm, _, _ = compute_put_greeks(spot, atm_row["strike"], T, RISK_FREE_RATE, atm_put_price)
    if iv_atm <= 0:
        iv_atm = tech["hv20"] if tech["hv20"] > 0 else 28.0

    # Calcolo GEX, Zero-Gamma Flip Level e Bande ±1σ / ±2σ
    gex_info = compute_gex_and_bands(valid_chain, spot, dte, RISK_FREE_RATE, iv_atm)
    zg = gex_info["zero_gamma"]
    zg_txt = f"<code>{zg:.2f} €</code>" if zg else "<code>n/d</code>"

    # Distanza Put Wall dalla banda -1σ (in € e in σ)
    overshoot_1sd = gex_info["low_1sd"] - put_wall["strike"]
    z_pw = (spot - put_wall["strike"]) / gex_info["em_1sd"] if gex_info["em_1sd"] > 0 else 0.0

    hv20 = tech["hv20"]
    vol_edge_str = f"IV <code>{iv_atm:.1f}%</code> vs HV20 <code>{hv20:.1f}%</code>"
    if hv20 > 0 and iv_atm > hv20 * 1.10:
        vol_edge_str += " (🟢 Premi Ricchi)"
    elif hv20 > 0:
        vol_edge_str += " (⚪ Premi Normali)"

    msg = f"📊 <b>QUANT REPORT EUREX — {ticker} ({cfg['name']})</b>\n"
    msg += f"📅 <b>Scadenza:</b> <code>{exp_date_str}</code> ({dte} gg) | <b>Strike Lette:</b> <code>{len(valid_chain)}</code>\n"
    msg += f"💶 <b>Spot Live:</b> <code>{spot:.2f} €</code> | <b>PMC:</b> <code>{pmc:.2f} €</code> (Eff: <code>{eff_pmc:.2f} €</code> | <code>{stock_pl:+.0f}€ / {stock_pl_pct:+.1f}%</code>) | <b>FV:</b> <code>{fv:.0f} €</code>\n"
    msg += f"📈 <b>RSI(14):</b> <code>{tech['rsi']:.1f}</code> | <b>ATR14:</b> <code>{tech['atr14']:.2f}€</code> | {vol_edge_str}\n\n"

    # Alert automatico su Regime Gamma Negativo o Pin Risk Trimestrale
    if gex_info["net_gex_m"] < 0 and (tot_c_oi + tot_p_oi) >= 15000:
        alerts_out.append(
            f"🔴 <b>{ticker}</b>: Regime <b>GAMMA NEGATIVO</b> ({gex_info['net_gex_m']:+.2f}M€, Zero-Gamma {zg:.2f}€) -> Attenzione ad accelerazioni ribassiste fino a -1σ ({gex_info['low_1sd']:.2f}€)."
            if zg else f"🔴 <b>{ticker}</b>: Regime <b>GAMMA NEGATIVO</b> ({gex_info['net_gex_m']:+.2f}M€) -> Possibile espansione volatilità."
        )
    if is_quarterly and dte <= 15 and gex_info["pin_shares_per_eur"] >= 50000:
        alerts_out.append(
            f"🧲 <b>{ticker}</b>: Finestra <b>Gamma Pinning</b> ({dte} gg a trimestrale) -> Calamita principale a <code>{gex_info['pin_strike']:.1f}€</code> ({gex_info['pin_shares_per_eur']:,} az./€)."
        )

    # Sezione 1: Monitoraggio Posizioni Opzioni Aperte + Calcolatore Automatico di Roll
    open_opts = cfg.get("open_options", [])
    ticker_opt_pl = 0.0
    if open_opts:
        msg += f"💼 <b>POSIZIONI OPZIONI APERTE SU {ticker} (Mid Live):</b>\n"
        for pos in open_opts:
            match = next((r for r in chain if r["ticker"] == ticker and r["expiration"] == pos["exp"] and abs(r["strike"] - pos["strike"]) < 0.01), None)
            curr_val = pos["entry"]
            bid_v, ask_v = 0.0, 0.0
            if match:
                if pos["type"] == "P":
                    bid_v, ask_v = match["p_bid"], match["p_ask"]
                    curr_val = get_live_price(bid_v, ask_v, match["p_last"], match["p_settle"]) or pos["entry"]
                else:
                    bid_v, ask_v = match["c_bid"], match["c_ask"]
                    curr_val = get_live_price(bid_v, ask_v, match["c_last"], match["c_settle"]) or pos["entry"]

            if pos["side"] == "SHORT":
                pnl_eur = (pos["entry"] - curr_val) * 100.0
                pnl_pct = ((pos["entry"] - curr_val) / pos["entry"]) * 100.0
                lbl = f"SHORT {'PUT' if pos['type'] == 'P' else 'CALL'}"
                tp_str = f" | TP50%: <code>{pos['entry'] * 0.50:.2f}€</code>"
                if pnl_pct >= 50.0:
                    alerts_out.append(f"🟢 <b>{ticker}</b>: {lbl} {pos['strike']:.1f}€ a +{pnl_pct:.0f}% (+{pnl_eur:.0f}€) -> Pronta per Take Profit!")
                elif pos["type"] == "P" and spot < pos["strike"] * 1.01:
                    alerts_out.append(f"🟡 <b>{ticker}</b>: {lbl} {pos['strike']:.1f}€ vicina a ITM (Spot {spot:.2f}€) -> Valuta Roll su {next_exp_str}.")
                elif pos["type"] == "C" and spot > pos["strike"] * 0.99:
                    alerts_out.append(f"🟡 <b>{ticker}</b>: {lbl} {pos['strike']:.1f}€ vicina/ITM (Spot {spot:.2f}€) -> Valuta assegnazione o Roll Up &amp; Out su {next_exp_str}.")
            else:
                pnl_eur = (curr_val - pos["entry"]) * 100.0
                pnl_pct = ((curr_val - pos["entry"]) / pos["entry"]) * 100.0
                lbl = f"LONG {'PUT' if pos['type'] == 'P' else 'CALL'}"
                tp_str = ""

            ticker_opt_pl += pnl_eur
            icon = "🟢" if pnl_eur >= 0 else "🔴"
            msg += (
                f"• <b>{lbl} {pos['strike']:.2f}€</b> ({pos['exp']}) @ <code>{pos['entry']:.2f}€</code>\n"
                f"  Mid Live: <code>{curr_val:.2f}€</code> (B/A: {bid_v:.2f}/{ask_v:.2f}) | "
                f"P&amp;L: {icon} <b>{pnl_eur:+.1f}€</b> (<code>{pnl_pct:+.1f}%</code>){tp_str}\n"
            )

            # Simulatore di Roll automatico (sia per Put Short sia per Call Short)
            if pos["side"] == "SHORT" and next_chain:
                if pos["type"] == "P":
                    for target_k in [pos["strike"], pos["strike"] - 1.0]:
                        n_row = next((x for x in next_chain if abs(x["strike"] - target_k) < 0.01), None)
                        if n_row:
                            next_mid = get_live_price(n_row["p_bid"], n_row["p_ask"], n_row["p_last"], n_row["p_settle"])
                            net_cred = next_mid - curr_val
                            msg += f"  🔄 <i>Roll a {next_exp_str[:5]} Put {target_k:.0f}€: Net Mid <b>{net_cred:+.2f}€</b> ({net_cred*100:+.0f}€)</i>\n"
                else:
                    for target_k in [pos["strike"], pos["strike"] + 1.0, pos["strike"] + 2.0]:
                        n_row = next((x for x in next_chain if abs(x["strike"] - target_k) < 0.01), None)
                        if n_row:
                            next_mid = get_live_price(n_row["c_bid"], n_row["c_ask"], n_row["c_last"], n_row["c_settle"])
                            net_cred = next_mid - curr_val
                            msg += f"  🔄 <i>Roll a {next_exp_str[:5]} Call {target_k:.0f}€: Net Mid <b>{net_cred:+.2f}€</b> ({net_cred*100:+.0f}€)</i>\n"
        msg += "\n"

    if not any(o["side"] == "SHORT" for o in open_opts):
        alerts_out.append(f"🔵 <b>{ticker}</b>: Nessuna opzione Short attiva (RSI {tech['rsi']:.0f}) -> Valuta ingresso Ruota.")

    # Sezione 2: Muri Istituzionali, Regime GEX, Zero-Gamma & Bande 1σ / 2σ
    top_put_vol = max(valid_chain, key=lambda r: r["p_vol"])
    msg += "🧱 <b>ARCHITETTURA ISTITUZIONALE &amp; REGIME GAMMA</b>\n"
    msg += f"• <b>Regime GEX:</b> {gex_info['regime_icon']} <b>{gex_info['regime_label']}</b> (<code>{gex_info['net_gex_m']:+.2f} M€</code>/1%)\n"
    msg += f"• <b>Zero-Gamma Flip Level:</b> {zg_txt} | <b>Max Pain:</b> <code>{max_pain_strike:.2f} €</code>\n"
    msg += f"• <b>Put Wall OTM:</b> <code>{put_wall['strike']:.2f} €</code> ({put_wall['p_oi']:,} OI | dist. <code>{z_pw:.2f}σ</code>) | <b>Call Wall:</b> <code>{call_wall['strike']:.2f} €</code> ({call_wall['c_oi']:,} OI)\n"
    msg += f"• <b>Banda ±1σ (68%):</b> <code>{gex_info['low_1sd']:.2f} €</code> ↔️ <code>{gex_info['high_1sd']:.2f} €</code> (±<code>{gex_info['em_1sd']:.2f}€</code> | vs PW: <code>{overshoot_1sd:+.2f}€</code>)\n"
    msg += f"• <b>Banda ±2σ (95%):</b> <code>{gex_info['low_2sd']:.2f} €</code> ↔️ <code>{gex_info['high_2sd']:.2f} €</code> (±<code>{gex_info['em_2sd']:.2f}€</code>)\n"
    msg += f"• <b>Forza Magnetica Top:</b> <code>{gex_info['pin_strike']:.1f} €</code> ({gex_info['pin_shares_per_eur']:,} az./€) | <b>OI Tot:</b> C <code>{tot_c_oi:,}</code> / P <code>{tot_p_oi:,}</code> (P/C <code>{pc_oi:.2f}</code>)\n"
    msg += f"• <b>Volumi Oggi:</b> C <code>{tot_c_vol:,}</code> | P <code>{tot_p_vol:,}</code> (Top Put Vol: <code>{top_put_vol['strike']:.1f}€</code> con {top_put_vol['p_vol']:,})\n\n"

    # Sezione 3: Scanner Cash-Secured Put
    msg += "🎯 <b>LATO PUT (Vendita Put / Mediazione PMC)</b>\n"
    for r_row in valid_chain:
        k = r_row["strike"]
        if not ((spot * 0.88) <= k <= (spot * 1.01)):
            continue
        prem = get_live_price(r_row["p_bid"], r_row["p_ask"], r_row["p_last"], r_row["p_settle"])
        if prem <= 0.10:
            continue
        iv, delta, prob_prof = compute_put_greeks(spot, k, T, RISK_FREE_RATE, prem)
        be = k - prem
        ann_roc = ((prem / be) * 100.0) * (365.0 / dte)
        new_pmc = (pmc + be) / 2.0
        tag = "⭐" if -0.32 <= delta <= -0.20 else "🔹"
        msg += (
            f"{tag} <b>Put {k:.1f}€</b> | Mid: <code>{prem:.2f}€</code> (B/A: {r_row['p_bid']:.2f}/{r_row['p_ask']:.2f})\n"
            f"   Δ: <code>{delta:.2f}</code> | Prob: <code>{prob_prof:.0f}%</code> | BE: <code>{be:.2f}€</code> | "
            f"Ann: <b>{ann_roc:.1f}%</b> | PMC 200az: <code>{new_pmc:.2f}€</code>\n"
        )

    # Sezione 4: Scanner Covered Call
    msg += "\n🛡️ <b>LATO CALL (Vendita Covered Call >= 0.20€)</b>\n"
    found_call = False
    for r_row in valid_chain:
        k = r_row["strike"]
        if not ((spot * 1.01) <= k <= (spot * 1.16)):
            continue
        prem = get_live_price(r_row["c_bid"], r_row["c_ask"], r_row["c_last"], r_row["c_settle"])
        if prem < 0.20:
            continue
        found_call = True
        iv_c, delta_c, prob_c = compute_call_greeks(spot, k, T, RISK_FREE_RATE, prem)
        ann_roc_c = ((prem / spot) * 100.0) * (365.0 / dte)
        tag_c = "⭐" if (0.18 <= delta_c <= 0.35 and k >= pmc * 0.95) else "🔸"
        msg += (
            f"{tag_c} <b>Call {k:.1f}€</b> | Mid: <code>{prem:.2f}€</code> (B/A: {r_row['c_bid']:.2f}/{r_row['c_ask']:.2f})\n"
            f"   Δ: <code>+{delta_c:.2f}</code> | Prob OTM: <code>{prob_c:.0f}%</code> | "
            f"Yield Annuo: <b>{ann_roc_c:.1f}%</b> | OI: <code>{r_row['c_oi']:,}</code>\n"
        )
    if not found_call:
        msg += "<i>Nessuna Call OTM con premio >= 0.20€ su questa scadenza.</i>\n"

    return msg, spot, max_pain_strike, stock_pl, ticker_opt_pl, gex_info


def prepare_enriched_rows(all_chains: list, spots_by_ticker: dict, prev_oi_map: dict) -> list:
    today = datetime.utcnow()
    enriched = []
    for r_row in all_chains:
        tkr = r_row["ticker"]
        spot = spots_by_ticker.get(tkr, 50.0)
        pmc = WATCHLIST.get(tkr, {}).get("pmc", spot)
        dte = 18
        try:
            exp_dt = datetime.strptime(r_row["expiration"], "%d/%m/%Y")
            dte = max(1, (exp_dt - today).days)
        except Exception:
            pass
        T = dte / 365.0

        p_mid = get_live_price(r_row["p_bid"], r_row["p_ask"], r_row["p_last"], r_row["p_settle"])
        p_iv, p_delta, p_prob = compute_put_greeks(spot, r_row["strike"], T, RISK_FREE_RATE, p_mid)
        p_be = (r_row["strike"] - p_mid) if p_mid > 0 else r_row["strike"]
        p_roc = (((p_mid / p_be) * 100.0) * (365.0 / dte)) if (p_mid > 0 and p_be > 0) else 0.0
        new_pmc_200 = (pmc + p_be) / 2.0
        p_spread_pct = (((r_row["p_ask"] - r_row["p_bid"]) / p_mid) * 100.0) if (r_row["p_bid"] > 0 and r_row["p_ask"] > 0 and p_mid > 0) else 0.0

        c_mid = get_live_price(r_row["c_bid"], r_row["c_ask"], r_row["c_last"], r_row["c_settle"])
        c_iv, c_delta, c_prob = compute_call_greeks(spot, r_row["strike"], T, RISK_FREE_RATE, c_mid)
        c_roc = (((c_mid / spot) * 100.0) * (365.0 / dte)) if (c_mid > 0 and spot > 0) else 0.0

        sig_k = (p_iv / 100.0) if p_iv > 5.0 else ((c_iv / 100.0) if c_iv > 5.0 else 0.28)
        gamma_k = bs_gamma(spot, r_row["strike"], T, RISK_FREE_RATE, sig_k)
        net_gex_strike_m = ((r_row["c_oi"] - r_row["p_oi"]) * gamma_k * 100.0 * (spot ** 2) * 0.01) / 1e6

        old_c_oi, old_p_oi = prev_oi_map.get((tkr, r_row["expiration"], float(r_row["strike"])), (r_row["c_oi"], r_row["p_oi"]))
        delta_c_oi = r_row["c_oi"] - old_c_oi
        delta_p_oi = r_row["p_oi"] - old_p_oi

        row_out = dict(r_row)
        row_out.update({
            "dte": dte,
            "spot_implied": round(spot, 2),
            "c_mid": round(c_mid, 4),
            "p_mid": round(p_mid, 4),
            "p_spread_pct": round(p_spread_pct, 1),
            "delta_c_oi": int(delta_c_oi),
            "delta_p_oi": int(delta_p_oi),
            "gamma": round(gamma_k, 4),
            "net_gex_m": round(net_gex_strike_m, 3),
            "put_iv_pct": round(p_iv, 2),
            "put
