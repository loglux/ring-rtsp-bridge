import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import threading
import time
import time as _time
from pathlib import Path

import docker
import httpx
import paho.mqtt.client as mqtt
import yaml
from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

app = FastAPI()
templates = Jinja2Templates(directory="/app/templates")

# ── auth ──────────────────────────────────────────────────────────────────────

AUTH_CONFIG_PATH = Path("/frigate-config/auth.json")
_sessions: dict = {}          # token → expiry timestamp
_SESSION_TTL    = 7 * 24 * 3600

def _read_auth() -> dict:
    try:
        return json.loads(AUTH_CONFIG_PATH.read_text())
    except Exception:
        return {}

def _write_auth(d: dict):
    AUTH_CONFIG_PATH.write_text(json.dumps(d, indent=2))

def _hash_password(pw: str) -> str:
    salt = secrets.token_hex(16)
    h = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt.encode(), 260_000)
    return f"pbkdf2:260000:{salt}:{h.hex()}"

def _verify_password(pw: str, stored: str) -> bool:
    try:
        _, iters, salt, h = stored.split(":")
        computed = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt.encode(), int(iters))
        return hmac.compare_digest(computed.hex(), h)
    except Exception:
        return False

def _new_session() -> str:
    tok = secrets.token_urlsafe(32)
    _sessions[tok] = _time.time() + _SESSION_TTL
    return tok

def _valid_session(tok: str | None) -> bool:
    if not tok:
        return False
    exp = _sessions.get(tok)
    if not exp or _time.time() > exp:
        _sessions.pop(tok, None)
        return False
    return True

@app.middleware("http")
async def _auth_guard(request: Request, call_next):
    public = {"/login", "/setup", "/api/ring-status"}
    if request.url.path in public:
        return await call_next(request)
    has_password = bool(_read_auth().get("password_hash"))
    if request.url.path == "/api/set-password":
        # Only reachable without a session during first-run (no password set yet).
        # Once a password exists, changing it requires being logged in — otherwise
        # this endpoint would be a permanent, unauthenticated way to take over admin.
        if not has_password or _valid_session(request.cookies.get("ring_session")):
            return await call_next(request)
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    # No password set → no auth required (backward compat / first run)
    if not has_password:
        return await call_next(request)
    if _valid_session(request.cookies.get("ring_session")):
        return await call_next(request)
    if request.url.path.startswith("/api/"):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)
    return RedirectResponse(f"/login?next={request.url.path}", status_code=302)

RING_CONFIG_PATH    = Path("/ring-mqtt-data/config.json")
RING_STATE_PATH     = Path("/ring-mqtt-data/ring-state.json")
GO2RTC_PATH         = Path("/ring-mqtt-data/go2rtc.yaml")
FRIGATE_CONFIG_PATH = Path("/frigate-config/config.yaml")
CAMERA_META_PATH    = Path("/frigate-config/camera_meta.json")
FRIGATE_DB_PATH         = Path("/frigate-config/frigate.db")
FRIGATE_CLIPS_PATH      = Path("/media/frigate/clips")
FRIGATE_RECORDINGS_PATH = Path("/media/frigate/recordings")
FRIGATE_EXPORTS_PATH    = Path("/media/frigate/exports")
FRIGATE_API         = "http://ring-frigate:5000"
WATCHDOG_EVENTS_PATH = Path("/frigate-config/watchdog_events.json")

try:
    FRIGATE_EXPORTS_PATH.mkdir(parents=True, exist_ok=True)
except OSError:
    pass  # e.g. /media/frigate not mounted (local dev, tests) — dir is created by entrypoint.sh in the container
app.mount("/clips", StaticFiles(directory=str(FRIGATE_EXPORTS_PATH), check_dir=False), name="clips")

SERVICES = {
    "mosquitto": "ring-rtsp-mosquitto",
    "ring-mqtt": "ring-rtsp-bridge",
    "frigate":   "ring-frigate",
}

ALL_OBJECTS = ["person", "car", "dog", "cat", "bicycle", "motorcycle", "truck", "bird"]

def _go2rtc_rtsp_credentials() -> tuple[str, str]:
    """Read RTSP username/password from go2rtc.yaml."""
    try:
        cfg = yaml.safe_load(GO2RTC_PATH.read_text()) or {}
        rtsp = cfg.get("rtsp", {})
        return rtsp.get("username", "stream_user"), rtsp.get("password", "")
    except Exception:
        return "stream_user", ""

# Frigate config template for a Ring camera.
# battery=True  → _live stream added/removed on motion events (saves battery between events)
# battery=False → _live stream always present (wired/transformer-powered cameras)
def ring_camera_config(camera_id: str, battery: bool = True) -> dict:
    user, password = _go2rtc_rtsp_credentials()
    cfg = {
        "ffmpeg": {
            "inputs": [{
                "path": f"rtsp://{user}:{password}@ring-mqtt:8554/{camera_id}_live",
                "roles": ["detect", "record"],
            }],
            # Ring cameras send H.264 with data partitioning (an obscure H.264 feature
            # not supported by ffmpeg or browsers). Stream-copying those frames into
            # recordings produces unplayable files. Re-encode with libx264 to strip them.
            "output_args": {
                "record": [
                    "-f", "segment", "-segment_time", "10",
                    "-segment_format", "mp4", "-reset_timestamps", "1", "-strftime", "1",
                    "-c:v", "libx264", "-preset", "ultrafast", "-crf", "23",
                    "-c:a", "aac",
                ],
            },
        },
        "detect": {"enabled": True, "width": 640, "height": 360, "fps": 5},
        "motion": {"threshold": 25, "contour_area": 100},
    }
    # battery cameras must stay enabled:true in Frigate config —
    # Frigate 0.17 blocks MQTT enable/disable if config has enabled:false.
    # We disable them via MQTT after startup instead (see _disable_battery_cameras_on_startup).
    return cfg

