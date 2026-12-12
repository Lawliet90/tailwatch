#!/usr/bin/env python3
"""
TailWatch — Solana long-tail sentinel agent.

An autonomous monitoring agent for a Solana wallet holder who holds long-tail
tokens (memecoins / small caps) and cannot watch them 24/7.

Loop: OBSERVE (wallet holdings + pool/token enrichment via Coingecko API)
    -> SCORE   (transparent 0-100 risk score per holding, every factor shown)
    -> DECIDE  (HOLD / WATCH / TRIM-ALERT / EXIT-ALERT with a numeric reason)
    -> REPORT  (CLI report + local web dashboard)
    -> REMEMBER (append-only decision log; next run diffs against it and
                 escalates when liquidity drains or price breaks)

Python 3.11+ standard library only. No pip installs.

Data by Coingecko API. Risk scores and decisions are computed by TailWatch,
not Coingecko fields. Not financial advice.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

# --------------------------------------------------------------------------
# Constants
# --------------------------------------------------------------------------

BASE_URL = "https://pro-api.coingecko.com/api/v3"
NETWORK = "solana"
ROOT = Path(__file__).resolve().parent
CACHE_DIR = ROOT / ".cache"
STATE_DIR = ROOT / "state"
LOG_PATH = STATE_DIR / "decision_log.jsonl"

# Public demo wallet: an active long-tail holder found via the Coingecko API
# (top holder of a trending Solana token, Dec 2026). It is NOT the author's
# wallet; it is used read-only so anyone can see a real run with no setup
# beyond an API key.
DEMO_WALLET = "EnPjBjzy6zaufzpZ2m3Q8nPS3KpyiRxNLKtcSiMYwWCa"
DEMO_LABEL = "public demo wallet (active long-tail holder, read-only)"

# Tokens treated as "core" rather than long-tail: native/wrapped SOL and the
# two big USD stablecoins. Everything else is scored as tail risk.
CORE_TOKENS = {
    "11111111111111111111111111111111": "SOL (native)",
    "So11111111111111111111111111111111111111112": "SOL (wrapped)",
    "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v": "USDC",
    "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB": "USDT",
}

DECISIONS = ["HOLD", "WATCH", "TRIM-ALERT", "EXIT-ALERT"]
DECISION_RANK = {d: i for i, d in enumerate(DECISIONS)}

CREDIT = "Data by Coingecko API"
DISCLAIMER = ("Risk scores and decisions are computed by TailWatch from the "
              "numbers above — they are not Coingecko fields. Not financial advice.")

BASE58_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

def fnum(value):
    """Coerce API numbers (str | float | int | None) to float or None."""
    if value is None:
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def fmt_usd(v, digits=2):
    if v is None:
        return "n/a"
    sign = "-" if v < 0 else ""
    v = abs(v)
    if v >= 1_000_000:
        return f"{sign}${v / 1_000_000:,.2f}M"
    if v >= 10_000:
        return f"{sign}${v:,.0f}"
    return f"{sign}${v:,.{digits}f}"


def fmt_price(v):
    if v is None:
        return "n/a"
    if v >= 1:
        return f"${v:,.4f}".rstrip("0").rstrip(".")
    if v == 0:
        return "$0"
    # tiny memecoin prices: keep 4 significant figures
    digits = max(4, -math.floor(math.log10(v)) + 3)
    return f"${v:.{digits}f}"


def fmt_pct(v, digits=1):
    if v is None:
        return "n/a"
    return f"{v:+,.{digits}f}%"


def fmt_num(v):
    if v is None:
        return "n/a"
    if abs(v) >= 1_000_000:
        return f"{v / 1_000_000:,.2f}M"
    if abs(v) >= 1_000:
        return f"{v / 1_000:,.1f}k" if abs(v) < 10_000 else f"{v:,.0f}"
    return f"{v:,.2f}".rstrip("0").rstrip(".")


def short_addr(addr):
    if not addr or len(addr) <= 12:
        return addr or "?"
    return f"{addr[:4]}…{addr[-4:]}"


def clamp(v, lo=0.0, hi=100.0):
    return max(lo, min(hi, v))


def log_scale_score(value, points):
    """Piecewise-linear score on a log10 axis.

    points: list of (value, score) sorted by value; value<=0 -> first score.
    """
    if value is None:
        return None
    if value <= points[0][0]:
        return float(points[0][1])
    if value >= points[-1][0]:
        return float(points[-1][1])
    lv = math.log10(value)
    for (v0, s0), (v1, s1) in zip(points, points[1:]):
        if v0 <= value <= v1:
            t = (lv - math.log10(v0)) / (math.log10(v1) - math.log10(v0))
            return s0 + t * (s1 - s0)
    return float(points[-1][1])


def parse_ts(iso):
    if not iso:
        return None
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return None


def age_days(iso, now=None):
    dt = parse_ts(iso)
    if dt is None:
        return None
    now = now or datetime.now(timezone.utc)
    return max(0.0, (now - dt).total_seconds() / 86400.0)


def fmt_age(days):
    if days is None:
        return "n/a"
    if days < 1:
        return f"{days * 24:.0f}h"
    if days < 90:
        return f"{days:.0f}d"
    return f"{days / 30.4:.1f}mo"


# --------------------------------------------------------------------------
# Config / API client (cache + backoff + call counting)
# --------------------------------------------------------------------------

def load_api_key():
    key = os.environ.get("COINGECKO_API_KEY", "").strip()
    if key:
        return key
    env_path = ROOT / ".env"
    if env_path.exists():
        for line in env_path.read_text().splitlines():
            line = line.strip()
            if line.startswith("COINGECKO_API_KEY="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


class CoinGeckoClient:
    """Minimal Coingecko API client: disk cache with TTL, 429 backoff,
    graceful failure (returns None, records the error, never raises)."""

    def __init__(self, api_key, use_cache=True, cache_ttl=120):
        self.api_key = api_key
        self.use_cache = use_cache
        self.cache_ttl = cache_ttl
        self.calls = 0          # real HTTP calls this run
        self.cache_hits = 0
        self.errors = []        # human-readable, shown in the report footer
        if use_cache:
            CACHE_DIR.mkdir(exist_ok=True)

    def _cache_path(self, path):
        digest = hashlib.sha256(path.encode()).hexdigest()[:24]
        return CACHE_DIR / f"{digest}.json"

    def get(self, path, ttl=None):
        ttl = self.cache_ttl if ttl is None else ttl
        cache_file = self._cache_path(path)
        if self.use_cache and cache_file.exists():
            try:
                blob = json.loads(cache_file.read_text())
                if time.time() - blob["fetched_at"] < ttl:
                    self.cache_hits += 1
                    return blob["data"]
            except (ValueError, KeyError, OSError):
                pass  # corrupt cache entry -> refetch

        url = BASE_URL + path
        last_error = None
        for attempt in range(4):
            req = urllib.request.Request(url, headers={
                "x-cg-pro-api-key": self.api_key,
                "accept": "application/json",
                "user-agent": "TailWatch/1.0 (Long Tail hackathon)",
            })
            try:
                self.calls += 1
                with urllib.request.urlopen(req, timeout=30) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                if self.use_cache:
                    try:
                        cache_file.write_text(json.dumps(
                            {"fetched_at": time.time(), "path": path, "data": data}))
                    except OSError:
                        pass
                return data
            except urllib.error.HTTPError as e:
                last_error = f"HTTP {e.code} on {path.split('?')[0]}"
                if e.code == 429 and attempt < 3:
                    wait = fnum(e.headers.get("Retry-After")) or (2 ** attempt * 2)
                    time.sleep(min(wait, 30))
                    continue
                if e.code in (401, 403):
                    last_error += " (check COINGECKO_API_KEY / plan access)"
                break
            except (urllib.error.URLError, TimeoutError, ValueError) as e:
                last_error = f"{type(e).__name__} on {path.split('?')[0]}: {e}"
                if attempt < 2:
                    time.sleep(2 ** attempt)
                    continue
                break
        self.errors.append(last_error or f"unknown error on {path}")
        return None


# --------------------------------------------------------------------------
# OBSERVE — wallet holdings + enrichment
# --------------------------------------------------------------------------

def observe(client, wallet, min_value=10.0, top_n=10):
    """Pull holdings, enrich the meaningful tail positions, get market context.

    Returns a state dict. Missing API data degrades to None fields; the
    scoring layer marks those factors unavailable instead of inventing data.
    """
    state = {
        "wallet": wallet,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "holdings": [],        # enriched, scored later
        "dust_count": 0,       # holdings below min_value (counted, not scored)
        "dust_value": 0.0,
        "unvalued_count": 0,   # value_usd null (look-alike / unpriced tokens)
        "total_value": 0.0,
        "trending": [],
        "errors": [],
        "api_total_holdings": None,   # wallet's true holding count (API returns top 50)
        "returned_holdings": 0,
    }

    raw = client.get(f"/onchain/wallets/{wallet}/balances?networks={NETWORK}", ttl=60)
    holdings = []
    if raw:
        attrs = (raw.get("data") or {}).get("attributes") or {}
        holdings = attrs.get("balances") or attrs.get("holdings") or []
        state["api_total_holdings"] = attrs.get("total_holdings")
        state["returned_holdings"] = len(holdings)
    if not holdings:
        state["errors"].append("No holdings returned for this wallet "
                                "(empty wallet, wrong address, or API error — see footer).")

    parsed = []
    for h in holdings:
        value = fnum(h.get("value_usd"))
        if value is None:
            state["unvalued_count"] += 1
            continue
        parsed.append({
            "address": h.get("address") or "",
            "symbol": h.get("symbol") or "?",
            "name": h.get("name") or h.get("symbol") or "?",
            "balance": fnum(h.get("balance")),
            "price_usd": fnum(h.get("price_usd")),
            "value_usd": value,
            "change_24h": fnum(h.get("h24_price_change_percentage")),
            "total_reserve_usd": fnum(h.get("total_reserve_in_usd")),
            "is_core": (h.get("address") or "") in CORE_TOKENS,
            # enrichment (filled below for tail positions)
            "image_url": None, "gt_score": None,
            "mint_authority": None, "freeze_authority": None,
            "holders_count": None,
            "top_pool": None,        # dict: name/reserve/volume/changes/created
            "pool_count": 0,
            "enriched": False,
        })

    parsed.sort(key=lambda x: x["value_usd"], reverse=True)
    state["total_value"] = sum(h["value_usd"] for h in parsed)

    meaningful = [h for h in parsed if h["value_usd"] >= min_value]
    dust = [h for h in parsed if h["value_usd"] < min_value]
    state["dust_count"] = len(dust)
    state["dust_value"] = sum(h["value_usd"] for h in dust)
    state["holdings"] = meaningful[:top_n]
    overflow = meaningful[top_n:]
    if overflow:
        state["dust_count"] += len(overflow)
        state["dust_value"] += sum(h["value_usd"] for h in overflow)

    for h in state["holdings"]:
        if not h["is_core"]:
            enrich(client, h)

    trend = client.get(f"/onchain/networks/{NETWORK}/trending_pools?page=1", ttl=300)
    if trend:
        for p in (trend.get("data") or [])[:5]:
            a = p.get("attributes") or {}
            state["trending"].append({
                "name": a.get("name") or "?",
                "reserve_usd": fnum(a.get("reserve_in_usd")),
                "volume_24h": fnum((a.get("volume_usd") or {}).get("h24")),
                "change_24h": fnum((a.get("price_change_percentage") or {}).get("h24")),
            })
    state["errors"].extend(client.errors)
    return state


def enrich(client, h):
    """Token info (safety) + top pools (liquidity / volatility / age)."""
    addr = h["address"]
    info = client.get(f"/onchain/networks/{NETWORK}/tokens/{addr}/info", ttl=900)
    if info:
        a = (info.get("data") or {}).get("attributes") or {}
        h["image_url"] = a.get("image_url")
        h["gt_score"] = fnum(a.get("gt_score"))
        h["mint_authority"] = a.get("mint_authority")
        h["freeze_authority"] = a.get("freeze_authority")
        holders = a.get("holders") or {}
        h["holders_count"] = holders.get("count")
        h["enriched"] = True

    tok = client.get(f"/onchain/networks/{NETWORK}/tokens/{addr}?include=top_pools", ttl=120)
    if tok:
        a = (tok.get("data") or {}).get("attributes") or {}
        if fnum(a.get("total_reserve_in_usd")) is not None:
            h["total_reserve_usd"] = fnum(a.get("total_reserve_in_usd"))
        h["volume_24h"] = fnum((a.get("volume_usd") or {}).get("h24"))
        h["fdv_usd"] = fnum(a.get("fdv_usd"))
        pools = []
        for p in tok.get("included") or []:
            pa = p.get("attributes") or {}
            chg = pa.get("price_change_percentage") or {}
            vol = pa.get("volume_usd") or {}
            tx = (pa.get("transactions") or {}).get("h24") or {}
            pools.append({
                "name": pa.get("name") or "?",
                "reserve_usd": fnum(pa.get("reserve_in_usd")),
                "volume_1h": fnum(vol.get("h1")),
                "volume_24h": fnum(vol.get("h24")),
                "change_1h": fnum(chg.get("h1")),
                "change_6h": fnum(chg.get("h6")),
                "change_24h": fnum(chg.get("h24")),
                "created_at": pa.get("pool_created_at"),
                "buys_24h": tx.get("buys"),
                "sells_24h": tx.get("sells"),
            })
        pools = [p for p in pools if p["reserve_usd"] is not None]
        pools.sort(key=lambda p: p["reserve_usd"], reverse=True)
        h["pool_count"] = len(pools)
        if pools:
            h["top_pool"] = pools[0]
            oldest = min((p["created_at"] for p in pools if p["created_at"]), default=None)
            h["oldest_pool_at"] = oldest
        h["enriched"] = True


# --------------------------------------------------------------------------
# SCORE — transparent risk factors (weights sum to 100)
# --------------------------------------------------------------------------

FACTOR_DEFS = [
    # key, label, weight, what it measures
    ("exit", "Exit feasibility", 35,
     "Position size vs top-pool liquidity — can you actually sell, and at what slippage?"),
    ("depth", "Liquidity depth", 15,
     "Absolute top-pool reserve; thin pools gap on small orders."),
    ("volatility", "Volatility", 20,
     "1h/24h price swings in the top pool."),
    ("concentration", "Wallet concentration", 15,
     "Share of total wallet value riding on this one token."),
    ("age", "Token age", 10,
     "Age of the oldest top pool; brand-new tokens die young."),
    ("safety", "Authority & score", 5,
     "Mint/freeze authority still live, and GeckoTerminal GT Score."),
]


def est_exit_slippage(position_usd, reserve_usd):
    """Rough AMM exit cost: selling V into a pool with total reserve R
    (both sides ~R/2) moves price by roughly V / (R/2 + V). An estimate,
    labelled as such everywhere it is shown."""
    if position_usd is None or not reserve_usd:
        return None
    return 100.0 * position_usd / (reserve_usd / 2.0 + position_usd)


def score_holding(h, total_value):
    """Return (score 0-100, factors list). Each factor carries its raw
    numbers so the report can show its work. Unavailable factors are
    excluded and the remaining weights renormalized."""
    pool = h.get("top_pool") or {}
    reserve = pool.get("reserve_usd")
    value = h["value_usd"]
    share = (100.0 * value / total_value) if total_value else None
    h["wallet_share_pct"] = share
    h["exit_ratio"] = (value / reserve) if reserve else None
    h["est_slippage_pct"] = est_exit_slippage(value, reserve)

    factors = {}

    # 1. Exit feasibility — the question that matters at 3am.
    if h["is_core"]:
        factors["exit"] = (0.0, "core asset — deep markets everywhere")
    elif reserve:
        s = log_scale_score(h["exit_ratio"],
                            [(0.0005, 0), (0.005, 25), (0.02, 50), (0.08, 75), (0.25, 100)])
        factors["exit"] = (s, f"position {fmt_usd(value)} = {100 * h['exit_ratio']:.1f}% of "
                              f"top pool {pool.get('name', '?')} ({fmt_usd(reserve)} reserve); "
                              f"est. exit slippage ~{h['est_slippage_pct']:.1f}%")
    else:
        factors["exit"] = (None, "no pool liquidity data returned")

    # 2. Liquidity depth (absolute)
    if h["is_core"]:
        factors["depth"] = (0.0, "core asset")
    elif reserve:
        s = 100.0 - log_scale_score(reserve,
                                    [(500, 0), (5_000, 30), (50_000, 55), (500_000, 80), (5_000_000, 100)])
        detail = f"top pool reserve {fmt_usd(reserve)}"
        if h.get("pool_count"):
            detail += f" ({h['pool_count']} pools tracked)"
        factors["depth"] = (s, detail)
    else:
        factors["depth"] = (None, "no pool liquidity data returned")

    # 3. Volatility
    chg1, chg24 = pool.get("change_1h"), pool.get("change_24h")
    if chg24 is None:
        chg24 = h.get("change_24h")
    if h["is_core"] and "SOL" in h["symbol"]:
        chg24 = h.get("change_24h")
    if chg1 is None and chg24 is None:
        factors["volatility"] = (None, "no price-change data returned")
    else:
        s24 = log_scale_score(abs(chg24 or 0), [(1, 0), (5, 20), (20, 45), (60, 70), (200, 100)])
        s1 = log_scale_score(abs(chg1 or 0), [(0.5, 0), (2, 20), (8, 50), (25, 80), (60, 100)])
        s = max(s24, s1) if chg1 is not None else s24
        if h["is_core"]:
            s = min(s, 25.0)
        factors["volatility"] = (s, f"1h {fmt_pct(chg1)} · 24h {fmt_pct(chg24)}")

    # 4. Concentration
    if share is None:
        factors["concentration"] = (None, "wallet total unknown")
    else:
        s = log_scale_score(share, [(0.5, 0), (2, 15), (8, 40), (20, 65), (40, 85), (70, 100)])
        factors["concentration"] = (s, f"{share:.1f}% of wallet value")

    # 5. Age
    days = age_days(h.get("oldest_pool_at") or pool.get("created_at"))
    h["age_days"] = days
    if h["is_core"]:
        factors["age"] = (0.0, "core asset")
    elif days is None:
        factors["age"] = (None, "pool creation date unavailable")
    else:
        s = 100.0 - log_scale_score(days, [(0.04, 0), (1, 25), (7, 50), (30, 72), (180, 92), (730, 100)])
        factors["age"] = (s, f"oldest top pool is {fmt_age(days)} old")

    # 6. Authority & GT score
    if h["is_core"]:
        factors["safety"] = (0.0, "core asset")
    elif not h.get("enriched"):
        factors["safety"] = (None, "token info unavailable")
    else:
        notes, s = [], 0.0
        if h.get("mint_authority"):
            notes.append("mint authority LIVE (supply can inflate)")
            s = max(s, 85.0)
        if h.get("freeze_authority"):
            notes.append("freeze authority LIVE (your tokens can be frozen)")
            s = max(s, 90.0)
        if not notes:
            notes.append("mint+freeze authority revoked")
        gt = h.get("gt_score")
        if gt is not None:
            notes.append(f"GT Score {gt:.0f}/100")
            s = max(s, clamp(100.0 - gt * 1.2))
        if h.get("holders_count"):
            notes.append(f"{h['holders_count']:,} holders")
        factors["safety"] = (s, "; ".join(notes))

    out, weighted, weight_sum = [], 0.0, 0.0
    for key, label, weight, _desc in FACTOR_DEFS:
        s, detail = factors[key]
        out.append({"key": key, "label": label, "weight": weight,
                    "score": None if s is None else round(clamp(s), 1),
                    "detail": detail})
        if s is not None:
            weighted += clamp(s) * weight
            weight_sum += weight
    score = round(weighted / weight_sum, 1) if weight_sum else None
    return score, out


# --------------------------------------------------------------------------
# DECIDE — decision + one-line numeric reason
# --------------------------------------------------------------------------

def decide(h, score, change):
    """change: dict from diff_vs_previous (may be empty on first run)."""
    if h["is_core"]:
        return "HOLD", f"core asset ({CORE_TOKENS.get(h['address'], h['symbol'])}); " \
                       f"{h.get('wallet_share_pct') or 0:.1f}% of wallet — no tail risk to manage."
    if score is None:
        return "WATCH", "insufficient data returned to score this position — verify manually."

    score = round(score)  # thresholds match the displayed integer score
    liq_drop = -(change.get("liquidity_pct") or 0)   # positive = liquidity drained
    price_move = change.get("price_pct")
    ratio = h.get("exit_ratio") or 0
    share = h.get("wallet_share_pct") or 0
    reserve = (h.get("top_pool") or {}).get("reserve_usd")

    # Hard triggers first — these override the blended score.
    if liq_drop >= 30:
        return "EXIT-ALERT", (f"pool liquidity drained {liq_drop:.0f}% since last check "
                              f"(now {fmt_usd(reserve)}); exit window is closing.")
    if price_move is not None and price_move <= -40:
        return "EXIT-ALERT", (f"price fell {abs(price_move):.0f}% since last check "
                              f"({fmt_price(h['price_usd'])} now) — momentum and liquidity rarely recover together.")
    if score >= 75:
        return "EXIT-ALERT", (f"risk {score:.0f}/100; position is {100 * ratio:.1f}% of top-pool "
                              f"liquidity (est. exit slippage ~{h.get('est_slippage_pct') or 0:.0f}%) — "
                              f"getting out later will cost more than getting out now.")
    if liq_drop >= 15:
        return "TRIM-ALERT", (f"pool liquidity down {liq_drop:.0f}% since last check "
                              f"(now {fmt_usd(reserve)}); trim while the exit is still cheap "
                              f"(est. slippage ~{h.get('est_slippage_pct') or 0:.1f}%).")
    if score >= 55:
        return "TRIM-ALERT", (f"risk {score:.0f}/100 with {share:.0f}% of the wallet in it; "
                              f"position = {100 * ratio:.1f}% of top-pool liquidity — "
                              f"take some off while you still can.")
    if score >= 45 and share >= 25:
        return "TRIM-ALERT", (f"risk {score:.0f}/100 and {share:.0f}% wallet concentration — "
                              f"one bad hour here decides the whole portfolio.")
    if score >= 35:
        if h.get("exit_ratio") is None:
            return "WATCH", (f"risk {score:.0f}/100 and pool liquidity data unavailable — "
                             f"cannot verify the exit; treat as guilty until proven liquid.")
        return "WATCH", (f"risk {score:.0f}/100; exit is still feasible "
                         f"(est. slippage ~{h.get('est_slippage_pct') or 0:.1f}%) but the tail can turn fast.")
    if price_move is not None and abs(price_move) >= 20:
        return "WATCH", f"price moved {fmt_pct(price_move)} since last check; risk {score:.0f}/100."
    if h.get("exit_ratio") is None:
        return "HOLD", (f"risk {score:.0f}/100 from available factors, but pool liquidity data "
                        f"was unavailable — exit feasibility unknown, position is small "
                        f"({share:.1f}% of wallet).")
    return "HOLD", (f"risk {score:.0f}/100; position is {100 * ratio:.2f}% of top-pool liquidity, "
                    f"exit stays cheap (est. slippage ~{h.get('est_slippage_pct') or 0:.1f}%).")


# --------------------------------------------------------------------------
# REMEMBER — decision log + change detection
# --------------------------------------------------------------------------

def load_previous(wallet):
    if not LOG_PATH.exists():
        return None
    prev = None
    try:
        for line in LOG_PATH.read_text().splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            if entry.get("wallet") == wallet:
                prev = entry
    except OSError:
        return None
    return prev


def diff_vs_previous(h, prev):
    """Per-holding change since the previous run of the same wallet."""
    if not prev:
        return {}
    old = {x["address"]: x for x in prev.get("holdings", [])}
    o = old.get(h["address"])
    if not o:
        return {"new_position": True}
    change = {"prev_decision": o.get("decision"), "prev_score": o.get("score")}
    if o.get("price_usd") and h.get("price_usd"):
        change["price_pct"] = 100.0 * (h["price_usd"] / o["price_usd"] - 1)
    new_res = (h.get("top_pool") or {}).get("reserve_usd")
    if o.get("reserve_usd") and new_res:
        change["liquidity_pct"] = 100.0 * (new_res / o["reserve_usd"] - 1)
    if o.get("value_usd") is not None:
        change["value_delta_usd"] = h["value_usd"] - o["value_usd"]
    return change


def append_log(state):
    STATE_DIR.mkdir(exist_ok=True)
    entry = {
        "ts": state["fetched_at"],
        "wallet": state["wallet"],
        "total_value": round(state["total_value"], 2),
        "holdings": [{
            "address": h["address"], "symbol": h["symbol"],
            "value_usd": round(h["value_usd"], 2),
            "price_usd": h["price_usd"],
            "reserve_usd": (h.get("top_pool") or {}).get("reserve_usd"),
            "score": h.get("score"), "decision": h.get("decision"),
        } for h in state["holdings"]],
    }
    with LOG_PATH.open("a") as f:
        f.write(json.dumps(entry) + "\n")
    return entry


def load_log(wallet=None, limit=10):
    if not LOG_PATH.exists():
        return []
    out = []
    try:
        for line in LOG_PATH.read_text().splitlines():
            if not line.strip():
                continue
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if wallet is None or e.get("wallet") == wallet:
                out.append(e)
    except OSError:
        return []
    return out[-limit:]


# --------------------------------------------------------------------------
# Portfolio summary
# --------------------------------------------------------------------------

def summarize(state):
    holdings = state["holdings"]
    total = state["total_value"]
    tail = [h for h in holdings if not h["is_core"]]
    high = [h for h in tail if (h.get("score") or 0) >= 55]
    exit_risk = max(tail, key=lambda h: h.get("exit_ratio") or 0, default=None)
    counts = {d: 0 for d in DECISIONS}
    for h in holdings:
        counts[h.get("decision", "HOLD")] += 1
    return {
        "total_value": total,
        "tail_value": sum(h["value_usd"] for h in tail),
        "tail_pct": 100.0 * sum(h["value_usd"] for h in tail) / total if total else 0,
        "high_risk_value": sum(h["value_usd"] for h in high),
        "high_risk_pct": 100.0 * sum(h["value_usd"] for h in high) / total if total else 0,
        "biggest_exit_risk": exit_risk,
        "counts": counts,
        "alerts": [h for h in holdings if h.get("decision") in ("TRIM-ALERT", "EXIT-ALERT")],
    }


def run_agent(client, wallet, min_value=10.0, top_n=10, write_log=True):
    """One full observe -> score -> decide -> remember cycle."""
    state = observe(client, wallet, min_value=min_value, top_n=top_n)
    prev = load_previous(wallet)
    state["previous_ts"] = prev.get("ts") if prev else None
    for h in state["holdings"]:
        h["score"], h["factors"] = score_holding(h, state["total_value"])
        h["change"] = diff_vs_previous(h, prev)
        h["decision"], h["reason"] = decide(h, h["score"], h["change"])
        prev_dec = h["change"].get("prev_decision")
        h["escalated"] = bool(prev_dec and DECISION_RANK[h["decision"]] > DECISION_RANK[prev_dec])
    state["summary"] = summarize(state)
    state["api_calls"] = client.calls
    state["cache_hits"] = client.cache_hits
    if write_log and state["holdings"]:
        append_log(state)
    return state


# --------------------------------------------------------------------------
# REPORT — CLI
# --------------------------------------------------------------------------

class Palette:
    def __init__(self, enabled=True):
        self.enabled = enabled

    def c(self, code, text):
        return f"\033[{code}m{text}\033[0m" if self.enabled else text

    def bold(self, t): return self.c("1", t)
    def dim(self, t): return self.c("2", t)
    def green(self, t): return self.c("32", t)
    def yellow(self, t): return self.c("33", t)
    def orange(self, t): return self.c("38;5;208", t)
    def red(self, t): return self.c("31;1", t)
    def cyan(self, t): return self.c("36", t)


DECISION_COLOR = {"HOLD": "green", "WATCH": "yellow",
                  "TRIM-ALERT": "orange", "EXIT-ALERT": "red"}


def risk_band(score):
    if score is None:
        return "unknown"
    if score < 35:
        return "low"
    if score < 55:
        return "elevated"
    if score < 75:
        return "high"
    return "critical"


def change_line(h):
    ch = h.get("change") or {}
    bits = []
    if ch.get("new_position"):
        bits.append("new position since last check")
    if ch.get("price_pct") is not None and abs(ch["price_pct"]) >= 0.1:
        bits.append(f"price {fmt_pct(ch['price_pct'])} since last check")
    if ch.get("liquidity_pct") is not None and abs(ch["liquidity_pct"]) >= 0.1:
        bits.append(f"pool liquidity {fmt_pct(ch['liquidity_pct'])} since last check")
    if ch.get("prev_decision") and ch["prev_decision"] != h["decision"]:
        arrow = "ESCALATED" if h.get("escalated") else "de-escalated"
        bits.append(f"{arrow} {ch['prev_decision']} -> {h['decision']}")
    return "; ".join(bits)


def render_cli(state, label=None, color=True):
    p = Palette(color and sys.stdout.isatty())
    s = state["summary"]
    out = []
    out.append(p.bold("=" * 72))
    out.append(p.bold("  TailWatch — Solana long-tail sentinel agent"))
    out.append(f"  Wallet {state['wallet']}" + (f"  ({label})" if label else ""))
    out.append(f"  Run {state['fetched_at'][:19].replace('T', ' ')} UTC"
               + (f"   ·   previous check {state['previous_ts'][:19].replace('T', ' ')} UTC"
                  if state.get("previous_ts") else "   ·   first check (no memory yet)"))
    out.append(p.bold("=" * 72))
    out.append("")
    out.append(p.bold("PORTFOLIO"))
    out.append(f"  Total value        {fmt_usd(s['total_value'])}"
               f"   across {len(state['holdings'])} scored positions"
               f" (+{state['dust_count']} dust worth {fmt_usd(state['dust_value'])})")
    out.append(f"  Long-tail exposure {fmt_usd(s['tail_value'])}  ({s['tail_pct']:.1f}% of wallet)")
    out.append(f"  High-risk tail     {fmt_usd(s['high_risk_value'])}  ({s['high_risk_pct']:.1f}% of wallet, risk >= 55)")
    ber = s["biggest_exit_risk"]
    if ber and ber.get("exit_ratio"):
        out.append(f"  Biggest exit risk  {ber['symbol']} — position is {100 * ber['exit_ratio']:.1f}% of its "
                   f"top pool; est. exit slippage ~{ber.get('est_slippage_pct') or 0:.1f}%")
    counts = " · ".join(f"{d} {s['counts'][d]}" for d in DECISIONS if s["counts"][d])
    out.append(f"  Decisions          {counts or 'none'}")
    if state["unvalued_count"]:
        out.append(p.dim(f"  ({state['unvalued_count']} holdings could not be valued by the API "
                         f"— look-alike/unpriced tokens, excluded from totals)"))
    if state.get("api_total_holdings") and state["api_total_holdings"] > state["returned_holdings"]:
        out.append(p.dim(f"  (wallet holds {state['api_total_holdings']} tokens in total; "
                         f"API returns the top {state['returned_holdings']} by value — "
                         f"totals above cover those)"))
    out.append("")

    for h in state["holdings"]:
        color_fn = getattr(p, DECISION_COLOR[h["decision"]])
        badge = color_fn(f"[{h['decision']}]")
        score_txt = "risk n/a" if h["score"] is None else f"risk {h['score']:.0f}/100 ({risk_band(h['score'])})"
        out.append(f"{badge} {p.bold(h['symbol'])}  {fmt_usd(h['value_usd'])}"
                   f"  ·  {h.get('wallet_share_pct') or 0:.1f}% of wallet"
                   f"  ·  {fmt_price(h['price_usd'])}  ·  24h {fmt_pct(h.get('change_24h'))}"
                   f"  ·  {score_txt}")
        out.append(f"    {h['name']}  {p.dim(short_addr(h['address']))}"
                   f"  balance {fmt_num(h['balance'])}")
        for f in h["factors"]:
            fs = "  n/a" if f["score"] is None else f"{f['score']:5.0f}"
            bar = ""
            if f["score"] is not None:
                filled = int(f["score"] / 10)
                bar = "█" * filled + "░" * (10 - filled)
            out.append(p.dim(f"      {f['label']:<22} {fs} {bar}  {f['detail']}"))
        out.append(f"    -> {h['reason']}")
        cl = change_line(h)
        if cl:
            out.append(p.cyan(f"    Δ {cl}"))
        out.append("")

    if state["trending"]:
        out.append(p.bold("MARKET CONTEXT — trending Solana pools"))
        for t in state["trending"]:
            out.append(f"  {t['name']:<28} reserve {fmt_usd(t['reserve_usd']):>10}"
                       f"  vol24h {fmt_usd(t['volume_24h']):>10}  24h {fmt_pct(t['change_24h'])}")
        out.append("")

    for err in state["errors"]:
        out.append(p.yellow(f"  ! {err}"))
    out.append(p.dim(f"API calls this run: {state['api_calls']} "
                     f"(+{state['cache_hits']} served from local cache)"))
    out.append(p.dim(f"{CREDIT}. {DISCLAIMER}"))
    return "\n".join(out)


# --------------------------------------------------------------------------
# REPORT — web dashboard (single HTML page, dark theme)
# --------------------------------------------------------------------------

DECISION_HEX = {"HOLD": "#2ecc71", "WATCH": "#f1c40f",
                "TRIM-ALERT": "#e67e22", "EXIT-ALERT": "#e74c3c"}


def esc(v):
    return html.escape(str(v if v is not None else ""))


def risk_hex(score):
    if score is None:
        return "#7f8c8d"
    if score < 35:
        return "#2ecc71"
    if score < 55:
        return "#f1c40f"
    if score < 75:
        return "#e67e22"
    return "#e74c3c"


def render_dashboard(state, label=None):
    s = state["summary"]
    log = load_log(state["wallet"], limit=12)
    cards = []
    for h in state["holdings"]:
        dc = DECISION_HEX[h["decision"]]
        rc = risk_hex(h["score"])
        score_txt = "n/a" if h["score"] is None else f"{h['score']:.0f}"
        img = (f'<img class="logo" src="{esc(h["image_url"])}" alt="" '
               f'onerror="this.style.display=\'none\'">') if h.get("image_url") else ""
        factor_rows = []
        for f in h["factors"]:
            if f["score"] is None:
                bar = '<div class="bar"><div class="fill na" style="width:0%"></div></div>'
                fs = "n/a"
            else:
                bar = (f'<div class="bar"><div class="fill" style="width:{f["score"]:.0f}%;'
                       f'background:{risk_hex(f["score"])}"></div></div>')
                fs = f"{f['score']:.0f}"
            factor_rows.append(
                f'<tr><td class="flabel">{esc(f["label"])} <span class="dim">w{f["weight"]}</span></td>'
                f'<td class="fbar">{bar}</td><td class="fscore">{fs}</td>'
                f'<td class="fdetail">{esc(f["detail"])}</td></tr>')
        cl = change_line(h)
        change_html = f'<div class="change">Δ {esc(cl)}</div>' if cl else ""
        cards.append(f"""
        <section class="card" style="border-left:4px solid {dc}">
          <header>
            {img}
            <div class="title">
              <h3>{esc(h['symbol'])} <span class="dim">{esc(h['name'])}</span></h3>
              <div class="sub">{esc(short_addr(h['address']))} · balance {esc(fmt_num(h['balance']))}</div>
            </div>
            <div class="nums">
              <div class="value">{esc(fmt_usd(h['value_usd']))}</div>
              <div class="sub">{h.get('wallet_share_pct') or 0:.1f}% of wallet · {esc(fmt_price(h['price_usd']))} · 24h {esc(fmt_pct(h.get('change_24h')))}</div>
            </div>
            <div class="badge" style="background:{dc}">{esc(h['decision'])}</div>
            <div class="risk"><span style="color:{rc}">{score_txt}</span><small>/100 risk</small></div>
          </header>
          <p class="reason">{esc(h['reason'])}</p>
          {change_html}
          <details><summary>Why this score? (every factor, raw numbers)</summary>
            <table class="factors">{''.join(factor_rows)}</table>
          </details>
        </section>""")

    timeline = []
    for e in reversed(log):
        dec = {}
        for x in e.get("holdings", []):
            dec[x.get("decision")] = dec.get(x.get("decision"), 0) + 1
        dec_txt = " · ".join(f"{d} {dec[d]}" for d in DECISIONS if dec.get(d))
        timeline.append(f'<li><span class="dim">{esc(e["ts"][:19].replace("T", " "))} UTC</span>'
                        f' — total {esc(fmt_usd(e.get("total_value")))} — {esc(dec_txt)}</li>')
    if not timeline:
        timeline.append('<li class="dim">No previous runs logged yet.</li>')

    trending_rows = "".join(
        f'<tr><td>{esc(t["name"])}</td><td>{esc(fmt_usd(t["reserve_usd"]))}</td>'
        f'<td>{esc(fmt_usd(t["volume_24h"]))}</td><td>{esc(fmt_pct(t["change_24h"]))}</td></tr>'
        for t in state["trending"])
    errors_html = "".join(f'<div class="err">! {esc(e)}</div>' for e in state["errors"])
    ber = s["biggest_exit_risk"]
    ber_html = ""
    if ber and ber.get("exit_ratio"):
        ber_html = (f'<div class="stat"><label>Biggest exit risk</label>'
                    f'<strong>{esc(ber["symbol"])}</strong>'
                    f'<span>{100 * ber["exit_ratio"]:.1f}% of top pool · est. slippage '
                    f'~{ber.get("est_slippage_pct") or 0:.1f}%</span></div>')

    label_html = f" · {esc(label)}" if label else ""
    holdings_note = ""
    if state.get("api_total_holdings") and state["api_total_holdings"] > state["returned_holdings"]:
        holdings_note = (f"<br>wallet holds {state['api_total_holdings']} tokens; "
                         f"top {state['returned_holdings']} by value shown")
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>TailWatch — Solana long-tail sentinel</title>
<style>
  body {{ background:#0d1117; color:#e6edf3; font-family:-apple-system,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;
         margin:0; padding:24px; max-width:980px; margin-inline:auto; }}
  h1 {{ margin:0 0 4px; font-size:28px; }} h1 .eye {{ color:#2ecc71; }}
  .dim {{ color:#8b949e; }} .sub {{ color:#8b949e; font-size:13px; }}
  .credit {{ color:#2ecc71; font-weight:600; }}
  .stats {{ display:flex; gap:12px; flex-wrap:wrap; margin:18px 0; }}
  .stat {{ background:#161b22; border:1px solid #30363d; border-radius:10px; padding:12px 16px; min-width:160px; }}
  .stat label {{ display:block; color:#8b949e; font-size:12px; text-transform:uppercase; letter-spacing:.05em; }}
  .stat strong {{ font-size:22px; display:block; margin:2px 0; }}
  .stat span {{ color:#8b949e; font-size:13px; }}
  .card {{ background:#161b22; border:1px solid #30363d; border-radius:10px; padding:16px; margin:12px 0; }}
  .card header {{ display:flex; align-items:center; gap:14px; flex-wrap:wrap; }}
  .logo {{ width:36px; height:36px; border-radius:50%; }}
  .title {{ flex:1; min-width:180px; }} .title h3 {{ margin:0; font-size:19px; }}
  .nums {{ text-align:right; }} .value {{ font-size:20px; font-weight:700; }}
  .badge {{ color:#0d1117; font-weight:800; padding:5px 12px; border-radius:999px; font-size:13px; }}
  .risk {{ text-align:center; min-width:64px; }} .risk span {{ font-size:26px; font-weight:800; }}
  .risk small {{ display:block; color:#8b949e; }}
  .reason {{ margin:10px 0 4px; line-height:1.45; }}
  .change {{ color:#58a6ff; font-size:14px; margin:4px 0; }}
  details {{ margin-top:8px; }} summary {{ cursor:pointer; color:#58a6ff; font-size:14px; }}
  table.factors {{ width:100%; border-collapse:collapse; margin-top:8px; font-size:13px; }}
  table.factors td {{ padding:5px 8px; border-top:1px solid #21262d; vertical-align:middle; }}
  .flabel {{ width:170px; }} .fbar {{ width:130px; }} .fscore {{ width:36px; text-align:right; font-weight:700; }}
  .fdetail {{ color:#c9d1d9; }}
  .bar {{ background:#21262d; border-radius:4px; height:10px; overflow:hidden; }}
  .fill {{ height:100%; }} .fill.na {{ background:transparent; }}
  table.trend {{ width:100%; border-collapse:collapse; font-size:14px; }}
  table.trend td, table.trend th {{ padding:6px 8px; border-top:1px solid #21262d; text-align:left; }}
  .err {{ color:#f1c40f; margin:6px 0; }}
  footer {{ margin-top:28px; color:#8b949e; font-size:13px; line-height:1.5; }}
  ul.timeline {{ line-height:1.7; font-size:14px; }}
</style></head><body>
<h1><span class="eye">◉</span> TailWatch</h1>
<div class="sub">Solana long-tail sentinel agent · wallet {esc(state['wallet'])}{label_html}</div>
<div class="sub">Run {esc(state['fetched_at'][:19].replace('T', ' '))} UTC · <span class="credit">{CREDIT}</span></div>

<div class="stats">
  <div class="stat"><label>Total value</label><strong>{esc(fmt_usd(s['total_value']))}</strong>
    <span>{len(state['holdings'])} scored + {state['dust_count']} dust ({esc(fmt_usd(state['dust_value']))}){holdings_note}</span></div>
  <div class="stat"><label>Long-tail exposure</label><strong>{s['tail_pct']:.1f}%</strong>
    <span>{esc(fmt_usd(s['tail_value']))} outside SOL/stables</span></div>
  <div class="stat"><label>High-risk tail</label><strong>{s['high_risk_pct']:.1f}%</strong>
    <span>{esc(fmt_usd(s['high_risk_value']))} at risk ≥ 55</span></div>
  {ber_html}
</div>
{errors_html}
{''.join(cards)}

<h2>Market context — trending Solana pools</h2>
<table class="trend"><tr><th>Pool</th><th>Reserve</th><th>Volume 24h</th><th>24h</th></tr>
{trending_rows}</table>

<h2>Decision log (agent memory)</h2>
<ul class="timeline">{''.join(timeline)}</ul>

<footer>
  <span class="credit">{CREDIT}</span> · API calls this run: {state['api_calls']}
  (+{state['cache_hits']} from local cache).<br>
  {DISCLAIMER} Exit slippage is an AMM estimate, not a quote.
</footer>
</body></html>"""


