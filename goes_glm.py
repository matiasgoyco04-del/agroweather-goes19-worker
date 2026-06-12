"""
Procesamiento GOES-19 GLM (Geostationary Lightning Mapper).

Lee archivos GLM-L2-LCFA (Lightning Cluster-Filter Algorithm) de los últimos
15 min, extrae flashes (lat/lon/energy/time) y los expone para agregación
por radio alrededor de cada predio.
"""
from __future__ import annotations

import asyncio
import io
import math
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

import numpy as np
import s3fs
import xarray as xr

BUCKET = "noaa-goes19"
PRODUCT = "GLM-L2-LCFA"
LOOKBACK_MIN = 15

_fs = s3fs.S3FileSystem(anon=True)
_cache: dict = {}


@dataclass
class GlmFlash:
    lat: float
    lon: float
    energy: float
    time: str


@dataclass
class GlmSnapshot:
    available: bool
    flashes: list[dict]
    last_flash_at: Optional[str] = None
    note: Optional[str] = None


def _haversine_km(lat1, lon1, lat2, lon2) -> float:
    R = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * R * math.asin(math.sqrt(a))


async def _list_recent_glm_keys(minutes_back: int = LOOKBACK_MIN) -> list[str]:
    now = datetime.now(timezone.utc)
    start = now - timedelta(minutes=minutes_back)
    keys: list[str] = []
    # GLM genera ~3 archivos/min — listamos las horas relevantes
    hours = set()
    t = start
    while t <= now:
        hours.add((t.year, int(t.strftime("%j")), int(t.strftime("%H"))))
        t += timedelta(minutes=10)

    for year, doy, hour in hours:
        prefix = f"{BUCKET}/{PRODUCT}/{year}/{doy:03d}/{hour:02d}/"
        try:
            entries = await asyncio.to_thread(_fs.ls, prefix)
        except Exception:
            continue
        for k in entries:
            m = re.search(r"_s(\d{14})", k)
            if not m:
                continue
            try:
                ts = datetime.strptime(m.group(1), "%Y%j%H%M%S%f").replace(tzinfo=timezone.utc)
            except ValueError:
                continue
            if ts >= start:
                keys.append(k)
    keys.sort()
    return keys


async def fetch_glm_snapshot(region: dict) -> GlmSnapshot:
    keys = await _list_recent_glm_keys(LOOKBACK_MIN)
    if not keys:
        return GlmSnapshot(available=False, flashes=[], note="No hay archivos GLM recientes")

    all_flashes: list[dict] = []
    # Procesar últimos ~10 archivos (suficiente para 3-5 min con varios MB c/u)
    for key in keys[-20:]:
        try:
            with _fs.open(key, "rb") as f:
                data = f.read()
            ds = xr.open_dataset(io.BytesIO(data), engine="h5netcdf")
            lats = ds["flash_lat"].values
            lons = ds["flash_lon"].values
            energies = ds["flash_energy"].values
            times = ds["flash_time_offset_of_first_event"].values  # ns desde product_time
            product_time_str = ds.attrs.get("time_coverage_start", "")
            ds.close()
            try:
                base = datetime.fromisoformat(product_time_str.replace("Z", "+00:00"))
            except Exception:
                base = datetime.now(timezone.utc)

            for la, lo, e, t in zip(lats, lons, energies, times):
                if math.isnan(la) or math.isnan(lo):
                    continue
                if not (region["lat_min"] <= la <= region["lat_max"] and
                        region["lon_min"] <= lo <= region["lon_max"]):
                    continue
                # t es timedelta64[ns]
                t_ns = int(t) if not np.isnan(float(t)) else 0
                ts = base + timedelta(microseconds=t_ns / 1000)
                all_flashes.append({
                    "lat": float(la),
                    "lon": float(lo),
                    "energy": float(e) if not math.isnan(float(e)) else 0.0,
                    "time": ts.isoformat(),
                })
        except Exception:
            continue

    if not all_flashes:
        return GlmSnapshot(available=True, flashes=[], note="Sin actividad eléctrica en la región")

    all_flashes.sort(key=lambda x: x["time"])
    return GlmSnapshot(
        available=True,
        flashes=all_flashes,
        last_flash_at=all_flashes[-1]["time"],
    )


def localize_for_point(snapshot: GlmSnapshot, lat: float, lon: float) -> dict:
    if not snapshot.available:
        return {
            "available": False,
            "count_25km": 0, "count_50km": 0, "count_100km": 0,
            "flash_density_per_min": 0.0,
            "trend": "unknown",
            "last_flash_at": None,
        }
    c25 = c50 = c100 = 0
    times: list[datetime] = []
    for f in snapshot.flashes:
        d = _haversine_km(lat, lon, f["lat"], f["lon"])
        if d <= 100:
            c100 += 1
            if d <= 50:
                c50 += 1
                if d <= 25:
                    c25 += 1
                    try:
                        times.append(datetime.fromisoformat(f["time"].replace("Z", "+00:00")))
                    except Exception:
                        pass

    density = round(c50 / LOOKBACK_MIN, 2)
    # Tendencia: comparar primera mitad vs segunda mitad de la ventana
    trend = "steady"
    if c50 >= 4:
        now = datetime.now(timezone.utc)
        mid = now - timedelta(minutes=LOOKBACK_MIN / 2)
        recent = sum(1 for f in snapshot.flashes
                     if _haversine_km(lat, lon, f["lat"], f["lon"]) <= 50
                     and datetime.fromisoformat(f["time"].replace("Z", "+00:00")) >= mid)
        older = c50 - recent
        if recent > older * 1.5:
            trend = "rising"
        elif older > recent * 1.5:
            trend = "falling"

    return {
        "available": True,
        "count_25km": c25,
        "count_50km": c50,
        "count_100km": c100,
        "flash_density_per_min": density,
        "trend": trend,
        "last_flash_at": snapshot.last_flash_at,
    }
