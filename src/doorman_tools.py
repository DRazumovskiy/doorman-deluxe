#!/usr/bin/env python3
"""Doorman tools (Phase 2, Task 2.3): tools the model can call during a door interaction.

snapshot_front_door()  -> grab a still of the front door camera, save to disk, return path.
notify_owner(msg)       -> push a notification to the homeowner's devices (notify.all_devices).
open_gate(reason)      -> open the garden gate (only the gate cover; limits enforced here).
house_status()         -> Operative / Sleep / Alone / unknown (house-mode entity, e.g. input_select).
end_call()             -> hang up (the caller ends the session once the goodbye has played).

Each tool is exposed to Gemini Live as a FunctionDeclaration and dispatched by
run_tool_call(name, args). All HTTP calls are async via aiohttp.
"""

import json
import os
import time
import logging

import doorman_config as _dc

log = logging.getLogger("doorman.tools")


# All config comes from doorman_config (env > profile files > defaults).
def _cfg():
    return _dc.load()


def _creds():
    """Return dict with hass creds + frigate_url (snapshot endpoint needs no login)."""
    c = _cfg()
    return {
        "hass_url": c.get("HASS_URL"),
        "hass_token": c.get("HASS_TOKEN"),
        "frigate_url": c.get("FRIGATE_URL"),
        "front_camera": c.get("FRONT_CAMERA") or "front_doorbell",
        "ha_camera": c.get("DOORMAN_HA_CAMERA") or "camera.front_doorbell",
        "notify_service": c.get("DOORMAN_NOTIFY_SERVICE") or "notify.all_devices",
        "notify_image_entity": (c.get("DOORMAN_NOTIFY_IMAGE_ENTITY") or "").strip(),
        "notify_image_max_age_s": float(c.get("DOORMAN_NOTIFY_IMAGE_MAX_AGE_S") or 600),
        "ha_snapshot_dir": (c.get("DOORMAN_HA_SNAPSHOT_DIR") or "/config/www/doorbell").strip(),
        "house_state_entity": (c.get("DOORMAN_HOUSE_STATE_ENTITY") or "").strip(),
        "gate_cover": (c.get("DOORMAN_GATE_COVER") or "").strip(),
        "gate_state_sensor": (c.get("DOORMAN_GATE_STATE_SENSOR") or "").strip(),
        "gate_closed_state": (c.get("DOORMAN_GATE_CLOSED_STATE") or "Closed").strip(),
        "gate_close_check_s": float(c.get("DOORMAN_GATE_CLOSE_CHECK_S") or 0),
        "gate_cooldown_s": float(c.get("DOORMAN_GATE_COOLDOWN_S") or 600),
        "gate_max_per_day": int(float(c.get("DOORMAN_GATE_MAX_PER_DAY") or 6)),
        "gate_hours": (c.get("DOORMAN_GATE_HOURS") or "").strip(),
    }


def _snapshot_dir():
    """Snapshot output dir from config, guaranteed non-None (falls back to project default)."""
    return _cfg().get("DOORMAN_SNAPSHOT_DIR") or "/snapshots"


