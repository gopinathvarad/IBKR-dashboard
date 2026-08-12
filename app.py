"""FastAPI server for the local IBKR portfolio dashboard."""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse

from ib_bridge import IBBridge

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
ROOT = Path(__file__).resolve().parent
# Constructing IB() before Uvicorn starts its asyncio loop can bind ib_insync to a
# different loop (especially when uvloop is installed).  Create it in lifespan.
bridge: IBBridge | None = None


def get_bridge() -> IBBridge:
    if bridge is None:
        raise HTTPException(status_code=503, detail="IBKR bridge is starting up.")
    return bridge


@asynccontextmanager
async def lifespan(_: FastAPI):
    global bridge
    bridge = IBBridge()
    await bridge.start()
    yield
    await bridge.stop()
    bridge = None


app = FastAPI(title="IBKR Portfolio Dashboard", version="1.0.0", lifespan=lifespan)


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

