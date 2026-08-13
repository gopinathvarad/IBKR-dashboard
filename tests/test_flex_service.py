import unittest
from unittest.mock import AsyncMock, patch

from flex_service import FlexService, FlexServiceError, HTTPResponse, parse_flex_statement


STATEMENT_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<FlexQueryResponse queryName="Dashboard">
  <FlexStatements count="1">
    <FlexStatement accountId="REDACT-ME" fromDate="20260801" toDate="20260812">
      <OpenPositions>
        <OpenPosition symbol="AAPL" description="APPLE INC" assetCategory="STK"
          currency="USD" position="5" markPrice="225.5" positionValue="1127.5"
          costBasisMoney="1000" fifoPnlUnrealized="127.5" percentOfNAV="10" />
      </OpenPositions>
      <CashReport>
        <CashReportCurrency currency="USD" startingCash="500" deposits="100"
          withdrawals="0" dividends="12.5" commissions="-1" endingCash="611.5"
          endingSettledCash="611.5" />
      </CashReport>
      <NetAssetValueSummary>
        <NetAssetValue currency="BASE_SUMMARY" assetCategory="Total" cash="611.5"
          stock="1127.5" total="1739" reportDate="20260812" />
      </NetAssetValueSummary>
      <RealizedUnrealizedPerformanceSummaryInBase>
        <RealizedUnrealizedPerformanceSummary currency="BASE_SUMMARY" assetCategory="Total"
          fifoPnlRealized="22" fifoPnlUnrealized="127.5" mtmPnl="149.5" total="149.5" />
      </RealizedUnrealizedPerformanceSummaryInBase>
      <Trades>
        <Trade accountId="REDACT-ME" symbol="AAPL" assetCategory="STK" currency="USD"
          dateTime="20260801;093000" buySell="BUY" quantity="5" tradePrice="200"
          proceeds="-1000" ibCommission="-1" netCash="-1001" />
      </Trades>
      <CashTransactions>
        <CashTransaction accountId="REDACT-ME" symbol="AAPL" currency="USD"
          dateTime="20260808" type="Dividends" description="AAPL DIVIDEND" amount="12.5" />
      </CashTransactions>
    </FlexStatement>
  </FlexStatements>
</FlexQueryResponse>"""


def success(reference: str = "123456") -> bytes:
    return (
        "<FlexStatementResponse><Status>Success</Status>"
        f"<ReferenceCode>{reference}</ReferenceCode>"
        "<Url>https://example.invalid/GetStatement</Url></FlexStatementResponse>"
    ).encode()


def failure(code: int) -> bytes:
    return (
        "<FlexStatementResponse><Status>Fail</Status>"
        f"<ErrorCode>{code}</ErrorCode><ErrorMessage>redacted</ErrorMessage>"
        "</FlexStatementResponse>"
    ).encode()


class FlexParserTest(unittest.TestCase):
    def test_statement_is_normalized_without_account_identifiers(self) -> None:
        result = parse_flex_statement(STATEMENT_XML)
        self.assertEqual(result["holdings"][0]["symbol"], "AAPL")
        self.assertEqual(result["holdings"][0]["position_value"], 1127.5)
        self.assertEqual(result["cash_balances"][0]["ending_cash"], 611.5)
        self.assertEqual(result["account_value"]["total"], 1739)
        self.assertEqual(result["profit_loss"]["realized"], 22)
        self.assertEqual(result["trades"][0]["side"], "BUY")
        self.assertEqual(result["dividends"][0]["amount"], 12.5)
        self.assertFalse(result["missing_sections"])
        self.assertNotIn("REDACT-ME", str(result))

    def test_missing_sections_are_explicit(self) -> None:
        result = parse_flex_statement(
            b"<FlexQueryResponse><FlexStatements><FlexStatement toDate='20260812' />"
            b"</FlexStatements></FlexQueryResponse>"
        )
        self.assertEqual(set(result["missing_sections"]), set(result["sections"]))


class FlexClientTest(unittest.IsolatedAsyncioTestCase):
    async def test_two_step_flow_is_cached_and_uses_fixed_statement_endpoint(self) -> None:
        responses = [HTTPResponse(200, success()), HTTPResponse(200, STATEMENT_XML)]
        calls = []

        def transport(url, parameters, timeout):
            calls.append((url, parameters, timeout))
            return responses.pop(0)

        service = FlexService(
            token="test-token-not-a-secret",
            query_id="654321",
            cache_seconds=900,
            transport=transport,
        )
        with patch("flex_service.asyncio.sleep", new=AsyncMock()):
            first = await service.portfolio()
            second = await service.portfolio()

        self.assertEqual(len(calls), 2)
        self.assertTrue(calls[0][0].endswith("/SendRequest"))
        self.assertTrue(calls[1][0].endswith("/GetStatement"))
        self.assertEqual(calls[1][1]["q"], "123456")
        self.assertFalse(first["cache"]["hit"])
        self.assertTrue(second["cache"]["hit"])
        self.assertNotIn("test-token-not-a-secret", str(first))

    async def test_pending_report_is_polled_then_returned(self) -> None:
        responses = [
            HTTPResponse(200, success()),
            HTTPResponse(200, failure(1019)),
            HTTPResponse(200, STATEMENT_XML),
        ]

        def transport(url, parameters, timeout):
            return responses.pop(0)

        service = FlexService(token="token", query_id="query", transport=transport)
        with patch("flex_service.asyncio.sleep", new=AsyncMock()):
            result = await service.portfolio()
        self.assertEqual(result["status"], "ok")

    async def test_invalid_expired_and_rate_limited_errors_are_clear_and_sanitized(self) -> None:
        cases = [
            (1015, "invalid_token", 401),
            (1012, "token_expired", 401),
            (1018, "rate_limited", 429),
        ]
        for ibkr_code, expected_code, expected_status in cases:
            with self.subTest(ibkr_code=ibkr_code):
                def transport(url, parameters, timeout, code=ibkr_code):
                    return HTTPResponse(200, failure(code))

                service = FlexService(
                    token="never-show-this-token", query_id="query", transport=transport
                )
                with self.assertRaises(FlexServiceError) as raised:
                    await service.portfolio()
                self.assertEqual(raised.exception.code, expected_code)
                self.assertEqual(raised.exception.status_code, expected_status)
                self.assertNotIn("never-show-this-token", str(raised.exception.payload()))

    async def test_empty_http_rate_limit_response_is_mapped_to_429(self) -> None:
        def transport(url, parameters, timeout):
            return HTTPResponse(429, b"", "45")

        service = FlexService(token="token", query_id="query", transport=transport)
        with self.assertRaises(FlexServiceError) as raised:
            await service.portfolio()
        self.assertEqual(raised.exception.code, "rate_limited")
        self.assertEqual(raised.exception.status_code, 429)
        self.assertEqual(raised.exception.retry_after, 45)


if __name__ == "__main__":
    unittest.main()
