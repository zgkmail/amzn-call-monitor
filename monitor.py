"""
AMZN Covered Call Monitor
Checks alert conditions and sends Gmail notifications.
Runs via GitHub Actions on a schedule during market hours.
"""

import json
import os
import smtplib
import sys
from datetime import datetime, date, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")

def _now_et():
    return datetime.now(ET)

import pandas as pd

from market_data import get_source, occ_symbol

# ── CONFIG ────────────────────────────────────────────────────────────────
GMAIL_TO      = "zgkmail@gmail.com"
GMAIL_FROM    = os.environ.get("GMAIL_FROM")      # set in GitHub Secrets
GMAIL_PASS    = os.environ.get("GMAIL_APP_PASS")  # set in GitHub Secrets
POSITIONS_FILE = "positions.json"

# Alert thresholds
ASSIGNMENT_ZONE_PCT = 2.0   # alert if strike is within 2% of spot
WARN_ZONE_PCT       = 4.0   # warning if strike is within 4% of spot
ROLL_DTE_TRIGGER    = 21    # alert when days-to-expiry <= this
LOSS_MULTIPLE       = 2.0   # alert if current option ask >= X times premium sold
BUY_BACK_PCT        = 50.0  # alert when call has lost this % of value (profit lock-in)
DROP_ALERT_PCT      = 5.0   # alert if AMZN drops this % in one day
EARNINGS_DATE       = date(2027, 2, 4)   # Q4 2026 report, after close
EARNINGS_QUARTER    = "Q4"
EARNINGS_CONFIRMED  = False  # estimate (Amazon reports Q4 on the first Thu of Feb); set True once IR announces it
EARNINGS_LABEL      = EARNINGS_DATE.strftime("%b ") + str(EARNINGS_DATE.day) + ("" if EARNINGS_CONFIRMED else " (est.)")
EARNINGS_WARN_DAYS  = 14    # start warning this many days before earnings
MAX_LEGS            = 3     # recommend a new leg when fewer than this are open
RECOMMEND_MIN_DTE   = 28    # min DTE for the recommended leg
RECOMMEND_MAX_DTE   = 70    # max DTE for the recommended leg

# Chain snapshot (for AI analysis)
ANALYSIS_MIN_DTE    = 14    # earliest expiry to include in chain snapshot
ANALYSIS_MAX_DTE    = 130   # latest expiry to include in chain snapshot
ANALYSIS_MAX_EXP    = 4     # number of expiries to fetch
ANALYSIS_MIN_OTM    = 0.02  # 2% OTM lower bound
ANALYSIS_MAX_OTM    = 0.25  # 25% OTM upper bound

# New-leg candidates (written to option_prices.json for the morning brief)
NEW_LEG_MIN_DTE     = 45    # ladder rule: 45–60 DTE when written
NEW_LEG_MAX_DTE     = 60
NEW_LEG_MAX_EXP     = 3     # at most this many expiries
NEW_LEG_FALLBACK_DTE = (30, 100)  # if the window has no listed expiry, take the nearest ones in this range
NEW_LEG_MIN_OTM     = 0.03  # 3% OTM lower bound
NEW_LEG_MAX_OTM     = 0.20  # 20% OTM upper bound
NEW_LEG_STRIKE_STEP = 5     # only $5 strikes, to keep the list short
PREMIUM_FLOOR_PCT   = 2.0   # rule: premium ≥ ~2% of spot for ~60 DTE

# ── DATA LOGGING ──────────────────────────────────────────────────────────
def _yf_log(call, ok, detail=""):
    status = "OK  " if ok else "FAIL"
    note   = f"  {detail}" if detail else ""
    print(f"[DATA] {call:<26} {status}{note}", flush=True)

def _src():
    return get_source()

def _round(v, n=2):
    return None if v is None or pd.isna(v) else round(float(v), n)

def _row_quote(row):
    """Normalized quote dict for one chain row (bid/ask/mid + greeks when available)."""
    bid = round(float(row["bid"]), 2)
    ask = round(float(row["ask"]), 2)
    iv  = _round(row["iv"], 4)
    return {
        "bid":           bid,
        "ask":           ask,
        "mid":           round((bid + ask) / 2, 2),
        "last":          _round(row["last"]),
        "volume":        int(row["volume"] or 0),
        "open_interest": int(row["open_interest"] or 0),
        "iv":            round(iv * 100, 1) if iv is not None else None,
        "delta":         _round(row["delta"], 4),
        "gamma":         _round(row["gamma"], 4),
        "theta":         _round(row["theta"], 4),
        "vega":          _round(row["vega"], 4),
        "greeks_as_of":  row["greeks_as_of"],
        "occ_symbol":    row["symbol"],
    }

# ── LOAD POSITIONS ────────────────────────────────────────────────────────
def load_positions():
    with open(POSITIONS_FILE) as f:
        return json.load(f)

# ── MARKET DATA ───────────────────────────────────────────────────────────
def get_market_data():
    src   = _src()
    q     = src.quote()
    price = round(q["last"], 2)
    prev_close = round(q["prev_close"], 2) if q.get("prev_close") else price
    change_pct = round((price - prev_close) / prev_close * 100, 2)
    _yf_log("market data", True, f"AMZN ${price} ({change_pct:+.2f}%)")

    iv = None
    try:
        exp_dates = src.expirations()
        if exp_dates:
            # Pick the expiry closest to 30 DTE for a meaningful IV reading
            target_exp = min(
                exp_dates,
                key=lambda e: abs((datetime.strptime(e, "%Y-%m-%d").date() - date.today()).days - 30)
            )
            dte_used = (datetime.strptime(target_exp, "%Y-%m-%d").date() - date.today()).days
            calls    = src.calls(target_exp).dropna(subset=["iv"])
            atm      = calls.iloc[(calls["strike"] - price).abs().argsort()[:1]]
            iv       = round(float(atm["iv"].values[0]) * 100, 1)
            _yf_log("IV (ATM chain)", True, f"{iv}%  [{target_exp} / {dte_used} DTE]")
        else:
            _yf_log("IV (ATM chain)", False, "no expiries returned")
    except Exception as e:
        _yf_log("IV (ATM chain)", False, str(e))

    return {"price": price, "prev_close": prev_close, "change_pct": change_pct, "iv": iv,
            "quote": q}

