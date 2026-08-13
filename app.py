"""FastAPI server for the local IBKR portfolio dashboard."""
from __future__ import annotations

import logging
import os
import re
from contextlib import asynccontextmanager
from ipaddress import ip_address
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse

from flex_service import FlexService, FlexServiceError
from ib_bridge import IBBridge

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
ROOT = Path(__file__).resolve().parent
ENV_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# Constructing IB() before Uvicorn starts its asyncio loop can bind ib_insync to a
# different loop (especially when uvloop is installed).  Create it in lifespan.
bridge: IBBridge | None = None
flex_service: FlexService | None = None


def load_local_environment() -> None:
    """Load non-committed local settings without printing their contents."""
    candidates = [
        ROOT / ".env",
        Path.home() / "Library" / "Application Support" / "AtlasPortfolio" / ".env",
    ]
    for path in candidates:
        if not path.is_file():
            continue
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key, value = key.strip(), value.strip()
            if not ENV_KEY.fullmatch(key):
                continue
            if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
                value = value[1:-1]
            os.environ.setdefault(key, value)


def get_bridge() -> IBBridge:
    if bridge is None:
        raise HTTPException(status_code=503, detail="IBKR bridge is starting up.")
    return bridge


def get_flex_service() -> FlexService:
    if flex_service is None:
        raise HTTPException(status_code=503, detail="IBKR Flex service is starting up.")
    return flex_service


def require_loopback(request: Request) -> None:
    host = request.client.host if request.client else ""
    try:
        local = ip_address(host).is_loopback
    except ValueError:
        local = False
    if not local:
        raise HTTPException(status_code=403, detail="This endpoint is available only on this Mac.")


@asynccontextmanager
async def lifespan(_: FastAPI):
    global bridge, flex_service
    load_local_environment()
    flex_service = FlexService()
    bridge = IBBridge()
    await bridge.start()
    yield
    await bridge.stop()
    bridge = None
    flex_service = None


app = FastAPI(title="IBKR Portfolio Dashboard", version="1.1.0", lifespan=lifespan)


@app.get("/", include_in_schema=False)
async def index() -> FileResponse:
    return FileResponse(ROOT / "index.html")


@app.get("/api/health")
async def health() -> dict:
    return {"connection": get_bridge().dashboard()["connection"]}


@app.get("/api/dashboard")
async def dashboard() -> dict:
    return get_bridge().dashboard()


@app.get("/api/performance")
async def performance(symbol: str = "SPY") -> dict:
    try:
        return await get_bridge().performance(symbol)
    except Exception as exc:
        logging.getLogger(__name__).warning("Performance request failed: %s", exc)
        raise HTTPException(status_code=503, detail="Historical data is temporarily unavailable; please retry shortly.") from exc


@app.get("/api/flex/portfolio")
async def flex_portfolio(request: Request) -> JSONResponse:
    """Return a sanitized Flex statement to this machine only."""
    require_loopback(request)
    try:
        payload = await get_flex_service().portfolio()
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})
    except FlexServiceError as exc:
        headers = {"Cache-Control": "no-store"}
        if exc.retry_after is not None:
            headers["Retry-After"] = str(exc.retry_after)
        return JSONResponse(exc.payload(), status_code=exc.status_code, headers=headers)