# ---------------------------------------------------------------- function declarations
def tool_declarations():
    """Return the list of FunctionDeclaration objects for the Live session."""
    from google.genai import types

    obj = types.Type.OBJECT
    string = types.Type.STRING
    decls = [
        types.FunctionDeclaration(
            name="snapshot_front_door",
            description=(
                "Capture a current still image of the front door camera and save it to "
                "disk. Use this when you need a visual of who/what is at the door, e.g. "
                "before notifying the homeowner. Returns the file path of the saved image."
            ),
            parameters=types.Schema(
                type=obj,
                properties={},
                required=[],
            ),
        ),
        types.FunctionDeclaration(
            name="notify_owner",
            description=(
                "Send a push notification to the homeowner's phone. Use "
                "this to alert them about a package delivery, an emergency or urgent "
                "report from a neighbor, a courier or a visitor asking for a resident. "
                "Provide a concise message. Returns confirmation."
            ),
            parameters=types.Schema(
                type=obj,
                properties={
                    "message": types.Schema(
                        type=string,
                        description="Concise notification text for the homeowner, e.g. "
                        '"Water leak reported behind the house by a neighbor. '
                        'See snapshot."',
                    ),
                },
                required=["message"],
            ),
        ),
    ]
    if (_cfg().get("DOORMAN_GATE_COVER") or "").strip():
        decls.append(
            types.FunctionDeclaration(
                name="open_gate",
                description=(
                    "Open the garden gate (only the gate, never the house door) so a courier "
                    "can leave a package inside. Use ONLY for a courier who cannot pass the "
                    "package over/through the gate. The gate can be opened at most once per "
                    "visit; outside allowed hours or limits the call is refused - then tell "
                    "the courier you cannot open it. Returns whether the gate was opened."
                ),
                parameters=types.Schema(
                    type=obj,
                    properties={
                        "reason": types.Schema(
                            type=string,
                            description='Short reason in Russian for the homeowner, e.g. "Курьер GLS, посылка не проходит через калитку".',
                        ),
                    },
                    required=["reason"],
                ),
            )
        )
    decls.append(
        types.FunctionDeclaration(
            name="end_call",
            description=(
                "Hang up: end the conversation at the gate and turn off the intercom. "
                "Only in two cases: right after politely refusing a canvasser/seller, or "
                "after the visitor has said goodbye to you and you have said goodbye back. "
                "Otherwise stay on the line (it hangs up by itself after silence). "
                "Do not speak after calling it."
            ),
            parameters=types.Schema(type=obj, properties={}, required=[]),
            # NON_BLOCKING + a SILENT response (see doorman.receive_loop_with_tools):
            # with the default the model answers the tool result with a new turn and
            # repeats its goodbye (sessions 2026-12-13, 2026-12-18; reproduced 3/3).
            behavior=types.Behavior.NON_BLOCKING,
        )
    )
    if (_cfg().get("DOORMAN_HOUSE_STATE_ENTITY") or "").strip():
        decls.append(
            types.FunctionDeclaration(
                name="house_status",
                description=(
                    "Check the house mode right now. Returns one of: Operative (someone is "
                    "at home), Sleep (everyone at home is sleeping), Alone (nobody is at home), "
                    "unknown. "
                    "Use it when a neighbour or someone asking for a resident is at the gate, "
                    "to decide what to tell them."
                ),
                parameters=types.Schema(type=obj, properties={}, required=[]),
            )
        )
    return decls


# ---------------------------------------------------------------- tool implementations
async def _ha_request(cfg, method, path, data=None, raw=False):
    import aiohttp

    url = cfg["hass_url"].rstrip("/") + path
    headers = {"Authorization": "Bearer " + cfg["hass_token"], "Content-Type": "application/json"}
    async with aiohttp.ClientSession() as s:
        async with s.request(method, url, headers=headers, json=data, timeout=15) as r:
            if raw:
                body = await r.read()
            else:
                body = await r.text()
            return r.status, body


async def _frigate_snapshot_bytes(cfg):
    """Pull a snapshot image of the front door camera from Frigate, return bytes.
    No auth login needed - the snapshot endpoint is read-only and accessible without
    a session (verified). Falls back to HA camera snapshot if Frigate unavailable."""
    import aiohttp

    frigate = cfg["frigate_url"].rstrip("/")
    # Frigate snapshot of the front_doorbell camera: latest detection image (no login)
    async with aiohttp.ClientSession() as s:
        async with s.get(frigate + "/api/" + cfg.get("front_camera", "front_doorbell") + "/latest.jpg", timeout=15) as r:
            if r.status == 200:
                return await r.read()
    return None