def rtsp_camera_config(rtsp_url: str) -> dict:
    return {
        "ffmpeg": {"inputs": [{"path": rtsp_url, "roles": ["detect", "record"]}]},
        "detect": {"enabled": True, "width": 640, "height": 360, "fps": 5},
        "motion": {"threshold": 25, "contour_area": 100},
    }


# ── file helpers ──────────────────────────────────────────────────────────────

def docker_client():
    return docker.from_env()

def container_status(name: str) -> dict:
    try:
        c = docker_client().containers.get(name)
        return {"status": c.status, "name": name}
    except Exception:
        return {"status": "missing", "name": name}

def read_ring_config() -> dict:
    try:
        return json.loads(RING_CONFIG_PATH.read_text())
    except Exception:
        return {}

def write_ring_config(data: dict):
    RING_CONFIG_PATH.write_text(json.dumps(data, indent=2))

def read_frigate_config() -> dict:
    try:
        return yaml.safe_load(FRIGATE_CONFIG_PATH.read_text()) or {}
    except Exception:
        return {}

def write_frigate_config(data: dict):
    FRIGATE_CONFIG_PATH.write_text(
        yaml.dump(data, default_flow_style=False, allow_unicode=True)
    )

def read_camera_meta() -> dict:
    """
    {cam_name: {battery: bool, active: bool, camera_id?: str, config: dict}}
    Stored in the shared frigate-config volume alongside config.yaml.
    """
    try:
        return json.loads(CAMERA_META_PATH.read_text())
    except Exception:
        return {}

def write_camera_meta(data: dict):
    CAMERA_META_PATH.write_text(json.dumps(data, indent=2))

def discovered_cameras() -> list[str]:
    try:
        cfg = yaml.safe_load(GO2RTC_PATH.read_text()) or {}
        ids: set[str] = set()
        for key in cfg.get("streams", {}):
            m = re.match(r"^(.+?)_(live|event)$", key)
            if m:
                ids.add(m.group(1))
        return sorted(ids)
    except Exception:
        return []

def frigate_stats() -> dict:
    try:
        r = httpx.get(f"{FRIGATE_API}/api/stats", timeout=3)
        return r.json()
    except Exception:
        return {}

def frigate_events_today() -> dict:
    """Return per-camera per-label event counts for today + last event timestamp.

    Result: {cam_name: {label: count, ..., "last_event": float|None}}
    """
    import datetime
    midnight = datetime.datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    after = int(midnight.timestamp())
    try:
        r = httpx.get(
            f"{FRIGATE_API}/api/events",
            params={"after": after, "include_thumbnails": "0", "limit": 2000},
            timeout=5,
        )
        events = r.json()
    except Exception:
        return {}

    result: dict = {}
    for ev in events:
        cam   = ev.get("camera", "")
        label = ev.get("label", "unknown")
        ts    = ev.get("end_time") or ev.get("start_time")
        entry = result.setdefault(cam, {"last_event": None})
        entry[label] = entry.get(label, 0) + 1
        if ts and (entry["last_event"] is None or ts > entry["last_event"]):
            entry["last_event"] = ts
    return result

def container_logs(service_key: str, lines: int = 60) -> str:
    name = SERVICES.get(service_key, "")
    try:
        c = docker_client().containers.get(name)
        raw = c.logs(tail=lines, timestamps=False).decode("utf-8", errors="replace")
        return re.sub(r"\x1b\[[0-9;]*m", "", raw)
    except Exception as e:
        return f"Could not fetch logs: {e}"

def restart_container(service_key: str):
    name = SERVICES.get(service_key, "")
    docker_client().containers.get(name).restart()


# ── camera helpers ────────────────────────────────────────────────────────────

def all_known_cameras() -> dict:
    """
    Returns all cameras: active ones from Frigate config + inactive battery cameras from meta.
    {name: {battery, active, config}}
    """
    fcfg   = read_frigate_config()
    meta   = read_camera_meta()
    active = fcfg.get("cameras", {})
    result = {}

    # Cameras in Frigate config (enabled or disabled)
    for name, cfg in active.items():
        m = meta.get(name, {})
        # battery cameras: active = camera-level enabled flag in Frigate config
        # wired cameras:   active = True (always on)
        is_battery = m.get("battery", False)
        if is_battery:
            # Runtime state tracked in camera_meta (toggled via MQTT).
            # Frigate config no longer has enabled:false — see ring_camera_config().
            is_active = m.get("active", False)
        else:
            is_active = True
        result[name] = {
            "battery":        is_battery,
            "active":         is_active,
            "config":         cfg,
            "camera_id":      m.get("camera_id"),
            "battery_level":  m.get("battery_level"),
            "last_motion":    m.get("last_motion"),
            "events":         m.get("events", {}),
            "record_seconds": m.get("record_seconds", 120),
        }

    # Inactive battery cameras (in meta but not in Frigate)
    for name, m in meta.items():
        if name not in result and m.get("battery"):
            result[name] = {
                "battery":        True,
                "active":         False,
                "config":         m.get("config", {}),
                "camera_id":      m.get("camera_id"),
                "battery_level":  m.get("battery_level"),
                "last_motion":    m.get("last_motion"),
                "events":         m.get("events", {}),
                "record_seconds": m.get("record_seconds", 120),
            }

    return result


# ── pages ─────────────────────────────────────────────────────────────────────

@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    fcfg = read_frigate_config()
    cameras = all_known_cameras()
    if not cameras:
        return RedirectResponse("/setup", status_code=302)
    statuses = {k: container_status(v) for k, v in SERVICES.items()}
    stats    = frigate_stats()
    ring_cfg = read_ring_config()
    disc     = discovered_cameras()
    frigate_url  = f"http://{request.url.hostname}:5000"
    events_today = frigate_events_today()
    auth_enabled = bool(_read_auth().get("password_hash"))
    return templates.TemplateResponse(request, "index.html", {
        "statuses":     statuses,
        "stats":        stats,
        "fcfg":         fcfg,
        "cameras":      cameras,
        "ring_cfg":     ring_cfg,
        "disc":         disc,
        "all_objects":  ALL_OBJECTS,
        "frigate_url":  frigate_url,
        "events_today": events_today,
        "auth_enabled": auth_enabled,
    })

