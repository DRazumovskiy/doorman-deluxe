"""Notification image from an HA image entity (image_proxy), with a staleness guard."""

import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import doorman_tools as dt  # noqa: E402

CFG = {"hass_url": "http://ha", "hass_token": "t", "notify_service": "notify.x",
       "notify_image_entity": "image.camera_04_person", "notify_image_max_age_s": 600}
T = 1796980000.0


def _fake(calls, state_ts):
    from datetime import datetime, timezone

    async def f(cfg, method, path, data=None, raw=False):
        calls.append((method, path, data))
        if method == "GET":
            return 200, json.dumps({"state": datetime.fromtimestamp(state_ts, timezone.utc).isoformat()})
        return 200, "[]"

    return f


def test_fresh_entity_image(monkeypatch):
    calls = []
    monkeypatch.setattr(dt, "_ha_request", _fake(calls, T - 30))
    monkeypatch.setattr(dt.time, "time", lambda: T)
    ok, _ = asyncio.run(dt.notify_owner("Курьер", CFG))
    post = [c for c in calls if c[0] == "POST"]
    assert ok and post[0][1] == "/api/services/notify/x"
    assert post[0][2]["data"] == {"image": "/api/image_proxy/image.camera_04_person"}
    assert not any("camera/snapshot" in c[1] for c in calls)


def test_stale_entity_no_image(monkeypatch):
    calls = []
    monkeypatch.setattr(dt, "_ha_request", _fake(calls, T - 3600))
    monkeypatch.setattr(dt.time, "time", lambda: T)
    ok, _ = asyncio.run(dt.notify_owner("Курьер", CFG))
    post = [c for c in calls if c[0] == "POST"]
    assert ok and "data" not in post[0][2]
    assert not any("camera/snapshot" in c[1] for c in calls)
