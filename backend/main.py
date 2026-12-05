import asyncio
import json
import hmac
import logging
import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import List, Optional, Set

from dotenv import load_dotenv
load_dotenv(os.path.join(os.path.dirname(__file__), "..", ".env"))

from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException, Header, Query
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware

import db
import poller
import ai_engine
import github_client
import webhook
from config import SERVICES, GITHUB_TOKEN, WEBHOOK_URL, WEBHOOK_SEVERITIES

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
)
logger = logging.getLogger("healer.main")

POLL_INTERVAL_SECONDS = int(os.getenv("POLL_INTERVAL", "30"))
PR_OPERATOR_TOKEN = os.getenv("PR_OPERATOR_TOKEN", "")
PR_TARGET_REPO = (
    os.getenv("PR_TARGET_REPO", "").strip()
    or "https://github.com/sakkutify/drcodepulse"
)
pr_jobs: Set[int] = set()
background_jobs: Set[asyncio.Task] = set()
poll_lock = asyncio.Lock()

def start_background(coro):
    task = asyncio.create_task(coro)
    background_jobs.add(task)
    task.add_done_callback(background_jobs.discard)


# ── WebSocket connection manager ──────────────────────────────────────────────

class ConnectionManager:
    def __init__(self):
        self.active: Set[WebSocket] = set()

    async def connect(self, ws: WebSocket):
        await ws.accept()
        self.active.add(ws)

    def disconnect(self, ws: WebSocket):
        self.active.discard(ws)

    async def broadcast(self, message: dict):
        if not self.active:
            return
        text = json.dumps(message)
        dead: Set[WebSocket] = set()
        for ws in list(self.active):
            try:
                await ws.send_text(text)
            except Exception:
                dead.add(ws)
        for ws in dead:
            self.active.discard(ws)


manager = ConnectionManager()

# ── Polling loop ──────────────────────────────────────────────────────────────

async def polling_loop():
    logger.info(f"Polling loop started — interval={POLL_INTERVAL_SECONDS}s, services={[s['name'] for s in SERVICES]}")
    while True:
        try:
            await run_poll_cycle()
        except Exception as e:
            logger.error(f"Polling cycle error: {e}", exc_info=True)
        await asyncio.sleep(POLL_INTERVAL_SECONDS)


async def run_poll_cycle():
    """Poll every configured service and analyse new logs."""
    if poll_lock.locked():
        return
    async with poll_lock:
        for service in SERVICES:
            try:
                await _poll_service(service)
            except Exception:
                logger.exception("Polling failed for %s", service["name"])


async def _poll_service(service: dict):
    service_name = service["name"]
    new_logs, _ = await poller.poll_new_logs(service)

    if not new_logs:
        return

    await manager.broadcast({
        "type": "log_update",
        "service": service_name,
        "count": len(new_logs),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    })

    groups = poller.group_by_trace(new_logs)

    for trace_id, logs in groups.items():
        if not poller.is_incident_worthy(logs):
            continue

        logger.info(f"[{service_name}] Incident-worthy trace={trace_id} logs={len(logs)}")

        try:
            rca = await asyncio.to_thread(ai_engine.analyze_logs, logs)
        except Exception as e:
            logger.error(f"[{service_name}] RCA failed trace={trace_id}: {e}")
            continue

        incident_data = {
            "service_name": service_name,
            "trace_id": trace_id,
            "detected_at": datetime.now(timezone.utc).isoformat(),
            "error_types": rca.get("error_types", []),
            "root_cause": rca.get("root_cause", ""),
            "blast_radius": rca.get("blast_radius", "LOW"),
            "fix_suggestion": rca.get("fix_suggestion", ""),
            "pr_description": rca.get("pr_description"),
            "raw_logs": logs,
            "pr_status": "none",
            "pr_url": None,
            "pr_number": None,
            "pr_branch": None,
        }

        incident_id = db.save_incident(incident_data)
        incident_data["id"] = incident_id
        incident_data["resolved"] = False

        await manager.broadcast({"type": "new_incident", "incident": incident_data})
        logger.info(f"[{service_name}] Incident #{incident_id} blast={incident_data['blast_radius']}")

        # Fire webhook for CRITICAL / HIGH (or whatever WEBHOOK_SEVERITIES specifies)
        if WEBHOOK_URL and incident_data["blast_radius"] in WEBHOOK_SEVERITIES:
            start_background(webhook.send(WEBHOOK_URL, incident_data))



async def _create_pr_for_incident(incident_id: int, incident_data: dict, repo_url: str):
    """Create a GitHub PR and broadcast the result."""
    logger.info(f"Creating PR for incident #{incident_id} → {repo_url}")
    try:
        result = await github_client.create_pr(GITHUB_TOKEN, repo_url, incident_data)
    except Exception:
        logger.exception("GitHub request failed for incident %s", incident_id)
        result = {"pr_status": "failed", "error": "GitHub request failed"}
    finally:
        pr_jobs.discard(incident_id)

    db.update_incident_pr(
        incident_id,
        pr_status=result["pr_status"],
        pr_url=result.get("pr_url"),
        pr_number=result.get("pr_number"),
        pr_branch=result.get("branch"),
    )

    if result.get("error"):
        logger.warning(f"PR for incident #{incident_id}: {result['error']}")

    await manager.broadcast({
        "type": "pr_update",
        "incident_id": incident_id,
        "pr_status": result["pr_status"],
        "pr_url": result.get("pr_url"),
        "pr_number": result.get("pr_number"),
        "pr_branch": result.get("branch"),
    })