@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    if _valid_session(request.cookies.get("ring_session")):
        return RedirectResponse("/", status_code=302)
    return templates.TemplateResponse(request, "login.html", {
        "error": request.query_params.get("error"),
    })

@app.post("/login")
async def login_post(request: Request, password: str = Form(...)):
    cfg = _read_auth()
    stored = cfg.get("password_hash", "")
    if stored and _verify_password(password, stored):
        tok = _new_session()
        nxt = request.query_params.get("next", "/")
        resp = RedirectResponse(nxt, status_code=303)
        resp.set_cookie("ring_session", tok, httponly=True, samesite="lax",
                        max_age=_SESSION_TTL, secure=False)
        return resp
    return RedirectResponse("/login?error=1", status_code=303)

@app.post("/logout")
async def logout(request: Request):
    _sessions.pop(request.cookies.get("ring_session"), None)
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie("ring_session")
    return resp

@app.post("/api/set-password")
async def api_set_password(request: Request):
    data = await request.json()
    pw = data.get("password", "")
    if len(pw) < 8:
        return JSONResponse({"error": "Password must be at least 8 characters"}, status_code=400)
    cfg = _read_auth()
    cfg["password_hash"] = _hash_password(pw)
    cfg.setdefault("mode", "local")
    _write_auth(cfg)
    return {"ok": True}

@app.get("/setup", response_class=HTMLResponse)
async def setup(request: Request):
    ring_cfg = read_ring_config()
    disc     = discovered_cameras()
    return templates.TemplateResponse(request, "setup.html", {
        "ring_cfg": ring_cfg,
        "disc":     disc,
    })


# ── API: status ───────────────────────────────────────────────────────────────

@app.get("/api/status")
async def api_status():
    statuses     = {k: container_status(v) for k, v in SERVICES.items()}
    stats        = frigate_stats()
    cameras      = all_known_cameras()
    events_today = frigate_events_today()
    return {"services": statuses, "frigate_stats": stats, "cameras": cameras,
            "events_today": events_today}


# ── API: ring connection ──────────────────────────────────────────────────────

@app.get("/api/ring-status")
async def api_ring_status():
    svc = container_status(SERVICES["ring-mqtt"])

    # Check for saved Ring auth token
    has_token = False
    token_error = False
    try:
        state = json.loads(RING_STATE_PATH.read_text())
        has_token = bool(state.get("ring_token") or state.get("refreshToken"))
    except Exception:
        pass

    if svc["status"] != "running":
        return {"connected": False, "has_token": has_token,
                "token_error": False, "cameras": 0, "status": svc["status"]}

    cams = discovered_cameras()
    connected = len(cams) > 0

    try:
        c = docker_client().containers.get(SERVICES["ring-mqtt"])
        logs = c.logs(tail=100).decode("utf-8", errors="replace")
        if not connected:
            connected = "Successfully established connection to Ring API" in logs
        # Detect token errors (expired / revoked)
        token_error = has_token and any(
            phrase in logs for phrase in [
                "Failed to refresh token", "401", "invalid_token",
                "Token is not valid", "not authorized",
            ]
        )
    except Exception:
        pass

    return {
        "connected":   connected,
        "has_token":   has_token,
        "token_error": token_error,
        "cameras":     len(cams),
        "status":      svc["status"],
    }


# ── API: restart ──────────────────────────────────────────────────────────────

@app.post("/api/restart/{service}")
async def api_restart(service: str):
    if service not in SERVICES:
        return JSONResponse({"error": "unknown service"}, status_code=400)
    try:
        restart_container(service)
        return {"ok": True}
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


# ── API: logs ─────────────────────────────────────────────────────────────────

@app.get("/api/logs/{service}")
async def api_logs(service: str, lines: int = 60):
    if service not in SERVICES:
        return JSONResponse({"error": f"Unknown service: {service}"}, status_code=400)
    return {"logs": container_logs(service, lines)}


# ── API: cameras ──────────────────────────────────────────────────────────────

@app.get("/api/cameras")
async def api_cameras():
    return {
        "discovered": discovered_cameras(),
        "active":     list(read_frigate_config().get("cameras", {}).keys()),
        "all":        all_known_cameras(),
    }


_SAFE_ID = re.compile(r'^[A-Za-z0-9_-]+$')

@app.post("/api/cameras/add")
async def api_add_ring_camera(
    camera_id: str = Form(...),
    camera_name: str = Form(...),
    wired: str = Form("false"),
):
    """Add a Ring camera. wired=true → _live stream (powered); default → battery."""
    camera_name = camera_name.strip().replace(" ", "_")
    if not _SAFE_ID.match(camera_id):
        return JSONResponse({"error": "Invalid camera_id"}, status_code=400)
    if not _SAFE_ID.match(camera_name):
        return JSONResponse({"error": "Camera name may only contain letters, digits, _ and -"}, status_code=400)
    is_battery = wired.lower() not in ("true", "1", "yes")
    cfg = ring_camera_config(camera_id, battery=is_battery)
    meta = read_camera_meta()
    meta[camera_name] = {"battery": is_battery, "active": True, "camera_id": camera_id, "config": cfg}
    write_camera_meta(meta)
    fcfg = read_frigate_config()
    fcfg.setdefault("cameras", {})[camera_name] = cfg
    write_frigate_config(fcfg)
    restart_container("frigate")
    return {"ok": True}


@app.post("/api/cameras/add-rtsp")
async def api_add_rtsp_camera(request: Request):
    """Add a wired IP camera by RTSP URL."""
    data = await request.json()
    name     = data.get("name", "").strip().replace(" ", "_")
    rtsp_url = data.get("rtsp_url", "").strip()
    if not name or not rtsp_url:
        return JSONResponse({"error": "name and rtsp_url required"}, status_code=400)

    cfg = rtsp_camera_config(rtsp_url)

    # Save to meta (battery=False)
    meta = read_camera_meta()
    meta[name] = {"battery": False, "active": True, "config": cfg}
    write_camera_meta(meta)

    # Add to Frigate config
    fcfg = read_frigate_config()
    if name in fcfg.get("cameras", {}):
        return JSONResponse({"error": f"Camera '{name}' already exists"}, status_code=400)
    fcfg.setdefault("cameras", {})[name] = cfg
    write_frigate_config(fcfg)
    restart_container("frigate")
    return {"ok": True}