# ── OPTION QUOTES ─────────────────────────────────────────────────────────
def get_option_quotes(positions):
    """Fetch quotes (bid/ask/mid, volume, OI, IV, greeks) for each open position.
    Returns {option_symbol: {...}} or {} on failure."""
    src    = _src()
    result = {}
    try:
        available = set(src.expirations())
    except Exception as e:
        _yf_log("quotes expirations", False, str(e))
        return result

    # Group by expiry to minimise API calls (one chain fetch per expiry date)
    by_expiry = {}
    for pos in positions:
        if pos.get("option_symbol"):
            by_expiry.setdefault(pos["expiry"], []).append(pos)

    for exp, legs in by_expiry.items():
        if exp not in available:
            _yf_log(f"quotes chain {exp}", False, "expiry not listed")
            continue
        try:
            calls   = src.calls(exp)
            fetched = []
            for pos in legs:
                row = calls[calls["strike"] == float(pos["strike"])]
                if row.empty:
                    _yf_log(f"quotes chain {exp}", False, f"strike ${pos['strike']} not found")
                    continue
                q = _row_quote(row.iloc[0])
                result[pos["option_symbol"]] = q
                fetched.append(f"${pos['strike']} mid=${q['mid']} delta={q['delta']}")
            if fetched:
                _yf_log(f"quotes chain {exp}", True, "  ".join(fetched))
        except Exception as e:
            _yf_log(f"quotes chain {exp}", False, str(e))

    return result

# ── ROLL QUOTES ───────────────────────────────────────────────────────────
def get_roll_quotes(positions):
    """Fetch call chains for the next 2 expiry dates beyond each position's expiry.
    Returns {expiry_str: {strike_float: {bid, ask, mid, delta, iv, ...}}}"""
    src = _src()
    try:
        available = sorted(src.expirations())
    except Exception as e:
        _yf_log("roll expirations", False, str(e))
        return {}
    needed = set()
    for pos in positions:
        after = [e for e in available if e > pos["expiry"]]
        needed.update(after[:2])
    result = {}
    for exp in sorted(needed):
        try:
            calls = src.calls(exp)
            result[exp] = {float(r["strike"]): _row_quote(r) for _, r in calls.iterrows()}
            _yf_log(f"roll chain {exp}", True, f"{len(result[exp])} strikes")
        except Exception as e:
            _yf_log(f"roll chain {exp}", False, str(e))
    return result

# ── DAYS TO EXPIRY ────────────────────────────────────────────────────────
def days_to_expiry(expiry_str):
    exp = datetime.strptime(expiry_str, "%Y-%m-%d").date()
    return max(0, (exp - date.today()).days)

# ── ROLL PLAN HELPER ──────────────────────────────────────────────────────
def _roll_plan(pos, close_ask, roll_quotes, strike_delta=0, after_expiry=None):
    """Return a formatted 3-line step-by-step roll plan, or None if data unavailable.
    after_expiry: find the first available expiry after this date (defaults to pos expiry)."""
    expiry    = pos["expiry"]
    strike    = pos["strike"]
    contracts = pos["contracts"]
    shares    = contracts * 100
    ref       = after_expiry or expiry
    after     = sorted(e for e in roll_quotes if e > ref)
    if not after:
        return None
    next_exp = after[0]
    chain    = roll_quotes.get(next_exp, {})
    target   = float(strike + strike_delta)
    if not chain:
        return None
    closest = min(chain, key=lambda s: abs(s - target))
    if abs(closest - target) > 12.5:
        return None
    q          = chain[closest]
    new_dte    = days_to_expiry(next_exp)
    net_per_sh = round(q["bid"] - close_ask, 2)
    net_total  = round(net_per_sh * shares, 2)
    sign       = "+" if net_per_sh >= 0 else ""
    flow       = "credit" if net_per_sh >= 0 else "debit"
    sym        = pos.get("option_symbol") or f"${strike} Call {expiry}"
    return (
        f"     Step 1 — Buy to close:  {sym}"
        f" @ ${close_ask:.2f} ask  ->  -${close_ask * shares:,.0f} ({contracts} contracts)\n"
        f"     Step 2 — Sell to open:  ${closest:.0f} Call  {next_exp} ({new_dte} DTE)"
        f" @ ${q['bid']:.2f} bid  ->  +${q['bid'] * shares:,.0f} ({contracts} contracts)\n"
        f"     Net: {sign}${abs(net_per_sh):.2f}/sh · {sign}${abs(net_total):,.0f} total"
        f" ({flow})  [{_src().label}]"
    )

def _build_roll_reco(pos, close_ask, roll_quotes, deltas, fallback, suffix=""):
    """Build a lettered reco block with specific roll plans for each strike delta.
    Falls back to generic text if no roll data is available."""
    if not (close_ask and roll_quotes):
        return fallback
    parts  = []
    letter = ord("A")
    for delta in deltas:
        plan = _roll_plan(pos, close_ask, roll_quotes, strike_delta=delta)
        if plan:
            label = f"${pos['strike']} (same)" if delta == 0 else f"${pos['strike'] + delta}"
            parts.append(
                f"  {chr(letter)}) Roll to {label} Call → next expiry:\n{plan}"
            )
            letter += 1
    if not parts:
        return fallback
    if suffix:
        parts.append(suffix.replace("__LETTER__", chr(letter)))
    return "\n\n".join(parts)