# ── App lifecycle ─────────────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    logger.info(f"Database initialised — tracking {len(SERVICES)} service(s)")
    task = asyncio.create_task(polling_loop())
    yield
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


app = FastAPI(title="Dr. CodePulse — AI Log Diagnostics", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── REST endpoints ────────────────────────────────────────────────────────────

@app.get("/api/services")
async def list_services():
    """Return all configured services with their live health status."""
    results = []
    for svc in SERVICES:
        health = await poller.fetch_health(svc["url"])
        results.append({
            "name": svc["name"],
            "url": svc["url"],
            "health": health,
            "last_success": poller.last_success.get(svc["name"]),
        })
    return results


@app.get("/api/incidents")
async def list_incidents(
    limit: int = 100,
    resolved: Optional[bool] = None,
    service: Optional[str] = None,
):
    return db.get_incidents(limit=limit, resolved=resolved, service_name=service)


@app.get("/api/incidents/{incident_id}")
async def get_incident(incident_id: int):
    inc = db.get_incident_by_id(incident_id)
    if not inc:
        raise HTTPException(status_code=404, detail="Incident not found")
    return inc


@app.post("/api/incidents/{incident_id}/resolve")
async def resolve_incident(incident_id: int):
    ok = db.resolve_incident(incident_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Incident not found")
    await manager.broadcast({"type": "resolved", "incident_id": incident_id})
    return {"ok": True}


def missing_pr_settings() -> List[str]:
    return [name for name, value in (
        ("GITHUB_TOKEN", GITHUB_TOKEN),
        ("PR_OPERATOR_TOKEN", PR_OPERATOR_TOKEN),
    ) if not value]


@app.get("/api/logs")
async def list_logs(
    service: Optional[str] = None,
    trace_id: Optional[str] = None,
    level: Optional[str] = None,
    q: str = Query("", max_length=200),
    limit: int = Query(200, ge=1, le=500),
):
    query = q.casefold()
    rows = [
        {**row, "source_service": name}
        for name, logs in poller.recent_logs.items()
        if not service or service == name
        for row in logs
        if (not trace_id or row.get("trace_id") == trace_id)
        and (not level or str(row.get("level", "")).upper() == level.upper())
        and (not query or any(query in str(row.get(key, "")).casefold()
                              for key in ("message", "error_type", "trace_id", "service")))
    ]
    rows.sort(key=lambda row: str(row.get("timestamp", "")), reverse=True)
    return {"logs": rows[:limit], "matched": len(rows)}


@app.get("/api/incidents/{incident_id}/pr-preview")
async def preview_incident_pr(incident_id: int):
    incident = db.get_incident_by_id(incident_id)
    if not incident:
        raise HTTPException(status_code=404, detail="Incident not found")
    missing = missing_pr_settings()
    return {
        "repo": PR_TARGET_REPO,
        "pr_status": incident["pr_status"],
        "pr_url": incident["pr_url"],
        "pr_number": incident["pr_number"],
        "title": github_client.incident_title(incident),
        "report": github_client.incident_report(incident),
        "enabled": not missing,
        "missing_settings": missing,
        "pending": incident_id in pr_jobs,
    }


@app.post("/api/incidents/{incident_id}/create-pr", status_code=202)
async def manual_create_pr(incident_id: int, x_pr_operator_token: Optional[str] = Header(None)):
    """Create a report PR after explicit approval by a trusted operator."""
    missing = missing_pr_settings()
    if missing:
        raise HTTPException(status_code=503, detail=f"PR creation requires {', '.join(missing)}")
    if not x_pr_operator_token or not hmac.compare_digest(
        x_pr_operator_token.encode(), PR_OPERATOR_TOKEN.encode()
    ):
        raise HTTPException(status_code=403, detail="A valid operator key is required")

    incident = db.get_incident_by_id(incident_id)
    if not incident:
        raise HTTPException(status_code=404, detail="Incident not found")
    if incident["pr_status"] == "created" or incident_id in pr_jobs:
        raise HTTPException(status_code=409, detail="A PR already exists or is being created")

    pr_jobs.add(incident_id)
    start_background(_create_pr_for_incident(incident_id, incident, PR_TARGET_REPO))
    return {"ok": True, "message": "PR creation started"}


@app.get("/api/stats")
async def stats(service: Optional[str] = None):
    s = db.get_stats(service_name=service)
    # Include health for the requested service (or first service if all)
    if service and service != "all":
        svc = next((x for x in SERVICES if x["name"] == service), SERVICES[0])
    else:
        svc = SERVICES[0]
    s["target_health"] = await poller.fetch_health(svc["url"])
    return s


@app.get("/api/health")
async def healer_health():
    return {"status": "ok", "service": "healer", "tracking": len(SERVICES)}


@app.get("/api/inventory")
async def inventory(service: Optional[str] = None):
    if service:
        svc = next((x for x in SERVICES if x["name"] == service), SERVICES[0])
    else:
        svc = SERVICES[0]
    return await poller.fetch_inventory(svc["url"])


@app.post("/api/analyze-now")
async def analyze_now():
    start_background(run_poll_cycle())
    return {"ok": True, "message": f"Polling {len(SERVICES)} service(s)"}


@app.post("/api/webhook/test")
async def test_webhook():
    """Send a test payload to the configured WEBHOOK_URL."""
    if not WEBHOOK_URL:
        raise HTTPException(status_code=400, detail="WEBHOOK_URL is not configured")
    dummy = {
        "id": 0, "service_name": "Test Service", "blast_radius": "CRITICAL",
        "error_types": ["TEST_WEBHOOK"], "trace_id": "test-trace-id",
        "root_cause": "This is a test notification from Healer.",
        "fix_suggestion": "No action required — this is a test.",
        "detected_at": datetime.now(timezone.utc).isoformat(),
        "pr_url": None,
    }
    ok = await webhook.send(WEBHOOK_URL, dummy)
    return {"ok": ok, "url": WEBHOOK_URL, "severities": list(WEBHOOK_SEVERITIES)}


@app.get("/api/analytics")
async def analytics(service: Optional[str] = None, hours: Optional[int] = None):
    """Aggregated data for the analytics dashboard."""
    import json as _json
    from collections import defaultdict

    incidents = db.get_incidents(limit=2000, service_name=service)

    # Optional time filter
    if hours:
        from datetime import datetime, timezone, timedelta
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
        incidents = [i for i in incidents if (i.get("detected_at") or "") >= cutoff]

    by_blast:   dict = defaultdict(int)
    by_service: dict = defaultdict(int)
    by_error:   dict = defaultdict(int)
    by_level:   dict = defaultdict(int)
    by_pr:      dict = defaultdict(int)
    by_hour:    dict = defaultdict(lambda: {"total": 0, "CRITICAL": 0, "HIGH": 0, "MEDIUM": 0, "LOW": 0})
    resolved_times: list = []

    for inc in incidents:
        blast = inc.get("blast_radius", "LOW")
        if blast not in ("CRITICAL", "HIGH", "MEDIUM", "LOW"):
            blast = "LOW"
        by_blast[blast] += 1
        by_service[inc.get("service_name", "Unknown")] += 1
        by_pr[inc.get("pr_status") or "none"] += 1

        for et in (inc.get("error_types") or []):
            if et and et.upper() != "NONE":
                by_error[et] += 1

        for log in (inc.get("raw_logs") or []):
            lvl = log.get("level", "INFO")
            by_level[lvl] += 1

        # Bucket by hour
        ts = (inc.get("detected_at") or "")[:13]  # "2024-05-09T14"
        if ts:
            by_hour[ts]["total"] += 1
            by_hour[ts][blast] += 1

    # Sort top error types
    top_errors = sorted(by_error.items(), key=lambda x: -x[1])[:15]

    # Timeline sorted
    timeline = [
        {"hour": k, **v} for k, v in sorted(by_hour.items())
    ]

    return {
        "total": len(incidents),
        "open": sum(1 for i in incidents if not i.get("resolved")),
        "by_blast_radius": dict(by_blast),
        "by_service": dict(by_service),
        "by_error_type": dict(top_errors),
        "by_log_level": dict(by_level),
        "by_pr_status": dict(by_pr),
        "timeline": timeline,
        "configured_services": [s["name"] for s in SERVICES],
    }


# ── WebSocket ─────────────────────────────────────────────────────────────────

@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await manager.connect(websocket)
    try:
        incidents = db.get_incidents(limit=50)
        s = db.get_stats()
        s["target_health"] = await poller.fetch_health(SERVICES[0]["url"])
        services_info = [{"name": sv["name"], "url": sv["url"]} for sv in SERVICES]
        await websocket.send_text(json.dumps({
            "type": "init",
            "incidents": incidents,
            "stats": s,
            "services": services_info,
        }))
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        manager.disconnect(websocket)


# ── Static frontend ───────────────────────────────────────────────────────────

FRONTEND_DIR = os.path.join(os.path.dirname(__file__), "..", "frontend")
ASSETS_DIR = os.path.join(FRONTEND_DIR, "assets")
if os.path.isdir(ASSETS_DIR):
    app.mount("/assets", StaticFiles(directory=ASSETS_DIR), name="assets")

@app.get("/")
@app.get("/incidents")
@app.get("/incidents/{incident_id:int}")
@app.get("/logs")
@app.get("/analytics")
@app.get("/notifications")
@app.get("/pull-requests")
async def serve_dashboard(incident_id: Optional[int] = None):
    index = os.path.join(FRONTEND_DIR, "index.html")
    if os.path.exists(index):
        return FileResponse(index)
    return JSONResponse({"message": "Healer API running. Frontend not found."})