@app.post("/api/cameras/rename")
async def api_rename_camera(request: Request):
    data     = await request.json()
    old_name = data.get("old_name", "").strip()
    new_name = data.get("new_name", "").strip().replace(" ", "_")
    if not old_name or not new_name:
        return JSONResponse({"error": "old_name and new_name required"}, status_code=400)

    # Validate before any writes
    fcfg    = read_frigate_config()
    cameras = fcfg.get("cameras", {})
    if old_name not in cameras:
        return JSONResponse({"error": f"Camera '{old_name}' not found in Frigate"}, status_code=404)
    if new_name in cameras:
        return JSONResponse({"error": f"Camera '{new_name}' already exists"}, status_code=400)

    # Both checks passed — now write
    meta = read_camera_meta()
    if old_name in meta:
        meta[new_name] = meta.pop(old_name)
        write_camera_meta(meta)

    cameras[new_name] = cameras.pop(old_name)
    write_frigate_config(fcfg)
    restart_container("frigate")
    return {"ok": True}


@app.post("/api/cameras/remove")
async def api_remove_camera(camera_name: str = Form(...)):
    # Remove from meta entirely
    meta = read_camera_meta()
    meta.pop(camera_name, None)
    write_camera_meta(meta)

    # Remove from Frigate config
    fcfg = read_frigate_config()
    fcfg.get("cameras", {}).pop(camera_name, None)
    write_frigate_config(fcfg)
    restart_container("frigate")
    return {"ok": True}


# ── API: live toggle ──────────────────────────────────────────────────────────

@app.post("/api/camera/{camera}/live")
async def api_camera_live(camera: str, request: Request):
    data     = await request.json()
    enabled  = bool(data.get("enabled", True))
    meta     = read_camera_meta()
    cam_meta = meta.get(camera, {})

    # Cancel any pending auto-disable timer
    if not enabled:
        with _timer_lock:
            t = _motion_timers.pop(camera, None)
            if t:
                t.cancel()

    # Toggle detect + record via Frigate MQTT commands — no restart needed
    _frigate_set_camera_enabled(camera, enabled)

    return {"ok": True, "camera": camera, "enabled": enabled}


# ── API: detection ────────────────────────────────────────────────────────────

@app.post("/api/detection")
async def api_save_detection(request: Request):
    data           = await request.json()
    global_objects = data.get("global_objects", [])
    per_camera     = data.get("per_camera", {})

    fcfg = read_frigate_config()
    fcfg["objects"] = {"track": global_objects}

    for cam_name, cam_cfg in fcfg.get("cameras", {}).items():
        overrides = per_camera.get(cam_name)
        if overrides is not None and sorted(overrides) != sorted(global_objects):
            cam_cfg.setdefault("objects", {})["track"] = overrides
        else:
            cam_cfg.pop("objects", None)

    # Also update templates in meta so they stay in sync
    meta = read_camera_meta()
    for cam_name, m in meta.items():
        if cam_name not in fcfg.get("cameras", {}):
            continue
        overrides = per_camera.get(cam_name)
        cfg = m.get("config", {})
        if overrides is not None and sorted(overrides) != sorted(global_objects):
            cfg.setdefault("objects", {})["track"] = overrides
        else:
            cfg.pop("objects", None)
    write_camera_meta(meta)

    write_frigate_config(fcfg)
    restart_container("frigate")
    return {"ok": True}


# ── API: retention ────────────────────────────────────────────────────────────

@app.post("/api/retention")
async def api_save_retention(request: Request):
    data = await request.json()
    fcfg = read_frigate_config()
    record = fcfg.setdefault("record", {})
    continuous_days = int(data.get("continuous_days", 0))
    if continuous_days > 0:
        record["continuous"] = {"days": continuous_days}
    else:
        record.pop("continuous", None)
    record["motion"] = {"days": int(data.get("motion_days", 7))}
    record.setdefault("alerts", {})["retain"]      = {"days": int(data.get("alerts_days", 30))}
    record.setdefault("detections", {})["retain"]  = {"days": int(data.get("detections_days", 14))}
    write_frigate_config(fcfg)
    restart_container("frigate")
    return {"ok": True}


# ── API: camera settings ─────────────────────────────────────────────────────

@app.post("/api/camera/{camera}/record-seconds")
async def api_set_record_seconds(camera: str, request: Request):
    data = await request.json()
    seconds = max(30, min(600, int(data.get("seconds", 120))))
    meta = read_camera_meta()
    if camera not in meta:
        return JSONResponse({"error": "camera not found"}, status_code=404)
    meta[camera]["record_seconds"] = seconds
    write_camera_meta(meta)
    return {"ok": True, "camera": camera, "record_seconds": seconds}


# ── API: credentials ──────────────────────────────────────────────────────────

@app.post("/api/credentials")
async def api_save_credentials(request: Request):
    data     = await request.json()
    ring_cfg = read_ring_config()
    ring_cfg["livestream_user"] = data.get("user", ring_cfg.get("livestream_user", ""))
    ring_cfg["livestream_pass"] = data.get("pass", ring_cfg.get("livestream_pass", ""))
    write_ring_config(ring_cfg)
    restart_container("ring-mqtt")
    return {"ok": True, "note": "ring-mqtt restarted. Update RING_RTSP_PASS in .env and restart Frigate."}


# ── API: storage cleanup ─────────────────────────────────────────────────────


