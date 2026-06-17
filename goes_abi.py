"""
Procesamiento GOES-19 ABI banda 13 (IR 10.3 µm).

Lee el último archivo NetCDF de noaa-goes19/ABI-L2-CMIPF (Cloud and Moisture
Imagery Product, Full Disk), extrae temperaturas de brillo en la región de
interés, identifica píxeles con topes fríos (< -50 °C) y los clusteriza en
celdas convectivas. Compara con el scan previo para estimar movimiento.
"""
from __future__ import annotations

import asyncio
import io
import math
import os
import re
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta, timezone
from typing import Optional

import numpy as np
import s3fs
import xarray as xr
from PIL import Image

# Grid crudo del último scan, usado para renderizar la imagen ABI on-demand.
_last_grid: dict = {}

BUCKET = "noaa-goes19"
PRODUCT = "ABI-L2-CMIPF"  # Cloud & Moisture Imagery, Full Disk
BAND = 13  # 10.3 µm IR ventana atmosférica - topes nubosos

COLD_THRESHOLD_C = -50.0          # núcleo convectivo
VERY_COLD_THRESHOLD_C = -60.0     # overshooting / tormenta madura
RAPID_COOLING_C_PER_MIN = -0.3    # >4°C en 15 min

# Geometría GOES-East (perspectiva geoestacionaria a 75.2°W)
GOES_SAT_LON = -75.2
GOES_HEIGHT_M = 35786023.0
EARTH_R = 6378137.0


@dataclass
class AbiCell:
    distance_km: float
    bearing_deg: float
    direction: str
    speed_kmh: float
    eta_min: Optional[float]
    min_top_c: float
    intensity: float  # 0-100


@dataclass
class AbiSnapshot:
    available: bool
    last_scan_at: Optional[str] = None
    min_top_temp_c: Optional[float] = None
    cooling_rate_c_per_min: Optional[float] = None
    coldest_top_distance_km: Optional[float] = None
    cell_count_50km: int = 0
    cell_count_100km: int = 0
    nearest_cell: Optional[AbiCell] = None
    cells: list[dict] | None = None  # para tracking interno
    note: Optional[str] = None


_fs = s3fs.S3FileSystem(anon=True)
_previous: dict = {}  # cache scan anterior para tracking


def _bearing_to_cardinal(deg: float) -> str:
    dirs = ["N", "NE", "E", "SE", "S", "SW", "W", "NW"]
    idx = round(deg / 45) % 8
    return dirs[idx]


def _haversine_km(lat1, lon1, lat2, lon2) -> float:
    R = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * R * math.asin(math.sqrt(a))


def _bearing_deg(lat1, lon1, lat2, lon2) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    x = math.sin(dl) * math.cos(p2)
    y = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(x, y)) + 360) % 360


async def _list_recent_keys(hours_back: int = 1) -> list[str]:
    """Lista los archivos NetCDF más recientes del producto ABI banda 13."""
    now = datetime.now(timezone.utc)
    keys: list[str] = []
    for h in range(hours_back + 1):
        t = now - timedelta(hours=h)
        prefix = f"{BUCKET}/{PRODUCT}/{t.year}/{t.strftime('%j')}/{t.strftime('%H')}/"
        try:
            entries = await asyncio.to_thread(_fs.ls, prefix)
        except Exception:
            continue
        for k in entries:
            # Sólo banda 13
            if re.search(rf"M6C{BAND:02d}_G19", k):
                keys.append(k)
    keys.sort(reverse=True)
    return keys


