# GOES-19 Nowcasting Worker

Servicio Python (FastAPI) que procesa datos reales de **GOES-19 ABI** y **GOES-19 GLM**
desde los buckets públicos de NOAA en S3 (`noaa-goes19`) y expone endpoints JSON
livianos para que AgroWeather Smart-Alert haga nowcasting de tormentas 0–2 h.

## Por qué este worker existe

Los datos crudos de GOES-19 vienen en NetCDF (decenas de MB cada uno, nuevos cada
1–10 min). Procesarlos requiere `xarray` + `netCDF4` + `s3fs` y un proceso
Python persistente — no se puede hacer en un edge runtime (Cloudflare Workers,
navegador, etc). Por eso AgroWeather delega esto a este worker, que tiene que
correr en Railway / Fly / Render.

## Endpoints

| Método | Ruta | Descripción |
|--------|------|-------------|
| GET | `/health` | Health check |
| GET | `/goes19/abi/latest` | Último snapshot ABI (banda 13 IR, topes nubosos) |
| GET | `/goes19/glm/latest` | Últimos 15 min de flashes GLM (lat/lon/energy) |
| GET | `/nowcasting/predio?lat={lat}&lon={lon}` | Nowcasting combinado para un punto |

### Shape de `/nowcasting/predio`

```json
{
  "generated_at": "2026-06-12T17:23:00Z",
  "abi": {
    "available": true,
    "min_top_temp_c": -62.3,
    "cooling_rate_c_per_min": -1.8,
    "coldest_top_distance_km": 38,
    "cell_count_50km": 2,
    "cell_count_100km": 5,
    "nearest_cell": {
      "distance_km": 38,
      "bearing_deg": 220,
      "direction": "SW",
      "speed_kmh": 42,
      "eta_min": 54,
      "min_top_c": -62.3,
      "intensity": 78
    },
    "last_scan_at": "2026-06-12T17:21:24Z"
  },
  "glm": {
    "available": true,
    "count_25km": 0,
    "count_50km": 3,
    "count_100km": 17,
    "flash_density_per_min": 1.1,
    "trend": "rising",
    "last_flash_at": "2026-06-12T17:22:51Z"
  },
  "level": "probable",
  "headline": "Tormenta probable",
  "message": "Celda con tope de -62°C a 38 km al SW, ETA 54 min. Actividad eléctrica en aumento."
}
```

## Lógica de detección

**ABI banda 13 (10.3 µm IR):**
- Tope nuboso < -50 °C → núcleo convectivo
- Tope nuboso < -60 °C → tormenta madura / overshooting probable
- Enfriamiento > 4 °C en 15 min → desarrollo rápido (rapid cooling)
- Tracking: centroides de píxeles fríos comparados scan-a-scan → vector de movimiento

**GLM:**
- Flashes agregados por minuto en radios 25/50/100 km
- Tendencia (rising/steady/falling) comparando últimos 5 vs 5 min previos
- Densidad > 5 flashes/min en 25 km → tormenta activa sobre el predio

**Niveles combinados:**
- 🔴 `imminent`: celda <25 km Y (ETA <30 min O GLM activo en 25 km)
- 🟠 `probable`: celda <50 km O ETA <90 min O GLM rising en 50 km
- 🟡 `watch`: celda <100 km O tope frío detectado en región
- 🟢 `none`: nada de lo anterior

## Deploy en Railway

1. **Crear nuevo proyecto** en https://railway.app/new
2. **Deploy from GitHub repo** — apuntá a este directorio (`/worker-goes19`)
   - O usá Railway CLI: `cd worker-goes19 && railway up`
3. Railway detecta `Dockerfile` automáticamente. Settings → Networking → **Generate Domain**.
4. **Variables de entorno** (Settings → Variables):
   ```
   GOES_REGION_LAT_MIN=-40
   GOES_REGION_LAT_MAX=-28
   GOES_REGION_LON_MIN=-60
   GOES_REGION_LON_MAX=-52
   REFRESH_SECONDS=300
   API_TOKEN=<generá-un-token-largo-aleatorio>
   ```
   (la región por defecto cubre Uruguay; ajustá si servís otros países)
5. Una vez deployado, copiá la URL pública (`https://xxx.up.railway.app`).

## Conectar con AgroWeather

En Lovable, agregá dos secrets del proyecto:
- `VITE_GOES_WORKER_URL` = `https://xxx.up.railway.app`
- `VITE_GOES_WORKER_TOKEN` = el mismo `API_TOKEN` de arriba

Reiniciá el preview. La card de Nowcasting va a mostrar **GOES-19 ABI ✓** y
**GOES-19 GLM ✓** en vez del estado "próximamente".

## Costos / consumo

- NOAA S3 (`noaa-goes19`) es **gratis** y sin autenticación (Requester Pays = no).
- Railway Hobby plan (~$5/mes) alcanza: el worker consume ~200-400 MB RAM y
  procesa ~50 MB de NetCDF cada 5 min.
- Tráfico de salida hacia AgroWeather: ~5-20 KB JSON por request.

## Desarrollo local

```bash
cd worker-goes19
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
uvicorn main:app --reload --port 8000
# en otra terminal:
curl http://localhost:8000/nowcasting/predio?lat=-34.9&lon=-56.2
```