@app.get("/api/cleanup/preview")
async def api_cleanup_preview():
    """Return count of events that have no video clip on disk."""
    import sqlite3, glob as _glob
    try:
        conn = sqlite3.connect(str(FRIGATE_DB_PATH))
        c = conn.cursor()
        c.execute("SELECT camera, COUNT(*) FROM event WHERE has_clip=1 GROUP BY camera")
        rows = c.fetchall()
        conn.close()
        result = {}
        for camera, total in rows:
            orphaned = sum(
                1 for row_id in _get_clip_ids(camera)
                if not (FRIGATE_CLIPS_PATH / f"{row_id}.mp4").exists()
            )
            if orphaned:
                result[camera] = orphaned
        return {"orphaned": result}
    except Exception as e:
        return {"error": str(e)}

def _get_clip_ids(camera: str) -> list[str]:
    import sqlite3
    try:
        conn = sqlite3.connect(str(FRIGATE_DB_PATH))
        c = conn.cursor()
        c.execute("SELECT id FROM event WHERE camera=? AND has_clip=1", (camera,))
        ids = [r[0] for r in c.fetchall()]
        conn.close()
        return ids
    except Exception:
        return []

@app.post("/api/cleanup/orphaned")
async def api_cleanup_orphaned(request: Request):
    """Delete snapshot files for events that have no video clip."""
    import sqlite3, glob as _glob
    data   = await request.json()
    camera = data.get("camera")  # optional: clean only this camera
    try:
        conn = sqlite3.connect(str(FRIGATE_DB_PATH))
        c    = conn.cursor()
        query = "SELECT id FROM event WHERE has_clip=1"
        params: tuple = ()
        if camera:
            query += " AND camera=?"
            params = (camera,)
        c.execute(query, params)
        event_ids = [r[0] for r in c.fetchall()]

        deleted_files = 0
        cleaned_events = 0
        for eid in event_ids:
            if not (FRIGATE_CLIPS_PATH / f"{eid}.mp4").exists():
                for f in _glob.glob(str(FRIGATE_CLIPS_PATH / f"{eid}*")):
                    Path(f).unlink(missing_ok=True)
                    deleted_files += 1
                c.execute("UPDATE event SET has_clip=0, has_snapshot=0 WHERE id=?", (eid,))
                cleaned_events += 1
        conn.commit()
        conn.close()
        return {"ok": True, "cleaned_events": cleaned_events, "deleted_files": deleted_files}
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


# ── API: recordings viewer ───────────────────────────────────────────────────
# Frigate's own on-the-fly clip API (/api/<camera>/start/.../end/.../clip.mp4)
# re-muxes segments live on request and gets very slow under load (observed
# minutes-long stalls). We build clips ourselves instead: look up segment
# paths directly from Frigate's recordings table and concat with `-c copy`
# (no re-encode), which is fast regardless of system load.

@app.get("/api/recordings/summary")
async def api_recordings_summary():
    """Per-camera recording behavior: mode, retention, storage actually used.

    Answers "what are we even saving" — battery cameras only record on a Ring
    motion/ding event; wired cameras record continuously by default. Retention
    defaults to the global policy (see /api/retention) unless a camera has its
    own override (see /api/camera/{camera}/retention).
    """
    import sqlite3
    fcfg = read_frigate_config()
    record_cfg = fcfg.get("record", {})
    global_continuous_days = (record_cfg.get("continuous") or {}).get("days", 0)
    global_motion_days = (record_cfg.get("motion") or {}).get("days", 7)

    stats_by_cam = {}
    try:
        conn = sqlite3.connect(str(FRIGATE_DB_PATH))
        c = conn.cursor()
        c.execute(
            "SELECT camera, COUNT(*), SUM(segment_size), MIN(start_time), MAX(start_time) "
            "FROM recordings GROUP BY camera"
        )
        for cam, count, size_mb, earliest, latest in c.fetchall():
            stats_by_cam[cam] = {
                "segment_count": count,
                "size_bytes": int((size_mb or 0) * 1024 * 1024),
                "earliest": earliest,
                "latest": latest,
            }
        conn.close()
    except Exception as e:
        logger.warning("recordings summary: db query failed: %s", e)

    cameras = all_known_cameras()
    result = {}
    for name, meta in cameras.items():
        stats = stats_by_cam.get(name, {"segment_count": 0, "size_bytes": 0, "earliest": None, "latest": None})
        cam_record = (meta.get("config") or {}).get("record") or {}
        has_override = bool(cam_record)
        result[name] = {
            "battery": meta["battery"],
            "mode": "motion-triggered" if meta["battery"] else "continuous",
            "continuous_days": (cam_record.get("continuous") or {}).get("days", global_continuous_days),
            "motion_days": (cam_record.get("motion") or {}).get("days", global_motion_days),
            "has_override": has_override,
            **stats,
        }
    return result


@app.post("/api/camera/{camera}/retention")
async def api_camera_retention(camera: str, request: Request):
    """Set a per-camera retention override, or clear it to inherit the global policy."""
    data = await request.json()
    continuous_days = int(data.get("continuous_days", 0))
    motion_days = max(1, int(data.get("motion_days", 7)))

    fcfg = read_frigate_config()
    cameras = fcfg.get("cameras", {})
    if camera not in cameras:
        return JSONResponse({"error": "camera not found"}, status_code=404)

    global_record = fcfg.get("record", {})
    global_continuous_days = (global_record.get("continuous") or {}).get("days", 0)
    global_motion_days = (global_record.get("motion") or {}).get("days", 7)

    if continuous_days == global_continuous_days and motion_days == global_motion_days:
        cameras[camera].pop("record", None)  # inherit global policy
    else:
        override = {"motion": {"days": motion_days}}
        if continuous_days > 0:
            override["continuous"] = {"days": continuous_days}
        cameras[camera]["record"] = override

    meta = read_camera_meta()
    if camera in meta:
        cam_cfg = meta[camera].setdefault("config", {})
        if "record" in cameras[camera]:
            cam_cfg["record"] = cameras[camera]["record"]
        else:
            cam_cfg.pop("record", None)
        write_camera_meta(meta)

    write_frigate_config(fcfg)
    restart_container("frigate")
    return {"ok": True}


