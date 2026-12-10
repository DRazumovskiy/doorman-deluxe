"""open_gate tool: limits enforced in code, only the gate cover is touched."""

import asyncio
import json
import time

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import doorman_tools as dt  # noqa: E402


def _cfg(**kw):
    c = {
        "hass_url": "http://ha",
        "hass_token": "t",
        "gate_cover": "cover.gate",
        "gate_state_sensor": "",
        "gate_closed_state": "Closed",
        "gate_close_check_s": 0,
        "gate_cooldown_s": 600,
        "gate_max_per_day": 2,
        "gate_hours": "",
        "notify_service": "notify.x",
    }
    c.update(kw)
    return c


def _noon():
    lt = list(time.localtime())
    lt[3:6] = [12, 0, 0]
    return time.mktime(tuple(lt))


def test_not_configured():
    dt._GATE_OPENS.clear()
    ok, why = dt.gate_open_allowed(_cfg(gate_cover=""))
    assert not ok and "configured" in why


def test_hours():
    dt._GATE_OPENS.clear()
    noon = _noon()
    assert dt.gate_open_allowed(_cfg(gate_hours="07-21"), now=noon)[0]
    assert not dt.gate_open_allowed(_cfg(gate_hours="13-21"), now=noon)[0]
    assert dt.gate_open_allowed(_cfg(gate_hours="22-13"), now=noon)[0]  # wraps midnight


def test_cooldown_and_daily_limit():
    dt._GATE_OPENS.clear()
    noon = _noon()
    dt._GATE_OPENS.append(noon - 60)
    ok, why = dt.gate_open_allowed(_cfg(), now=noon)
    assert not ok and "already" in why
    dt._GATE_OPENS[:] = [noon - 7200, noon - 3600]
    ok, why = dt.gate_open_allowed(_cfg(), now=noon)
    assert not ok and "daily" in why
    dt._GATE_OPENS.clear()


def test_open_calls_only_gate_cover(monkeypatch):
    dt._GATE_OPENS.clear()
    calls, notes = [], []

    async def fake_ha(cfg, method, path, data=None, raw=False):
        calls.append((method, path, data))
        return 200, "[]"

    async def fake_notify(msg, cfg=None, image_path=None):
        notes.append(msg)
        return True, "ok"

    monkeypatch.setattr(dt, "_ha_request", fake_ha)
    monkeypatch.setattr(dt, "notify_owner", fake_notify)
    ok, val = asyncio.run(dt.open_gate("Курьер BRT", _cfg()))
    assert ok, val
    assert calls == [("POST", "/api/services/cover/open_cover", {"entity_id": "cover.gate"})]
    assert notes and "Курьер BRT" in notes[0]
    # second open in the same visit is refused without touching HA
    ok2, val2 = asyncio.run(dt.open_gate("again", _cfg()))
    assert not ok2 and "refused" in val2 and len(calls) == 1
    dt._GATE_OPENS.clear()


def test_dispatcher_open_gate(monkeypatch):
    async def fake_open(reason, cfg=None):
        return True, "opened " + reason

    monkeypatch.setattr(dt, "open_gate", fake_open)

    class Call:
        name = "open_gate"
        args = {"reason": "r"}

    out = asyncio.run(dt.run_tool_call(Call(), _cfg()))
    assert json.loads(out["result"]) == {"ok": True, "value": "opened r"}


def test_snapshot_target_media_is_authenticated_path():
    p, u = dt._ha_snapshot_target({"ha_snapshot_dir": "/media/doorkeeper"}, "a.jpg")
    assert p == "/media/doorkeeper/a.jpg" and u == "/media/local/doorkeeper/a.jpg"
    p, u = dt._ha_snapshot_target({"ha_snapshot_dir": "/config/www/doorbell/"}, "a.jpg")
    assert p == "/config/www/doorbell/a.jpg" and u == "/local/doorbell/a.jpg"
    assert dt._ha_snapshot_target({"ha_snapshot_dir": "/tmp/x"}, "a.jpg")[1] is None
