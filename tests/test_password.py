"""open_with_password: comparison, limits and what the model gets to know."""

import asyncio
import json
import os
import sys
import types as pytypes

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import doorman_tools as dt  # noqa: E402

RU, IT = "input_text.ru", "input_text.it"


def _cfg(**kw):
    c = {
        "gate_cover": "cover.gate",
        "gate_close_check_s": 0,
        "password_entities": [RU, IT],
        "password_lock": "lock.door",
        "password_max_fails": 3,
        "password_lockout_s": 600,
    }
    c.update(kw)
    return c


@pytest.fixture
def ha(monkeypatch):
    """Fake HA + clock. ha.states: entity -> state (None = HTTP 500)."""
    h = pytypes.SimpleNamespace(
        states={RU: "Застенчивый банан", IT: "banana timida"}, calls=[], pushes=[], now=1000.0, broken=set()
    )

    async def req(cfg, method, path, data=None, raw=False):
        if method == "GET":
            st = h.states.get(path.rsplit("/", 1)[1])
            return (500, "") if st is None else (200, json.dumps({"state": st}))
        svc = path.split("/services/")[1]
        h.calls.append((svc, data["entity_id"]))
        return (500 if svc in h.broken else 200), "[]"

    async def notify(msg, cfg=None, image_path=None):
        h.pushes.append(msg)
        return True, "sent"

    monkeypatch.setattr(dt, "_ha_request", req)
    monkeypatch.setattr(dt, "notify_owner", notify)
    monkeypatch.setattr(dt.time, "monotonic", lambda: h.now)
    monkeypatch.setattr(dt, "_PW", {"fails": [], "locked_until": 0.0, "last": float("-inf")})

    def say(phrase, wait=10, **kw):
        h.now += wait
        return asyncio.run(dt.open_with_password(phrase, _cfg(**kw)))

    h.say = say
    return h


OPENED = {("cover/open_cover", "cover.gate"), ("lock/unlock", "lock.door")}


@pytest.mark.parametrize(
    "heard",
    ["застенчивый банан", "Застенчивая банан!", "банан застенчивый", "zastenchivyy banan", "пароль: застенчивый банан"],
)
def test_matches(heard):
    assert dt.password_matches(heard, "Застенчивый банан")


@pytest.mark.parametrize("heard", ["", "банан", "застенчивый", "смелый банан", "shy banana", "раз два три застенчивый банан"])
def test_does_not_match(heard):
    assert not dt.password_matches(heard, "Застенчивый банан")


def test_short_words_must_be_exact():
    assert dt.password_matches("tre gatti", "tre gatti")
    assert not dt.password_matches("due gatti", "tre gatti")
    assert not dt.password_matches("banana", "banana")  # a single word is never a password


@pytest.mark.parametrize("phrase", ["застенчивый банан", "banana timida"])
def test_right_phrase_opens_gate_and_door_only(ha, phrase):
    ok, _ = ha.say(phrase)
    assert ok and set(ha.calls) == OPENED and len(ha.pushes) == 1


def test_wrong_phrase_opens_nothing_and_gives_no_hint(ha):
    assert ha.say("смелый банан") == (False, "not opened")
    assert not ha.calls


def test_lockout_refuses_even_the_right_phrase_then_expires(ha):
    for _ in range(3):
        ha.say("смелый банан")
    assert len(ha.pushes) == 1
    assert ha.say("banana timida") == (False, "not opened") and not ha.calls
    assert ha.say("banana timida", wait=600)[0]


def test_success_and_time_clear_the_failures(ha):
    ha.say("смелый банан"), ha.say("смелый банан")
    assert ha.say("banana timida")[0]
    ha.say("смелый банан"), ha.say("смелый банан")
    ha.say("смелый банан", wait=700)
    assert ha.say("banana timida")[0]


def test_one_attempt_per_utterance(ha):
    ha.say("смелый банан")
    assert not ha.say("banana timida", wait=1)[0]
    assert ha.say("banana timida", wait=3)[0]


def test_empty_helpers_never_open_and_never_lock(ha):
    ha.states = {RU: "unknown", IT: ""}
    for p in ("", "unknown", "unknown unknown", "x y", "x y"):
        assert not ha.say(p)[0]
    ha.states[IT] = "banana timida"
    assert ha.say("banana timida")[0]


def test_ha_failure_is_not_the_visitors_mistake(ha):
    ha.states[RU] = None
    for _ in range(4):
        assert not ha.say("застенчивый банан")[0]
    assert ha.say("banana timida")[0]  # the readable phrase still works


def test_partial_and_full_failure_are_reported(ha):
    ha.broken = {"lock/unlock"}
    ok, msg = ha.say("banana timida")
    assert ok and "only the gate" in msg and "только калитка" in ha.pushes[-1]
    ha.broken = {"lock/unlock", "cover/open_cover"}
    assert not ha.say("banana timida")[0]


def test_not_configured_is_refused(ha):
    assert not ha.say("banana timida", password_lock="")[0]
    assert not ha.say("banana timida", password_entities=[])[0]
    assert not ha.calls


def test_declared_only_when_configured(monkeypatch):
    full = {"DOORMAN_GATE_COVER": "cover.g", "DOORMAN_PASSWORD_ENTITIES": "input_text.a, input_text.b", "DOORMAN_PASSWORD_LOCK": "lock.d"}
    for missing in (None, *full):
        cfg = {k: v for k, v in full.items() if k != missing}
        monkeypatch.setattr(dt, "_cfg", lambda cfg=cfg: cfg)
        names = [d.name for d in dt.tool_declarations()]
        assert ("open_with_password" in names) == (missing is None)


def test_dispatch(ha):
    call = pytypes.SimpleNamespace(name="open_with_password", args={"phrase": "banana timida"})
    r = asyncio.run(dt.run_tool_call(call, _cfg()))
    assert json.loads(r["result"])["ok"] is True
