"""
FastAPI app — GOES-19 Nowcasting Worker.
"""
from __future__ import annotations

import asyncio
import os
import re
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import datetime, timezone
from urllib.request import Request, urlopen

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Response
import base64
import math

from goes_abi import AbiSnapshot, fetch_abi_snapshot, render_abi_png
from goes_glm import GlmSnapshot, fetch_glm_snapshot
from nowcast import build_nowcast


def _haversine_km(lat1, lon1, lat2, lon2) -> float:
    R = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * R * math.asin(math.sqrt(a))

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


@app.get("/goes19/abi/image/latest", dependencies=[Depends(require_token)])
async def abi_image_latest(
    format: str = Query("json", pattern="^(json|png)$"),
    width: int = Query(640, ge=128, le=1536),
    height: int = Query(480, ge=128, le=1536),
):
    """Imagen RGBA equirectangular del último scan ABI banda 13.
    `format=png` devuelve binario; `format=json` (default) devuelve base64 + bounds."""
    snap: AbiSnapshot | None = _state["abi"]
    if not snap or not snap.available:
        raise HTTPException(status_code=503, detail="No hay scan ABI reciente")
    img = render_abi_png(width=width, height=height)
    if not img:
        raise HTTPException(status_code=503, detail="No se pudo renderizar la imagen ABI")
    if format == "png":
        return Response(
            content=img["png"],
            media_type="image/png",
            headers={
                "X-Bounds": f"{img['bounds'][0][0]},{img['bounds'][0][1]},{img['bounds'][1][0]},{img['bounds'][1][1]}",
                "X-Scan-Time": img["scan_time"],
            },
        )
    return {
        "available": True,
        "scan_time": img["scan_time"],
        "bounds": img["bounds"],
        "min_temp_c": img["min_temp_c"],
        "width": img["width"],
        "height": img["height"],
        "image_b64": base64.b64encode(img["png"]).decode("ascii"),
        "mime": "image/png",
    }


@app.get("/goes19/glm/points/latest", dependencies=[Depends(require_token)])
async def glm_points_latest(
    lat: float | None = Query(None, ge=-60, le=15),
    lon: float | None = Query(None, ge=-90, le=-30),
    radius_km: float = Query(200, ge=10, le=1000),
    max_age_min: int = Query(15, ge=1, le=60),
):
    """Flashes GLM recientes en GeoJSON-like.  Si lat/lon dado, filtra por radio."""
    snap: GlmSnapshot | None = _state["glm"]
    if not snap:
        raise HTTPException(status_code=503, detail="GLM data not yet loaded")
    if not snap.available:
        return {"available": False, "count": 0, "features": [], "note": snap.note}

    now = datetime.now(timezone.utc)
    out = []
    for f in snap.flashes:
        try:
            ts = datetime.fromisoformat(f["time"].replace("Z", "+00:00"))
        except Exception:
            continue
        age_min = (now - ts).total_seconds() / 60.0
        if age_min < 0 or age_min > max_age_min:
            continue
        if lat is not None and lon is not None:
            d = _haversine_km(lat, lon, f["lat"], f["lon"])
            if d > radius_km:
                continue
        else:
            d = None
        out.append({
            "lat": f["lat"],
            "lon": f["lon"],
            "energy": f.get("energy", 0.0),
            "time": f["time"],
            "age_min": round(age_min, 1),
            "distance_km": round(d, 1) if d is not None else None,
        })
    out.sort(key=lambda x: x["age_min"])
    return {
        "available": True,
        "count": len(out),
        "last_flash_at": snap.last_flash_at,
        "lookback_min": max_age_min,
        "features": out,
    }






# ---------------------------------------------------------------------------
# NOAA STAR sector images (MVP visual layer — JPG ya procesado por NOAA).
# ---------------------------------------------------------------------------

# Bounds aproximados del sector "ssa" (South America Southern) — proyección
# Mercator/equirect. cropping. Sirve como overlay visual aproximado.
STAR_SECTOR_BOUNDS = {
    "ssa": [[-56.5, -94.0], [-10.0, -32.0]],
}

