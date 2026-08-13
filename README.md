# Atlas Portfolio for macOS

Atlas Portfolio is a native macOS window around a strictly read-only IBKR portfolio dashboard. It starts a private FastAPI service on `127.0.0.1:8765` and stops that service when the app closes. There are no trading routes and no order-placement calls.

## What is included

- Account KPIs and automatically updating open positions
- IBKR-classified sector allocation with a 30-day SQLite metadata cache
- Daily, one-month, month-to-date, year-to-date and one-year NAV changes
- Daily portfolio equity curve retained locally across app restarts
- Historical and implied-volatility views with paced, cached IBKR requests
- Reconnect backoff, bounded quote aggregation and visible entitlement errors
- Fully offline HTML/CSS/SVG charts; no CDN or browser internet dependency
- A bundled Python 3.11 runtime; Python is not required on the destination Mac

Return figures are simple changes in daily `NetLiquidation`. The local TWS socket API does not provide PortfolioAnalyst cash-flow history, so deposits, withdrawals and transfers can affect the result. Returns become available only after the required baseline dates have been collected.

## Connect TWS or IB Gateway

1. Sign into TWS and open **Global Configuration → API → Settings**.
2. Enable **ActiveX and Socket Clients** and **Read-Only API**.
3. Use socket port `7496` for live TWS or `7497` for paper TWS.
4. Keep TWS running, then open Atlas Portfolio.

The app defaults to port `7496`. To use paper TWS when launching the source server:

```bash
IBKR_PORT=7497 .venv/bin/uvicorn app:app --host 127.0.0.1 --port 8000 --loop asyncio
```

## Develop and test

```bash
python3.11 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m unittest discover -s tests -v
```

Run the safe, read-only TWS smoke test after TWS is ready:

```bash
IBKR_PORT=7496 PYTHONPATH=. .venv/bin/python scripts/verify_tws_readonly.py
```

The output reports counts only; it does not print account identifiers or holdings. If the account has no positions, the connected account check passes and the position check reports `not_applicable_no_positions`.

## Build the self-contained app

The build Mac needs Homebrew Python 3.11 and the project virtual environment. End-user Macs do not.

```bash
chmod +x build_macos_app.sh
./build_macos_app.sh
open "dist/Atlas Portfolio.app"
```

The local cache and backend log are stored in `~/Library/Application Support/AtlasPortfolio/`.

## Optional IBKR Flex statement access

Flex adds read-only statement data without exposing its credential to the browser. In IBKR Portal, create an Activity Flex Query that includes **Open Positions**, **Cash Report**, **NAV Summary in Base**, **Realized/Unrealized Performance Summary in Base**, **Trades**, and **Cash Transactions**. Enable Flex Web Service, then copy the generated token and Query ID.

For source development, create a private `.env` beside `app.py`:

```bash
cp .env.example .env
chmod 600 .env
```

Replace both placeholders in `.env`. The file is ignored by Git. For the packaged macOS app, put the same private file at:

```text
~/Library/Application Support/AtlasPortfolio/.env
```

With the local server running, the normalized statement is available only from the same Mac:

```bash
curl http://127.0.0.1:8000/api/flex/portfolio
```

The JSON contains holdings, cash balances, account value, profit/loss, trades, dividends, source freshness, section availability, and cache state. It deliberately omits the Flex token and IBKR account identifiers. Flex is asynchronous statement reporting rather than streaming market data, so the endpoint caches successful reports for 15 minutes by default. TWS remains the source for live dashboard prices.

## Developer ID signing and notarization

Apple distribution needs credentials belonging to the developer. Store notarization credentials in Keychain once:

```bash
xcrun notarytool store-credentials "atlas-notary" \
  --apple-id "YOUR_APPLE_ID" --team-id "YOUR_TEAM_ID" --password "APP_SPECIFIC_PASSWORD"
```

Then sign and notarize without putting secrets in the repository:

```bash
chmod +x release_macos.sh
APPLE_SIGNING_IDENTITY="Developer ID Application: Your Name (TEAMID)" \
NOTARY_PROFILE="atlas-notary" ./release_macos.sh
```

The release script applies hardened-runtime signing, submits the ZIP with `notarytool`, staples the ticket, and validates Gatekeeper acceptance.
