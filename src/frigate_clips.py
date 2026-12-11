#!/usr/bin/env python3
"""Resolve Doorman sessions to Frigate events / clips.

Exact path: a session's stored frigate_event_id (the triggering event).
Fallback: the recent front-door events list, matched by time overlap with
the session start — covers sessions recorded before frigate_event_id
existed, doorbell-press-triggered sessions (event id None at the edge),
and the case where the triggering event has no clip yet (a sibling event
from the same visit usually does).

All Frigate calls use DOORMAN_FRIGATE_URL; no login needed (verified on
Frigate 0.18.0: /api/events and /api/events/{id}/clip.mp4 answer without a
cookie). The events endpoint takes ?camera=<name>&limit=<n>; results are
newest-first. There is no timestamp filter (?after/ ?before expect event
ids), so the fallback filters in-process by start_time.
"""

import os
import time
from datetime import datetime

import aiohttp

import doorman_config as _dc

_CLIPS = {"limit": 200}  # bounded fetch; ~13 days of front-door events


def _base():
    c = _dc.load()
    return (c.get("FRIGATE_URL") or "").rstrip("/")


def _camera():
    return _dc.load().get("FRONT_CAMERA") or "front_doorbell"


def _fallback_window_s():
    try:
        return int(float(_dc.load().get("DOORMAN_CLIP_FALLBACK_WINDOW_S") or 300))
    except (TypeError, ValueError):
        return 300


def _parse_dt(iso):
    try:
        return datetime.fromisoformat(iso)
    except (TypeError, ValueError):
        return None


async def _fetch_json(session, url, timeout=15):
    async with session.get(url, timeout=aiohttp.ClientTimeout(total=timeout)) as r:
        if r.status != 200:
            return None
        return await r.json(content_type=None)


async def get_event_has_clip(event_id):
    """True if the event exists and has_clip is true; else False. Never raises."""
    if not event_id:
        return False
    try:
        async with aiohttp.ClientSession() as s:
            data = await _fetch_json(s, _base() + "/api/events/" + event_id)
        return bool(data and data.get("has_clip"))
    except Exception:
        return False


def _score(event, started):
    """Higher is better: overlap with [started, started+60s]; else closeness."""
    st, en = event.get("start_time"), event.get("end_time")
    if st is None:
        return -1
    s_ts = started.timestamp()
    s_end = s_ts + 60.0
    overlap = min(en or st, s_end) - max(st, s_ts)
    if overlap > 0:
        return (1, overlap)
    return (0, -abs(st - s_ts))


async def resolve_event_id(session_id):
    """Return {'event_id', 'clip_url', 'match'} or None. Never raises."""
    import transcripts as _tr

    s = _tr.load_session(session_id)
    if not s:
        return None
    started = _parse_dt(s.get("started_at"))
    if not started:
        return None
    exact = s.get("frigate_event_id")
    if exact and await get_event_has_clip(exact):
        return {"event_id": exact, "clip_url": _base() + "/api/events/" + exact + "/clip.mp4", "match": "exact"}
    # Fallback: recent events, best time overlap, prefer events with a clip.
    try:
        async with aiohttp.ClientSession() as a:
            data = await _fetch_json(a, _base() + "/api/events?limit=%d&camera=%s" % (_CLIPS["limit"], _camera()))
    except Exception:
        return None
    if not isinstance(data, list):
        return None
    cands = []
    for e in data:
        if not e.get("has_clip"):
            continue
        st = e.get("start_time")
        if st is None:
            continue
        if abs(st - started.timestamp()) > _fallback_window_s():
            continue
        if ((e.get("end_time") or time.time()) - st) > _REC["max_s"]:
            continue  # e.g. a parked car: hours long, GB-sized clip
        cands.append(e)
    if not cands:
        return None
    best = max(cands, key=lambda e: _score(e, started))
    return {"event_id": best["id"], "clip_url": _base() + "/api/events/" + best["id"] + "/clip.mp4", "match": "time"}


# ------------------------------------------------------------ recording clips
# Preferred over event clips: cut exactly the session window out of Frigate's
# continuous recordings (/api/<camera>/start/<ts>/end/<ts>/clip.mp4) and cache
# it on disk, so the UI serves a file with Range support. Event clips can be
# huge (a parked car event lasts hours -> a 1 GB clip) and Frigate's clip.mp4
# has no Range support, so the browser re-downloads it on every seek.
_REC = {"pad_s": 5.0, "max_s": 600.0, "settle_s": 20.0, "keep": 100}


def _clips_dir():
    d = os.path.join(_dc.load().get("DOORMAN_DATA_DIR") or "/data", "clips")
    os.makedirs(d, exist_ok=True)
    return d


def recording_window(session, now=None):
    """(start_ts, end_ts) to cut for a finished session, or None if it is not
    finished yet / too recent for Frigate to have flushed the segments."""
    st = _parse_dt((session or {}).get("started_at"))
    en = _parse_dt((session or {}).get("ended_at"))
    if not st or not en:
        return None
    a = st.timestamp() - _REC["pad_s"]
    b = min(en.timestamp() + _REC["pad_s"], a + _REC["max_s"])
    if (now if now is not None else time.time()) < b + _REC["settle_s"]:
        return None
    return a, b


def _prune_clips(d):
    files = sorted((os.path.join(d, f) for f in os.listdir(d) if f.endswith(".mp4")), key=os.path.getmtime)
    for f in files[: max(0, len(files) - _REC["keep"])]:
        try:
            os.remove(f)
        except OSError:
            pass


async def recording_clip_path(session_id):
    """Local path of the session's recording clip (fetched and cached on first
    use), or None. Never raises."""
    import transcripts as _tr

    if not session_id or "/" in session_id or session_id.startswith("."):
        return None
    try:
        d = _clips_dir()
        path = os.path.join(d, session_id + ".mp4")
        if os.path.exists(path) and os.path.getsize(path) > 0:
            return path
        win = recording_window(_tr.load_session(session_id))
        if not win:
            return None
        url = _base() + "/api/%s/start/%.1f/end/%.1f/clip.mp4" % (_camera(), win[0], win[1])
        tmp = path + ".part"
        async with aiohttp.ClientSession() as s:
            async with s.get(url, timeout=aiohttp.ClientTimeout(total=120)) as r:
                if r.status != 200:
                    return None
                with open(tmp, "wb") as f:
                    async for chunk in r.content.iter_chunked(1 << 20):
                        f.write(chunk)
        if os.path.getsize(tmp) == 0:
            os.remove(tmp)
            return None
        os.replace(tmp, path)
        _prune_clips(d)
        return path
    except Exception:
        return None
