"""Market data sources for the AMZN covered call monitor.

Tradier (real-time quotes and chains, hourly ORATS greeks) is used when
TRADIER_TOKEN is set; Yahoo Finance (~15 min delayed, no greeks) is the fallback,
both when no token is set and per call whenever a Tradier request fails.

Every source returns the same shapes:
  quote()         -> dict  (see _QUOTE_KEYS)
  expirations()   -> list of "YYYY-MM-DD"
  calls(expiry)   -> pandas DataFrame with columns CHAIN_COLUMNS
                     (iv is a fraction, e.g. 0.36; greeks are per share)
"""
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd

SYMBOL        = "AMZN"
ET            = ZoneInfo("America/New_York")
CACHE_TTL_SEC = 60   # reuse chains within a run (roll and new-leg expiries overlap)
TRADIER_BASE  = os.environ.get("TRADIER_BASE_URL", "https://api.tradier.com/v1")

CHAIN_COLUMNS = [
    "symbol", "strike", "bid", "ask", "last", "volume", "open_interest",
    "iv", "delta", "gamma", "theta", "vega", "greeks_as_of",
]
_QUOTE_KEYS = [
    "last", "bid", "ask", "prev_close", "change", "change_pct", "open", "high",
    "low", "volume", "avg_volume", "week_52_high", "week_52_low", "quote_time_et",
]


def occ_symbol(expiry, strike, right="C", root=SYMBOL):
    """Standard OCC option symbol, e.g. AMZN270115C00280000."""
    yymmdd = datetime.strptime(expiry, "%Y-%m-%d").strftime("%y%m%d")
    return f"{root}{yymmdd}{right}{int(round(float(strike) * 1000)):08d}"


def _num(v):
    try:
        return None if v is None or pd.isna(v) else float(v)
    except (TypeError, ValueError):
        return None


class _Cache:
    def __init__(self):
        self._d = {}

    def get(self, key, fn):
        hit = self._d.get(key)
        if hit and time.monotonic() - hit[0] < CACHE_TTL_SEC:
            return hit[1]
        val = fn()
        self._d[key] = (time.monotonic(), val)
        return val


# ── TRADIER ───────────────────────────────────────────────────────────────
class TradierSource:
    name     = "tradier"
    realtime = True
    label    = "Tradier real-time"

    def __init__(self, token):
        self._token = token
        self._cache = _Cache()

    def _get(self, path, **params):
        url = f"{TRADIER_BASE}{path}?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(url, headers={
            "Authorization": f"Bearer {self._token}",
            "Accept":        "application/json",
        })
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                body = r.read().decode()
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:200]
            raise RuntimeError(f"Tradier {path} HTTP {e.code}: {detail}") from None
        if "Quota Violation" in body:   # Tradier signals rate limiting with a 400 + text body
            raise RuntimeError(f"Tradier {path}: rate limited")
        return json.loads(body)

    def quote(self):
        def fetch():
            q = self._get("/markets/quotes", symbols=SYMBOL)["quotes"]["quote"]
            ts = q.get("trade_date")
            return {
                "last":          _num(q.get("last")),
                "bid":           _num(q.get("bid")),
                "ask":           _num(q.get("ask")),
                "prev_close":    _num(q.get("prevclose")),
                "change":        _num(q.get("change")),
                "change_pct":    _num(q.get("change_percentage")),
                "open":          _num(q.get("open")),
                "high":          _num(q.get("high")),
                "low":           _num(q.get("low")),
                "volume":        q.get("volume"),
                "avg_volume":    q.get("average_volume"),
                "week_52_high":  _num(q.get("week_52_high")),
                "week_52_low":   _num(q.get("week_52_low")),
                "quote_time_et": (datetime.fromtimestamp(ts / 1000, ET).strftime("%Y-%m-%d %H:%M ET")
                                  if ts else None),
            }
        return self._cache.get("quote", fetch)

    def expirations(self):
        def fetch():
            dates = (self._get("/markets/options/expirations", symbol=SYMBOL)
                     .get("expirations") or {}).get("date") or []
            return [dates] if isinstance(dates, str) else list(dates)
        return self._cache.get("expirations", fetch)

    def calls(self, expiry):
        def fetch():
            opts = (self._get("/markets/options/chains", symbol=SYMBOL,
                              expiration=expiry, greeks="true")
                    .get("options") or {}).get("option") or []
            if isinstance(opts, dict):
                opts = [opts]
            rows = []
            for o in opts:
                if o.get("option_type") != "call":
                    continue
                g = o.get("greeks") or {}
                rows.append({
                    "symbol":        o.get("symbol"),
                    "strike":        _num(o.get("strike")),
                    "bid":           _num(o.get("bid")) or 0.0,
                    "ask":           _num(o.get("ask")) or 0.0,
                    "last":          _num(o.get("last")),
                    "volume":        o.get("volume") or 0,
                    "open_interest": o.get("open_interest") or 0,
                    "iv":            _num(g.get("mid_iv")),
                    "delta":         _num(g.get("delta")),
                    "gamma":         _num(g.get("gamma")),
                    "theta":         _num(g.get("theta")),
                    "vega":          _num(g.get("vega")),
                    "greeks_as_of":  g.get("updated_at"),
                })
            if not rows:
                raise RuntimeError(f"Tradier returned no calls for {expiry}")
            return pd.DataFrame(rows, columns=CHAIN_COLUMNS).sort_values("strike").reset_index(drop=True)
        return self._cache.get(("calls", expiry), fetch)