# ── ALERT ENGINE ──────────────────────────────────────────────────────────
def run_alerts(positions, mkt, option_quotes=None, roll_quotes=None):
    alerts = []
    price  = mkt["price"]
    if option_quotes is None:
        option_quotes = {}
    if roll_quotes is None:
        roll_quotes = {}

    # ── Earnings proximity ──────────────────────────────────────────────
    days_to_earn = (EARNINGS_DATE - date.today()).days
    if 0 < days_to_earn <= EARNINGS_WARN_DAYS:
        earn_move   = price * 0.06
        earn_urgent = days_to_earn <= 7
        alerts.append({
            "level": "RISK" if earn_urgent else "WARN",
            "emoji": "🔴" if earn_urgent else "📅",
            "title": f"Earnings in {days_to_earn} days ({EARNINGS_LABEL})",
            "detail": (
                f"AMZN reports {EARNINGS_QUARTER} earnings on {EARNINGS_LABEL}. The options market is pricing in a "
                f"±6% implied move (~${earn_move:.0f} per share). IV typically spikes into "
                f"the event and collapses immediately after (IV crush), making short calls "
                f"temporarily more expensive to buy back. Any leg whose expiry falls after "
                f"{EARNINGS_LABEL} carries full earnings risk — a bullish surprise could rapidly push "
                f"AMZN through your strikes."
            ),
            "reco": (
                f"  A) Roll to post-earnings expiry BEFORE {EARNINGS_LABEL}: sell the same (or "
                f"higher) strike on the next monthly cycle to sidestep the event.\n"
                f"  B) Close the leg 1–2 weeks before earnings while IV is still elevated "
                f"— you'll pay more to close, but eliminate binary risk.\n"
                f"  C) If keeping through earnings, buy a protective call $5–10 above "
                f"each strike to cap upside loss (converts short call to a spread).\n"
                f"  D) Do nothing only if AMZN is comfortably OTM and you are prepared "
                f"to roll/defend quickly the morning after earnings."
            ),
        })

    # ── Per-position checks ─────────────────────────────────────────────
    for pos in positions:
        strike    = pos["strike"]
        contracts = pos["contracts"]
        premium   = pos["premium"]
        expiry    = pos["expiry"]
        leg       = pos["leg"].upper()
        shares    = contracts * 100
        dte       = days_to_expiry(expiry)
        otm_pct   = (strike - price) / price * 100
        sym       = pos.get("option_symbol")
        close_ask = option_quotes.get(sym, {}).get("ask") if sym else None

        # Assignment risk
        itm_dollars = abs(price - strike)
        if otm_pct < 0:
            intrinsic = itm_dollars * shares
            reco = _build_roll_reco(
                pos, close_ask, roll_quotes, [5, 10],
                fallback=(
                    f"  A) Buy to close NOW: limits further damage. Net loss so far is "
                    f"approximately ${max(0, itm_dollars - premium):.2f}/sh "
                    f"(${max(0, (itm_dollars - premium) * shares):,.0f} total).\n"
                    f"  B) Roll up & out: buy back this ${strike} call and sell a higher "
                    f"strike (${strike + 5}–${strike + 15}) on a later expiry for a net "
                    f"credit or small debit — buys time and moves the ceiling higher.\n"
                    f"  C) Accept assignment only if you want to sell {shares} shares at "
                    f"${strike} and are happy with that exit price. You keep all premium "
                    f"collected but cap any further AMZN upside."
                ),
                suffix=(
                    f"  __LETTER__) Accept assignment only if you want to sell {shares} shares "
                    f"at ${strike}. You keep all premium collected but cap further upside."
                ),
            )
            alerts.append({
                "level": "RISK",
                "emoji": "🔴",
                "title": f"IN THE MONEY — ${strike} Call ({leg})",
                "detail": (
                    f"AMZN at ${price} has breached your ${strike} strike by "
                    f"${itm_dollars:.2f}/sh (${intrinsic:,.0f} intrinsic value across "
                    f"{contracts} contracts). The call is now deep-in-the-money and delta "
                    f"is near 1.0 — every $1 AMZN rises costs you ~$1/sh to buy back. "
                    f"Early assignment is possible on American-style options even before "
                    f"expiry ({expiry}, {dte} DTE). You collected ${premium}/sh "
                    f"(${premium * shares:,.0f} total) upfront — that partially offsets "
                    f"the current loss, but the position needs immediate attention."
                ),
                "reco": reco,
            })
        elif otm_pct < ASSIGNMENT_ZONE_PCT:
            gap_dollars = strike - price
            reco = _build_roll_reco(
                pos, close_ask, roll_quotes, [5, 10],
                fallback=(
                    f"  A) Roll up & out today: buy back the ${strike} call and sell a "
                    f"higher strike (${strike + 5}–${strike + 10}) on the next monthly "
                    f"expiry. Target a net credit or at worst a small debit.\n"
                    f"  B) Buy to close and wait: eliminates risk entirely; re-sell a new "
                    f"covered call when AMZN settles or IV normalises.\n"
                    f"  C) Hold but set a hard stop: if AMZN crosses ${strike - 1:.0f} "
                    f"(1 point below strike), commit to rolling immediately — don't wait "
                    f"for expiry to force the decision."
                ),
                suffix=(
                    f"  __LETTER__) Buy to close only, no re-sell: eliminates all risk immediately.\n"
                    f"  Hold but set a hard stop at ${strike - 1:.0f} — commit to rolling if breached."
                ),
            )
            alerts.append({
                "level": "RISK",
                "emoji": "🔴",
                "title": f"Assignment risk — ${strike} Call ({leg})",
                "detail": (
                    f"AMZN at ${price} is only {otm_pct:.1f}% (${gap_dollars:.2f}/sh) "
                    f"below your ${strike} strike ({shares} shares, {dte} DTE). "
                    f"At this distance the call delta is typically 0.45–0.55, meaning the "
                    f"market assigns roughly 45–55% probability of finishing ITM. A single "
                    f"strong session could push AMZN through the strike. You still have "
                    f"${premium}/sh of premium cushion (${premium * shares:,.0f} total), "
                    f"but that buffer is nearly consumed."
                ),
                "reco": reco,
            })
        elif otm_pct < WARN_ZONE_PCT:
            gap_dollars = strike - price
            reco = _build_roll_reco(
                pos, close_ask, roll_quotes, [0, 5],
                fallback=(
                    f"  A) No action required yet, but watch the tape. Check back at the "
                    f"next 30-minute interval.\n"
                    f"  B) If IV is elevated today (see header), this is a decent time to "
                    f"roll up preemptively — you'll get a better credit for the new leg "
                    f"than you would after further upside.\n"
                    f"  C) Tighten your mental stop: plan the specific roll trade you'd "
                    f"execute if AMZN reaches ${strike * 0.98:.2f} (2% OTM threshold) so "
                    f"you can act fast without deliberating under pressure."
                ),
                suffix=(
                    f"  __LETTER__) No immediate action needed — monitor closely. "
                    f"If AMZN reaches ${strike * 0.98:.2f} (2% OTM), execute one of the rolls above."
                ),
            )
            alerts.append({
                "level": "WARN",
                "emoji": "🟡",
                "title": f"Strike proximity warning — ${strike} Call ({leg})",
                "detail": (
                    f"AMZN at ${price} is {otm_pct:.1f}% (${gap_dollars:.2f}/sh) from "
                    f"your ${strike} strike ({shares} shares, {dte} DTE). The call delta "
                    f"is likely 0.30–0.45 — meaningful but not yet critical. You still have "
                    f"${premium}/sh of premium collected (${premium * shares:,.0f} total) "
                    f"as a buffer. The position needs active monitoring; another 2% move "
                    f"triggers a red alert."
                ),
                "reco": reco,
            })

        # Roll trigger
        if 0 < dte <= ROLL_DTE_TRIGGER:
            reco = _build_roll_reco(
                pos, close_ask, roll_quotes, [0, 5],
                fallback=(
                    f"  A) Roll now (preferred at 21 DTE): buy back the ${strike} call "
                    f"and sell the same strike (or higher if AMZN has rallied) for the "
                    f"next monthly expiry. A net credit of $0.50–$1.50/sh is typical.\n"
                    f"  B) Close and re-evaluate: buy back today, wait a few sessions for "
                    f"AMZN to move, then sell a fresh covered call at a better strike or "
                    f"higher IV.\n"
                    f"  C) Hold to expiry only if the strike is comfortably OTM (>5%) and "
                    f"you have no near-term catalyst risk (check earnings overlap above). "
                    f"Commit to rolling immediately if AMZN presses the strike."
                ),
                suffix=(
                    f"  __LETTER__) Close and re-evaluate: buy back today, wait a few sessions, "
                    f"then re-sell at a better strike or higher IV.\n"
                    f"  Hold to expiry only if >5% OTM and no catalyst risk."
                ),
            )
            alerts.append({
                "level": "WARN",
                "emoji": "🟡",
                "title": f"Roll window — ${strike} Call ({leg}, {dte} DTE)",
                "detail": (
                    f"At {dte} DTE, theta decay is in its steepest phase — roughly 50–60% "
                    f"of remaining extrinsic value will evaporate over the next two weeks. "
                    f"You originally collected ${premium}/sh (${premium * shares:,.0f} "
                    f"total). The current buyback cost is likely much lower than that, "
                    f"meaning the bulk of your profit is already locked in. Holding to "
                    f"expiry captures the last few cents of extrinsic value but introduces "
                    f"gamma risk — the call becomes increasingly sensitive to sudden price "
                    f"moves as expiry nears."
                ),
                "reco": reco,
            })

        # Live option P&L checks
        symbol = pos.get("option_symbol")
        if symbol and symbol in option_quotes:
            oq          = option_quotes[symbol]
            current_ask = oq["ask"]
            current_mid = oq["mid"]

            if current_ask and current_ask >= premium * LOSS_MULTIPLE:
                loss_per_sh = round(current_ask - premium, 2)
                total_loss  = round(loss_per_sh * shares, 2)
                multiple    = round(current_ask / premium, 2)
                reco = _build_roll_reco(
                    pos, current_ask, roll_quotes, [5, 10],
                    fallback=(
                        f"  A) Buy to close immediately: cap the loss at ${total_loss:,.2f}. "
                        f"Re-evaluate before selling a new covered call.\n"
                        f"  B) Roll up & out: buy back this call and sell a higher strike "
                        f"(${strike + 5}–${strike + 15}) on the next monthly expiry for a "
                        f"net credit or small debit — moves your ceiling higher and buys "
                        f"time for AMZN to pull back.\n"
                        f"  C) Do NOT hold and hope without a defined exit plan — losses "
                        f"on short calls are theoretically uncapped above the strike."
                    ),
                    suffix=(
                        f"  __LETTER__) Buy to close only (no re-sell): locks the loss at "
                        f"${total_loss:,.2f}.\n"
                        f"  Do NOT hold and hope — losses on short calls are uncapped above the strike."
                    ),
                )
                alerts.append({
                    "level": "RISK",
                    "emoji": "🔴",
                    "title": f"Call loss ×{multiple:.1f} — ${strike} Call ({leg})",
                    "detail": (
                        f"The {symbol} call you sold for ${premium}/sh is now quoted at "
                        f"${current_ask:.2f}/sh (ask) — {multiple:.1f}× your original "
                        f"premium. Buying back now costs ${loss_per_sh:.2f}/sh more than "
                        f"you received, a net loss of ${total_loss:,.2f} across {contracts} "
                        f"contracts. This typically signals AMZN has moved strongly toward "
                        f"or through your ${strike} strike. The longer you wait, the more "
                        f"delta and gamma will compound the loss if AMZN keeps rising."
                    ),
                    "reco": reco,
                })
            elif current_mid is not None:
                profit_pct = (premium - current_mid) / premium * 100
                if profit_pct >= BUY_BACK_PCT:
                    locked_per_sh = round(premium - current_mid, 2)
                    total_locked  = round(locked_per_sh * shares, 2)
                    alerts.append({
                        "level": "WARN",
                        "emoji": "💰",
                        "title": f"Profit lock-in opportunity — ${strike} Call ({leg})",
                        "detail": (
                            f"The {symbol} call you sold for ${premium}/sh is now worth "
                            f"~${current_mid:.2f}/sh (mid). You can close for "
                            f"${locked_per_sh:.2f}/sh profit (${total_locked:,.2f} total), "
                            f"locking in {profit_pct:.0f}% of the maximum possible gain "
                            f"with {dte} DTE still remaining. The last few cents of "
                            f"extrinsic value are not worth the continued assignment risk."
                        ),
                        "reco": (
                            f"  A) Buy to close now: pocket ${total_locked:,.2f} and free "
                            f"up the position. Re-sell a new covered call at the same or "
                            f"higher strike if AMZN has pulled back.\n"
                            f"  B) Place a GTC buy-to-close order at ${current_mid * 0.5:.2f} "
                            f"(50% of current mid) to auto-close if the call decays further "
                            f"without requiring you to watch it.\n"
                            f"  C) Hold only if you expect a near-term move in your favour "
                            f"and are comfortable with assignment risk for {dte} more DTE."
                        ),
                    })

        # Earnings overlap
        if days_to_earn > 0 and dte >= days_to_earn:
            earn_move    = price * 0.06
            breach_price = price + earn_move
            earnings_str = EARNINGS_DATE.strftime("%Y-%m-%d")
            # Build specific post-earnings roll plans (same strike and +5)
            earn_reco_parts = []
            if close_ask and roll_quotes:
                for delta in [0, 5]:
                    plan = _roll_plan(pos, close_ask, roll_quotes,
                                      strike_delta=delta, after_expiry=earnings_str)
                    if plan:
                        label  = f"${strike} (same)" if delta == 0 else f"${strike + delta}"
                        letter = chr(ord("A") + len(earn_reco_parts))
                        earn_reco_parts.append(
                            f"  {letter}) Roll to {label} Call → post-earnings expiry:\n{plan}"
                        )
            if earn_reco_parts:
                next_letter = chr(ord("A") + len(earn_reco_parts))
                earn_reco_parts += [
                    f"  {next_letter}) Close 1–2 weeks before {EARNINGS_LABEL}: eliminates gap-risk; "
                    f"you pay elevated IV but sidestep the binary event.",
                    f"  {chr(ord(next_letter)+1)}) Convert to a spread: buy a ${strike + 10} Call "
                    f"to cap max loss. Costs ~$0.50–$1.50/sh.\n"
                    f"  {chr(ord(next_letter)+2)}) Hold only if >${strike} is >8% OTM and you have "
                    f"a roll plan ready for the open on Jul 31.",
                ]
                earn_reco = "\n\n".join(earn_reco_parts)
            else:
                earn_reco = (
                    f"  A) Roll to post-earnings expiry (e.g., Aug/Sep) at the same or "
                    f"higher strike before Jul 28 — you'll capture elevated pre-earnings "
                    f"IV in the credit you receive.\n"
                    f"  B) Close the leg 1–2 weeks before {EARNINGS_LABEL}: yes, you pay elevated "
                    f"IV, but you eliminate the gap-risk entirely.\n"
                    f"  C) Convert to a spread: buy a call at ${strike + 10} to cap your "
                    f"maximum loss. Costs ~$0.50–$1.50/sh but limits a runaway scenario.\n"
                    f"  D) Hold only if ${strike} is >8% OTM AND you have a roll plan "
                    f"ready to execute on the open on Jul 31."
                )
            alerts.append({
                "level": "WARN",
                "emoji": "📅",
                "title": f"Earnings within leg window — ${strike} Call ({leg})",
                "detail": (
                    f"{EARNINGS_LABEL} earnings falls before your {expiry} expiry, so this leg "
                    f"carries full binary earnings risk. The options market's implied move "
                    f"is ±6% (~${earn_move:.0f}/sh), which would put AMZN at "
                    f"~${breach_price:.0f} on a bullish print — "
                    f"{'ABOVE' if breach_price >= strike else f'still {strike - breach_price:.0f} pts below'} "
                    f"your ${strike} strike. Additionally, IV typically spikes 30–50% in "
                    f"the week before earnings, making the call more expensive to buy back "
                    f"right now. After earnings, IV collapses, so the call rapidly loses "
                    f"extrinsic value — but by then the damage from intrinsic value "
                    f"(if ITM) is already done."
                ),
                "reco": earn_reco,
            })

    # ── Daily drop ──────────────────────────────────────────────────────
    if mkt["change_pct"] <= -DROP_ALERT_PCT:
        drop_dollars = mkt["prev_close"] - price
        alerts.append({
            "level": "WARN",
            "emoji": "📉",
            "title": f"AMZN down {mkt['change_pct']:.1f}% today",
            "detail": (
                f"AMZN dropped ${drop_dollars:.2f}/sh ({mkt['change_pct']:.1f}%) from "
                f"${mkt['prev_close']} to ${price}. Because you are short calls, this move "
                f"works in your favour — the calls you sold are now worth significantly "
                f"less, so your unrealised P&L on the short legs has improved. "
                f"However, sharp drops can be followed by fast recoveries (dead-cat "
                f"bounces), and elevated IV from the sell-off makes calls temporarily "
                f"pricier to buy back than they'll be once volatility subsides."
            ),
            "reco": (
                f"  A) Buy back to lock in profits: if the call has lost 50–80% of its "
                f"value since you sold it, closing now captures most of the premium "
                f"without waiting for expiry. Re-sell at a higher strike once AMZN "
                f"stabilises.\n"
                f"  B) Hold if conviction is low: the drop may be a temporary move. "
                f"Monitor the next session — if AMZN bounces hard, your calls will "
                f"regain value quickly.\n"
                f"  C) Check your strikes: re-verify all OTM percentages in the "
                f"Positions section below. A big drop widens your safety margin — "
                f"confirm you are still comfortable with each strike level."
            ),
        })

    return alerts