@app.get("/api/recordings/activity")
async def api_recordings_activity(camera: str, after: int, before: int, scale: int = 600):
    """Proxy Frigate's per-bucket motion activity — used to render the heatmap."""
    try:
        r = httpx.get(
            f"{FRIGATE_API}/api/review/activity/motion",
            params={"cameras": camera, "after": after, "before": before, "scale": scale},
            timeout=10,
        )
        return JSONResponse(content=r.json(), status_code=r.status_code)
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=502)


@app.get("/api/recordings/exports")
async def api_recordings_exports():
    """List previously generated clips, newest first."""
    items = []
    for f in FRIGATE_EXPORTS_PATH.glob("*.mp4"):
        st = f.stat()
        items.append({"name": f.name, "size": st.st_size, "mtime": st.st_mtime})
    items.sort(key=lambda i: -i["mtime"])
    return {"exports": items}


@app.delete("/api/recordings/exports/{name}")
async def api_recordings_delete_export(name: str):
    if not re.match(r'^[A-Za-z0-9_.-]+\.mp4$', name):
        return JSONResponse({"error": "invalid filename"}, status_code=400)
    (FRIGATE_EXPORTS_PATH / name).unlink(missing_ok=True)
    return {"ok": True}


@app.post("/api/recordings/clip")
async def api_recordings_clip(request: Request):
    import subprocess
    import sqlite3

    data   = await request.json()
    camera = str(data.get("camera", ""))
    start  = int(data.get("start", 0))
    end    = int(data.get("end", 0))

    if camera not in all_known_cameras():
        return JSONResponse({"error": "unknown camera"}, status_code=400)
    if end <= start:
        return JSONResponse({"error": "end must be after start"}, status_code=400)
    if end - start > 4 * 3600:
        return JSONResponse({"error": "max clip length is 4 hours"}, status_code=400)

    try:
        conn = sqlite3.connect(str(FRIGATE_DB_PATH))
        c = conn.cursor()
        c.execute(
            "SELECT path FROM recordings WHERE camera=? AND start_time<? AND end_time>? "
            "ORDER BY start_time ASC",
            (camera, end, start),
        )
        paths = [row[0] for row in c.fetchall()]
        conn.close()
    except Exception as e:
        return JSONResponse({"error": f"db error: {e}"}, status_code=500)

    paths = [p for p in paths if Path(p).exists()]
    if not paths:
        return JSONResponse({"error": "no recordings found in that range"}, status_code=404)

    import datetime
    s = datetime.datetime.fromtimestamp(start, datetime.UTC)
    e = datetime.datetime.fromtimestamp(end, datetime.UTC)
    out_name = f"{camera}_{s.strftime('%Y-%m-%d_%H%M')}-{e.strftime('%H%M')}_UTC.mp4"
    out_path = FRIGATE_EXPORTS_PATH / out_name
    list_path = FRIGATE_EXPORTS_PATH / f".{camera}_{start}_{end}.filelist.txt"
    list_path.write_text("".join(f"file '{p}'\n" for p in paths))

    try:
        result = subprocess.run(
            ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(list_path),
             "-c", "copy", str(out_path)],
            capture_output=True, text=True, timeout=120,
        )
        if result.returncode != 0:
            return JSONResponse({"error": f"ffmpeg failed: {result.stderr[-500:]}"}, status_code=500)
    except subprocess.TimeoutExpired:
        return JSONResponse({"error": "clip generation timed out"}, status_code=504)
    finally:
        list_path.unlink(missing_ok=True)

    return {"ok": True, "url": f"/clips/{out_name}", "segments": len(paths)}


# ── MQTT listener ─────────────────────────────────────────────────────────────
# Battery cameras stay IN Frigate config permanently (removing them causes
# Frigate to delete their recordings). We toggle camera-level `enabled` flag:
#
#   motion ON  → set enabled:true  in Frigate config → restart Frigate → records
#   motion OFF → set enabled:false in Frigate config → restart Frigate → Ring sleeps
#
# `enabled:false` stops the ffmpeg process entirely (no RTSP connection = no
# battery drain) while keeping the camera in config so recordings are preserved.

logger = logging.getLogger("ring_admin")
logging.basicConfig(level=logging.INFO)

MQTT_HOST  = "mosquitto"
MQTT_PORT  = 1883
RING_TOPIC = "ring"

_motion_timers: dict[str, threading.Timer] = {}
_timer_lock = threading.Lock()

# ── watchdog event history (for the "System health" panel) ─────────────────────
_WATCHDOG_EVENTS_MAX = 200

