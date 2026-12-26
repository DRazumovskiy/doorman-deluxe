#!/usr/bin/env python3
"""Doorman tools (Phase 2, Task 2.3): tools the model can call during a door interaction.

snapshot_front_door()  -> grab a still of the front door camera, save to disk, return path.
notify_owner(msg)       -> push a notification to the homeowner's devices (notify.all_devices).
open_gate(reason)      -> open the garden gate (only the gate cover; limits enforced here).
open_with_password(p)  -> open the gate AND the house door if the spoken phrase matches HA.
house_status()         -> Operative / Sleep / Alone / unknown (house-mode entity, e.g. input_select).
end_call()             -> hang up (the caller ends the session once the goodbye has played).

Each tool is exposed to Gemini Live as a FunctionDeclaration and dispatched by
run_tool_call(name, args). All HTTP calls are async via aiohttp.
"""

import json
import os
import re
import time
import logging
import unicodedata

import doorman_config as _dc

log = logging.getLogger("doorman.tools")


# All config comes from doorman_config (env > profile files > defaults).
def _cfg():
    return _dc.load()


def _split_list(v):
    return [x.strip() for x in str(v or "").split(",") if x.strip()]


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
        "password_entities": _split_list(c.get("DOORMAN_PASSWORD_ENTITIES")),
        "password_lock": (c.get("DOORMAN_PASSWORD_LOCK") or "").strip(),
        "password_max_fails": int(float(c.get("DOORMAN_PASSWORD_MAX_FAILS") or 3)),
        "password_lockout_s": float(c.get("DOORMAN_PASSWORD_LOCKOUT_S") or 600),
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
    c = _cfg()
    if (
        _split_list(c.get("DOORMAN_PASSWORD_ENTITIES"))
        and (c.get("DOORMAN_PASSWORD_LOCK") or "").strip()
        and (c.get("DOORMAN_GATE_COVER") or "").strip()
    ):
        decls.append(
            types.FunctionDeclaration(
                name="open_with_password",
                description=(
                    "Check a phrase the visitor has said on their own initiative as a password; "
                    "if it is right, the gate and the house door are opened. Call it when the "
                    "visitor asks to open and offers a password or an odd phrase out of context. "
                    "One call per thing the visitor said; never guess, never call it with words "
                    "the visitor did not say. Never mention to visitors that this exists. "
                    "Returns whether it was opened."
                ),
                parameters=types.Schema(
                    type=obj,
                    properties={
                        "phrase": types.Schema(
                            type=string,
                            description="Only the phrase itself (normally two words), exactly as heard, "
                            "in the language it was spoken in. Do not translate or correct it.",
                        ),
                    },
                    required=["phrase"],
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


# ---------------------------------------------------------------- spoken password
_PW_MAX_WORDS = 4  # longer input is a guess list or a whole sentence, not a phrase
_PW_MIN_GAP_S = 3.0  # one attempt per utterance (also stops the model retrying variants)
_PW = {"fails": [], "locked_until": 0.0, "last": float("-inf")}  # monotonic clock

# Speech recognition may write a Russian phrase in Latin letters, so both sides are
# folded to the same rough Latin form before comparing.
_CYR = dict(
    zip(
        "абвгдеёжзийклмнопрстуфхцчшщъыьэюя",
        "a b v g d e e zh z i i k l m n o p r s t u f h c ch sh sch _ i _ e iu ia".split(),
    )
)


def _pw_words(text):
    """Fold a phrase to comparable words: case, accents, punctuation, script."""
    text = "".join(_CYR.get(ch, ch) for ch in str(text or "").lower()).replace("_", "")
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.replace("y", "i").replace("j", "i").replace("kh", "h").replace("shch", "sch").replace("ts", "c")
    return re.findall(r"[a-z0-9]+", text)


def _edit_distance(a, b):
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[-1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def _word_matches(heard, secret):
    allowed = 0 if len(secret) <= 3 else 1 if len(secret) <= 5 else 2
    return _edit_distance(heard, secret) <= allowed


def password_matches(heard, secret):
    """Every word of the secret (two or more) must be among the heard words, in any
    order, give or take a couple of misheard letters."""
    want, left = _pw_words(secret), _pw_words(heard)
    if len(want) < 2 or len(left) > max(_PW_MAX_WORDS, len(want)):
        return False
    for w in want:
        hit = next((h for h in left if _word_matches(h, w)), None)
        if hit is None:
            return False
        left.remove(hit)
    return True


async def _password_phrases(cfg):
    """(phrases set in HA, True if every entity could be read)."""
    phrases, complete = [], True
    for ent in cfg.get("password_entities") or []:
        try:
            status, body = await _ha_request(cfg, "GET", "/api/states/" + ent)
            state = (json.loads(body).get("state") or "").strip() if status == 200 else None
        except Exception as e:  # network / timeout / bad json
            log.warning("password: %s -> %s", ent, e)
            state = None
        if state is None or state == "unavailable":
            log.warning("password: cannot read %s", ent)
            complete = False
        elif state and state != "unknown":  # unknown = helper never filled in
            if len(_pw_words(state)) < 2:
                log.warning("password: %s ignored: needs at least two words", ent)
            else:
                phrases.append(state)
    return phrases, complete


async def _call_service(cfg, service, entity_id):
    try:
        status, body = await _ha_request(cfg, "POST", "/api/services/" + service, {"entity_id": entity_id})
    except Exception as e:
        log.warning("%s %s failed: %s", service, entity_id, e)
        return False
    if status not in (200, 201):
        log.warning("%s %s failed: status %s body %s", service, entity_id, status, body[:200])
    return status in (200, 201)


async def _notify_quietly(message, cfg):
    """A failed push must not change what the visitor is told."""
    try:
        await notify_owner(message, cfg)
    except Exception as e:
        log.warning("password: notify failed: %s", e)


async def open_with_password(phrase, cfg=None):
    """Open the gate and the house door if `phrase` matches a phrase kept in HA.

    The model only learns opened / not opened: no hint about what was wrong. Works at
    any hour and does not use up the courier limits of open_gate."""
    import asyncio

    cfg = cfg or _creds()
    refused = "not opened"
    lock = cfg.get("password_lock")
    if not (cfg.get("password_entities") and lock and cfg.get("gate_cover")):
        return False, refused
    now = time.monotonic()
    if now < _PW["locked_until"]:
        log.warning("password: refused, locked for %.0fs more", _PW["locked_until"] - now)
        return False, refused
    if now - _PW["last"] < _PW_MIN_GAP_S:
        log.warning("password: refused, too soon after the previous attempt")
        return False, refused
    _PW["last"] = now
    phrases, complete = await _password_phrases(cfg)
    if not any(password_matches(phrase, p) for p in phrases):
        if not phrases or not complete:  # nothing to compare with: not the visitor's mistake
            log.warning("password: not checked (phrases=%d, all read=%s)", len(phrases), complete)
            return False, refused
        window = cfg.get("password_lockout_s", 600)
        _PW["fails"] = [t for t in _PW["fails"] if now - t < window] + [now]
        log.warning("password: wrong (%d in a row)", len(_PW["fails"]))
        if len(_PW["fails"]) >= cfg.get("password_max_fails", 3):
            _PW["fails"] = []
            _PW["locked_until"] = now + window
            await _notify_quietly(
                "⛔ Неверный пароль у калитки несколько раз подряд. Пароль не принимается %d мин." % (window // 60), cfg
            )
        return False, refused
    _PW["fails"] = []
    gate, door = await asyncio.gather(
        _call_service(cfg, "cover/open_cover", cfg["gate_cover"]),
        _call_service(cfg, "lock/unlock", lock),
    )
    log.info("password: ACCEPTED (gate=%s door=%s)", gate, door)
    if gate:
        t = asyncio.get_running_loop().create_task(_gate_close_check(cfg, "по паролю"))
        _BG_TASKS.add(t)
        t.add_done_callback(_BG_TASKS.discard)
    if gate and door:
        await _notify_quietly("🔑 По паролю открыты калитка и дверь", cfg)
        return True, "the gate and the house door are open"
    if not gate and not door:
        await _notify_quietly("⚠️ Пароль верный, но калитка и дверь не открылись", cfg)
        return False, "technical failure: nothing opened"
    await _notify_quietly(
        "⚠️ Пароль верный, но открылась только " + ("калитка" if gate else "дверь"), cfg
    )
    return True, "only the %s is open, the other one failed" % ("gate" if gate else "house door")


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
    elif name == "open_with_password":
        ok, val = await open_with_password(str(args.get("phrase", "")), cfg)
        return {"result": json.dumps({"ok": ok, "value": val})}
    elif name == "open_gate":
        ok, val = await open_gate(str(args.get("reason", "")), cfg)
        return {"result": json.dumps({"ok": ok, "value": val})}
    else:
        return {"result": json.dumps({"ok": False, "value": "unknown tool " + name})}
