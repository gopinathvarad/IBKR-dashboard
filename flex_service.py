"""Read-only Interactive Brokers Flex Web Service client and XML parser."""
from __future__ import annotations

import asyncio
import math
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from xml.etree import ElementTree

SEND_REQUEST_URL = (
    "https://ndcdyn.interactivebrokers.com/AccountManagement/FlexWebService/SendRequest"
)
GET_STATEMENT_URL = (
    "https://ndcdyn.interactivebrokers.com/AccountManagement/FlexWebService/GetStatement"
)
USER_AGENT = "AtlasPortfolio/1.1 Python/3.11"
MAX_RESPONSE_BYTES = 20 * 1024 * 1024
MIN_REQUEST_INTERVAL_SECONDS = 1.1
PENDING_CODES = {1001, 1003, 1004, 1005, 1006, 1007, 1008, 1009, 1019, 1021}


@dataclass(frozen=True)
class HTTPResponse:
    status: int
    body: bytes
    retry_after: str | None = None


class FlexServiceError(Exception):
    """A deliberately sanitized error safe to return from the local API."""

    def __init__(
        self,
        code: str,
        message: str,
        status_code: int,
        *,
        retry_after: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.retry_after = retry_after

    def payload(self) -> dict:
        result = {"status": "pending" if self.status_code == 202 else "error"}
        result["error"] = {"code": self.code, "message": self.message}
        if self.retry_after is not None:
            result["error"]["retry_after_seconds"] = self.retry_after
        return result


def _http_get(url: str, parameters: dict[str, str], timeout: float) -> HTTPResponse:
    """Perform one Flex request without ever including its credential URL in errors."""
    request = Request(
        f"{url}?{urlencode(parameters)}",
        headers={"Accept": "application/xml, text/xml", "User-Agent": USER_AGENT},
        method="GET",
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            body = response.read(MAX_RESPONSE_BYTES + 1)
            if len(body) > MAX_RESPONSE_BYTES:
                raise FlexServiceError(
                    "response_too_large",
                    "The IBKR Flex statement exceeded the safe response-size limit.",
                    502,
                )
            return HTTPResponse(
                status=response.status,
                body=body,
                retry_after=response.headers.get("Retry-After"),
            )
    except HTTPError as exc:
        body = exc.read(MAX_RESPONSE_BYTES + 1)
        if len(body) > MAX_RESPONSE_BYTES:
            body = b""
        return HTTPResponse(exc.code, body, exc.headers.get("Retry-After"))
    except (URLError, TimeoutError, OSError) as exc:
        raise FlexServiceError(
            "network_unavailable",
            "The IBKR Flex service is temporarily unreachable.",
            503,
            retry_after=30,
        ) from exc


class FlexService:
    """Cached, paced, read-only Flex client."""

    def __init__(
        self,
        *,
        token: str | None = None,
        query_id: str | None = None,
        cache_seconds: int | None = None,
        timeout: float = 30,
        transport: Callable[[str, dict[str, str], float], HTTPResponse] = _http_get,
    ) -> None:
        self.token = (token if token is not None else os.getenv("IBKR_FLEX_TOKEN", "")).strip()
        self.query_id = (
            query_id if query_id is not None else os.getenv("IBKR_FLEX_QUERY_ID", "")
        ).strip()
        configured_cache = cache_seconds
        if configured_cache is None:
            try:
                configured_cache = int(os.getenv("IBKR_FLEX_CACHE_SECONDS", "900"))
            except ValueError:
                configured_cache = 900
        self.cache_seconds = max(60, configured_cache)
        self.timeout = timeout
        self.transport = transport
        self._lock = asyncio.Lock()
        self._cached: dict | None = None
        self._cached_at = 0.0
        self._last_request_at = 0.0

    @property
    def configured(self) -> bool:
        placeholders = {"", "PASTE_TOKEN_HERE", "PASTE_QUERY_ID_HERE"}
        return self.token not in placeholders and self.query_id not in placeholders

    async def portfolio(self) -> dict:
        if not self.configured:
            raise FlexServiceError(
                "not_configured",
                "IBKR Flex is not configured. Set IBKR_FLEX_TOKEN and IBKR_FLEX_QUERY_ID server-side.",
                503,
            )

        async with self._lock:
            age = time.monotonic() - self._cached_at
            if self._cached is not None and age < self.cache_seconds:
                return _with_cache_metadata(self._cached, True, max(0, int(age)), self.cache_seconds)

            reference = await self._send_request()
            statement = await self._get_statement(reference)
            parsed = parse_flex_statement(statement)
            self._cached = parsed
            self._cached_at = time.monotonic()
            return _with_cache_metadata(parsed, False, 0, self.cache_seconds)

    async def _send_request(self) -> str:
        response = await self._request(
            SEND_REQUEST_URL,
            {"t": self.token, "q": self.query_id, "v": "3"},
        )
        root = _response_root(response)
        error = _service_error(root, response.status, response.retry_after)
        if error is not None:
            raise error
        reference = _child_text(root, "ReferenceCode")
        if not reference:
            raise FlexServiceError(
                "invalid_response",
                "IBKR did not return a Flex statement reference code.",
                502,
            )
        return reference

    async def _get_statement(self, reference: str) -> bytes:
        for attempt in range(6):
            response = await self._request(
                GET_STATEMENT_URL,
                {"t": self.token, "q": reference, "v": "3"},
            )
            root = _response_root(response)
            error = _service_error(root, response.status, response.retry_after)
            if error is None:
                return response.body
            if error.code != "report_pending":
                raise error
            if attempt < 5:
                await asyncio.sleep(error.retry_after or 2)
        raise FlexServiceError(
            "report_pending",
            "The Flex statement is still being generated. Retry shortly.",
            202,
            retry_after=30,
        )

    async def _request(self, url: str, parameters: dict[str, str]) -> HTTPResponse:
        remaining = MIN_REQUEST_INTERVAL_SECONDS - (time.monotonic() - self._last_request_at)
        if remaining > 0:
            await asyncio.sleep(remaining)
        response = await asyncio.to_thread(self.transport, url, parameters, self.timeout)
        self._last_request_at = time.monotonic()
        return response


def _with_cache_metadata(payload: dict, hit: bool, age: int, ttl: int) -> dict:
    return {**payload, "cache": {"hit": hit, "age_seconds": age, "ttl_seconds": ttl}}


def _parse_xml(body: bytes) -> ElementTree.Element:
    if not body:
        raise FlexServiceError("empty_response", "IBKR returned an empty Flex response.", 502)
    try:
        return ElementTree.fromstring(body)
    except ElementTree.ParseError as exc:
        raise FlexServiceError(
            "invalid_response", "IBKR returned an unreadable Flex response.", 502
        ) from exc


def _response_root(response: HTTPResponse) -> ElementTree.Element:
    try:
        return _parse_xml(response.body)
    except FlexServiceError:
        error = _service_error(ElementTree.Element("Response"), response.status, response.retry_after)
        if error is not None:
            raise error
        raise


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child_text(root: ElementTree.Element, name: str) -> str:
    for child in root.iter():
        if _local_name(child.tag) == name:
            return (child.text or "").strip()
    return ""


def _service_error(
    root: ElementTree.Element, http_status: int, retry_after_header: str | None
) -> FlexServiceError | None:
    status = _child_text(root, "Status").lower()
    code_text = _child_text(root, "ErrorCode")
    try:
        numeric_code = int(code_text)
    except ValueError:
        numeric_code = 0

    if http_status == 429 or numeric_code == 1018:
        retry = _positive_int(retry_after_header) or 60
        return FlexServiceError(
            "rate_limited",
            "IBKR Flex request limit reached. Wait before trying again.",
            429,
            retry_after=retry,
        )
    if numeric_code == 1012:
        return FlexServiceError(
            "token_expired", "The IBKR Flex token has expired. Generate a replacement token.", 401
        )
    if numeric_code == 1015 or http_status in {401, 403}:
        return FlexServiceError(
            "invalid_token", "IBKR rejected the Flex token.", 401
        )
    if numeric_code == 1014:
        return FlexServiceError(
            "invalid_query", "IBKR rejected the Flex Query ID.", 400
        )
    if numeric_code in PENDING_CODES:
        return FlexServiceError(
            "report_pending",
            "The Flex statement is still being generated. Retry shortly.",
            202,
            retry_after=2,
        )
    if http_status >= 500:
        return FlexServiceError(
            "service_unavailable", "The IBKR Flex service is temporarily unavailable.", 503, retry_after=30
        )
    if http_status >= 400 or status in {"fail", "failed", "error"} or numeric_code:
        return FlexServiceError(
            "request_rejected", "IBKR rejected the Flex request.", 502
        )
    return None


def _positive_int(value: str | None) -> int | None:
    try:
        result = int(value or "")
        return result if result > 0 else None
    except ValueError:
        return None


def _attributes(element: ElementTree.Element) -> dict[str, str]:
    return {key.lower(): value.strip() for key, value in element.attrib.items()}


def _value(attributes: dict[str, str], *names: str) -> str | None:
    for name in names:
        result = attributes.get(name.lower())
        if result not in {None, ""}:
            return result
    return None


def _number(attributes: dict[str, str], *names: str) -> float | None:
    raw = _value(attributes, *names)
    if raw is None:
        return None
    try:
        result = float(raw.replace(",", ""))
        return result if math.isfinite(result) else None
    except ValueError:
        return None


def _elements(root: ElementTree.Element, name: str) -> list[ElementTree.Element]:
    return [element for element in root.iter() if _local_name(element.tag) == name]


def _total_row(rows: list[dict]) -> dict | None:
    if not rows:
        return None
    for row in reversed(rows):
        category = str(row.get("asset_category") or "").lower()
        currency = str(row.get("currency") or "").lower()
        if category in {"total", "all"} or currency in {"base_summary", "base"}:
            return row
    return rows[-1]


def parse_flex_statement(body: bytes) -> dict:
    """Normalize selected Flex sections and intentionally omit account identifiers."""
    root = _parse_xml(body)
    if _local_name(root.tag) not in {"FlexQueryResponse", "FlexStatement"}:
        error = _service_error(root, 200, None)
        if error is not None:
            raise error
        raise FlexServiceError("invalid_response", "IBKR returned an unexpected Flex response.", 502)

    tags = {_local_name(element.tag) for element in root.iter()}
    statements = _elements(root, "FlexStatement")
    as_of_values = [
        value
        for statement in statements
        if (value := _value(_attributes(statement), "toDate", "whenGenerated"))
    ]

    holdings = []
    for element in _elements(root, "OpenPosition"):
        attrs = _attributes(element)
        holdings.append(
            {
                "symbol": _value(attrs, "symbol", "underlyingSymbol"),
                "description": _value(attrs, "description"),
                "asset_category": _value(attrs, "assetCategory"),
                "currency": _value(attrs, "currency"),
                "quantity": _number(attrs, "position", "quantity"),
                "mark_price": _number(attrs, "markPrice"),
                "position_value": _number(attrs, "positionValue"),
                "cost_basis": _number(attrs, "costBasisMoney", "costBasis"),
                "unrealized_pnl": _number(attrs, "fifoPnlUnrealized", "unrealizedPnl"),
                "percent_of_nav": _number(attrs, "percentOfNAV"),
                "side": _value(attrs, "side"),
                "as_of": _value(attrs, "reportDate", "date"),
            }
        )

    cash_balances = []
    for element in _elements(root, "CashReportCurrency"):
        attrs = _attributes(element)
        cash_balances.append(
            {
                "currency": _value(attrs, "currency"),
                "starting_cash": _number(attrs, "startingCash"),
                "deposits": _number(attrs, "deposits"),
                "withdrawals": _number(attrs, "withdrawals"),
                "dividends": _number(attrs, "dividends"),
                "interest": _number(attrs, "brokerInterest", "interest"),
                "commissions": _number(attrs, "commissions"),
                "net_trades": _number(attrs, "netTradesSales", "netTrades"),
                "ending_cash": _number(attrs, "endingCash"),
                "ending_settled_cash": _number(attrs, "endingSettledCash"),
            }
        )

    nav_rows = []
    for element in _elements(root, "NetAssetValue"):
        attrs = _attributes(element)
        nav_rows.append(
            {
                "currency": _value(attrs, "currency"),
                "asset_category": _value(attrs, "assetCategory"),
                "cash": _number(attrs, "cash"),
                "stock": _number(attrs, "stock"),
                "options": _number(attrs, "options"),
                "bonds": _number(attrs, "bonds"),
                "funds": _number(attrs, "funds"),
                "total": _number(attrs, "total", "netAssetValue"),
                "as_of": _value(attrs, "reportDate", "date"),
            }
        )

    pnl_rows = []
    for element in _elements(root, "RealizedUnrealizedPerformanceSummary"):
        attrs = _attributes(element)
        if not attrs:
            continue
        pnl_rows.append(
            {
                "symbol": _value(attrs, "symbol", "underlyingSymbol"),
                "asset_category": _value(attrs, "assetCategory"),
                "currency": _value(attrs, "currency"),
                "realized": _number(attrs, "fifoPnlRealized", "realizedPnl"),
                "unrealized": _number(attrs, "fifoPnlUnrealized", "unrealizedPnl"),
                "mark_to_market": _number(attrs, "mtmPnl"),
                "total": _number(attrs, "total", "totalPnl"),
            }
        )

    trades = []
    for element in _elements(root, "Trade"):
        attrs = _attributes(element)
        trades.append(
            {
                "symbol": _value(attrs, "symbol", "underlyingSymbol"),
                "description": _value(attrs, "description"),
                "asset_category": _value(attrs, "assetCategory"),
                "currency": _value(attrs, "currency"),
                "date_time": _value(attrs, "dateTime", "tradeDate"),
                "side": _value(attrs, "buySell", "side"),
                "quantity": _number(attrs, "quantity"),
                "price": _number(attrs, "tradePrice", "price"),
                "proceeds": _number(attrs, "proceeds"),
                "commission": _number(attrs, "ibCommission", "commission"),
                "taxes": _number(attrs, "taxes"),
                "net_cash": _number(attrs, "netCash"),
                "realized_pnl": _number(attrs, "fifoPnlRealized", "realizedPnl"),
            }
        )

    dividends = []
    for element in _elements(root, "CashTransaction"):
        attrs = _attributes(element)
        transaction_type = _value(attrs, "type", "transactionType") or ""
        if "dividend" not in transaction_type.lower():
            continue
        dividends.append(
            {
                "symbol": _value(attrs, "symbol"),
                "description": _value(attrs, "description"),
                "currency": _value(attrs, "currency"),
                "date_time": _value(attrs, "dateTime", "settleDate", "reportDate"),
                "amount": _number(attrs, "amount", "netCash"),
                "type": transaction_type,
            }
        )

    section_tags = {
        "holdings": {"OpenPositions", "OpenPosition"},
        "cash_balances": {"CashReport", "CashReportCurrency"},
        "account_value": {"NetAssetValueSummary", "NetAssetValue"},
        "profit_loss": {
            "RealizedUnrealizedPerformanceSummaryInBase",
            "RealizedUnrealizedPerformanceSummary",
        },
        "trades": {"Trades", "Trade"},
        "dividends": {"CashTransactions", "CashTransaction"},
    }
    sections = {name: bool(expected & tags) for name, expected in section_tags.items()}

    return {
        "status": "ok",
        "source": "ibkr_flex_web_service",
        "fetched_at": datetime.now(timezone.utc).isoformat(),
        "statement_as_of": max(as_of_values) if as_of_values else None,
        "statement_count": len(statements) or 1,
        "sections": sections,
        "missing_sections": [name for name, present in sections.items() if not present],
        "holdings": holdings,
        "cash_balances": cash_balances,
        "account_value": _total_row(nav_rows),
        "account_value_details": nav_rows,
        "profit_loss": _total_row(pnl_rows),
        "profit_loss_details": pnl_rows,
        "trades": trades,
        "dividends": dividends,
    }