# ── LEG RECOMMENDATION ────────────────────────────────────────────────────
def get_leg_recommendation(positions, mkt):
    """Return a recommended new leg dict, or None if fewer than 3 legs are open or MAX_LEGS are already open."""
    if len(positions) < 3 or len(positions) >= MAX_LEGS:
        return None

    price = mkt["price"]
    today = date.today()

    try:
        available = list(_src().expirations())
    except Exception:
        return None

    existing_expiries = {pos["expiry"] for pos in positions}
    existing_strikes  = sorted(pos["strike"] for pos in positions)

    # First expiry in [RECOMMEND_MIN_DTE, RECOMMEND_MAX_DTE] not already held
    target_expiry    = None
    earnings_overlap = False
    for exp_str in available:
        exp = datetime.strptime(exp_str, "%Y-%m-%d").date()
        dte = (exp - today).days
        if RECOMMEND_MIN_DTE <= dte <= RECOMMEND_MAX_DTE and exp_str not in existing_expiries:
            target_expiry    = exp_str
            earnings_overlap = (exp >= EARNINGS_DATE)
            break

    if not target_expiry:
        return None

    # Strike: next $5 above highest open strike, floored at 10% OTM
    base          = max(existing_strikes) + 5 if existing_strikes else round(price * 1.12 / 5) * 5
    target_strike = max(base, round(price * 1.10 / 5) * 5)

    try:
        chain  = _src().calls(target_expiry)
        liquid = chain[chain["bid"] > 0.05].copy()
        if liquid.empty:
            return None
        liquid["_dist"] = abs(liquid["strike"] - target_strike)
        row = liquid.nsmallest(1, "_dist").iloc[0]

        strike  = float(row["strike"])
        bid     = round(float(row["bid"]), 2)
        ask     = round(float(row["ask"]), 2)
        mid     = round((bid + ask) / 2,   2)
        dte     = days_to_expiry(target_expiry)
        otm_pct = round((strike - price) / price * 100, 1)
        iv_raw  = row.get("iv")
        iv_pct  = round(float(iv_raw) * 100, 1) if iv_raw is not None and not pd.isna(iv_raw) else None

        if mid < 0.10:
            return None

        return {
            "strike":           strike,
            "expiry":           target_expiry,
            "dte":              dte,
            "otm_pct":          otm_pct,
            "bid":              bid,
            "ask":              ask,
            "mid":              mid,
            "iv":               iv_pct,
            "per_contract":     round(mid * 100, 2),
            "total_4contracts": round(mid * 400, 2),
            "earnings_overlap": earnings_overlap,
            "earnings_label":   EARNINGS_LABEL,
            "open_legs":        len(positions),
        }
    except Exception:
        return None

