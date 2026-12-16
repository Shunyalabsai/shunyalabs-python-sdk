"""End-of-session summary (SDK 1.1.2): opt-in config field, the ``session_summary`` message, and its text.

Unset must leave the config frame exactly as before. The message must reach subscribers before the
socket closes, so a plugin that ends the stream with ``end()`` gets it."""
import asyncio
import datetime as dt

from shunyalabs.asr import StreamingSessionSummary, format_session_summary
from shunyalabs.asr._models import StreamingConfig, StreamingMessageType, parse_streaming_message
from shunyalabs.asr._streaming import ASRStreamingConnection

SAMPLE = {
    "type": "session_summary", "v": 1, "session_id": "9a1599c5abcd",
    "first_audio_at": "2026-12-16T06:03:52.241Z", "audio_received_s": 157.6, "clock_s": 168.8,
    "audio_behind_clock_s": 11.2, "largest_packet_gap_ms": 268.0, "lines_sent": 2,
    "stt_ms": {"n": 2, "p50": 842.0, "p90": 925.0, "max": 1030.0},
    "lines": [
        {"seg": 0, "time_in_call_s": 15.6, "reached_at": "2026-12-16T06:04:07.800Z", "late_by_s": 0.0,
         "stt_ms": 1030, "lang": "hi"},
        {"seg": 9, "time_in_call_s": 149.8, "reached_at": "2026-12-16T06:06:32.400Z", "late_by_s": 10.43,
         "stt_ms": 920, "lang": "hi"},
    ],
    "lines_dropped": 0,
    "something_new": 1,
}


def test_unset_sends_nothing_and_true_sends_the_field():
    assert "session_summary" not in StreamingConfig(language="auto").to_ws_payload()
    assert StreamingConfig(language="auto", session_summary=True).to_ws_payload()["session_summary"] is True


def test_message_parses_and_keeps_unknown_fields():
    m = parse_streaming_message(SAMPLE)
    assert isinstance(m, StreamingSessionSummary)
    assert StreamingMessageType("session_summary") is StreamingMessageType.SESSION_SUMMARY
    assert m.session_id == "9a1599c5abcd" and m.lines_sent == 2 and m.lines[1]["late_by_s"] == 10.43
    assert m.audio_behind_clock_s == 11.2 and m.stt_ms["p90"] == 925.0


def test_text_has_header_and_one_row_per_line():
    utc = dt.timezone.utc
    out = format_session_summary(parse_streaming_message(SAMPLE), tz=utc)
    rows = out.splitlines()
    assert "session=9a1599c5abcd" in rows[0] and "p50 842 ms" in rows[0] and "(11.2 s behind)" in rows[0]
    assert "largest gap between audio packets 268 ms" in rows[0]
    assert rows[1].strip().startswith("Time in") and "UTC" in rows[2]
    assert rows[3].split("|")[2].strip() == "06:04:07.800" and rows[3].split("|")[3].strip() == "0.0 s"
    assert rows[4].split("|")[0].strip() == "149.8 s" and rows[4].split("|")[3].strip() == "10.4 s"
    assert rows[4].split("|")[4].strip() == "0.92 s" and rows[4].split("|")[7].strip() == "hi"
    # without the plugin's own timings the plugin columns show "-"
    assert rows[4].split("|")[1].strip() == "-" and rows[4].split("|")[6].strip() == "-"
    # a raw dict works too, and odd values never raise
    assert format_session_summary(SAMPLE, tz=utc) == out
    odd = format_session_summary({"lines": [{"time_in_call_s": "x", "reached_at": "bad", "stt_ms": None}]})
    assert "?" in odd


class _FakeTransport:
    """Serves a final, the summary, then a clean close (as /v1/realtime does after "end")."""

    def __init__(self, msgs):
        self.msgs = list(msgs)
        self.sent = []

    async def send_message(self, msg):
        self.sent.append(msg)

    async def receive_message(self):
        await asyncio.sleep(0)
        if self.msgs:
            return self.msgs.pop(0)
        raise ConnectionResetError("closed")   # stands in for the socket closing

    async def close(self):
        pass


def test_summary_reaches_subscribers_before_end_returns():
    async def go():
        t = _FakeTransport([{"type": "final", "seg": 0, "text": "haan ji", "end_of_utterance": True}, SAMPLE])
        conn = ASRStreamingConnection(t, "9a1599c5abcd", ready={"type": "ready"})
        got = []

        @conn.on(StreamingMessageType.SESSION_SUMMARY)
        async def on_summary(msg):
            got.append(msg)

        conn._start_receiver()
        await conn.end()
        await asyncio.sleep(0.05)
        await conn.close()
        return t, got

    t, got = asyncio.run(go())
    assert t.sent == ["end"]
    assert len(got) == 1 and got[0].lines_sent == 2


class _Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def _feed(monkeypatch, rate, seconds=60, frame_s=0.02):
    import shunyalabs.asr._summary as sm
    clk = _Clock()
    monkeypatch.setattr(sm.time, "perf_counter", clk)
    ct = sm.ClientTiming(bytes_per_s=32000)
    nb = int(32000 * frame_s)
    buf = 0
    for i in range(int(seconds / frame_s)):
        clk.t = 1000.0 + i * frame_s / rate          # frames reach the plugin every frame_s / rate seconds
        ct.audio_in(nb)
        buf += nb
        if buf >= 3200:
            ct.audio_sent(3200)
            buf -= 3200
    t_recv = clk.t
    clk.t += 0.004
    ct.final_handed_on(t_recv, seg=7)
    return ct.result()


