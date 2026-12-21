# Monitoring ComicForge with Uptime Kuma

ComicForge exposes cheap, unauthenticated, zero-network health endpoints suitable for
Uptime Kuma and Docker healthchecks. They never run library scans, touch external
integrations, or leak credentials, host paths, comic titles, or raw errors.

## Endpoints

| Endpoint | Purpose | HTTP 200 | HTTP 503 |
| :--- | :--- | :--- | :--- |
| `GET /api/health/live` | Cheap process liveness (used by Docker `HEALTHCHECK`) | Always while serving (`{"status": "ok"}`) | Process down / unreachable |
| `GET /api/health/ready` | Operational readiness & scheduler health (**recommended for Uptime Kuma**) | Storage OK and scheduler healthy/idle/starting/disabled (`ready: true`) | Storage unavailable, failed cycle, stalled heartbeat, or crashed scheduler (`ready: false`) |
| `GET /api/health` | Backward-compatible summary | `{"status": "ok"}` or `{"status": "degraded"}` (optional adapter degraded) | `{"status": "degraded"}` when unhealthy/stalled/crashed |

### `/api/health/ready` JSON Schema

```json
{
  "status": "ok",
  "ready": true,
  "storage": "ok",
  "scheduler": "running",
  "cycle_status": "completed"
}
```

- `status`: `"ok"` (healthy), `"degraded"` (core healthy, optional Kapowarr/Kavita deliveries have failed/review items — still returns HTTP 200 so external outages do not cause false down alerts), or `"unhealthy"` (HTTP 503).
- `scheduler`: `"running"`, `"starting"` (startup grace), `"disabled"`, `"not_started"`, `"stalled"`, or `"crashed"`.
- `cycle_status`: `"idle"`, `"running"`, `"completed"`, `"failed"`, or `"disabled"`.

## Uptime Kuma Setup

1. **Primary Monitor (HTTP(s)):**
   - **URL:** `http://<your-host-or-nas>:8000/api/health/ready`
   - **Heartbeat Interval:** `60` seconds
   - **Retries:** `3`
   - **Accepted Status Codes:** `200-299`
   - Optional: use **HTTP(s) - JSON Query** with query `$.ready` and expected value `true` (or `$.status` == `ok` if you also want alerts when optional external deliveries are degraded).
2. **Optional Liveness Monitor (HTTP(s)):**
   - **URL:** `http://<your-host-or-nas>:8000/api/health/live`
   - Confirms the container web server is up even if the scheduler reports an error.

## Docker `HEALTHCHECK`

The container `Dockerfile` checks `/api/health/live` so temporary external Kapowarr or Kavita
outages never trigger Docker restart loops, while Uptime Kuma monitors `/api/health/ready` for
true operational health.

## Smoke Test

```bash
curl -i http://<your-host-or-nas>:8000/api/health/live
curl -i http://<your-host-or-nas>:8000/api/health/ready
```
