"""pipecat-shunyalabsai 1.1.14: end-of-session summary. On by default with shunyalabsai 1.1.2+: the config frame
asks for it and the summary the gateway sends after "end" is logged once. Off sends and logs nothing."""
import asyncio
import json
import logging

import pytest

pytest.importorskip("pipecat", reason="pipecat-shunyalabsai plugin not installed")
websockets = pytest.importorskip("websockets")

import pipecat_shunyalabs.stt as stt_mod  # noqa: E402
from pipecat_shunyalabs.stt import ShunyalabsSTTService  # noqa: E402
from shunyalabs._core._auth import StaticKeyAuth  # noqa: E402

SUMMARY = {
    "type": "session_summary", "v": 1, "session_id": "abc123def456",
    "first_audio_at": "2026-12-16T06:03:52.241Z", "audio_received_s": 157.6, "clock_s": 168.8,
    "audio_behind_clock_s": 11.2, "largest_packet_gap_ms": 268.0, "lines_sent": 1,
    "stt_ms": {"n": 1, "p50": 920.0, "p90": 920.0, "max": 920.0},
    "lines": [{"seg": 9, "time_in_call_s": 149.8, "reached_at": "2026-12-16T06:06:32.400Z",
               "late_by_s": 10.43, "stt_ms": 920, "lang": "hi"}],
    "lines_dropped": 0,
}


class Gateway:
    """init -> ready; "end" -> the summary only if the init asked for it, then close (as /v1/realtime)."""

    def __init__(self, send_summary=True):
        self.inits = []
        self.send_summary = send_summary

    async def __aenter__(self):
        self.server = await websockets.serve(self._handler, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc):
        self.server.close()
        await self.server.wait_closed()

    @property
    def url(self):
        return f"ws://127.0.0.1:{self.port}/v1/realtime"

    async def _handler(self, ws):
        init = json.loads(await ws.recv())
        self.inits.append(init)
        await ws.send(json.dumps({"type": "ready", "session_id": "abc123def456"}))
        try:
            async for raw in ws:
                if raw == "end":
                    if init.get("session_summary") and self.send_summary:
                        await ws.send(json.dumps(SUMMARY))
                    break
        except websockets.ConnectionClosed:
            pass


def _run(caplog, send_summary=True, **kw):
    async def main():
        async with Gateway(send_summary=send_summary) as gw:
            svc = ShunyalabsSTTService(api_key="test-key", url=gw.url, language="hi", **kw)
            svc._auth = StaticKeyAuth("test-token")
            await svc._connect()
            for _ in range(5):              # 5 x 20 ms through run_stt, as pipecat feeds it
                async for _f in svc.run_stt(b"\x00\x00" * 320):
                    pass
                await asyncio.sleep(0.02)
            await svc._disconnect()
            await asyncio.sleep(0.05)
            return gw.inits[0]

    with caplog.at_level(logging.INFO, logger="pipecat_shunyalabs.stt"):
        init = asyncio.run(main())
    text = "\n".join(r.getMessage() for r in caplog.records
                     if r.getMessage().startswith("ShunyalabsSTTService session summary"))
    return init, text


@pytest.mark.skipif(not stt_mod._HAS_SUMMARY, reason="needs shunyalabsai 1.1.2 or later")
def test_on_by_default_asks_and_logs_once(caplog):
    init, text = _run(caplog)
    assert init["session_summary"] is True
    assert text.count("ShunyalabsSTTService session summary") == 1
    assert "session=abc123def456" in text and "(11.2 s behind)" in text
    row = [r for r in text.splitlines() if "149.8 s" in r][0].split("|")
    assert row[3].strip() == "10.4 s" and row[4].strip() == "0.92 s" and row[7].strip() == "hi"
    assert "This machine: audio reached the plugin" in text and "of audio over" in text
    assert "event loop delay" in text


@pytest.mark.skipif(not stt_mod._HAS_SUMMARY, reason="needs shunyalabsai 1.1.2 or later")
def test_older_server_still_logs_this_machines_checks(caplog):
    init, text = _run(caplog, send_summary=False)
    assert init["session_summary"] is True
    assert text.count("ShunyalabsSTTService session summary") == 1
    assert "no server summary" in text and "This machine: audio reached the plugin" in text
    assert "0.1 s of audio" in text


def test_off_sends_nothing_and_logs_nothing(caplog):
    init, text = _run(caplog, session_summary=False)
    assert "session_summary" not in init
    assert text == ""


@pytest.mark.skipif(stt_mod._HAS_SUMMARY, reason="only with a core older than 1.1.2")
def test_older_core_asks_for_nothing(caplog):
    init, text = _run(caplog)
    assert "session_summary" not in init and text == ""
    assert not [r for r in caplog.records if r.getMessage().startswith("ShunyalabsSTTService timing")]


def _timing(caplog):
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("ShunyalabsSTTService timing")]


@pytest.mark.skipif(not stt_mod._HAS_SUMMARY, reason="needs shunyalabsai 1.1.2 or later")
def test_timing_log_on_when_asked(caplog):
    init, text = _run(caplog, log_timing=True)
    tl = _timing(caplog)
    assert len(tl) == 1 and "session=abc123def456" in tl[0]
    assert "audio sent" in tl[0] and "1 packet, 0.10 s of audio" in tl[0]
    assert "log_timing" not in init                  # a plugin setting, never sent to the server


@pytest.mark.skipif(not stt_mod._HAS_SUMMARY, reason="needs shunyalabsai 1.1.2 or later")
def test_timing_log_off_by_default_keeps_the_summary(caplog):
    init, text = _run(caplog)
    assert _timing(caplog) == [] and text.count("ShunyalabsSTTService session summary") == 1


@pytest.mark.skipif(not stt_mod._HAS_SUMMARY, reason="needs shunyalabsai 1.1.2 or later")
def test_timing_log_without_the_summary(caplog):
    init, text = _run(caplog, session_summary=False, log_timing=True)
    assert "session_summary" not in init and text == ""
    assert len(_timing(caplog)) == 1


def _events(caplog):
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("ShunyalabsSTTService event")]


def test_event_log_on_when_asked(caplog):
    init, text = _run(caplog, log_timing=True)
    ev = _events(caplog)
    names = [e.split(" ", 4)[4] for e in ev]
    assert any(n.startswith("connecting") for n in names)
    con = [e for e in ev if " connected open_ms=" in e]
    assert len(con) == 1 and "session=abc123def456" in con[0]
    assert any(" end sent" in e for e in ev)
    dis = [e for e in ev if " disconnected " in e]
    assert len(dis) == 1 and "partials=0 finals=0" in dis[0]
    assert "log_timing" not in init


def test_event_log_off_by_default(caplog):
    _run(caplog)
    assert _events(caplog) == []