# ── NEW-LEG CANDIDATES ────────────────────────────────────────────────────
def get_new_leg_candidates(positions, mkt):
    """Calls 3–20% OTM ($5 strikes) on unheld expiries in the 45–60 DTE window.
    AMZN often lists no expiry inside that window, so expiries are ranked by distance
    from it within NEW_LEG_FALLBACK_DTE and the nearest NEW_LEG_MAX_EXP are kept;
    each says whether it is in_window and how far it sits from the open legs.
    yield_60d_pct scales the premium yield to 60 DTE by sqrt(60/dte) for the 2% floor rule.
    Returns {"window": {...}, "expiries": [{expiry, dte, spans_earnings, strikes: [...]}]}"""
    src   = _src()
    price = mkt["price"]
    today = date.today()
    held  = {pos["expiry"] for pos in positions}
    out   = {"window": {"min_dte": NEW_LEG_MIN_DTE, "max_dte": NEW_LEG_MAX_DTE,
                        "min_otm_pct": NEW_LEG_MIN_OTM * 100, "max_otm_pct": NEW_LEG_MAX_OTM * 100,
                        "premium_floor_pct": PREMIUM_FLOOR_PCT},
             "expiries": []}
    try:
        available = sorted(src.expirations())
    except Exception as e:
        _yf_log("new-leg expirations", False, str(e))
        return out

    def _dte(e):
        return (datetime.strptime(e, "%Y-%m-%d").date() - today).days

    def _gap(e):   # 0 inside the window, else days outside it
        d = _dte(e)
        return max(NEW_LEG_MIN_DTE - d, d - NEW_LEG_MAX_DTE, 0)

    lo, hi = NEW_LEG_FALLBACK_DTE
    pool   = [e for e in available if e not in held and lo <= _dte(e) <= hi]
    picks  = sorted(sorted(pool, key=lambda e: (_gap(e), _dte(e)))[:NEW_LEG_MAX_EXP])
    if not picks:
        _yf_log("new-leg candidates", False, f"no unheld expiry in {lo}–{hi} DTE")
        return out
    held_dates = [datetime.strptime(e, "%Y-%m-%d").date() for e in held]

    earnings_known = EARNINGS_DATE >= today
    for exp in picks:
        exp_date = datetime.strptime(exp, "%Y-%m-%d").date()
        dte      = (exp_date - today).days
        try:
            calls = src.calls(exp)
            rows  = calls[(calls["strike"] >= price * (1 + NEW_LEG_MIN_OTM))
                          & (calls["strike"] <= price * (1 + NEW_LEG_MAX_OTM))
                          & (calls["strike"] % NEW_LEG_STRIKE_STEP == 0)
                          & (calls["bid"] > 0.05)]
            strikes = []
            for _, r in rows.iterrows():
                q   = _row_quote(r)
                yld = q["mid"] / price * 100
                y60 = yld * (60 / dte) ** 0.5   # premium scales ~ with sqrt(time)
                strikes.append({
                    "strike":        float(r["strike"]),
                    "otm_pct":       round((float(r["strike"]) - price) / price * 100, 2),
                    "bid":           q["bid"],
                    "ask":           q["ask"],
                    "mid":           q["mid"],
                    "delta":         q["delta"],
                    "iv":            q["iv"],
                    "open_interest": q["open_interest"],
                    "volume":        q["volume"],
                    "yield_pct":     round(yld, 2),
                    "yield_60d_pct": round(y60, 2),
                    "meets_floor":   y60 >= PREMIUM_FLOOR_PCT,
                    "premium_6_contracts": round(q["mid"] * 600, 2),
                })
            out["expiries"].append({
                "expiry":         exp,
                "dte":            dte,
                "in_window":      _gap(exp) == 0,
                "days_from_nearest_leg": (min(abs((exp_date - h).days) for h in held_dates)
                                          if held_dates else None),
                "spans_earnings": (exp_date >= EARNINGS_DATE) if earnings_known else None,
                "strikes":        strikes,
            })
            n_ok = sum(s["meets_floor"] for s in strikes)
            _yf_log(f"new-leg chain {exp}", True, f"{len(strikes)} strikes, {n_ok} meet {PREMIUM_FLOOR_PCT}% floor")
        except Exception as e:
            _yf_log(f"new-leg chain {exp}", False, str(e))
    return out

