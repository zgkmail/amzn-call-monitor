# AMZN Covered Call Monitor

Automated alert system for your AMZN covered call ladder.
Runs on GitHub Actions, started by a cron-job.org job — no server, no computer left on.

## What it does

- Checks AMZN price hourly at :30 on weekdays, 13:30–21:30 UTC (8:30am–4:30pm ET in winter, 9:30am–5:30pm ET in summer), so the 4pm close is captured. An external cron-job.org job starts each run through the GitHub `workflow_dispatch` API; the workflow has no GitHub `schedule` trigger, because GitHub's cron ran hours late or not at all.
- Sends Gmail alerts to zgkmail@gmail.com when:
  - AMZN is within 2% of any strike (assignment risk)
  - AMZN is within 4% of any strike (early warning)
  - A leg hits 21 days to expiry (roll trigger)
  - Earnings are within 14 days and a leg spans the date
  - AMZN drops more than 5% in a day
- Sends a daily summary email at ~4pm ET regardless

## Setup (one-time, ~10 minutes)

### Step 1 — Create Gmail App Password
1. Go to myaccount.google.com → Security → 2-Step Verification (must be enabled)
2. Search "App passwords" → create one named "AMZN Monitor"
3. Copy the 16-character password shown (you won't see it again)

### Step 2 — Add GitHub Secrets
In your repo: Settings → Secrets and variables → Actions → New repository secret

| Secret name     | Value                                      |
|-----------------|--------------------------------------------|
| `GMAIL_FROM`    | Your Gmail address (e.g. you@gmail.com)    |
| `GMAIL_APP_PASS`| The 16-char app password from Step 1       |

### Step 3 — Enable Actions
Go to the Actions tab in your repo → click "I understand my workflows, go ahead and enable them"

### Step 4 — Test it
Actions tab → "AMZN Covered Call Monitor" → "Run workflow" → Run
Check your inbox within 1–2 minutes.

## Managing positions

Edit `positions.json` directly on GitHub (click the file → pencil icon):

### Add a new leg
```json
{
  "leg": "1m",
  "contracts": 4,
  "strike": 275,
  "expiry": "2026-06-20",
  "premium": 4.20,
  "option_symbol": "AMZN260620C00275000",
  "notes": "Optional note"
}
```

### Roll a leg
Find the entry in positions.json → update `strike`, `expiry`, and `premium` → commit.

### Close / expire a leg
Delete that entry from the array → commit.

## Adjusting alert thresholds

Edit the constants at the top of `monitor.py`:

| Variable             | Default | Meaning                              |
|----------------------|---------|--------------------------------------|
| `ASSIGNMENT_ZONE_PCT`| 2.0     | % OTM that triggers red alert        |
| `WARN_ZONE_PCT`      | 4.0     | % OTM that triggers yellow warning   |
| `ROLL_DTE_TRIGGER`   | 21      | Days to expiry that triggers roll alert |
| `LOSS_MULTIPLE`      | 2.0     | Call value / premium sold for loss alert |
| `DROP_ALERT_PCT`     | 5.0     | AMZN daily drop % to alert           |
| `EARNINGS_WARN_DAYS` | 14      | Days before earnings to start warning |

## Market data: Tradier (real-time) with Yahoo fallback

`market_data.py` serves all quotes and option chains.

- **Tradier** (used when `TRADIER_TOKEN` is set): real-time AMZN quote and option
  chains, plus ORATS greeks (delta, gamma, theta, vega, IV) that Tradier refreshes
  about once an hour during market hours. Needs a Tradier brokerage account's
  production token (sandbox tokens are delayed and have no greeks; point
  `TRADIER_BASE_URL` at `https://sandbox.tradier.com/v1` to use one).
- **Yahoo Finance** (fallback): ~15 min delayed, no greeks. Used when no token is
  set, and per request whenever a Tradier call fails.

Setup: add the `TRADIER_TOKEN` repository secret (`gh secret set TRADIER_TOKEN`).

## option_prices.json (read by the Google Sheet and the morning brief)

Written on every run. The v1 keys are unchanged; schema v2 only adds keys.

| Key | Meaning |
|-----|---------|
| `as_of_et`, `as_of_utc` | When the monitor ran |
| `amzn_price`, `change_pct` | AMZN last price and % change vs. previous close |
| `schema_version` | `2` |
| `source`, `realtime` | `tradier`, `yahoo` or `mixed`; `true` only when all data came from Tradier |
| `underlying` | last, bid, ask, prev_close, change, change_pct, open, high, low, volume, avg_volume, week_52_high/low, quote_time_et |
| `iv_atm_30d` | At-the-money IV (%) of the expiry nearest 30 DTE |
| `earnings` | `date`, `days_until`, `confirmed` (false while the date is an estimate), `stale` (true once the date in monitor.py has passed) |
| `portfolio` | open_legs, contracts, shares_covered, premium_collected, cost_to_close (at ask), unrealized_pnl (at mid), delta_shares (share-equivalent delta of the short calls), theta_per_day ($ earned per day) |
| `alerts` | Current alert `level` (RISK/WARN) and `title` |
| `legs[]` | v1: leg, symbol, strike, expiry, dte, premium_sold, bid, ask, mid, profit_pct |
| `legs[]` (v2) | occ_symbol, contracts, otm_pct, last, volume, open_interest, iv (%), delta, gamma, theta, vega (per share), greeks_as_of, cost_to_close, unrealized_pnl, notes |
| `legs[].roll_candidates[]` | Same strike, +$5 and +$10 on the first 2 expiries after the leg that are at least 31 DTE (qualified covered call minimum): expiry, dte, strike, bid, ask, mid, delta, iv, net_credit (new bid − current ask, per share) |
| `new_leg_candidates` | `window` (DTE and OTM bounds, premium floor) and `expiries[]`: up to 5 unheld expiries, those 31–60 DTE first (more than 30 days, the qualified covered call minimum), then the nearest up to 100 DTE if the window has fewer, each with `dte`, `in_window`, `days_from_nearest_leg`, `spans_earnings` (null if the earnings date is stale) and `strikes[]` ($5 strikes 3–20% OTM): strike, otm_pct, bid, ask, mid, delta, iv, open_interest, volume, yield_pct (mid ÷ spot), yield_60d_pct (scaled to 60 DTE by √(60/dte), since premium grows roughly with √time), meets_floor (yield_60d_pct ≥ 2%), premium_6_contracts |

Greeks and `iv` are `null` when the data came from Yahoo. `new_leg_candidates` is `null` if that fetch failed.
