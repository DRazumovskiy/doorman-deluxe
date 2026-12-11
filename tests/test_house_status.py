"""house_status tool: maps the house-mode entity to a coarse status, never leaks raw values."""

import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import doorman_tools as dt  # noqa: E402

CFG = {"hass_url": "http://ha", "hass_token": "t", "house_state_entity": "input_select.house_state"}


def _fake(status, state=None, exc=None):
    async def f(cfg, method, path, data=None, raw=False):
        assert method == "GET" and path == "/api/states/input_select.house_state"
        if exc:
            raise exc
        return status, json.dumps({"state": state})

    return f


def test_mapping(monkeypatch):
    for raw, want in [("Operative", "someone_home"), ("Sleep", "asleep"), ("Alone", "nobody_home"),
                      ("Panic", "unknown"), ("unavailable", "unknown")]:
        monkeypatch.setattr(dt, "_ha_request", _fake(200, raw))
        ok, val = asyncio.run(dt.house_status(CFG))
        assert ok and val == want, raw


def test_errors_are_unknown(monkeypatch):
    monkeypatch.setattr(dt, "_ha_request", _fake(500))
    assert asyncio.run(dt.house_status(CFG)) == (False, "unknown")
    monkeypatch.setattr(dt, "_ha_request", _fake(0, exc=OSError("down")))
    assert asyncio.run(dt.house_status(CFG)) == (False, "unknown")
    assert asyncio.run(dt.house_status(dict(CFG, house_state_entity=""))) == (False, "unknown")


def test_dispatcher(monkeypatch):
    monkeypatch.setattr(dt, "_ha_request", _fake(200, "Sleep"))

    class C:
        name = "house_status"
        args = {}

    r = asyncio.run(dt.run_tool_call(C(), CFG))
    assert json.loads(r["result"]) == {"ok": True, "value": "asleep"}