# --------------------------------------------------------------------------
# Serve / watch / CLI entry
# --------------------------------------------------------------------------

def serve(client, wallet, label, port, min_value, top_n):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # keep terminal clean
            pass

        def do_GET(self):
            if self.path.startswith("/api/state"):
                state = run_agent(client, wallet, min_value, top_n)
                body = json.dumps(state, default=str).encode()
                ctype = "application/json"
            elif self.path in ("/", "/index.html"):
                state = run_agent(client, wallet, min_value, top_n)
                body = render_dashboard(state, label).encode()
                ctype = "text/html; charset=utf-8"
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"TailWatch dashboard: http://127.0.0.1:{port}/  (Ctrl-C to stop)")
    print(f"Watching wallet {wallet}" + (f" ({label})" if label else ""))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


def watch(client, wallet, label, minutes, min_value, top_n):
    print(f"TailWatch watching {wallet} every {minutes:g} min — printing changes/alerts only. Ctrl-C to stop.")
    first = True
    while True:
        state = run_agent(client, wallet, min_value, top_n)
        if first:
            print(render_cli(state, label))
            first = False
        else:
            lines = []
            for h in state["holdings"]:
                cl = change_line(h)
                if h["decision"] in ("TRIM-ALERT", "EXIT-ALERT") or h.get("escalated") or cl:
                    lines.append(f"[{h['decision']}] {h['symbol']} {fmt_usd(h['value_usd'])}"
                                 f" risk {h['score'] if h['score'] is not None else 'n/a'}"
                                 + (f" — {cl}" if cl else ""))
                    lines.append(f"    {h['reason']}")
            stamp = datetime.now(timezone.utc).strftime("%H:%M:%S UTC")
            if lines:
                print(f"\n--- {stamp} ---")
                print("\n".join(lines))
            else:
                print(f"[{stamp}] no changes, no alerts. Total {fmt_usd(state['summary']['total_value'])}.")
        try:
            time.sleep(minutes * 60)
        except KeyboardInterrupt:
            print("\nStopped.")
            return


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="agent.py",
        description="TailWatch — Solana long-tail sentinel agent (Data by Coingecko API).")
    ap.add_argument("--wallet", help="Solana wallet address to watch")
    ap.add_argument("--demo", action="store_true",
                    help=f"use the public demo wallet ({DEMO_WALLET})")
    ap.add_argument("--serve", action="store_true", help="serve the web dashboard on localhost")
    ap.add_argument("--port", type=int, default=8765, help="dashboard port (default 8765)")
    ap.add_argument("--watch", type=float, metavar="MINUTES",
                    help="loop mode: re-check every N minutes, print changes/alerts only")
    ap.add_argument("--html", metavar="FILE", help="also write the dashboard HTML to FILE")
    ap.add_argument("--min-value", type=float, default=10.0,
                    help="ignore positions below this USD value (default 10)")
    ap.add_argument("--top", type=int, default=10,
                    help="score at most this many positions (default 10)")
    ap.add_argument("--no-cache", action="store_true", help="bypass the local response cache")
    ap.add_argument("--no-color", action="store_true", help="disable ANSI colors")
    args = ap.parse_args(argv)

    wallet = DEMO_WALLET if args.demo else args.wallet
    label = DEMO_LABEL if args.demo else None
    if not wallet:
        ap.error("give --wallet <SOLANA_ADDRESS> or --demo")
    if not BASE58_RE.match(wallet):
        ap.error(f"'{wallet}' does not look like a Solana address (base58, 32-44 chars)")

    key = load_api_key()
    if not key:
        print("No COINGECKO_API_KEY found. Copy .env.example to .env and add your key:\n"
              "  cp .env.example .env   # then edit .env", file=sys.stderr)
        return 2

    client = CoinGeckoClient(key, use_cache=not args.no_cache)
    try:
        if args.serve:
            serve(client, wallet, label, args.port, args.min_value, args.top)
            return 0
        if args.watch:
            watch(client, wallet, label, args.watch, args.min_value, args.top)
            return 0
        state = run_agent(client, wallet, args.min_value, args.top)
        print(render_cli(state, label, color=not args.no_color))
        if args.html:
            Path(args.html).write_text(render_dashboard(state, label))
            print(f"\nDashboard written to {args.html}")
        return 0 if state["holdings"] else 1
    except KeyboardInterrupt:
        print("\nStopped.")
        return 0


if __name__ == "__main__":
    sys.exit(main())