def _goes_xy_to_latlon(x: np.ndarray, y: np.ndarray, sat_lon: float) -> tuple[np.ndarray, np.ndarray]:
    """Proyección geoestacionaria GOES → lat/lon (CGMS / GOES-R PUG)."""
    lambda_0 = math.radians(sat_lon)
    H = GOES_HEIGHT_M + EARTH_R
    r_eq = EARTH_R
    r_pol = 6356752.31414

    cos_x = np.cos(x)
    sin_x = np.sin(x)
    cos_y = np.cos(y)
    sin_y = np.sin(y)

    a = sin_x ** 2 + (cos_x ** 2) * (cos_y ** 2 + (r_eq ** 2 / r_pol ** 2) * sin_y ** 2)
    b = -2 * H * cos_x * cos_y
    c = H ** 2 - r_eq ** 2
    disc = b ** 2 - 4 * a * c
    disc = np.where(disc < 0, np.nan, disc)
    r_s = (-b - np.sqrt(disc)) / (2 * a)

    s_x = r_s * cos_x * cos_y
    s_y = -r_s * sin_x
    s_z = r_s * cos_x * sin_y

    lat = np.degrees(np.arctan((r_eq ** 2 / r_pol ** 2) * (s_z / np.sqrt((H - s_x) ** 2 + s_y ** 2))))
    lon = np.degrees(lambda_0 - np.arctan(s_y / (H - s_x)))
    return lat, lon


def _cluster_cold_pixels(lat_arr, lon_arr, temp_c, threshold_c=COLD_THRESHOLD_C):
    """Clustering grosero por grilla regular (resolución ~0.1°)."""
    mask = (~np.isnan(temp_c)) & (temp_c < threshold_c)
    if not np.any(mask):
        return []
    lats = lat_arr[mask]
    lons = lon_arr[mask]
    temps = temp_c[mask]

    # Bin a grilla 0.2° y agrupar
    lat_bins = np.round(lats * 5) / 5
    lon_bins = np.round(lons * 5) / 5
    groups: dict[tuple, list] = {}
    for la, lo, t, plat, plon in zip(lat_bins, lon_bins, temps, lats, lons):
        groups.setdefault((la, lo), []).append((plat, plon, t))
    # Fusionar bins adyacentes simplemente devolviendo centroides + min temp
    cells = []
    for (_la, _lo), pts in groups.items():
        if len(pts) < 3:  # mínimo de píxeles para considerar "celda"
            continue
        arr = np.array(pts)
        cells.append({
            "lat": float(np.mean(arr[:, 0])),
            "lon": float(np.mean(arr[:, 1])),
            "min_temp_c": float(np.min(arr[:, 2])),
            "pixel_count": len(pts),
        })
    return cells


def _process_dataset(ds: xr.Dataset, region: dict) -> tuple[float, np.ndarray, np.ndarray, np.ndarray, datetime]:
    """Extrae temperatura de brillo en la región (en °C) + lat/lon de cada píxel."""
    cmi = ds["CMI"]  # Cloud and Moisture Imagery, ya en Kelvin
    x = ds["x"].values  # radianes (geos)
    y = ds["y"].values
    X, Y = np.meshgrid(x, y)
    sat_lon = float(ds["goes_imager_projection"].attrs.get("longitude_of_projection_origin", GOES_SAT_LON))
    lat, lon = _goes_xy_to_latlon(X, Y, sat_lon)

    # Convertir K → °C
    temp_c = cmi.values - 273.15

    # Recortar a región
    mask = (
        (lat >= region["lat_min"]) & (lat <= region["lat_max"]) &
        (lon >= region["lon_min"]) & (lon <= region["lon_max"])
    )
    lat_r = np.where(mask, lat, np.nan)
    lon_r = np.where(mask, lon, np.nan)
    temp_r = np.where(mask, temp_c, np.nan)

    scan_time = datetime.fromisoformat(
        ds.attrs.get("time_coverage_end", datetime.now(timezone.utc).isoformat()).replace("Z", "+00:00")
    )
    min_temp = float(np.nanmin(temp_r)) if np.any(~np.isnan(temp_r)) else float("nan")
    return min_temp, lat_r, lon_r, temp_r, scan_time