def _read_watchdog_events() -> list[dict]:
    try:
        return json.loads(WATCHDOG_EVENTS_PATH.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return []

def _record_watchdog_event(kind: str, service: str, detail: str):
    events = _read_watchdog_events()
    events.append({"ts": _time.time(), "kind": kind, "service": service, "detail": detail})
    events = events[-_WATCHDOG_EVENTS_MAX:]
    try:
        WATCHDOG_EVENTS_PATH.write_text(json.dumps(events))
    except OSError as e:
        logger.warning("Failed to persist watchdog event: %s", e)


@app.get("/api/watchdog/events")
async def api_watchdog_events():
    return {"events": list(reversed(_read_watchdog_events()))}

# ── push-channel watchdog ────────────────────────────────────────────────────
# ring-mqtt occasionally loses its push connection to Ring cloud silently — no
# error, warning, or reconnect is ever logged. REST polling (info/state) and
# token refresh keep working and the container stays "healthy", but motion/ding
# events stop arriving entirely and nothing gets recorded. There is no direct
# signal to detect this, so we defend in two layers:
#   1. Unconditional scheduled restart every SCHEDULED_RESTART_HOURS — bounds
#      the worst-case outage regardless of whether this happens again.
#   2. A silence watchdog with a much longer threshold as a backup, in case
#      the push channel dies again shortly after a scheduled restart.
SCHEDULED_RESTART_HOURS = float(os.environ.get("SCHEDULED_RESTART_HOURS", "24"))
MOTION_WATCHDOG_HOURS    = float(os.environ.get("MOTION_WATCHDOG_HOURS", "48"))
_last_motion_seen = _time.time()
_watchdog_lock = threading.Lock()


def _camera_name_for_id(camera_id: str) -> str | None:
    for name, m in read_camera_meta().items():
        if m.get("battery") and m.get("camera_id") == camera_id:
            return name
    return None


def _frigate_set_camera_enabled(cam_name: str, enabled: bool):
    """Toggle camera via Frigate MQTT — no Frigate restart needed.

    Publishes to frigate/<cam>/enabled/set ON|OFF.
    When OFF: Frigate stops the ffmpeg process (no RTSP = no battery drain).
    When ON:  Frigate starts ffmpeg and begins recording.
    Recordings are preserved because the camera stays in config.
    """
    state = "ON" if enabled else "OFF"
    try:
        pub = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        pub.connect(MQTT_HOST, MQTT_PORT, keepalive=10)
        pub.loop_start()
        # OFF is retained so Frigate gets it after any restart (keeps camera idle).
        # ON is not retained — ephemeral, only for the current recording window.
        info = pub.publish(f"frigate/{cam_name}/enabled/set", state, retain=(not enabled))
        info.wait_for_publish(timeout=5)
        pub.loop_stop()
        pub.disconnect()

        meta = read_camera_meta()
        if cam_name in meta:
            meta[cam_name]["active"] = enabled
            write_camera_meta(meta)

        logger.info("Camera %s → %s (via MQTT, no restart)", cam_name, state)
    except Exception as e:
        logger.warning("Could not toggle camera %s: %s", cam_name, e)


def _schedule_disable(cam_name: str, seconds: int):
    with _timer_lock:
        old = _motion_timers.get(cam_name)
        if old:
            old.cancel()
        t = threading.Timer(seconds, _frigate_set_camera_enabled, args=[cam_name, False])
        t.daemon = True
        t.start()
        _motion_timers[cam_name] = t


def _record_motion_event(cam_name: str):
    """Persist motion event timestamp and increment today's counter."""
    import datetime
    meta = read_camera_meta()
    if cam_name not in meta:
        return
    now = datetime.datetime.now()
    today = now.strftime("%Y-%m-%d")
    events = meta[cam_name].get("events", {})
    meta[cam_name]["last_motion"] = now.isoformat(timespec="seconds")
    if events.get("date") == today:
        events["count_today"] = events.get("count_today", 0) + 1
    else:
        events = {"date": today, "count_today": 1}
    meta[cam_name]["events"] = events
    write_camera_meta(meta)


def _on_mqtt_message(client, userdata, msg):
    topic   = msg.topic
    payload = msg.payload.decode("utf-8", errors="replace").strip()

    # motion/state  OR  ding/state — both trigger recording
    m = re.search(r"/camera/([^/]+)/(motion|ding)/state$", topic)
    if m:
        camera_id  = m.group(1)
        event_type = m.group(2)  # "motion" or "ding"
        cam_name   = _camera_name_for_id(camera_id)
        if not cam_name:
            return
        # "muted": true in camera_meta → keep the camera configured but ignore its events
        if read_camera_meta().get(cam_name, {}).get("muted"):
            return

        global _last_motion_seen
        with _watchdog_lock:
            _last_motion_seen = _time.time()

        meta     = read_camera_meta()
        cam_meta = meta.get(cam_name, {})
        record_seconds = cam_meta.get("record_seconds", 120)
        if payload.upper() == "ON":
            logger.info("%s ON — %s, recording for %ds", event_type.capitalize(), cam_name, record_seconds)
            _record_motion_event(cam_name)
            # Only restart Frigate if camera is currently disabled — avoid unnecessary restarts
            meta2 = read_camera_meta()
            if not meta2.get(cam_name, {}).get("active"):
                _frigate_set_camera_enabled(cam_name, True)
            _schedule_disable(cam_name, record_seconds)
        elif payload.upper() == "OFF" and event_type == "motion":
            # Don't reset the timer on motion OFF — let the ON timer expire naturally.
            # Resetting here doubles the effective recording window (motion_duration + record_seconds)
            # and drains battery unnecessarily.
            logger.info("Motion OFF — %s (timer unchanged)", cam_name)
        return

    # info/state → battery level
    m = re.search(r"/camera/([^/]+)/info/state$", topic)
    if m:
        camera_id = m.group(1)
        cam_name  = _camera_name_for_id(camera_id)
        if not cam_name:
            return
        try:
            data  = json.loads(payload)
            level = int(data.get("batteryLevel", data.get("batteryLife", -1)))
        except (ValueError, KeyError, TypeError):
            return
        if level < 0:
            return
        meta = read_camera_meta()
        if cam_name in meta and meta[cam_name].get("battery_level") != level:
            meta[cam_name]["battery_level"] = level
            write_camera_meta(meta)
            logger.info("Battery level for %s: %d%%", cam_name, level)


def _disable_battery_cameras():
    """Send enabled/set OFF for all battery cameras via the shared MQTT client.
    Called on connect/reconnect so cameras are always OFF between motion events.
    Uses a short-lived publish client to avoid threading issues with the listener client.
    """
    meta = read_camera_meta()
    battery_cams = [name for name, m in meta.items() if m.get("battery")]
    if not battery_cams:
        return
    try:
        pub = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        pub.connect(MQTT_HOST, MQTT_PORT, keepalive=10)
        pub.loop_start()
        for cam_name in battery_cams:
            # retain=True so Frigate receives OFF even if it subscribes after this publish
            info = pub.publish(f"frigate/{cam_name}/enabled/set", "OFF", retain=True)
            info.wait_for_publish(timeout=5)
            logger.info("Startup: disabled battery camera %s in Frigate", cam_name)
        pub.loop_stop()
        pub.disconnect()
    except Exception as e:
        logger.warning("Could not disable battery cameras on startup: %s", e)


def _start_mqtt_listener():
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    client.on_message = _on_mqtt_message

    def on_connect(c, userdata, flags, rc, properties=None):
        if rc == 0:
            c.subscribe(f"{RING_TOPIC}/#")
            logger.info("MQTT motion trigger connected, subscribed to %s/#", RING_TOPIC)
            # Disable all battery cameras in Frigate via MQTT on (re)connect.
            # Frigate 0.17 requires enabled:true in config for MQTT toggling to work,
            # so we can't set enabled:false in config. Instead we disable via MQTT here.
            _disable_battery_cameras()
        else:
            logger.warning("MQTT motion trigger connect failed rc=%d", rc)

    client.on_connect = on_connect

    while True:
        try:
            client.connect(MQTT_HOST, MQTT_PORT, keepalive=60)
            client.loop_forever()
        except Exception as e:
            logger.warning("MQTT motion trigger error: %s — retrying in 10s", e)
            time.sleep(10)


def _start_motion_watchdog():
    """Restart ring-mqtt if no motion/ding event has arrived in MOTION_WATCHDOG_HOURS.

    ring-mqtt can silently lose its push connection to Ring cloud while REST
    polling keeps the container "healthy" — this catches that case without
    needing anyone to notice missing recordings first.
    """
    global _last_motion_seen
    check_interval = min(1800, MOTION_WATCHDOG_HOURS * 3600 / 4)
    while True:
        time.sleep(check_interval)
        with _watchdog_lock:
            silence = _time.time() - _last_motion_seen
        if silence <= MOTION_WATCHDOG_HOURS * 3600:
            continue
        status = container_status(SERVICES["ring-mqtt"])
        if status["status"] != "running":
            continue
        logger.warning(
            "No motion/ding event for %.1fh (limit %.1fh) — restarting ring-mqtt",
            silence / 3600, MOTION_WATCHDOG_HOURS,
        )
        try:
            restart_container("ring-mqtt")
            _record_watchdog_event("motion_silence", "ring-mqtt", f"no motion/ding for {silence/3600:.1f}h")
        except Exception as e:
            logger.warning("Watchdog restart of ring-mqtt failed: %s", e)
            _record_watchdog_event("motion_silence", "ring-mqtt", f"restart failed: {e}")
        # Give it a fresh window regardless of outcome — avoids restart-looping
        # every check_interval if Ring cloud itself is down.
        with _watchdog_lock:
            _last_motion_seen = _time.time()


def _start_scheduled_restart():
    """Unconditionally restart ring-mqtt every SCHEDULED_RESTART_HOURS.

    This is the primary defense (vendor-documented recovery for silent push
    failures — see wiki: re-authenticating re-registers the FCM push-receiver).
    Runs regardless of activity so a repeat of the 18-day outage is bounded no
    matter what, without guessing whether "quiet" means "broken".
    """
    global _last_motion_seen
    while True:
        time.sleep(SCHEDULED_RESTART_HOURS * 3600)
        status = container_status(SERVICES["ring-mqtt"])
        if status["status"] != "running":
            continue
        logger.info("Scheduled restart of ring-mqtt (every %.1fh)", SCHEDULED_RESTART_HOURS)
        try:
            restart_container("ring-mqtt")
            _record_watchdog_event("scheduled_restart", "ring-mqtt", f"routine restart (every {SCHEDULED_RESTART_HOURS:.0f}h)")
        except Exception as e:
            logger.warning("Scheduled restart of ring-mqtt failed: %s", e)
            _record_watchdog_event("scheduled_restart", "ring-mqtt", f"restart failed: {e}")
        with _watchdog_lock:
            _last_motion_seen = _time.time()


# ── Frigate detector watchdog ────────────────────────────────────────────────
# The object detector subprocess can silently wedge (still running, near-zero
# CPU, no errors logged) while ffmpeg keeps feeding it frames — process_fps
# stays normal but detection_fps sticks at 0 and inference_speed reports a
# garbage value. Unlike the ring-mqtt case, this has a real signal: frames
# actively flowing (process_fps > 0) with zero completed detections is
# unambiguous, not "camera is just quiet" — so no scheduled-restart fallback
# needed here, just act on the signal directly.
FRIGATE_DETECTOR_STALL_MINUTES = float(os.environ.get("FRIGATE_DETECTOR_STALL_MINUTES", "30"))
_detector_stall_since: float | None = None

def _start_frigate_detector_watchdog():
    check_interval = min(300, FRIGATE_DETECTOR_STALL_MINUTES * 60 / 3)
    global _detector_stall_since
    while True:
        time.sleep(check_interval)
        stats = frigate_stats()
        cameras = stats.get("cameras", {})
        active = [c for c in cameras.values() if c.get("process_fps", 0) > 0.5]
        if not active:
            _detector_stall_since = None
            continue
        stalled = all(c.get("detection_fps", 0) == 0 for c in active)
        if not stalled:
            _detector_stall_since = None
            continue
        if _detector_stall_since is None:
            _detector_stall_since = _time.time()
            continue
        if _time.time() - _detector_stall_since < FRIGATE_DETECTOR_STALL_MINUTES * 60:
            continue
        status = container_status(SERVICES["frigate"])
        if status["status"] != "running":
            continue
        stall_minutes = (_time.time() - _detector_stall_since) / 60
        logger.warning(
            "Frigate detector stalled for %.0fm (frames flowing, zero detections) — restarting frigate",
            stall_minutes,
        )
        try:
            restart_container("frigate")
            _record_watchdog_event("detector_stall", "frigate", f"stalled {stall_minutes:.0f}m (frames flowing, zero detections)")
        except Exception as e:
            logger.warning("Watchdog restart of frigate failed: %s", e)
            _record_watchdog_event("detector_stall", "frigate", f"restart failed: {e}")
        _detector_stall_since = None


# Start MQTT listener + push-channel defenses in background threads at startup
_mqtt_thread = threading.Thread(target=_start_mqtt_listener, daemon=True)
_mqtt_thread.start()
_watchdog_thread = threading.Thread(target=_start_motion_watchdog, daemon=True)
_watchdog_thread.start()
_restart_thread = threading.Thread(target=_start_scheduled_restart, daemon=True)
_restart_thread.start()
_detector_watchdog_thread = threading.Thread(target=_start_frigate_detector_watchdog, daemon=True)
_detector_watchdog_thread.start()