async def snapshot_front_door(cfg=None):
    """Grab a still of the front door camera, save to snapshot dir, return (ok, path_or_err)."""
    cfg = cfg or _creds()
    sdir = _snapshot_dir()
    try:
        os.makedirs(sdir, exist_ok=True)
        data = await _frigate_snapshot_bytes(cfg)
        source = "frigate"
        if not data:
            # fallback: HA camera proxy (raw bytes)
            status, body = await _ha_request(cfg, "GET", "/api/camera_proxy/" + cfg.get("ha_camera", "camera.front_doorbell"), raw=True)
            if status == 200 and len(body) > 1000:
                data = body
                source = "ha"
            else:
                return False, "snapshot failed: HA camera_proxy status %s" % status
        fname = "front_door_%s.jpg" % time.strftime("%Y%m%d_%H%M%S")
        path = os.path.join(sdir, fname)
        if isinstance(data, str):
            data = data.encode("latin1")
        with open(path, "wb") as f:
            f.write(data)
        log.info("snapshot saved: %s (%d bytes, %s)", path, len(data), source)
        _prune_snapshots()
        return True, path
    except Exception as e:
        log.warning("snapshot_front_door error: %s", e)
        return False, "snapshot error: %s" % e


def _prune_snapshots():
    """Delete the oldest snapshots beyond the retention count (keep the N most recent).

    Retention from config DOORMAN_SNAPSHOT_RETENTION; 0 = keep all / no pruning.
    Called after a new snapshot is saved so the dir never grows unbounded.
    """
    keep = int(_cfg().get("DOORMAN_SNAPSHOT_RETENTION") or 0)
    if keep <= 0:
        return
    sdir = _snapshot_dir()
    try:
        files = [os.path.join(sdir, f) for f in os.listdir(sdir) if f.startswith("front_door_") and f.endswith(".jpg")]
        if len(files) <= keep:
            return
        # oldest first
        files.sort(key=os.path.getmtime)
        removed = 0
        for path in files[: len(files) - keep]:
            try:
                os.remove(path)
                removed += 1
            except OSError:
                pass
        if removed:
            log.info("pruned %d old snapshot(s), kept %d (retention=%d)", removed, keep, keep)
    except Exception as e:
        log.warning("prune snapshots error: %s", e)


# ---------------------------------------------------------------- HA-native snapshot for notifications
def _ha_snapshot_target(cfg, fname):
    """Return (path inside HA, notification URL) for a snapshot file.

    /media/... -> /media/local/... : media_source, requires auth (the companion app
                                     sends it); NOT publicly downloadable. Preferred.
    /config/www/... -> /local/...  : public, no login - anyone who guesses the
                                     timestamped name can fetch it (legacy default).
    The directory must be in HA's allowlist_external_dirs (/media is by default).
    """
    d = (cfg.get("ha_snapshot_dir") or "/config/www/doorbell").rstrip("/")
    ha_path = d + "/" + fname
    if d == "/media" or d.startswith("/media/"):
        url = "/media/local" + ha_path[len("/media"):]
    elif d.startswith("/config/www/"):
        url = "/local" + ha_path[len("/config/www"):]
    else:
        url = None
    return ha_path, url


async def _ha_snapshot_url(cfg):
    """Capture a frame of the doorbell via HA camera.snapshot; return its notification URL.

    The URL is relative: the HA companion app resolves it against its own server
    address (works outside the LAN; an internal HASS_URL would not).
    """
    fname = "front_door_%s.jpg" % time.strftime("%Y%m%d_%H%M%S")
    ha_path, url = _ha_snapshot_target(cfg, fname)
    if url is None:
        log.warning("snapshot dir %s is neither /media nor /config/www; no image", ha_path)
        return None
    status, body = await _ha_request(
        cfg,
        "POST",
        "/api/services/camera/snapshot",
        {"entity_id": cfg.get("ha_camera", "camera.front_doorbell"), "filename": ha_path},
    )
    if status not in (200, 201):
        log.warning("camera.snapshot failed: status %s body %s", status, body[:200])
        return None
    log.info("HA snapshot saved to %s -> %s", ha_path, url)
    return url