async def fetch_abi_snapshot(region: dict) -> AbiSnapshot:
    """Descarga y procesa el último scan ABI banda 13 en la región."""
    keys = await _list_recent_keys(hours_back=1)
    if not keys:
        return AbiSnapshot(available=False, note="No hay scans GOES-19 ABI en la última hora")

    latest_key = keys[0]
    try:
        with _fs.open(latest_key, "rb") as f:
            data = f.read()
        ds = xr.open_dataset(io.BytesIO(data), engine="h5netcdf")
    except Exception as e:
        return AbiSnapshot(available=False, note=f"Error leyendo NetCDF: {e}")

    min_temp, lat_r, lon_r, temp_r, scan_time = _process_dataset(ds, region)
    ds.close()

    cells = _cluster_cold_pixels(lat_r, lon_r, temp_r)

    # Cooling rate: comparar con scan previo si existe
    cooling_rate = None
    prev = _previous.get("abi")
    if prev and prev.get("scan_time"):
        prev_min = prev["min_temp"]
        dt_min = (scan_time - prev["scan_time"]).total_seconds() / 60.0
        if dt_min > 0 and not math.isnan(min_temp) and not math.isnan(prev_min):
            cooling_rate = round((min_temp - prev_min) / dt_min, 2)

    _previous["abi"] = {"scan_time": scan_time, "min_temp": min_temp, "cells": cells}

    # Cachear grid crudo para renderizado de imagen
    _last_grid.clear()
    _last_grid.update({
        "lat": lat_r,
        "lon": lon_r,
        "temp": temp_r,
        "scan_time": scan_time.isoformat(),
        "region": dict(region),
    })

    return AbiSnapshot(
        available=True,
        last_scan_at=scan_time.isoformat(),
        min_top_temp_c=round(min_temp, 1) if not math.isnan(min_temp) else None,
        cooling_rate_c_per_min=cooling_rate,
        coldest_top_distance_km=None,  # se calcula por predio
        cell_count_50km=0,
        cell_count_100km=0,
        nearest_cell=None,
        cells=cells,
    )


def render_abi_png(width: int = 640, height: int = 480) -> Optional[dict]:
    """Re-grilla el último scan a una imagen RGBA equirectangular sobre la región."""
    if not _last_grid:
        return None
    lat = _last_grid["lat"]
    lon = _last_grid["lon"]
    temp = _last_grid["temp"]
    region = _last_grid["region"]
    scan_time = _last_grid["scan_time"]

    mask = ~np.isnan(temp)
    if not np.any(mask):
        return None

    lats = lat[mask].ravel()
    lons = lon[mask].ravel()
    temps = temp[mask].ravel()

    lat_min, lat_max = region["lat_min"], region["lat_max"]
    lon_min, lon_max = region["lon_min"], region["lon_max"]

    iy = ((lat_max - lats) / (lat_max - lat_min) * (height - 1)).astype(np.int32)
    ix = ((lons - lon_min) / (lon_max - lon_min) * (width - 1)).astype(np.int32)
    valid = (iy >= 0) & (iy < height) & (ix >= 0) & (ix < width)
    iy, ix, temps = iy[valid], ix[valid], temps[valid]

    grid_flat = np.full(height * width, np.inf, dtype=np.float32)
    flat_idx = iy * width + ix
    np.minimum.at(grid_flat, flat_idx, temps.astype(np.float32))
    grid = grid_flat.reshape(height, width)

    valid_pix = np.isfinite(grid)
    t = np.where(valid_pix, grid, 100.0)  # invalidos → cálidos → transparentes

    rgba = np.zeros((height, width, 4), dtype=np.uint8)
    # Colormap por capas (IR convencional para topes nubosos)
    m2 = (t <= 0)   & (t > -20)
    m3 = (t <= -20) & (t > -40)
    m4 = (t <= -40) & (t > -55)
    m5 = (t <= -55) & (t > -70)
    m6 = (t <= -70)
    rgba[m2] = (180, 200, 220,  90)   # nubes medias, gris azulado
    rgba[m3] = (255, 230,  60, 170)   # amarillo
    rgba[m4] = (255, 110,  20, 210)   # naranja
    rgba[m5] = (220,  20, 120, 230)   # magenta (núcleo convectivo)
    rgba[m6] = (255, 255, 255, 250)   # blanco (overshooting)

    img = Image.fromarray(rgba, mode="RGBA")
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)

    finite_min = float(np.nanmin(np.where(valid_pix, grid, np.nan))) if np.any(valid_pix) else None
    return {
        "png": buf.getvalue(),
        "bounds": [[lat_min, lon_min], [lat_max, lon_max]],
        "scan_time": scan_time,
        "min_temp_c": round(finite_min, 1) if finite_min is not None else None,
        "width": width,
        "height": height,
    }



