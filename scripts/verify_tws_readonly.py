"""Safe end-to-end smoke test for a running TWS or IB Gateway session."""
from __future__ import annotations

import asyncio
import json
import os

from ib_insync import IB


async def main() -> int:
    host = os.getenv("IBKR_HOST", "127.0.0.1")
    port = int(os.getenv("IBKR_PORT", "7496"))
    client_id = int(os.getenv("IBKR_VERIFY_CLIENT_ID", "198"))
    ib = IB()
    result = {
        "connected": False,
        "read_only": True,
        "host": host,
        "port": port,
        "managed_account_count": 0,
        "account_summary_rows": 0,
        "open_position_count": 0,
    }
    try:
        await ib.connectAsync(host, port, clientId=client_id, timeout=8, readonly=True)
        result["connected"] = ib.isConnected()
        result["managed_account_count"] = len(ib.managedAccounts())
        result["account_summary_rows"] = len(await ib.accountSummaryAsync())
        result["open_position_count"] = len(ib.portfolio())
        result["position_check"] = "passed" if result["open_position_count"] else "not_applicable_no_positions"
        print(json.dumps(result, indent=2))
        return 0
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
        print(json.dumps(result, indent=2))
        return 1
    finally:
        if ib.isConnected():
            ib.disconnect()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