def test_client_timing_on_time_feed_shows_no_lag(monkeypatch):
    r = _feed(monkeypatch, rate=1.0)
    assert r["audio_in_s"] == 60.0 and r["in_behind_end_s"] == 0.0 and r["in_behind_worst_s"] == 0.0
    assert r["sent_behind_worst_s"] == 0.0
    assert r["final_handoff_by_seg"] == {7: 4.0} or abs(r["final_handoff_by_seg"][7] - 4.0) < 0.01


def test_client_timing_slow_feed_shows_the_lag_before_the_plugin(monkeypatch):
    r = _feed(monkeypatch, rate=0.93)
    # 60 s of audio handed over at 0.93x: about 4.5 s behind by the end, in and sent alike
    assert 4.3 < r["in_behind_end_s"] < 4.6 and 4.3 < r["sent_behind_worst_s"] < 4.7


def test_client_section_and_no_server_summary():
    client = {"audio_in_s": 157.6, "clock_s": 168.8, "in_behind_end_s": 11.1, "in_behind_worst_s": 11.1,
              "audio_sent_s": 157.6, "sent_behind_end_s": 11.1, "sent_behind_worst_s": 11.2,
              "final_handoff_ms": {"n": 2, "p50": 1.0, "p90": 2.0, "max": 2.0}, "final_handoff_by_seg": {9: 2.0},
              "event_loop_delay_ms": {"n": 1600, "p50": 1.2, "p90": 3.0, "max": 840.0, "over_500ms": 2}}
    out = format_session_summary(None, client=client, session_id="abc")
    assert out.splitlines()[0].startswith("session=abc: no server summary")
    assert "audio reached the plugin 11.1 s behind the clock at the end" in out
    assert "event loop delay p50 1 ms, p90 3 ms, max 840 ms (2 times over 0.5 s)" in out
    both = format_session_summary(SAMPLE, tz=dt.timezone.utc, client=client).splitlines()
    assert both[4].split("|")[8].strip() == "2 ms" and both[3].split("|")[8].strip() == "-"


def test_loop_probe_measures_and_stops():
    import shunyalabs.asr._summary as sm

    async def go():
        ct = sm.ClientTiming()
        ct.start_loop_probe()
        await asyncio.sleep(0.35)
        import time as _t
        _t.sleep(0.3)                     # block the loop: the probe must see it
        await asyncio.sleep(0.25)
        ct.stop_loop_probe()
        return ct.result()["event_loop_delay_ms"]

    lp = asyncio.run(go())
    assert lp["n"] >= 3 and lp["max"] >= 150


def test_vad_false_is_sent_as_false():
    from shunyalabs.asr._models import StreamingConfig
    assert StreamingConfig(vad=False).to_ws_payload()["vad"] is False
    assert StreamingConfig(vad="silero").to_ws_payload()["vad"] == "silero"
    assert "vad" not in StreamingConfig().to_ws_payload()


def test_timing_log_once_a_second_and_once_per_final(monkeypatch):
    import shunyalabs.asr._summary as sm
    clk = _Clock()
    monkeypatch.setattr(sm.time, "perf_counter", clk)
    got = []
    ct = sm.ClientTiming(bytes_per_s=32000, live_log=got.append)
    for i in range(150):                             # 3 s of 20 ms frames on time, sent in 100 ms packets
        clk.t = 1000.0 + i * 0.02
        ct.audio_in(640)
        if i % 5 == 4:
            ct.audio_sent(3200)
    sent = [g for g in got if g.startswith("audio sent")]
    assert len(sent) == 2                            # a line once a whole second has passed since the first
    assert "11 packets, 1.10 s of audio" in sent[0] and "largest gap between packets 100 ms" in sent[0]
    assert "the plugin is 0.00 s behind the clock" in sent[0]
    t_recv = clk.t
    clk.t += 0.004
    ct.final_handed_on(t_recv, seg=3)
    fin = [g for g in got if g.startswith("final seg=3 came back")]
    assert len(fin) == 1 and "handed to the pipeline in 4 ms" in fin[0] and "audio sent by then 3.0 s" in fin[0]
    ct.result()                                      # flushes the last partial second
    assert len([g for g in got if g.startswith("audio sent")]) == 3


def test_line_times_give_the_round_trip(monkeypatch):
    import shunyalabs.asr._summary as sm
    clk = _Clock()
    monkeypatch.setattr(sm.time, "perf_counter", clk)
    ct = sm.ClientTiming(bytes_per_s=32000)
    for i in range(500):                             # 10 s on time
        clk.t = 1000.0 + i * 0.02
        ct.audio_in(640)
        if i % 5 == 4:
            ct.audio_sent(3200)
    # the line ends at 5.5 s of audio, sent when that packet went (clock 1005.48); its final came back at 1006.30
    ct.final_handed_on(1006.30, seg=3)
    r = ct.result(lines=[{"seg": 3, "time_in_call_s": 5.5}, {"seg": 4, "time_in_call_s": 99.0}])
    assert r["line_times"][3]["round_trip_ms"] == 820
    assert r["line_times"][3]["sent_at"] and r["line_times"][3]["back_at"]
    assert r["line_times"][4] == {"sent_at": None, "back_at": None, "round_trip_ms": None}
    out = format_session_summary({"session_id": "s", "lines": [{"seg": 3, "time_in_call_s": 5.5,
                                  "reached_at": "2026-12-16T06:04:07.800Z", "stt_ms": 700}]},
                                 tz=dt.timezone.utc, client=r)
    row = out.splitlines()[3].split("|")
    assert row[1].strip() == r["line_times"][3]["sent_at"] and row[6].strip() == "0.82 s"