# ── YAHOO FINANCE ─────────────────────────────────────────────────────────
class YahooSource:
    name     = "yahoo"
    realtime = False
    label    = "Yahoo ~15 min delayed"

    def __init__(self):
        import yfinance as yf
        self._t     = yf.Ticker(SYMBOL)
        self._cache = _Cache()

    def quote(self):
        def fetch():
            info  = self._t.fast_info
            hist  = self._t.history(period="2d")
            last  = round(float(info.last_price), 2)
            prev  = round(float(hist["Close"].iloc[-2]), 2) if len(hist) >= 2 else last
            q = dict.fromkeys(_QUOTE_KEYS)
            q.update({
                "last": last, "prev_close": prev,
                "change": round(last - prev, 2),
                "change_pct": round((last - prev) / prev * 100, 2) if prev else 0.0,
            })
            return q
        return self._cache.get("quote", fetch)

    def expirations(self):
        return self._cache.get("expirations", lambda: list(self._t.options))

    def calls(self, expiry):
        def fetch():
            c = self._t.option_chain(expiry).calls
            df = pd.DataFrame({
                "symbol":        c["contractSymbol"],
                "strike":        c["strike"].astype(float),
                "bid":           c["bid"].fillna(0.0),
                "ask":           c["ask"].fillna(0.0),
                "last":          c["lastPrice"],
                "volume":        c["volume"].fillna(0),
                "open_interest": c["openInterest"].fillna(0),
                "iv":            c["impliedVolatility"],
            })
            for col in ("delta", "gamma", "theta", "vega", "greeks_as_of"):
                df[col] = None
            return df[CHAIN_COLUMNS]
        return self._cache.get(("calls", expiry), fetch)


# ── FALLBACK WRAPPER ──────────────────────────────────────────────────────
class MarketData:
    """Tries Tradier first (if configured) and falls back to Yahoo per call.
    `used` records which sources actually served data in this process."""

    def __init__(self):
        token          = os.environ.get("TRADIER_TOKEN", "").strip()
        self._primary  = TradierSource(token) if token else None
        self._fallback = None
        self.used      = set()
        if not token:
            print("[DATA] TRADIER_TOKEN not set — using Yahoo Finance (delayed)", flush=True)

    def _yahoo(self):
        if self._fallback is None:
            self._fallback = YahooSource()
        return self._fallback

    def _call(self, method, *args):
        if self._primary is not None:
            try:
                val = getattr(self._primary, method)(*args)
                self.used.add(self._primary.name)
                return val
            except Exception as e:
                print(f"[DATA] Tradier {method}{args} failed, falling back to Yahoo: {e}", flush=True)
        val = getattr(self._yahoo(), method)(*args)
        self.used.add("yahoo")
        return val

    def quote(self):
        return self._call("quote")

    def expirations(self):
        return self._call("expirations")

    def calls(self, expiry):
        return self._call("calls", expiry)

    @property
    def source_name(self):
        if not self.used:
            return "tradier" if self._primary else "yahoo"
        if len(self.used) == 1:
            return next(iter(self.used))
        return "mixed"

    @property
    def realtime(self):
        return self.source_name == "tradier"

    @property
    def label(self):
        return {"tradier": TradierSource.label, "yahoo": YahooSource.label}.get(
            self.source_name, "Tradier real-time, partly Yahoo delayed")


_instance = None


def get_source():
    global _instance
    if _instance is None:
        _instance = MarketData()
    return _instance