# Bandas soportadas por NOAA STAR para el sector ssa.
STAR_BANDS = {
    "GEOCOLOR": "GEOCOLOR",
    "13": "13",              # IR clean longwave 10.3 µm
    "AirMass": "AirMass",
    "DayCloudPhase": "DayCloudPhase",
}

STAR_INDEX_RE = re.compile(
    r"(\d{11})_GOES19-ABI-(ssa)-([A-Za-z0-9]+)-(\d+x\d+)\.jpg"
)


def _fetch_star_latest(sector: str, band: str, size: str) -> dict | None:
    """Scrapea la página oficial NOAA STAR para encontrar la imagen más reciente.
    No bloqueamos al event loop más de lo necesario (se usa con run_in_executor)."""
    url = (
        "https://www.star.nesdis.noaa.gov/goes/sector_band.php"
        f"?sat=G19&sector={sector}&band={band}&length=12"
    )
    req = Request(url, headers={"User-Agent": "agroweather-worker/1.0"})
    try:
        with urlopen(req, timeout=10) as r:
            html = r.read().decode("utf-8", errors="ignore")
    except Exception:
        return None
    matches = STAR_INDEX_RE.findall(html)
    if not matches:
        return None
    # Filtrar por banda + tamaño exactos; quedarnos con el timestamp mayor.
    candidates = [m for m in matches if m[2] == band and m[3] == size]
    if not candidates:
        candidates = [m for m in matches if m[2] == band]
    if not candidates:
        return None
    candidates.sort(key=lambda m: m[0])
    ts_str, sect, b, sz = candidates[-1]
    img_url = (
        f"https://cdn.star.nesdis.noaa.gov/GOES19/ABI/SECTOR/{sect}/{b}/"
        f"{ts_str}_GOES19-ABI-{sect}-{b}-{sz}.jpg"
    )
    # Timestamp: YYYY DDD HHMM
    try:
        year = int(ts_str[0:4]); doy = int(ts_str[4:7])
        hh = int(ts_str[7:9]); mm = int(ts_str[9:11])
        dt = datetime(year, 1, 1, tzinfo=timezone.utc).replace(
            hour=hh, minute=mm
        ) + (datetime(year, 1, doy, tzinfo=timezone.utc) - datetime(year, 1, 1, tzinfo=timezone.utc))
    except Exception:
        dt = None
    age_min = None
    if dt is not None:
        age_min = (datetime.now(timezone.utc) - dt).total_seconds() / 60.0
    return {
        "url": img_url,
        "scan_time": dt.isoformat() if dt else None,
        "age_min": round(age_min, 1) if age_min is not None else None,
        "band": b,
        "sector": sect,
        "size": sz,
        "bounds": STAR_SECTOR_BOUNDS.get(sect),
    }


@app.get("/goes19/star/sector/latest", dependencies=[Depends(require_token)])
async def star_sector_latest(
    band: str = Query("GEOCOLOR"),
    sector: str = Query("ssa", pattern="^(ssa)$"),
    size: str = Query("1800x1080", pattern="^\\d{3,4}x\\d{3,4}$"),
    max_age_min: int = Query(60, ge=5, le=720),
):
    """Devuelve la URL de la imagen GOES-19 más reciente publicada por NOAA STAR
    para el sector + banda solicitados.  No reprocesa NetCDF: simplemente apunta
    al JPG ya generado por NOAA (MVP visual)."""
    if band not in STAR_BANDS:
        raise HTTPException(status_code=400, detail=f"banda no soportada: {band}")
    loop = asyncio.get_running_loop()
    info = await loop.run_in_executor(None, _fetch_star_latest, sector, band, size)
    if not info:
        raise HTTPException(status_code=503, detail="Sin imagen STAR reciente")
    if info["age_min"] is not None and info["age_min"] > max_age_min:
        raise HTTPException(
            status_code=503,
            detail=f"Imagen STAR demasiado vieja ({info['age_min']:.0f} min)",
        )
    return {"available": True, "source": "NOAA STAR", **info}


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
