"""livekit-plugins-shunyalabsai 1.1.8: end-of-session summary asked for by default with shunyalabsai 1.1.2+; off sends nothing."""
import asyncio
import logging

import pytest

pytest.importorskip("livekit.agents", reason="livekit-plugins-shunyalabsai not installed")
pytest.importorskip("websockets")

import livekit.plugins.shunyalabs.stt as lk_stt  # noqa: E402

from tests.plugins.test_livekit_init_and_dispatch import AsrGateway, _stt, _transcribe  # noqa: E402


def _init(**kw):
    async def main():
        async with AsrGateway(partials=1) as gw:
            await _transcribe(_stt(gw, **kw))
            return gw.inits[0]
    return asyncio.run(main())


@pytest.mark.skipif(not lk_stt._HAS_SUMMARY, reason="needs shunyalabsai 1.1.2 or later")
def test_on_by_default():
    assert _init(codeswitch=True)["session_summary"] is True


def test_off_sends_nothing():
    assert "session_summary" not in _init(codeswitch=True, session_summary=False)


@pytest.mark.skipif(not lk_stt._HAS_SUMMARY, reason="needs shunyalabsai 1.1.2 or later")
def test_logs_this_machines_checks_once(caplog):
    with caplog.at_level(logging.INFO, logger="livekit.plugins.shunyalabs.stt"):
        _init(codeswitch=True)
    msgs = [r.getMessage() for r in caplog.records if r.getMessage().startswith("shunyalabs STT session summary")]
    assert len(msgs) == 1
    assert "no server summary" in msgs[0] and "This machine: audio reached the plugin" in msgs[0]


def _timing_lines(caplog, **kw):
    with caplog.at_level(logging.INFO, logger="livekit.plugins.shunyalabs.stt"):
        _init(codeswitch=True, **kw)
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("shunyalabs STT timing")]


@pytest.mark.skipif(not lk_stt._HAS_SUMMARY, reason="needs shunyalabsai 1.1.2 or later")
def test_timing_log_on_when_asked(caplog):
    tl = _timing_lines(caplog, log_timing=True)
    assert tl and any("audio sent" in t for t in tl)


def test_timing_log_off_by_default(caplog):
    assert _timing_lines(caplog) == []


def _event_lines(caplog, **kw):
    with caplog.at_level(logging.INFO, logger="livekit.plugins.shunyalabs.stt"):
        _init(codeswitch=True, **kw)
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("shunyalabs STT event")]


def test_event_log_on_when_asked(caplog):
    ev = _event_lines(caplog, log_timing=True)
    assert any(" connected open_ms=" in e for e in ev) and any(" disconnected " in e for e in ev)
    assert any(" server final " in e for e in ev)


def test_event_log_off_by_default(caplog):
    assert _event_lines(caplog) == []