# ── CHAIN SNAPSHOT (for AI analysis) ─────────────────────────────────────
def get_chain_snapshot(positions, mkt):
    """Fetch call chains for the next ANALYSIS_MAX_EXP expiries in the DTE window.
    Returns a list of expiry dicts each containing a list of strike rows."""
    price  = mkt["price"]
    today  = date.today()
    lo     = price * (1 + ANALYSIS_MIN_OTM)
    hi     = price * (1 + ANALYSIS_MAX_OTM)
    held   = {pos["expiry"] for pos in positions}

    try:
        available = list(_src().expirations())
    except Exception as e:
        _yf_log("snapshot options list", False, str(e))
        return []

    candidates = [
        exp_str for exp_str in available
        if ANALYSIS_MIN_DTE <= (datetime.strptime(exp_str, "%Y-%m-%d").date() - today).days <= ANALYSIS_MAX_DTE
    ][:ANALYSIS_MAX_EXP]
    _yf_log("snapshot options list", True, f"{len(candidates)} expiries selected")

    result = []
    for exp_str in candidates:
        exp = datetime.strptime(exp_str, "%Y-%m-%d").date()
        dte = (exp - today).days
        try:
            calls    = _src().calls(exp_str)
            filtered = calls[(calls["strike"] >= lo) & (calls["strike"] <= hi) & (calls["bid"] > 0.05)]
            strikes  = []
            for _, row in filtered.iterrows():
                strike  = float(row["strike"])
                bid     = round(float(row["bid"]), 2)
                ask     = round(float(row["ask"]), 2)
                mid     = round((bid + ask) / 2, 2)
                iv_raw  = row.get("iv")
                iv_ok   = iv_raw is not None and not pd.isna(iv_raw)
                strikes.append({
                    "strike":        strike,
                    "otm_pct":       round((strike - price) / price * 100, 1),
                    "bid":           bid,
                    "ask":           ask,
                    "mid":           mid,
                    "iv":            round(float(iv_raw) * 100, 1) if iv_ok else None,
                    "delta":         _round(row.get("delta"), 3),
                    "volume":        int(row.get("volume") or 0),
                    "open_interest": int(row.get("open_interest") or 0),
                })
            if strikes:
                result.append({
                    "expiry":           exp_str,
                    "dte":              dte,
                    "earnings_overlap": (exp >= EARNINGS_DATE),
                    "already_held":     exp_str in held,
                    "strikes":          strikes,
                })
            _yf_log(f"snapshot chain {exp_str}", True, f"{len(strikes)} strikes in range")
        except Exception as e:
            _yf_log(f"snapshot chain {exp_str}", False, str(e))
            continue
    return result

# ── EMAIL ─────────────────────────────────────────────────────────────────
def _wrap(text, width=72, indent="     "):
    import textwrap
    out = []
    for paragraph in text.split("\n"):
        if paragraph.strip() == "":
            out.append("")
        else:
            out.append(textwrap.fill(paragraph, width=width,
                                     initial_indent=indent,
                                     subsequent_indent=indent + "  "))
    return "\n".join(out)