async def _entity_image_url(cfg, now=None):
    """Notification URL of an HA image entity (e.g. Frigate's image.camera_04_person:
    the best frame Frigate picked), via /api/image_proxy - requires auth, no files.
    None if the entity is missing or its picture is older than notify_image_max_age_s
    (then it would be the previous visitor)."""
    from datetime import datetime

    ent = cfg.get("notify_image_entity")
    try:
        status, body = await _ha_request(cfg, "GET", "/api/states/" + ent)
        if status != 200:
            log.warning("notify image entity %s: status %s", ent, status)
            return None
        ts = datetime.fromisoformat(json.loads(body).get("state") or "").timestamp()
    except Exception as e:
        log.warning("notify image entity %s: %s", ent, e)
        return None
    age = (now if now is not None else time.time()) - ts
    max_age = cfg.get("notify_image_max_age_s") or 600
    if age > max_age:
        log.info("notify image entity %s is %.0fs old (> %ss): no image", ent, age, max_age)
        return None
    return "/api/image_proxy/" + ent


async def notify_owner(message, cfg=None, image_path=None):
    """Send a push notification to the homeowner via the configured HA notify service.

    Image: DOORMAN_NOTIFY_IMAGE_ENTITY set -> that HA image entity via image_proxy
    (auth required, nothing written anywhere); otherwise a frame captured by HA
    camera.snapshot into DOORMAN_HA_SNAPSHOT_DIR (upstream behaviour).
    image_path is accepted for backward compatibility and ignored."""
    cfg = cfg or _creds()
    payload = {"message": message, "title": "Doorman"}
    if cfg.get("notify_image_entity"):
        url = await _entity_image_url(cfg)
    else:
        url = await _ha_snapshot_url(cfg)
    if url:
        # mobile_app attachments: data.image = URL (relative: the app adds its server + auth)
        payload["data"] = {"image": url}
        log.info("notification image url: %s", url)
    svc = cfg.get("notify_service", "notify.all_devices").replace(".", "/", 1)
    status, body = await _ha_request(cfg, "POST", "/api/services/" + svc, payload)
    if status in (200, 201):
        log.info("notified owner: %s", message[:60])
        return True, "notification sent"
    else:
        log.warning("notify failed: status %s body %s", status, body[:200])
        return False, "notify failed: %s" % status


# ---------------------------------------------------------------- garden gate
# Limits live here, in code: the model can ask, but cannot talk its way past them.
_GATE_OPENS = []  # wall-clock timestamps of successful opens (recent)
_BG_TASKS = set()  # keep references to background close-checks


def _gate_hours_ok(spec, now=None):
    """spec 'HH-HH' (end exclusive, local time); empty/invalid -> allowed."""
    if not spec:
        return True
    try:
        a, b = (int(x) for x in spec.split("-", 1))
    except ValueError:
        log.warning("gate: bad DOORMAN_GATE_HOURS %r; allowing", spec)
        return True
    h = time.localtime(now).tm_hour
    return a <= h < b if a <= b else (h >= a or h < b)


def gate_open_allowed(cfg, now=None):
    """Return (ok, reason) for an open request right now."""
    now = time.time() if now is None else now
    if not cfg.get("gate_cover"):
        return False, "gate not configured"
    if not _gate_hours_ok(cfg.get("gate_hours", ""), now):
        return False, "outside allowed hours"
    if _GATE_OPENS and now - _GATE_OPENS[-1] < cfg.get("gate_cooldown_s", 600):
        return False, "gate was already opened for this visit"
    today = time.localtime(now)[:3]
    n_today = sum(1 for t in _GATE_OPENS if time.localtime(t)[:3] == today)
    if n_today >= cfg.get("gate_max_per_day", 6):
        return False, "daily limit reached"
    return True, ""


