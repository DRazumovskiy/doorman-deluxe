"""DOORMAN_VOICE (single or random from a list) and DOORMAN_VOICE_LANGUAGE."""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
import audio_bridge as ab  # noqa: E402


def _voice(cfg):
    return ab.voice_speech_config(cfg)["speech_config"]["voice_config"]["prebuilt_voice_config"]["voice_name"]


def test_empty_keeps_gemini_defaults():
    assert ab.voice_speech_config({}) == {}
    assert ab.voice_speech_config({"DOORMAN_VOICE": " , ", "DOORMAN_VOICE_LANGUAGE": " "}) == {}


def test_single_voice():
    assert _voice({"DOORMAN_VOICE": " Kore "}) == "Kore"


def test_list_picks_every_voice():
    assert {_voice({"DOORMAN_VOICE": "Alnilam, Umbriel"}) for _ in range(200)} == {"Alnilam", "Umbriel"}


def test_language():
    cfg = {"DOORMAN_VOICE": "Umbriel", "DOORMAN_VOICE_LANGUAGE": "it-IT"}
    assert ab.voice_speech_config(cfg)["speech_config"]["language_code"] == "it-IT"
    assert ab.voice_speech_config({"DOORMAN_VOICE_LANGUAGE": "it-IT"}) == {"speech_config": {"language_code": "it-IT"}}
    assert "language_code" not in ab.voice_speech_config({"DOORMAN_VOICE": "Kore"})["speech_config"]
