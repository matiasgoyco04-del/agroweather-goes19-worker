"""
FastAPI app — GOES-19 Nowcasting Worker.
"""
from __future__ import annotations

import asyncio
import os
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import datetime, timezone

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Header, HTTPException, Query

from goes_abi import AbiSnapshot, fetch_abi_snapshot
from goes_glm import GlmSnapshot, fetch_glm_snapshot
from nowcast import build_nowcast

load_dotenv()

REGION = {
    "lat_min": float(os.getenv("GOES_REGION_LAT_MIN", "-40")),
    "lat_max": float(os.getenv("GOES_REGION_LAT_MAX", "-28")),
    "lon_min": float(os.getenv("GOES_REGION_LON_MIN", "-60")),
    "lon_max": float(os.getenv("GOES_REGION_LON_MAX", "-52")),
}
REFRESH_SECONDS = int(os.getenv("REFRESH_SECONDS", "300"))
API_TOKEN = os.getenv("API_TOKEN")

_state: dict = {"abi": None, "glm": None, "refreshed_at": None, "error": None}
_lock = asyncio.Lock()


async def refresh_all():
    async with _lock:
        try:
            abi, glm = await asyncio.gather(
                fetch_abi_snapshot(REGION),
                fetch_glm_snapshot(REGION),
            )
            _state["abi"] = abi
            _state["glm"] = glm
            _state["refreshed_at"] = datetime.now(timezone.utc).isoformat()
            _state["error"] = None
        except Exception as e:
            _state["error"] = str(e)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Refresh inmediato + scheduler
    asyncio.create_task(refresh_all())
    scheduler = AsyncIOScheduler()
    scheduler.add_job(refresh_all, "interval", seconds=REFRESH_SECONDS)
    scheduler.start()
    yield
    scheduler.shutdown()


app = FastAPI(title="GOES-19 Nowcasting Worker", version="1.0.0", lifespan=lifespan)


def require_token(authorization: str | None = Header(default=None)):
    if not API_TOKEN:
        return  # token opcional en dev
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing Bearer token")
    if authorization.split(" ", 1)[1] != API_TOKEN:
        raise HTTPException(status_code=401, detail="Invalid token")


# CORS abierto (los datos no son sensibles; el token protege el endpoint)
@app.middleware("http")
async def cors(request, call_next):
    if request.method == "OPTIONS":
        from fastapi.responses import Response
        return Response(status_code=204, headers={
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Methods": "GET, OPTIONS",
            "Access-Control-Allow-Headers": "Authorization, Content-Type",
            "Access-Control-Max-Age": "86400",
        })
    resp = await call_next(request)
    resp.headers["Access-Control-Allow-Origin"] = "*"
    return resp


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "refreshed_at": _state["refreshed_at"],
        "abi_available": bool(_state["abi"] and _state["abi"].available),
        "glm_available": bool(_state["glm"] and _state["glm"].available),
        "error": _state["error"],
    }


@app.get("/goes19/abi/latest", dependencies=[Depends(require_token)])
async def abi_latest():
    snap: AbiSnapshot | None = _state["abi"]
    if not snap:
        raise HTTPException(status_code=503, detail="ABI data not yet loaded")
    d = asdict(snap)
    # cells es interno, no lo devolvemos crudo en este endpoint público
    d.pop("cells", None)
    return d


@app.get("/goes19/glm/latest", dependencies=[Depends(require_token)])
async def glm_latest():
    snap: GlmSnapshot | None = _state["glm"]
    if not snap:
        raise HTTPException(status_code=503, detail="GLM data not yet loaded")
    return {
        "available": snap.available,
        "flash_count_total": len(snap.flashes),
        "last_flash_at": snap.last_flash_at,
        "note": snap.note,
    }


@app.get("/nowcasting/predio", dependencies=[Depends(require_token)])
async def nowcasting_predio(
    lat: float = Query(..., ge=-60, le=15),
    lon: float = Query(..., ge=-90, le=-30),
):
    if not _state["abi"] or not _state["glm"]:
        raise HTTPException(status_code=503, detail="Worker still warming up; retry in ~30s")
    return build_nowcast(
        lat=lat,
        lon=lon,
        abi_snap=_state["abi"],
        glm_snap=_state["glm"],
        generated_at=datetime.now(timezone.utc).isoformat(),
    )