def build_email(alerts, positions, mkt, option_quotes=None):
    price      = mkt["price"]
    change_pct = mkt["change_pct"]
    iv         = mkt["iv"]
    sign       = "+" if change_pct >= 0 else ""
    oq         = option_quotes or {}

    risk_alerts = [a for a in alerts if a["level"] == "RISK"]
    warn_alerts = [a for a in alerts if a["level"] == "WARN"]

    subject = (
        f"[CALL/DESK] {'🔴 ACTION REQUIRED — ' if risk_alerts else '🟡 ' if warn_alerts else '✅ All clear — '}"
        f"AMZN ${price} ({sign}{change_pct}%) · {len(alerts)} alert{'s' if len(alerts) != 1 else ''}"
    )

    divider      = "─" * 72
    thin_divider = "·" * 72

    lines = [
        "AMZN COVERED CALL MONITOR",
        divider,
        f"  Price:       ${price}  ({sign}{change_pct}%)",
        f"  Prev close:  ${mkt['prev_close']}",
        f"  30D IV:      {iv}%" if iv else "  30D IV:      n/a",
        f"  As of:       {_now_et().strftime('%Y-%m-%d %H:%M ET')}",
        divider,
    ]

    def render_alert(a):
        block = [
            f"  {a['emoji']}  {a['title']}",
            "",
            "     WHAT'S HAPPENING",
            _wrap(a["detail"]),
        ]
        if a.get("reco"):
            block += [
                "",
                "     RECOMMENDED ACTIONS",
                _wrap(a["reco"]),
            ]
        block.append("")
        return block

    if not alerts:
        lines.append("  ✅  No alerts — all positions within normal parameters.")
    else:
        if risk_alerts:
            lines += ["", f"  🔴  {len(risk_alerts)} ACTION REQUIRED", divider]
            for a in risk_alerts:
                lines += render_alert(a)
                lines.append(thin_divider)
        if warn_alerts:
            lines += ["", f"  🟡  {len(warn_alerts)} WARNING{'S' if len(warn_alerts)>1 else ''}", divider]
            for a in warn_alerts:
                lines += render_alert(a)
                lines.append(thin_divider)

    lines += ["", divider, "  OPEN POSITIONS", divider]

    for pos in positions:
        dte     = days_to_expiry(pos["expiry"])
        otm     = (pos["strike"] - price) / price * 100
        premium = pos["premium"]
        shares  = pos["contracts"] * 100
        total   = premium * shares
        itm_tag = "  ⚠ ITM" if otm < 0 else ""
        lines += [
            f"  ${pos['strike']} Call · {pos['leg'].upper()} · {pos['contracts']} contracts "
            f"({shares} shares){itm_tag}",
            f"     Expiry: {pos['expiry']} ({dte} DTE)  |  "
            f"Sold: ${premium}/sh (${total:,.0f} total)  |  OTM: {otm:+.1f}%",
        ]
        sym = pos.get("option_symbol")
        if sym and sym in oq:
            q          = oq[sym]
            mid        = q["mid"]
            ask        = q["ask"]
            pnl_per_sh = round(premium - (mid if mid is not None else ask), 2)
            pnl_total  = round(pnl_per_sh * shares, 2)
            pnl_pct    = round(pnl_per_sh / premium * 100, 1) if premium else 0
            pnl_sign   = "+" if pnl_per_sh >= 0 else ""
            lines.append(
                f"     Current: bid ${q['bid']:.2f} / ask ${ask:.2f} / mid ${mid:.2f}  |  "
                f"P&L: {pnl_sign}${pnl_per_sh:.2f}/sh ({pnl_sign}{pnl_pct}%)  =  "
                f"{pnl_sign}${pnl_total:,.0f} total  ({_src().label})"
            )
        lines.append("")

    lines += [
        divider,
        "  To update positions: edit positions.json in your GitHub repo.",
        "  To silence an alert type: edit thresholds in monitor.py.",
        divider,
        "  CALL/DESK · github.com/zgkmail/amzn-call-monitor",
    ]

    return subject, "\n".join(lines)

# ── SEND EMAIL ────────────────────────────────────────────────────────────
def send_email(subject, body):
    if not GMAIL_FROM or not GMAIL_PASS:
        print("ERROR: GMAIL_FROM or GMAIL_APP_PASS secret not set in GitHub.")
        sys.exit(1)

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"]    = GMAIL_FROM
    msg["To"]      = GMAIL_TO
    msg.attach(MIMEText(body, "plain"))

    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
        server.login(GMAIL_FROM, GMAIL_PASS)
        server.sendmail(GMAIL_FROM, GMAIL_TO, msg.as_string())

    print(f"Email sent → {GMAIL_TO}")
    print(f"Subject: {subject}")

# ── OPTION PRICE LOG ──────────────────────────────────────────────────────
OPTION_LOG_FILE   = "option_prices.json"
SUMMARY_SENT_FILE = "last_summary_date.txt"

OPTION_LOG_SCHEMA = 2

def _roll_candidates(pos, close_ask, roll_quotes):
    """Same strike, +$5 and +$10 on the next 2 expiries after this leg, with the
    net credit (new bid - current ask) per share. Empty if no roll data."""
    out = []
    for exp in sorted(e for e in roll_quotes if e > pos["expiry"])[:2]:
        chain = roll_quotes[exp]
        for bump in (0, 5, 10):
            k = float(pos["strike"] + bump)
            q = chain.get(k)
            if not q:
                continue
            out.append({
                "expiry":     exp,
                "dte":        days_to_expiry(exp),
                "strike":     k,
                "bid":        q["bid"],
                "ask":        q["ask"],
                "mid":        q["mid"],
                "delta":      q.get("delta"),
                "iv":         q.get("iv"),
                "net_credit": round(q["bid"] - close_ask, 2) if close_ask is not None else None,
            })
    return out

