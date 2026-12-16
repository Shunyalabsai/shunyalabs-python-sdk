"""Readable text for the end-of-session summary (``session_summary`` message).

The plugins log this once per call, so a slow call can be read line by line from the client's
own logs: where each line ends in the call, when its audio reached the server, how far behind
the clock the audio was, and the STT time.
"""

from __future__ import annotations

import asyncio
import bisect
import collections
import datetime as _dt
import time
from typing import Any, Callable, Dict, List, Optional, Union


class ClientTiming:
    """Client-side timings for the end-of-session summary, kept by the plugins. Numbers only.

    1. Audio into the plugin: how far behind the clock the app's pipeline hands audio to the plugin
       (counted from the first audio frame). If this grows, the delay is before the plugin.
    2. Audio sent: how far behind the clock the plugin sends that audio. If only this grows, the
       delay is in the plugin or the network.
    3. Finals: time from a final reaching the plugin to it being handed to the app's pipeline.
    Plus the event loop delay: how late a 100 ms timer fires on the app's event loop. A busy or
    blocked process shows here, and it delays everything else on that loop.

    With ``live_log`` (a callable taking one string) it also logs as the call runs: once a second,
    the audio sent in that second (packets, seconds of audio, how far behind the clock, the largest
    gap between packets), and once per final, when it came back and how fast it was handed on.
    At the end, :meth:`result` with the server's lines gives, per line, when the plugin sent the end
    of that speech and when its final came back.

    Cheap and bounded: a few counters per audio frame, one timer task, at most a few thousand samples
    (the send log keeps the last ~30 minutes of 100 ms packets).
    """

    MAX_SAMPLES = 6000
    MAX_SENDS = 18000

    def __init__(self, bytes_per_s: int = 32000,
                 live_log: Optional[Callable[[str], None]] = None) -> None:
        self.bps = float(bytes_per_s or 32000)
        self.t0: Optional[float] = None
        self.wall0: Optional[float] = None
        self.live_log = live_log
        self.sends: "collections.deque[tuple]" = collections.deque(maxlen=self.MAX_SENDS)
        self.final_rx_by_seg: Dict[Any, float] = {}
        self._win_t: Optional[float] = None
        self._win_pk = 0
        self._win_bytes = 0
        self._win_gap = 0.0
        self._last_send: Optional[float] = None
        self.in_bytes = 0
        self.in_end = self.in_worst = 0.0
        self.out_bytes = 0
        self.out_end = self.out_worst = 0.0
        self.final_ms: "collections.deque[float]" = collections.deque(maxlen=self.MAX_SAMPLES)
        self.final_by_seg: Dict[Any, float] = {}
        self.loop_ms: "collections.deque[float]" = collections.deque(maxlen=self.MAX_SAMPLES)
        self.loop_max = 0.0
        self.loop_over_500 = 0
        self._probe: Optional["asyncio.Task[None]"] = None

    # -- recording (all cheap, never raise) ------------------------------------------------
    def audio_in(self, nbytes: int) -> None:
        try:
            now = time.perf_counter()
            if self.t0 is None:
                self.t0 = now
                self.wall0 = time.time()
            behind = (now - self.t0) - self.in_bytes / self.bps
            self.in_end = behind
            if behind > self.in_worst:
                self.in_worst = behind
            self.in_bytes += int(nbytes)
        except Exception:  # noqa: BLE001
            pass

    def audio_sent(self, nbytes: int) -> None:
        try:
            if self.t0 is None:
                return
            now = time.perf_counter()
            self.out_bytes += int(nbytes)
            # A chunk is complete when its last frame has arrived, one frame (~20 ms) before its
            # end position on a real-time feed; the small negative is floored at 0 when reported.
            behind = (now - self.t0) - self.out_bytes / self.bps
            self.out_end = behind
            if behind > self.out_worst:
                self.out_worst = behind
            self.sends.append((self.out_bytes / self.bps, now))
            if self.live_log is not None:
                self._live_send(now, int(nbytes))
        except Exception:  # noqa: BLE001
            pass

    def _live_send(self, now: float, nbytes: int) -> None:
        if self._last_send is not None:
            gap = (now - self._last_send) * 1000.0
            if gap > self._win_gap:
                self._win_gap = gap
        self._last_send = now
        if self._win_t is None:
            self._win_t = now
        self._win_pk += 1
        self._win_bytes += nbytes
        if now - self._win_t >= 1.0:
            self._flush_window(now)

    def _flush_window(self, now: float) -> None:
        if self.live_log is None or self._win_t is None or not self._win_pk:
            return
        try:
            self.live_log(
                "audio sent %s to %s: %d packet%s, %.2f s of audio (%.1f s in all); the plugin is %.2f s behind "
                "the clock, audio reached it %.2f s behind; largest gap between packets %d ms"
                % (self.wall_str(self._win_t), self.wall_str(now), self._win_pk, "" if self._win_pk == 1 else "s",
                   self._win_bytes / self.bps,
                   self.out_bytes / self.bps, max(0.0, self.out_end), max(0.0, self.in_end), round(self._win_gap)))
        except Exception:  # noqa: BLE001 - a log line must never break the audio path
            pass
        self._win_t, self._win_pk, self._win_bytes, self._win_gap = now, 0, 0, 0.0

    def wall_str(self, t_perf: Optional[float], tz: Optional[_dt.tzinfo] = None) -> str:
        """A perf_counter time as this machine's clock time, HH:MM:SS.mmm."""
        if t_perf is None or self.t0 is None or self.wall0 is None:
            return "?"
        try:
            t = _dt.datetime.fromtimestamp(self.wall0 + (t_perf - self.t0), tz)
            return t.strftime("%H:%M:%S.") + "%03d" % (t.microsecond // 1000)
        except (OverflowError, OSError, ValueError):
            return "?"

    def sent_time(self, audio_s: float) -> Optional[float]:
        """perf_counter time at which the plugin had sent audio up to ``audio_s``, or None if unknown."""
        try:
            sends = list(self.sends)
            if not sends or audio_s is None:
                return None
            i = bisect.bisect_left([a for a, _ in sends], float(audio_s) - 1e-6)
            return sends[i][1] if i < len(sends) else None
        except Exception:  # noqa: BLE001
            return None

    def final_handed_on(self, t_received: Optional[float], seg: Any = None) -> None:
        try:
            if t_received is None:
                return
            now = time.perf_counter()
            ms = (now - t_received) * 1000.0
            self.final_ms.append(ms)
            if seg is not None and len(self.final_by_seg) < self.MAX_SAMPLES:
                self.final_by_seg[seg] = ms
                self.final_rx_by_seg.setdefault(seg, t_received)
            if self.live_log is not None:
                behind = ((t_received - self.t0) - self.out_bytes / self.bps) if self.t0 is not None else 0.0
                self.live_log(
                    "final seg=%s came back %s, handed to the pipeline in %d ms; audio sent by then %.1f s, "
                    "%.2f s behind the clock"
                    % (seg, self.wall_str(t_received), round(ms), self.out_bytes / self.bps, max(0.0, behind)))
        except Exception:  # noqa: BLE001
            pass

    def start_loop_probe(self) -> None:
        """Start the event-loop delay probe (call on the running loop). Idempotent."""
        if self._probe is not None and not self._probe.done():
            return
        try:
            self._probe = asyncio.get_running_loop().create_task(self._run_probe())
        except RuntimeError:
            self._probe = None

    def stop_loop_probe(self) -> None:
        if self._probe is not None:
            self._probe.cancel()
            self._probe = None

    async def _run_probe(self) -> None:
        try:
            while True:
                t = time.perf_counter()
                await asyncio.sleep(0.1)
                d = max(0.0, (time.perf_counter() - t - 0.1) * 1000.0)
                self.loop_ms.append(d)
                if d > self.loop_max:
                    self.loop_max = d
                if d > 500.0:
                    self.loop_over_500 += 1
                    if self.live_log is not None:
                        try:
                            self.live_log("event loop stalled %d ms (a 100 ms timer fired at %s); everything on "
                                          "this loop, audio and finals included, waited that long"
                                          % (round(d), self.wall_str(time.perf_counter())))
                        except Exception:  # noqa: BLE001
                            pass
        except asyncio.CancelledError:
            pass

    # -- result ----------------------------------------------------------------------------
    def line_times(self, lines: Optional[List[Dict[str, Any]]]) -> Dict[Any, Dict[str, Any]]:
        """Per server line (seg, time_in_call_s): when the plugin sent the end of that speech, when its
        final came back, and the round trip between the two, on this machine's clock."""
        out: Dict[Any, Dict[str, Any]] = {}
        for ln in lines or []:
            try:
                seg, end_s = ln.get("seg"), ln.get("time_in_call_s")
                ts = self.sent_time(end_s) if end_s is not None else None
                tr = self.final_rx_by_seg.get(seg)
                out[seg] = {"sent_at": self.wall_str(ts) if ts is not None else None,
                            "back_at": self.wall_str(tr) if tr is not None else None,
                            "round_trip_ms": (round((tr - ts) * 1000.0) if ts is not None and tr is not None else None)}
            except Exception:  # noqa: BLE001
                continue
        return out

    def result(self, lines: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        def st(v):
            s = sorted(v)
            if not s:
                return None
            return {"n": len(s), "p50": round(s[(len(s) - 1) // 2], 1),
                    "p90": round(s[min(len(s) - 1, int(0.9 * len(s)))], 1), "max": round(s[-1], 1)}

        if self.live_log is not None and self._win_pk:
            self._flush_window(time.perf_counter())
        clock = (time.perf_counter() - self.t0) if self.t0 is not None else None
        loop = st(self.loop_ms) or {}
        if loop:
            loop["max"] = round(self.loop_max, 1)
            loop["over_500ms"] = self.loop_over_500
        return {
            "audio_in_s": round(self.in_bytes / self.bps, 2),
            "clock_s": round(clock, 2) if clock is not None else None,
            "in_behind_end_s": round(max(0.0, self.in_end), 2),
            "in_behind_worst_s": round(max(0.0, self.in_worst), 2),
            "audio_sent_s": round(self.out_bytes / self.bps, 2),
            "sent_behind_end_s": round(max(0.0, self.out_end), 2),
            "sent_behind_worst_s": round(max(0.0, self.out_worst), 2),
            "final_handoff_ms": st(self.final_ms),
            "final_handoff_by_seg": dict(self.final_by_seg),
            "event_loop_delay_ms": loop or None,
            "line_times": self.line_times(lines) if lines else {},
        }


def _get(summary: Any, name: str, default: Any = None) -> Any:
    if isinstance(summary, dict):
        return summary.get(name, default)
    return getattr(summary, name, default)


def _num(v: Any, fmt: str, unit: str) -> str:
    try:
        return (fmt % float(v)) + unit
    except (TypeError, ValueError):
        return "?"


def _local_time(iso: Optional[str], tz: Optional[_dt.tzinfo]) -> str:
    if not iso:
        return "?"
    try:
        t = _dt.datetime.fromisoformat(str(iso).replace("Z", "+00:00")).astimezone(tz)
        return t.strftime("%H:%M:%S.") + "%03d" % (t.microsecond // 1000)
    except (TypeError, ValueError):
        return "?"


def _ms(v: Any) -> str:
    return _num(v, "%.0f", " ms")


def _client_lines(c: Dict[str, Any]) -> "list[str]":
    fh = c.get("final_handoff_ms") or {}
    lp = c.get("event_loop_delay_ms") or {}
    return [
        "  This machine: audio reached the plugin %s behind the clock at the end (worst %s); the plugin sent it "
        "%s behind (worst %s); %s of audio over %s"
        % (_num(c.get("in_behind_end_s"), "%.1f", " s"), _num(c.get("in_behind_worst_s"), "%.1f", " s"),
           _num(c.get("sent_behind_end_s"), "%.1f", " s"), _num(c.get("sent_behind_worst_s"), "%.1f", " s"),
           _num(c.get("audio_in_s"), "%.1f", " s"), _num(c.get("clock_s"), "%.1f", " s")),
        "  This machine: finals handed to the pipeline in p50 %s, max %s; event loop delay p50 %s, p90 %s, "
        "max %s (%s times over 0.5 s)"
        % (_ms(fh.get("p50")), _ms(fh.get("max")), _ms(lp.get("p50")), _ms(lp.get("p90")), _ms(lp.get("max")),
           lp.get("over_500ms", "?")),
        "  How to read: audio late into the plugin = delay before the plugin (audio input, or a busy process: see "
        "event loop delay); late only when sent = plugin or network; 'Late by' above with neither = network. "
        "Round trip = from the plugin sending the end of a line's speech to its final coming back (includes the "
        "silence the server waits before ending a line, 700 ms by default).",
    ]


def format_session_summary(
    summary: Union[Dict[str, Any], Any, None],
    tz: Optional[_dt.tzinfo] = None,
    max_lines: int = 200,
    client: Optional[Dict[str, Any]] = None,
    session_id: Optional[str] = None,
) -> str:
    """Return the summary as a short header and a per-line table.

    Args:
        summary: A :class:`~shunyalabs.asr.StreamingSessionSummary` or the raw message dict, or
            ``None`` when the server sent none (an older server); then only ``client`` is shown.
        tz: Time zone for the "reached us at" column. Defaults to this machine's local zone.
        max_lines: Most table rows to include.
        client: :meth:`ClientTiming.result` from the plugin, if it kept one.
        session_id: Used in the header when ``summary`` is ``None``.
    """
    rows = []
    by_seg = (client or {}).get("final_handoff_by_seg") or {}
    lt = (client or {}).get("line_times") or {}
    if summary is None:
        rows.append("session=%s: no server summary (the server does not send one yet)" % (session_id or "?"))
    else:
        stt = _get(summary, "stt_ms") or {}
        lines = list(_get(summary, "lines") or [])
        tzname = _dt.datetime.now(tz).astimezone(tz).tzname() or "local"
        rows.append(
            "session=%s: %s lines; STT time p50 %s, p90 %s, max %s; "
            "audio received %s over %s of clock (%s behind); largest gap between audio packets %s"
            % (
                _get(summary, "session_id") or session_id or "?",
                _get(summary, "lines_sent", len(lines)),
                _ms(stt.get("p50")), _ms(stt.get("p90")), _ms(stt.get("max")),
                _num(_get(summary, "audio_received_s"), "%.1f", " s"),
                _num(_get(summary, "clock_s"), "%.1f", " s"),
                _num(_get(summary, "audio_behind_clock_s"), "%.1f", " s"),
                _ms(_get(summary, "largest_packet_gap_ms")),
            )
        )
        rows.append("  Time in | Plugin sent  | Reached us at | Late   | Our STT | Back at      | Round   | Lang | Handed to")
        rows.append("  call    | end of speech| (%-11s) | by     | time    | plugin       | trip    |      | pipeline"
                    % tzname[:11])
        for ln in lines[: max(0, int(max_lines))]:
            h = by_seg.get(ln.get("seg"))
            t = lt.get(ln.get("seg")) or {}
            rt = t.get("round_trip_ms")
            rows.append(
                "  %7s | %-12s | %-13s | %6s | %7s | %-12s | %7s | %-4s | %s"
                % (
                    _num(ln.get("time_in_call_s"), "%.1f", " s"),
                    t.get("sent_at") or "-",
                    _local_time(ln.get("reached_at"), tz),
                    _num(ln.get("late_by_s"), "%.1f", " s"),
                    _num((ln.get("stt_ms") or 0) / 1000.0 if ln.get("stt_ms") is not None else None, "%.2f", " s"),
                    t.get("back_at") or "-",
                    _num(rt / 1000.0, "%.2f", " s") if rt is not None else "-",
                    (ln.get("lang") or "")[:4],
                    _ms(h) if h is not None else "-",
                )
            )
        if len(lines) > max_lines:
            rows.append("  ... %d more lines" % (len(lines) - max_lines))
    if client:
        rows.extend(_client_lines(client))
    return "\n".join(rows)
