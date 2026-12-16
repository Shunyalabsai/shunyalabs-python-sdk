"""pipecat-shunyalabsai 1.1.14: ShunyalabsSTTService(boost_phrases=...) reaches the config frame; unset changes nothing."""
import asyncio

import pytest

pytest.importorskip("pipecat", reason="pipecat-shunyalabsai plugin not installed")

import pipecat_shunyalabs.stt as stt_mod  # noqa: E402
from pipecat_shunyalabs.stt import ShunyalabsSTTService  # noqa: E402


class _Captured(Exception):
    pass


class _FakeStreaming:
    payloads = []

    def __init__(self, **kw):
        pass

    async def stream(self, config):
        _FakeStreaming.payloads.append(config.to_ws_payload())
        raise _Captured()


class _FakeAuth:
    async def aget_endpoints(self):
        return {}


def _payload(monkeypatch, **kw):
    _FakeStreaming.payloads = []
    monkeypatch.setattr(stt_mod, "AsyncStreamingASR", _FakeStreaming)
    svc = ShunyalabsSTTService(api_key="test-key", **kw)
    svc._auth = _FakeAuth()
    try:
        asyncio.run(svc._connect())
    except Exception:
        pass
    assert _FakeStreaming.payloads, "the plugin never built a config frame"
    return _FakeStreaming.payloads[-1]


def test_boost_list_reaches_the_config_frame(monkeypatch):
    p = _payload(monkeypatch, language="auto", codeswitch=True, boost_phrases=["NEET", "JEE", "Aakash Digital"])
    assert p["boost_phrases"] == "NEET||JEE||Aakash Digital"


def test_string_form_and_cleaning(monkeypatch):
    p = _payload(monkeypatch, language="hi", boost_phrases=" Rohit Sharma || BCCI ||rohit sharma")
    assert p["boost_phrases"] == "Rohit Sharma||BCCI"


def test_unset_sends_no_boost_field(monkeypatch):
    p = _payload(monkeypatch, language="auto", codeswitch=True, endpoint_silence_ms=700, vad="silero")
    assert "boost_phrases" not in p
    # session_summary (1.1.14, on by default) is asked for only when the core can receive it (1.1.2+).
    assert set(p) == {"client", "language", "sample_rate", "dtype", "chunk_size_sec", "silence_threshold_sec",
                      "endpoint_silence_ms", "vad", "codeswitch"} | ({"session_summary"} if stt_mod._HAS_SUMMARY else set())


def test_more_than_ten_keeps_ten(monkeypatch):
    p = _payload(monkeypatch, language="hi", boost_phrases=[f"t{i}" for i in range(14)])
    assert p["boost_phrases"].split("||") == [f"t{i}" for i in range(10)]


def test_wrong_type_fails_when_the_service_is_built():
    with pytest.raises(TypeError):
        ShunyalabsSTTService(api_key="test-key", boost_phrases=[1, 2])
