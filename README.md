# OrbitTrade — local OKX bot dashboard

A responsive FastAPI dashboard for an OKX moving-average crossover bot. The server owns the OKX credentials and SQLite history. It defaults to **DEMO** trading, requires a dashboard password, refuses non-loopback clients, and displays a DEMO/LIVE badge throughout the interface.

> Trading carries substantial risk. The dashboard cannot guarantee execution prices, exchange availability, or loss limits. Keep OKX API withdrawal permissions disabled. LIVE mode is opt-in and can place real orders.

## Step 1: Connect a demo account and use Overview

Requires Python 3.10+.

```bash
cd /path/to/can-we-code
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env
```

Edit `.env`: set a unique `DASHBOARD_PASSWORD`, a random `SESSION_SECRET`, and the three credentials from an **OKX demo-trading API key**. Keep `OKX_FLAG=1`. For example, generate a signing secret with:

```bash
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Start the local server:

```bash
python app.py
```

Open <http://127.0.0.1:8000>, sign in with `DASHBOARD_PASSWORD`, and review the Overview screen. If the demo account cannot be reached, the screen shows the OKX error; balances and P/L are not fabricated. Today's P/L is the sum of USD- and USDT-denominated realized OKX bill P/L for the UTC day. Account equity, positions, and P/L require valid demo API credentials.

Quick local checks:

```bash
curl http://127.0.0.1:8000/health
python -m unittest discover -s tests -v
```

## Step 2: Configure and run the bot

After confirming the Overview connection, configure the pair, moving-average periods, timeframe, trade size, maximum position, daily loss limit, and stop loss under **Strategy** and **Risk**. The app persists these values in `dashboard.sqlite3`. Stop the bot before changing settings. The backend rejects invalid periods and trade sizes above the configured position limit.

**Start bot** enables the strategy loop. It evaluates closed candles, uses market orders only on a crossover, checks the daily loss and position limits before submitting, and queries OKX for each submitted order's status. An order is recorded as filled only when OKX reports `filled` and a nonzero fill size. Stop halts the loop; Emergency stop also attempts to cancel pending orders. Neither action closes open positions. **Close all positions** is a separate, confirmation-gated action.

## Chart, history, and runtime notes

- **Chart** refreshes OKX candles periodically and shows buy/sell markers for filled orders recorded by this dashboard.
- **History & logs** contains dashboard-submitted orders, bot actions, risk events, and API errors.
- Keep the server running only on the machine where you use the dashboard. The built-in launcher binds `127.0.0.1`, which allows local browser use and VS Code's local port forwarding without exposing a network listener.
- Do not use a public tunnel or change the bind address. There is no CORS access, and browser responses never include API credentials.
- Use a dedicated demo key for Step 1. For a deliberate LIVE deployment, set `OKX_FLAG=0` and provide a separately permissioned live key in the server environment. Restart the server and verify the persistent **LIVE** indicators and warning before starting the bot. LIVE mode is not needed to run the dashboard.
- The signed login cookie is HTTP-only, SameSite strict, and expires after 12 hours. On a trusted local machine, protect `.env` and `dashboard.sqlite3` with filesystem permissions.

## Tests

```bash
python -m unittest discover -s tests -v
```