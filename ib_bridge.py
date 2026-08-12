"""IBKR client bridge for strictly read-only portfolio monitoring."""
from __future__ import annotations

import asyncio
import calendar
import json
import logging
import math
import os
import sqlite3
import time
from collections import deque
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ib_insync import IB, Stock

LOG = logging.getLogger(__name__)


def _number(value: Any) -> float:
    """Convert IB's mixed numeric values to finite floats, defaulting to zero."""
    try:
        result = float(value)
        return result if math.isfinite(result) else 0.0
    except (TypeError, ValueError):
        return 0.0


def _months_before(day: date, months: int) -> date:
    month_index = day.year * 12 + day.month - 1 - months
    year, zero_based_month = divmod(month_index, 12)
    month = zero_based_month + 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def calculate_period_returns(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Calculate date-based NAV changes from durable daily observations.

    Returns are deliberately nullable when the cache does not reach the required
    baseline. They are simple NAV changes, so external cash flows can affect them.
    """
    points: dict[date, float] = {}
    for row in rows:
        try:
            day = date.fromisoformat(str(row["date"])[:10])
            nav = float(row["value"])
        except (KeyError, TypeError, ValueError):
            continue
        if math.isfinite(nav) and nav > 0:
            points[day] = nav
    ordered = sorted(points.items())
    if not ordered:
        return {
            "periods": {key: None for key in ("one_day", "one_month", "month_to_date", "year_to_date", "one_year")},
            "coverage": {"start": None, "end": None, "observations": 0},
            "methodology": "Simple change in daily NetLiquidation; not adjusted for deposits or withdrawals.",
            "cash_flow_adjusted": False,
        }

    latest_day, latest_nav = ordered[-1]

    def value_on_or_before(target: date) -> float | None:
        candidates = [value for day, value in ordered if day <= target and day < latest_day]
        return candidates[-1] if candidates else None

    def change_from(baseline: float | None) -> float | None:
        return (latest_nav / baseline - 1.0) if baseline and baseline > 0 else None

    previous_observation = ordered[-2][1] if len(ordered) > 1 else None
    month_start = latest_day.replace(day=1)
    year_start = latest_day.replace(month=1, day=1)
    periods = {
        "one_day": change_from(previous_observation),
        "one_month": change_from(value_on_or_before(_months_before(latest_day, 1))),
        "month_to_date": change_from(value_on_or_before(month_start - timedelta(days=1))),
        "year_to_date": change_from(value_on_or_before(year_start - timedelta(days=1))),
        "one_year": change_from(value_on_or_before(latest_day - timedelta(days=365))),
    }
    return {
        "periods": periods,
        "coverage": {
            "start": ordered[0][0].isoformat(),
            "end": latest_day.isoformat(),
            "observations": len(ordered),
        },
        "methodology": "Simple change in daily NetLiquidation; not adjusted for deposits or withdrawals.",
        "cash_flow_adjusted": False,
    }


class SQLiteCache:
    """Local retention for account history, contract metadata, and HMDS responses."""

    def __init__(self, database_path: str) -> None:
        Path(database_path).parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(database_path, check_same_thread=False)
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS snapshots (
                captured_at TEXT PRIMARY KEY,
                payload TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS daily_nav (
                trading_date TEXT PRIMARY KEY,
                captured_at TEXT NOT NULL,
                nav REAL NOT NULL,
                currency TEXT NOT NULL,
                realized_pnl REAL NOT NULL,
                unrealized_pnl REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sector_cache (
                con_id INTEGER PRIMARY KEY,
                sector TEXT NOT NULL,
                industry TEXT NOT NULL,
                category TEXT NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS historical_cache (
                cache_key TEXT PRIMARY KEY,
                saved_at REAL NOT NULL,
                payload TEXT NOT NULL
            );
            """
        )
        self.connection.commit()
        self._backfill_daily_nav()

    def _backfill_daily_nav(self) -> None:
        """Migrate the last valid legacy snapshot from each day into daily NAV."""
        rows = self.connection.execute(
            "SELECT captured_at, payload FROM snapshots ORDER BY captured_at"
        ).fetchall()
        for captured_at, payload in rows:
            try:
                kpis = json.loads(payload).get("kpis", {})
                nav = _number(kpis.get("net_liquidation"))
                captured = datetime.fromisoformat(captured_at)
            except (AttributeError, TypeError, ValueError, json.JSONDecodeError):
                continue
            if nav <= 0:
                continue
            self.connection.execute(
                """INSERT OR REPLACE INTO daily_nav
                   (trading_date, captured_at, nav, currency, realized_pnl, unrealized_pnl)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    captured.date().isoformat(),
                    captured_at,
                    nav,
                    str(kpis.get("currency") or "USD"),
                    _number(kpis.get("realized_pnl")),
                    _number(kpis.get("unrealized_pnl")),
                ),
            )
        self.connection.commit()

    def save_snapshot(self, payload: dict[str, Any], captured_at: datetime | None = None) -> None:
        now = captured_at or datetime.now(timezone.utc)
        self.connection.execute(
            "INSERT OR REPLACE INTO snapshots(captured_at, payload) VALUES (?, ?)",
            (now.isoformat(), json.dumps(payload)),
        )
        self.connection.commit()

    def prune_snapshots(self, retention_days: int = 14, now: datetime | None = None) -> None:
        cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=retention_days)
        self.connection.execute("DELETE FROM snapshots WHERE captured_at < ?", (cutoff.isoformat(),))
        self.connection.commit()

    def save_daily_nav(self, kpis: dict[str, Any], captured_at: datetime | None = None) -> None:
        now = captured_at or datetime.now(timezone.utc)
        nav = _number(kpis.get("net_liquidation"))
        if nav <= 0:
            return
        self.connection.execute(
            """INSERT OR REPLACE INTO daily_nav
               (trading_date, captured_at, nav, currency, realized_pnl, unrealized_pnl)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (
                now.date().isoformat(),
                now.isoformat(),
                nav,
                str(kpis.get("currency") or "USD"),
                _number(kpis.get("realized_pnl")),
                _number(kpis.get("unrealized_pnl")),
            ),
        )
        self.connection.commit()

    def daily_nav(self, limit: int = 2500) -> list[dict[str, Any]]:
        rows = self.connection.execute(
            """SELECT trading_date, captured_at, nav, currency
               FROM daily_nav ORDER BY trading_date DESC LIMIT ?""",
            (limit,),
        ).fetchall()
        return [
            {"date": day, "time": captured_at, "value": nav, "currency": currency}
            for day, captured_at, nav, currency in reversed(rows)
        ]

    def get_sector(self, con_id: int, ttl_days: int = 30) -> dict[str, str] | None:
        row = self.connection.execute(
            "SELECT sector, industry, category, updated_at FROM sector_cache WHERE con_id = ?", (con_id,)
        ).fetchone()
        if not row or time.time() - row[3] > ttl_days * 86400:
            return None
        return {"sector": row[0], "industry": row[1], "category": row[2]}

    def save_sector(self, con_id: int, sector: str, industry: str = "", category: str = "") -> None:
        self.connection.execute(
            """INSERT OR REPLACE INTO sector_cache
               (con_id, sector, industry, category, updated_at) VALUES (?, ?, ?, ?, ?)""",
            (con_id, sector, industry, category, time.time()),
        )
        self.connection.commit()

    def get_historical(self, key: str, ttl_seconds: int = 3600) -> dict[str, Any] | None:
        row = self.connection.execute(
            "SELECT saved_at, payload FROM historical_cache WHERE cache_key = ?", (key,)
        ).fetchone()
        if row and time.time() - row[0] < ttl_seconds:
            return json.loads(row[1])
        return None

    def save_historical(self, key: str, payload: dict[str, Any]) -> None:
        self.connection.execute(
            "INSERT OR REPLACE INTO historical_cache(cache_key, saved_at, payload) VALUES (?, ?, ?)",
            (key, time.time(), json.dumps(payload)),
        )
        self.connection.commit()

    def close(self) -> None:
        self.connection.close()


