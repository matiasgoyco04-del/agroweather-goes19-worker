"""
Combinador: fusiona señales ABI + GLM en un nivel de riesgo y mensaje.
"""
from __future__ import annotations

from dataclasses import asdict
from typing import Any

from goes_abi import AbiSnapshot, localize_for_point as abi_localize
from goes_glm import GlmSnapshot, localize_for_point as glm_localize


def classify(abi: dict, glm: dict) -> tuple[str, str, str]:
    nearest = abi.get("nearest_cell")
    cooling = abi.get("cooling_rate_c_per_min")
    min_top = abi.get("min_top_temp_c")

    rapid_cooling = cooling is not None and cooling <= -0.3
    very_cold = min_top is not None and min_top <= -60

    # 🔴 inminente
    if nearest and nearest["distance_km"] <= 25 and (
        (nearest.get("eta_min") is not None and nearest["eta_min"] <= 30)
        or glm.get("count_25km", 0) >= 3
    ):
        msg = (f"Celda activa a {nearest['distance_km']} km al {nearest['direction']}"
               f" (tope {nearest['min_top_c']}°C). ETA {nearest.get('eta_min','?')} min."
               f" {glm['count_25km']} rayos en 25 km.")
        return "imminent", "⚠️ Tormenta inminente", msg

    # 🟠 probable
    if nearest and (nearest["distance_km"] <= 50
                    or (nearest.get("eta_min") is not None and nearest["eta_min"] <= 90)
                    or (glm.get("trend") == "rising" and glm.get("count_50km", 0) >= 3)):
        msg = (f"Tope frío de {nearest['min_top_c']}°C a {nearest['distance_km']} km al"
               f" {nearest['direction']}.")
        if nearest.get("eta_min") is not None:
            msg += f" ETA ~{nearest['eta_min']} min."
        if glm.get("count_50km", 0) > 0:
            msg += f" Actividad eléctrica: {glm['count_50km']} rayos en 50 km ({glm['trend']})."
        return "probable", "Tormenta probable", msg

    # 🟡 vigilancia
    if (nearest and nearest["distance_km"] <= 100) or rapid_cooling or very_cold or glm.get("count_100km", 0) >= 5:
        parts = []
        if nearest:
            parts.append(f"Topes fríos a {nearest['distance_km']} km al {nearest['direction']}")
        if rapid_cooling:
            parts.append(f"enfriamiento rápido ({cooling}°C/min)")
        if glm.get("count_100km", 0) > 0:
            parts.append(f"{glm['count_100km']} rayos en 100 km")
        msg = "Ambiente convectivo activo: " + "; ".join(parts) + "."
        return "watch", "Vigilancia convectiva", msg

    return "none", "Sin tormentas cercanas", "Sin actividad convectiva detectada por GOES-19 en el entorno del predio."


def build_nowcast(
    lat: float,
    lon: float,
    abi_snap: AbiSnapshot,
    glm_snap: GlmSnapshot,
    generated_at: str,
) -> dict[str, Any]:
    abi_local = abi_localize(abi_snap, lat, lon)
    abi_dict = {
        "available": abi_local.available,
        "last_scan_at": abi_local.last_scan_at,
        "min_top_temp_c": abi_local.min_top_temp_c,
        "cooling_rate_c_per_min": abi_local.cooling_rate_c_per_min,
        "coldest_top_distance_km": abi_local.coldest_top_distance_km,
        "cell_count_50km": abi_local.cell_count_50km,
        "cell_count_100km": abi_local.cell_count_100km,
        "nearest_cell": asdict(abi_local.nearest_cell) if abi_local.nearest_cell else None,
        "note": abi_local.note,
    }
    glm_dict = glm_localize(glm_snap, lat, lon)

    level, headline, message = classify(abi_dict, glm_dict)

    cooling = abi_dict.get("cooling_rate_c_per_min")
    rapid_cooling = cooling is not None and cooling <= -0.3
    nearest = abi_dict.get("nearest_cell")
    last_update = abi_dict.get("last_scan_at") or glm_dict.get("last_flash_at") or generated_at

    return {
        # ---- contrato plano (spec AgroWeather) ----
        "source": "GOES-19 ABI + GLM",
        "abi_available": abi_dict["available"],
        "glm_available": glm_dict["available"],
        "last_update": last_update,
        "cloud_top_temperature_min": abi_dict.get("min_top_temp_c"),
        "rapid_cooling_detected": bool(rapid_cooling),
        "glm_flashes_25km": glm_dict.get("count_25km", 0),
        "glm_flashes_50km": glm_dict.get("count_50km", 0),
        "glm_flashes_100km": glm_dict.get("count_100km", 0),
        "nearest_cell_distance_km": nearest["distance_km"] if nearest else None,
        "movement_direction": nearest["direction"] if nearest else None,
        "movement_speed_kmh": nearest["speed_kmh"] if nearest else None,
        "eta_minutes": nearest.get("eta_min") if nearest else None,
        "risk_level": level,
        "alert_message": f"{headline}. {message}",
        # ---- detalle anidado (uso interno del frontend) ----
        "generated_at": generated_at,
        "abi": abi_dict,
        "glm": glm_dict,
        "level": level,
        "headline": headline,
        "message": message,
    }