def localize_for_point(snapshot: AbiSnapshot, lat: float, lon: float) -> AbiSnapshot:
    """Recalcula métricas dependientes del predio."""
    if not snapshot.available or not snapshot.cells:
        return snapshot

    enriched: list[tuple[float, float, dict]] = []
    for c in snapshot.cells:
        d = _haversine_km(lat, lon, c["lat"], c["lon"])
        b = _bearing_deg(lat, lon, c["lat"], c["lon"])
        enriched.append((d, b, c))

    enriched.sort(key=lambda x: x[0])
    cell_count_50 = sum(1 for d, _, _ in enriched if d <= 50)
    cell_count_100 = sum(1 for d, _, _ in enriched if d <= 100)

    nearest = None
    if enriched:
        d, b, c = enriched[0]
        # Estimación de velocidad/ETA usando tracking previo
        speed_kmh, eta_min = _estimate_motion(c, lat, lon, d)
        # Intensidad 0-100 según cuán frío sea el tope
        intensity = max(0, min(100, ((-c["min_temp_c"]) - 40) * 2))
        nearest = AbiCell(
            distance_km=round(d, 1),
            bearing_deg=round(b, 0),
            direction=_bearing_to_cardinal(b),
            speed_kmh=speed_kmh,
            eta_min=eta_min,
            min_top_c=round(c["min_temp_c"], 1),
            intensity=round(intensity, 0),
        )

    return AbiSnapshot(
        available=True,
        last_scan_at=snapshot.last_scan_at,
        min_top_temp_c=snapshot.min_top_temp_c,
        cooling_rate_c_per_min=snapshot.cooling_rate_c_per_min,
        coldest_top_distance_km=round(enriched[0][0], 1) if enriched else None,
        cell_count_50km=cell_count_50,
        cell_count_100km=cell_count_100,
        nearest_cell=nearest,
    )


def _estimate_motion(cell: dict, predio_lat: float, predio_lon: float, distance_km: float) -> tuple[float, Optional[float]]:
    """Tracking simple: match con celda más cercana del scan anterior."""
    prev = _previous.get("abi_prev_cells") or []
    if not prev:
        # Guardar para próximo scan y devolver velocidad típica
        _previous["abi_prev_cells"] = _previous.get("abi", {}).get("cells", [])
        return 30.0, round(distance_km / 30.0 * 60, 0) if distance_km > 0 else None

    # Match: prev cell más cercana a la actual
    best = None
    best_d = float("inf")
    for p in prev:
        d = _haversine_km(cell["lat"], cell["lon"], p["lat"], p["lon"])
        if d < best_d and d < 50:  # mismo sistema si <50 km de un scan a otro
            best_d = d
            best = p
    _previous["abi_prev_cells"] = _previous.get("abi", {}).get("cells", [])

    if best is None:
        return 30.0, round(distance_km / 30.0 * 60, 0) if distance_km > 0 else None

    # Velocidad: distancia / 5 min típico * 60
    speed_kmh = round(best_d / 5.0 * 60.0, 0)
    # ETA: si la celda se mueve hacia el predio, distancia actual / velocidad
    # (aproximación grosera; un cálculo riguroso usaría componente radial)
    eta_min = round(distance_km / max(speed_kmh, 5) * 60, 0)
    return speed_kmh, eta_min