async def _gate_close_check(cfg, reason):
    import asyncio

    delay = cfg.get("gate_close_check_s", 0)
    sensor = cfg.get("gate_state_sensor")
    if not delay or not sensor:
        return
    await asyncio.sleep(delay)
    status, body = await _ha_request(cfg, "GET", "/api/states/" + sensor)
    state = None
    if status == 200:
        try:
            state = json.loads(body).get("state")
        except ValueError:
            pass
    closed = str(cfg.get("gate_closed_state", "Closed")).lower()
    if state is not None and str(state).lower() == closed:
        log.info("gate: closed again after %.0fs", delay)
        return
    log.warning("gate: NOT closed %.0fs after opening (state=%s)", delay, state)
    await notify_owner("⚠️ Калитка не закрыта через %d мин после открытия (%s)" % (delay // 60, reason), cfg)


async def open_gate(reason, cfg=None):
    """Open the garden gate cover. Returns (ok, message)."""
    import asyncio

    cfg = cfg or _creds()
    ok, why = gate_open_allowed(cfg)
    if not ok:
        log.warning("gate: open refused: %s (reason=%s)", why, reason[:80])
        return False, "refused: " + why
    status, body = await _ha_request(
        cfg, "POST", "/api/services/cover/open_cover", {"entity_id": cfg["gate_cover"]}
    )
    if status not in (200, 201):
        log.warning("gate: open_cover failed: status %s body %s", status, body[:200])
        return False, "gate open failed"
    _GATE_OPENS.append(time.time())
    del _GATE_OPENS[:-50]
    log.info("gate: OPENED (%s)", reason[:80])
    await notify_owner("🚪 Калитка открыта: " + (reason or "без причины"), cfg)
    t = asyncio.get_running_loop().create_task(_gate_close_check(cfg, reason))
    _BG_TASKS.add(t)
    t.add_done_callback(_BG_TASKS.discard)
    return True, "gate opened; ask the courier to close it behind them"


_HOUSE_STATES = {"operative": "Operative", "sleep": "Sleep", "alone": "Alone"}


async def house_status(cfg=None):
    """House mode as named in HA: Operative / Sleep / Alone. Any other state
    (unavailable, other modes) or an error -> 'unknown'; other raw values never leak."""
    cfg = cfg or _creds()
    ent = cfg.get("house_state_entity")
    if not ent:
        return False, "unknown"
    try:
        status, body = await _ha_request(cfg, "GET", "/api/states/" + ent)
    except Exception as e:  # network / timeout
        log.warning("house_status: %s -> %s", ent, e)
        return False, "unknown"
    if status != 200:
        log.warning("house_status: %s -> status %s", ent, status)
        return False, "unknown"
    try:
        raw = (json.loads(body).get("state") or "").strip().lower()
    except ValueError:
        return False, "unknown"
    val = _HOUSE_STATES.get(raw, "unknown")
    log.info("house_status: %s -> %s", ent, val)
    return True, val


# ---------------------------------------------------------------- dispatcher
async def run_tool_call(call, cfg=None):
    """Execute a Gemini FunctionCall; return a dict {'result': ...} for send_tool_response.
    call: google.genai.types.FunctionCall"""
    name = getattr(call, "name", "")
    args = getattr(call, "args", {}) or {}
    cfg = cfg or _creds()
    log.info("tool call: %s args=%s", name, json.dumps(args)[:200])
    if name == "snapshot_front_door":
        ok, val = await snapshot_front_door(cfg)
        return {"result": json.dumps({"ok": ok, "value": val})}
    elif name == "notify_owner":
        ok, val = await notify_owner(str(args.get("message", "")), cfg)
        return {"result": json.dumps({"ok": ok, "value": val})}
    elif name == "house_status":
        ok, val = await house_status(cfg)
        return {"result": json.dumps({"ok": ok, "value": val})}
    elif name == "end_call":
        return {"result": json.dumps({"ok": True, "value": "hanging up after your goodbye finishes playing"})}
    elif name == "open_gate":
        ok, val = await open_gate(str(args.get("reason", "")), cfg)
        return {"result": json.dumps({"ok": ok, "value": val})}
    else:
        return {"result": json.dumps({"ok": False, "value": "unknown tool " + name})}