@dataclass
class ConnectionState:
    connected: bool = False
    host: str = "127.0.0.1"
    port: int = 7496
    message: str = "Starting connector"
    updated_at: str = ""


class IBBridge:
    """Own the single read-only IB socket and expose browser-safe data."""

    def __init__(self) -> None:
        running_loop = asyncio.get_running_loop()
        asyncio.set_event_loop(running_loop)
        import eventkit.event as eventkit_event
        import eventkit.util as eventkit_util

        eventkit_event.main_event_loop = running_loop
        eventkit_util.main_event_loop = running_loop
        self.host = os.getenv("IBKR_HOST", "127.0.0.1")
        self.port = int(os.getenv("IBKR_PORT", "7496"))
        self.client_id = int(os.getenv("IBKR_CLIENT_ID", "101"))
        self.account = os.getenv("IBKR_ACCOUNT", "")
        self.ib = IB()
        self.cache = SQLiteCache(os.getenv("IBKR_CACHE_DB", "data/ibkr_dashboard.sqlite3"))
        self.state = ConnectionState(host=self.host, port=self.port)
        self.market_data = {
            "status": "waiting",
            "message": "Waiting for held-position market data",
            "updated_at": "",
        }
        self._reconnect_task: asyncio.Task[None] | None = None
        self._refresh_task: asyncio.Task[None] | None = None
        self._historical_lock = asyncio.Lock()
        self._contract_details_lock = asyncio.Lock()
        self._last_historical_request = 0.0
        self._last_prune = 0.0
        self._tick_buffer: deque[dict[str, Any]] = deque(maxlen=500)
        self._tickers: dict[int, Any] = {}
        self._account_updates_active: str | None = None
        self._pnl_subscriptions: dict[int, Any] = {}
        self._daily_pnls: dict[int, float] = {}
        self._latest_positions: list[dict[str, Any]] = []
        self._latest_kpis: dict[str, Any] = self._empty_kpis()
        self.ib.disconnectedEvent += self._on_disconnected
        self.ib.pendingTickersEvent += self._on_tickers
        self.ib.pnlSingleEvent += self._on_pnl_single
        self.ib.errorEvent += self._on_ib_error

    @staticmethod
    def _empty_kpis() -> dict[str, Any]:
        return {
            "net_liquidation": 0.0,
            "realized_pnl": 0.0,
            "unrealized_pnl": 0.0,
            "available_funds": 0.0,
            "buying_power": 0.0,
            "currency": "USD",
        }

    @staticmethod
    def next_reconnect_delay(current: int) -> int:
        return min(max(current, 1) * 2, 30)

    async def start(self) -> None:
        self._reconnect_task = asyncio.create_task(self._reconnect_loop(), name="ibkr-reconnect")
        self._refresh_task = asyncio.create_task(self._refresh_loop(), name="ibkr-refresh")

    async def stop(self) -> None:
        tasks = [task for task in (self._reconnect_task, self._refresh_task) if task]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self.ib.isConnected():
            self.ib.disconnect()
        self.cache.close()

    def _on_disconnected(self) -> None:
        self.state.connected = False
        self._account_updates_active = None
        self.state.message = "Socket disconnected — reconnecting"
        self.state.updated_at = datetime.now(timezone.utc).isoformat()

    def _on_ib_error(self, req_id: int, error_code: int, error_string: str, contract: Any = None) -> None:
        """Surface pacing and entitlement failures without breaking the socket loop."""
        now = datetime.now(timezone.utc).isoformat()
        if error_code in {354, 10089, 10090, 10167}:
            self.market_data = {
                "status": "permission_required",
                "message": "Live quotes are unavailable for one or more holdings; check IBKR market-data permissions.",
                "updated_at": now,
            }
        elif error_code in {162, 420, 10147}:
            self.market_data = {
                "status": "paced",
                "message": "IBKR pacing limit reached; cached data remains visible while requests cool down.",
                "updated_at": now,
            }

    def _on_tickers(self, tickers: set[Any]) -> None:
        """Aggregate into a bounded buffer and never block IB's socket loop."""
        for ticker in tickers:
            price = _number(ticker.marketPrice())
            if not price:
                continue
            con_id = int(getattr(ticker.contract, "conId", 0))
            symbol = ticker.contract.localSymbol or ticker.contract.symbol
            self._tick_buffer.append({"con_id": con_id, "symbol": symbol, "price": price, "at": time.time()})
            market_type = int(getattr(ticker, "marketDataType", 0) or 0)
            label = {1: "Live", 2: "Frozen", 3: "Delayed", 4: "Delayed frozen"}.get(market_type, "Streaming")
            self.market_data = {
                "status": "live" if market_type in {0, 1} else "delayed",
                "message": f"{label} quotes received from IBKR",
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
            for position in self._latest_positions:
                if position["con_id"] == con_id:
                    position["market_price"] = price
                    position["market_value"] = price * position["quantity"]
                    position["unrealized_pnl"] = (price - position["average_cost"]) * position["quantity"]
                    cost = abs(position["average_cost"] * position["quantity"])
                    position["total_return_pct"] = position["unrealized_pnl"] / cost * 100 if cost else 0.0

    def _on_pnl_single(self, pnl: Any) -> None:
        con_id = int(getattr(pnl, "conId", 0))
        self._daily_pnls[con_id] = _number(getattr(pnl, "dailyPnL", 0))
        for position in self._latest_positions:
            if position["con_id"] == con_id:
                position["daily_pnl"] = self._daily_pnls[con_id]

    async def _reconnect_loop(self) -> None:
        delay = 1
        while True:
            try:
                if not self.ib.isConnected():
                    self.state.message = f"Connecting to TWS/Gateway at {self.host}:{self.port}"
                    self.state.updated_at = datetime.now(timezone.utc).isoformat()
                    await self.ib.connectAsync(
                        self.host, self.port, clientId=self.client_id, timeout=8, readonly=True
                    )
                    if not self.account and self.ib.managedAccounts():
                        self.account = self.ib.managedAccounts()[0]
                    if self.account:
                        await self.ib.reqAccountUpdatesAsync(self.account)
                        self._account_updates_active = self.account
                    self.state.connected = True
                    self.state.message = "Connected (read-only monitoring)"
                    self.state.updated_at = datetime.now(timezone.utc).isoformat()
                    delay = 1
                    await self.refresh()
                await asyncio.sleep(2)
            except asyncio.CancelledError:
                raise
            except ConnectionRefusedError:
                self.state.connected = False
                self.state.message = (
                    f"IBKR API is not listening at {self.host}:{self.port}. Start TWS/IB Gateway and enable its API socket."
                )
                self.state.updated_at = datetime.now(timezone.utc).isoformat()
                await asyncio.sleep(delay)
                delay = self.next_reconnect_delay(delay)
            except Exception as exc:
                self.state.connected = False
                self.state.message = f"Unavailable: {type(exc).__name__}; retrying in {delay}s"
                self.state.updated_at = datetime.now(timezone.utc).isoformat()
                LOG.warning("IBKR connection failed: %s", exc)
                await asyncio.sleep(delay)
                delay = self.next_reconnect_delay(delay)

    async def _refresh_loop(self) -> None:
        while True:
            try:
                if self.ib.isConnected():
                    await self.refresh()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                LOG.warning("IBKR refresh failed: %s", exc)
            await asyncio.sleep(5)

    async def _sector_for(self, contract: Any) -> tuple[str, str]:
        fallback = self._sector_hint(contract)
        con_id = int(getattr(contract, "conId", 0))
        if getattr(contract, "secType", "") != "STK" or not con_id:
            return fallback, "asset_class_fallback"
        cached = self.cache.get_sector(con_id)
        if cached:
            return cached["sector"], "ibkr_contract_details_cache"
        try:
            async with self._contract_details_lock:
                details = await self.ib.reqContractDetailsAsync(contract)
                await asyncio.sleep(0.25)
            first = details[0] if details else None
            industry = str(getattr(first, "industry", "") or "").strip()
            category = str(getattr(first, "category", "") or "").strip()
            sector = industry or category or fallback
            if first and (industry or category):
                self.cache.save_sector(con_id, sector, industry, category)
                return sector, "ibkr_contract_details"
        except Exception as exc:
            LOG.info("Sector details unavailable for conId %s: %s", con_id, exc)
        return fallback, "asset_class_fallback"

    async def refresh(self) -> None:
        """Read account state and maintain subscriptions for current holdings only."""
        if not self.ib.isConnected():
            return
        if self.account and self._account_updates_active != self.account:
            await self.ib.reqAccountUpdatesAsync(self.account)
            self._account_updates_active = self.account
        summary = await self.ib.accountSummaryAsync(account=self.account or "")
        values = {row.tag: row for row in summary if getattr(row, "tag", None)}
        currency = getattr(values.get("NetLiquidation"), "currency", "USD") or "USD"
        portfolio = self.ib.portfolio(self.account or "")
        positions: list[dict[str, Any]] = []
        active_con_ids: set[int] = set()
        for item in portfolio:
            contract = item.contract
            con_id = int(getattr(contract, "conId", 0))
            active_con_ids.add(con_id)
            symbol = contract.localSymbol or contract.symbol
            average_cost = _number(item.averageCost)
            market_price = _number(item.marketPrice)
            quantity = _number(item.position)
            unrealized = _number(item.unrealizedPNL)
            cost = abs(average_cost * quantity)
            sector, sector_source = await self._sector_for(contract)
            positions.append(
                {
                    "symbol": symbol,
                    "con_id": con_id,
                    "asset_class": contract.secType,
                    "sector": sector,
                    "sector_source": sector_source,
                    "quantity": quantity,
                    "average_cost": average_cost,
                    "market_price": market_price,
                    "market_value": _number(item.marketValue),
                    "daily_pnl": self._daily_pnls.get(con_id, 0.0),
                    "unrealized_pnl": unrealized,
                    "total_return_pct": (unrealized / cost * 100) if cost else 0.0,
                }
            )
            if con_id not in self._tickers:
                self._tickers[con_id] = self.ib.reqMktData(contract, "", False, False)
            if con_id not in self._pnl_subscriptions and self.account:
                self._pnl_subscriptions[con_id] = self.ib.reqPnLSingle(self.account, "", con_id)

        for con_id in set(self._tickers) - active_con_ids:
            ticker = self._tickers.pop(con_id)
            self.ib.cancelMktData(ticker.contract)
        for con_id in set(self._pnl_subscriptions) - active_con_ids:
            self._pnl_subscriptions.pop(con_id, None)
            self._daily_pnls.pop(con_id, None)
            if self.account:
                self.ib.cancelPnLSingle(self.account, "", con_id)

        kpis = {
            "net_liquidation": _number(getattr(values.get("NetLiquidation"), "value", 0)),
            "realized_pnl": _number(getattr(values.get("RealizedPnL"), "value", 0)),
            "unrealized_pnl": sum(p["unrealized_pnl"] for p in positions),
            "available_funds": _number(getattr(values.get("AvailableFunds"), "value", 0)),
            "buying_power": _number(getattr(values.get("BuyingPower"), "value", 0)),
            "currency": currency,
        }
        self._latest_positions, self._latest_kpis = positions, kpis
        now = datetime.now(timezone.utc)
        self.cache.save_snapshot({"kpis": kpis, "positions": positions}, now)
        self.cache.save_daily_nav(kpis, now)
        if time.monotonic() - self._last_prune > 3600:
            self.cache.prune_snapshots(now=now)
            self._last_prune = time.monotonic()

    @staticmethod
    def _sector_hint(contract: Any) -> str:
        return {"STK": "Equities", "OPT": "Options", "FUT": "Futures", "CASH": "Cash"}.get(
            getattr(contract, "secType", ""), "Other"
        )

    def _performance_summary(self) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        equity_curve = self.cache.daily_nav()
        return equity_curve, calculate_period_returns(equity_curve)

    def dashboard(self) -> dict[str, Any]:
        allocations: dict[str, float] = {}
        for position in self._latest_positions:
            allocations[position["sector"]] = allocations.get(position["sector"], 0) + abs(position["market_value"])
        equity_curve, returns = self._performance_summary()
        return {
            "connection": asdict(self.state),
            "market_data": self.market_data,
            "kpis": self._latest_kpis,
            "positions": self._latest_positions,
            "allocation": [{"label": label, "value": value} for label, value in allocations.items()],
            "performance": {"equity_curve": equity_curve, "returns": returns},
            "read_only": True,
            "refresh_seconds": 5,
            "as_of": datetime.now(timezone.utc).isoformat(),
        }

    async def performance(self, symbol: str) -> dict[str, Any]:
        symbol = symbol.upper().strip()
        equity_curve, returns = self._performance_summary()
        base = {"symbol": symbol, "equity_curve": equity_curve, "returns": returns}
        if not self.ib.isConnected():
            return {**base, "volatility": [], "message": self.state.message, "implied_volatility": None, "iv_available": False}
        key = f"daily-volatility-v2:{symbol}"
        cached = self.cache.get_historical(key)
        if cached:
            return {**cached, **base, **await self._current_iv(symbol)}
        async with self._historical_lock:
            elapsed = time.monotonic() - self._last_historical_request
            if elapsed < 10:
                await asyncio.sleep(10 - elapsed)
            contract = Stock(symbol, "SMART", "USD")
            await self.ib.qualifyContractsAsync(contract)
            bars = await self.ib.reqHistoricalDataAsync(
                contract,
                endDateTime="",
                durationStr="1 Y",
                barSizeSetting="1 day",
                whatToShow="TRADES",
                useRTH=True,
            )
            self._last_historical_request = time.monotonic()
        closes = [_number(bar.close) for bar in bars]
        records: list[dict[str, Any]] = []
        for index in range(21, len(closes)):
            window = closes[index - 20 : index + 1]
            log_returns = [
                math.log(window[i] / window[i - 1])
                for i in range(1, len(window))
                if window[i] > 0 and window[i - 1] > 0
            ]
            mean = sum(log_returns) / len(log_returns) if log_returns else 0
            variance = sum((item - mean) ** 2 for item in log_returns) / max(len(log_returns) - 1, 1)
            records.append(
                {"time": bars[index].date.isoformat(), "hv": math.sqrt(variance) * math.sqrt(252) * 100, "close": closes[index]}
            )
        current_hv = records[-1]["hv"] if records else None
        hv_percentile = (
            sum(point["hv"] <= current_hv for point in records) / len(records) * 100
            if records and current_hv is not None
            else None
        )
        historical = {"volatility": records, "hv_percentile": hv_percentile}
        self.cache.save_historical(key, historical)
        return {**historical, **base, **await self._current_iv(symbol)}

    async def _current_iv(self, symbol: str) -> dict[str, Any]:
        try:
            contract = Stock(symbol, "SMART", "USD")
            await self.ib.qualifyContractsAsync(contract)
            ticker = self.ib.reqMktData(contract, "106", True, False)
            await asyncio.sleep(1.2)
            self.ib.cancelMktData(contract)
            raw_iv = _number(getattr(ticker, "impliedVolatility", 0))
            implied_volatility = raw_iv * 100 if 0 < raw_iv <= 3 else raw_iv
            return {"implied_volatility": implied_volatility or None, "iv_available": bool(implied_volatility)}
        except Exception as exc:
            LOG.info("Live IV unavailable for %s: %s", symbol, exc)
            return {"implied_volatility": None, "iv_available": False}