def save_option_log(positions, mkt, option_quotes, alerts=None, roll_quotes=None,
                    new_leg_candidates=None):
    """Write option_prices.json for the Google Sheet and the morning brief.

    Schema v1 keys (as_of_et, as_of_utc, amzn_price, change_pct, and per-leg
    leg/symbol/strike/expiry/dte/premium_sold/bid/ask/mid/profit_pct) are kept
    unchanged; everything else is additive (schema_version 2)."""
    src         = _src()
    price       = mkt["price"]
    roll_quotes = roll_quotes or {}
    legs        = []
    totals      = {"contracts": 0, "premium_collected": 0.0, "cost_to_close": 0.0,
                   "unrealized_pnl": 0.0, "delta_shares": 0.0, "theta_per_day": 0.0}
    have_quotes, have_greeks = True, True

    for pos in positions:
        sym       = pos.get("option_symbol")
        oq        = option_quotes.get(sym, {}) if sym else {}
        bid, ask, mid = oq.get("bid"), oq.get("ask"), oq.get("mid")
        premium   = pos["premium"]
        contracts = pos["contracts"]
        shares    = contracts * 100
        profit_pct = round((premium - mid) / premium * 100, 1) if mid is not None else None
        delta, theta = oq.get("delta"), oq.get("theta")

        totals["contracts"]         += contracts
        totals["premium_collected"] += premium * shares
        if mid is not None and ask is not None:
            totals["cost_to_close"]  += ask * shares
            totals["unrealized_pnl"] += (premium - mid) * shares
        else:
            have_quotes = False
        if delta is not None and theta is not None:
            totals["delta_shares"]  += -delta * shares   # short calls: negative delta
            totals["theta_per_day"] += -theta * shares   # short calls earn theta
        else:
            have_greeks = False

        legs.append({
            # ── v1 fields (Google Sheet fetchOptionPrices reads these) ──
            "leg":          pos["leg"].upper(),
            "symbol":       sym,
            "strike":       pos["strike"],
            "expiry":       pos["expiry"],
            "dte":          days_to_expiry(pos["expiry"]),
            "premium_sold": premium,
            "bid":          bid,
            "ask":          ask,
            "mid":          mid,
            "profit_pct":   profit_pct,
            # ── v2 additions ──
            "occ_symbol":     oq.get("occ_symbol") or occ_symbol(pos["expiry"], pos["strike"]),
            "contracts":      contracts,
            "otm_pct":        round((pos["strike"] - price) / price * 100, 2),
            "last":           oq.get("last"),
            "volume":         oq.get("volume"),
            "open_interest":  oq.get("open_interest"),
            "iv":             oq.get("iv"),
            "delta":          delta,
            "gamma":          oq.get("gamma"),
            "theta":          theta,
            "vega":           oq.get("vega"),
            "greeks_as_of":   oq.get("greeks_as_of"),
            "cost_to_close":  round(ask * shares, 2) if ask is not None else None,
            "unrealized_pnl": round((premium - mid) * shares, 2) if mid is not None else None,
            "notes":          pos.get("notes"),
            "roll_candidates": _roll_candidates(pos, ask, roll_quotes),
        })

    days_to_earn = (EARNINGS_DATE - date.today()).days
    q = mkt.get("quote") or {}
    payload = {
        # ── v1 fields ──
        "as_of_et":   _now_et().strftime("%Y-%m-%d %H:%M ET"),
        "as_of_utc":  datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "amzn_price": price,
        "change_pct": mkt["change_pct"],
        "legs":       legs,
        # ── v2 additions ──
        "schema_version": OPTION_LOG_SCHEMA,
        "source":         src.source_name,     # tradier | yahoo | mixed
        "realtime":       src.realtime,
        "underlying": {
            "symbol":        "AMZN",
            "last":          price,
            "bid":           q.get("bid"),
            "ask":           q.get("ask"),
            "prev_close":    mkt["prev_close"],
            "change":        round(price - mkt["prev_close"], 2),
            "change_pct":    mkt["change_pct"],
            "open":          q.get("open"),
            "high":          q.get("high"),
            "low":           q.get("low"),
            "volume":        q.get("volume"),
            "avg_volume":    q.get("avg_volume"),
            "week_52_high":  q.get("week_52_high"),
            "week_52_low":   q.get("week_52_low"),
            "quote_time_et": q.get("quote_time_et"),
        },
        "iv_atm_30d": mkt.get("iv"),
        "earnings": {
            "date":       EARNINGS_DATE.isoformat(),
            "days_until": days_to_earn,
            "confirmed":  EARNINGS_CONFIRMED,
            "stale":      days_to_earn < 0,   # EARNINGS_DATE in monitor.py needs updating
        },
        "portfolio": {
            "open_legs":         len(positions),
            "contracts":         totals["contracts"],
            "shares_covered":    totals["contracts"] * 100,
            "premium_collected": round(totals["premium_collected"], 2),
            "cost_to_close":     round(totals["cost_to_close"], 2) if have_quotes else None,
            "unrealized_pnl":    round(totals["unrealized_pnl"], 2) if have_quotes else None,
            "delta_shares":      round(totals["delta_shares"], 1) if have_greeks else None,
            "theta_per_day":     round(totals["theta_per_day"], 2) if have_greeks else None,
        },
        "alerts": [{"level": a["level"], "title": a["title"]} for a in (alerts or [])],
        "new_leg_candidates": new_leg_candidates,
    }

    with open(OPTION_LOG_FILE, "w") as f:
        json.dump(payload, f, indent=2)
    print(f"Option log saved → {OPTION_LOG_FILE} (source: {src.source_name})")

# ── MAIN ──────────────────────────────────────────────────────────────────
def main():
    print(f"[{_now_et().strftime('%Y-%m-%d %H:%M ET')}] Running AMZN covered call monitor...")

    positions = load_positions()
    print(f"Loaded {len(positions)} position(s).")

    mkt = get_market_data()
    print(f"AMZN: ${mkt['price']} ({mkt['change_pct']:+.2f}%)  IV: {mkt['iv']}%")

    option_quotes = get_option_quotes(positions)
    if option_quotes:
        print(f"Option quotes fetched for: {list(option_quotes.keys())}")
    else:
        print("No option quotes available.")

    roll_quotes = get_roll_quotes(positions)
    if roll_quotes:
        print(f"Roll quotes fetched for expiries: {list(roll_quotes.keys())}")
    else:
        print("No roll quotes available.")

    # Always write the price log, even if the alert engine fails
    try:
        alerts, alert_err = run_alerts(positions, mkt, option_quotes, roll_quotes), None
    except Exception as e:
        alerts, alert_err = [], e
    try:
        new_legs = get_new_leg_candidates(positions, mkt)
    except Exception as e:
        _yf_log("new-leg candidates", False, str(e))
        new_legs = None
    save_option_log(positions, mkt, option_quotes, alerts, roll_quotes, new_legs)
    if alert_err:
        raise alert_err

    risk_alerts = [a for a in alerts if a["level"] == "RISK"]
    warn_alerts = [a for a in alerts if a["level"] == "WARN"]
    print(f"Alerts triggered: {len(alerts)} ({len(risk_alerts)} risk, {len(warn_alerts)} warn)")

    # Daily summary: first run at or after 19:30 UTC that hasn't sent today's summary yet.
    # Using a state file avoids the narrow time-window problem (GitHub Actions cron can
    # be delayed by 30-60+ min, causing the exact hour==20 check to miss entirely).
    now_utc   = datetime.now(timezone.utc)
    today_utc = now_utc.strftime("%Y-%m-%d")
    past_summary_window = now_utc.hour > 19 or (now_utc.hour == 19 and now_utc.minute >= 30)
    try:
        already_sent = open(SUMMARY_SENT_FILE).read().strip() == today_utc
    except FileNotFoundError:
        already_sent = False
    is_daily_summary = past_summary_window and not already_sent

    # Send immediately only for RISK alerts; WARNs appear in the daily summary only
    should_send = bool(risk_alerts) or is_daily_summary
    if should_send:
        subject, body = build_email(alerts, positions, mkt, option_quotes)
        send_email(subject, body)
        if is_daily_summary:
            open(SUMMARY_SENT_FILE, "w").write(today_utc)
            print("Daily summary sent.")
        if risk_alerts:
            print(f"RISK alert email sent ({len(risk_alerts)} risk condition(s)).")
    else:
        reason = f"{len(warn_alerts)} warn(s) — held for daily summary" if warn_alerts else "no alerts"
        print(f"Skipping email: {reason}.")

if __name__ == "__main__":
    main()
