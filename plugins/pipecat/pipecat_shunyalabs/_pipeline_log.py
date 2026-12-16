"""log_timing: the whole pipeline as the call runs, seen from inside the STT service.

The STT service adds one observer to the pipeline it is set up in (pipecat's own observer
mechanism, the same one its latency and turn observers use). The observer runs on pipecat's
observer task, off the frame path, so it cannot slow the call. It logs what happens around the
STT, on the bot's own machine:

* the path audio takes from the transport to this service, and every 5 s how much audio came
  in, how much of it reached this service, how long it took to get here and the largest gap;
* the LLM: each request (how many messages), the first text back, the end of the response
  (characters, chunks), tool calls and their results;
* TTS: started, first audio, stopped (seconds of audio), and every 5 s the bot audio produced;
* interruptions, user mute, service switches, errors, the end or cancel of the call;
* pipecat's own metrics frames (TTFB, processing time, token and character usage, turn model);
* one line per turn: from the end of the user's speech to the final, the LLM request, the
  first LLM text, the first TTS audio and the bot starting to speak (voice to voice);
* totals when the call ends.

Times, counts and sizes only. Never transcript, prompt or reply text.
"""

from __future__ import annotations

import time
from collections import OrderedDict
from typing import Any, Dict, Optional

from pipecat.observers.base_observer import BaseObserver
from pipecat.processors.frame_processor import FrameDirection

try:
    import pipecat.frames.frames as _F
except Exception:  # noqa: BLE001
    _F = None

try:  # pipecat before 1.0 sent the context in its own frame
    from pipecat.processors.aggregators.openai_llm_context import OpenAILLMContextFrame as _OAICtx
except Exception:  # noqa: BLE001
    _OAICtx = None

_WINDOW_NS = 5_000_000_000     # audio in and out are summed over 5 s
_MAX_TRACKED = 2000            # audio frame ids awaiting arrival at the STT
_SECONDS_FIELDS = ("value", "ttfa", "ttfb", "ttfat", "thinking_time", "leading_silence")


def _cls(*names):
    """The frame classes this pipecat has, by name (older and newer pipecat name some differently)."""
    out = []
    for n in names:
        c = getattr(_F, n, None) if _F is not None else None
        if isinstance(c, type):
            out.append(c)
    return tuple(out)


# Frame kinds, checked in this order (a subclass must come before its base).
_KINDS = (
    ("tts_audio", _cls("TTSAudioRawFrame")),
    ("audio_in", _cls("InputAudioRawFrame")),
    ("audio_out", _cls("OutputAudioRawFrame")),
    ("vad_start", _cls("VADUserStartedSpeakingFrame")),
    ("vad_stop", _cls("VADUserStoppedSpeakingFrame")),
    ("user_start", _cls("UserStartedSpeakingFrame")),
    ("user_stop", _cls("UserStoppedSpeakingFrame")),
    ("transcription", _cls("TranscriptionFrame")),
    ("interim", _cls("InterimTranscriptionFrame")),
    ("llm_request", _cls("LLMContextFrame", "LLMMessagesFrame") + ((_OAICtx,) if _OAICtx else ())),
    ("llm_start", _cls("LLMFullResponseStartFrame")),
    ("llm_end", _cls("LLMFullResponseEndFrame")),
    ("llm_text", _cls("LLMTextFrame")),
    ("tool_call", _cls("FunctionCallInProgressFrame")),
    ("tool_result", _cls("FunctionCallResultFrame")),
    ("tts_start", _cls("TTSStartedFrame")),
    ("tts_stop", _cls("TTSStoppedFrame")),
    ("bot_start", _cls("BotStartedSpeakingFrame")),
    ("bot_stop", _cls("BotStoppedSpeakingFrame")),
    ("interruption", _cls("InterruptionFrame", "StartInterruptionFrame")),
    ("interruption_asked", _cls("BotInterruptionFrame", "InterruptionTaskFrame")),
    ("metrics", _cls("MetricsFrame")),
    ("error", _cls("ErrorFrame")),
    ("start", _cls("StartFrame")),
    ("end", _cls("EndFrame", "CancelFrame", "StopFrame")),
    ("end_task", _cls("EndTaskFrame", "CancelTaskFrame", "StopTaskFrame", "EndWorkerFrame",
                      "CancelWorkerFrame", "StopWorkerFrame")),
    ("mute", _cls("UserMuteStartedFrame", "UserMuteStoppedFrame")),
    ("switch", _cls("ManuallySwitchServiceFrame")),
)


def _name(p) -> str:
    try:
        return str(getattr(p, "name", None) or type(p).__name__).replace(" ", "_")
    except Exception:  # noqa: BLE001
        return "?"


def _audio_s(frame) -> float:
    try:
        rate = int(getattr(frame, "sample_rate", 0) or 0)
        ch = int(getattr(frame, "num_channels", 1) or 1)
        return len(frame.audio) / (2.0 * rate * ch) if rate else 0.0
    except Exception:  # noqa: BLE001
        return 0.0


def _ms(ns) -> Optional[int]:
    return None if ns is None else round(ns / 1e6)


class _Window:
    """Audio summed over 5 s of pipeline time."""

    def __init__(self):
        self.reset(None)

    def reset(self, t0):
        self.t0 = t0
        self.frames = 0
        self.seconds = 0.0
        self.last = None
        self.gap_ns = 0
        self.rate = None
        self.ch = None
        self.reached = 0
        self.transit_sum = 0
        self.transit_max = 0

    def add(self, t, frame):
        if self.t0 is None:
            self.t0 = t
        if self.last is not None and t - self.last > self.gap_ns:
            self.gap_ns = t - self.last
        self.last = t
        self.frames += 1
        self.seconds += _audio_s(frame)
        self.rate = getattr(frame, "sample_rate", None)
        self.ch = getattr(frame, "num_channels", None)


class PipelineLog(BaseObserver):
    """One per pipeline, added by the STT service. Logs through the service's event log."""

    def __init__(self, svc, **kwargs):
        super().__init__(**kwargs)
        self._svc = svc
        self._kind_of: Dict[type, Optional[str]] = {}
        self._seen: "OrderedDict[int, None]" = OrderedDict()     # frame ids already logged
        self._audio_first: "OrderedDict[int, tuple]" = OrderedDict()  # audio frame id -> (t, source, hops)
        self._path_logged = False
        self._t_start = None
        self._win_in = _Window()
        self._win_out = _Window()
        self._first_in = None
        self._first_at_stt = None
        self._tot = {"audio_in_s": 0.0, "audio_at_stt_s": 0.0, "bot_audio_s": 0.0, "turns": 0,
                     "llm_requests": 0, "interruptions": 0, "errors": 0, "tool_calls": 0}
        self._turn: Dict[str, Any] = {}
        self._speech_end = None
        self._interims_after_end = 0
        self._llm: Dict[str, Any] = {}
        self._tts: Dict[str, Any] = {}
        self._tools: Dict[Any, int] = {}
        self._bot_speaking = False
        self._user_speaking = False
        self._last_final = None
        self._turn_user_stop = None
        self._last_interruption = None
        self._end = None          # (frame type, source, sink it must reach) once an end frame is seen
        self._last_t = None
        self._ended = False

    # -- helpers ----------------------------------------------------------------------------

    def _kind(self, frame) -> Optional[str]:
        t = type(frame)
        try:
            return self._kind_of[t]
        except KeyError:
            pass
        k = None
        for name, classes in _KINDS:
            if classes and issubclass(t, classes):
                k = name
                break
        self._kind_of[t] = k
        return k

    def _first(self, frame) -> bool:
        """True the first time this frame is seen (a frame is pushed once per processor it passes)."""
        fid = getattr(frame, "id", None)
        if fid is None:
            return True
        if fid in self._seen:
            return False
        self._seen[fid] = None
        if len(self._seen) > _MAX_TRACKED:
            self._seen.popitem(last=False)
        return True

    def _wall(self, t_ns) -> Optional[float]:
        """The wall clock time of a pipeline clock reading (the observer runs a little after the push)."""
        try:
            now = self._svc.get_clock().get_time()
            return time.time() - (now - t_ns) / 1e9
        except Exception:  # noqa: BLE001
            return None

    def _log(self, what, t_ns=None, **kv):
        try:
            self._svc._ev("pipeline " + what, _at=self._wall(t_ns) if t_ns is not None else None, **kv)
        except Exception:  # noqa: BLE001
            pass

    # -- observer hooks ---------------------------------------------------------------------

    async def on_process_frame(self, data):
        """Audio frames as this service starts on them: how long they took to get here."""
        try:
            if data.processor is not self._svc or self._kind(data.frame) != "audio_in":
                return
            first = self._audio_first.pop(getattr(data.frame, "id", None), None)
            t = data.timestamp
            if self._first_at_stt is None:
                self._first_at_stt = t
                kv = {"after_start_ms": _ms(t - self._t_start) if self._t_start is not None else None}
                if first is not None:
                    kv["path"] = ">".join(first[2] + [_name(self._svc)])
                self._log("first audio reached the STT", t, **kv)
            w = self._win_in
            w.reached += 1
            self._tot["audio_at_stt_s"] += _audio_s(data.frame)
            if first is not None:
                d = t - first[0]
                w.transit_sum += d
                if d > w.transit_max:
                    w.transit_max = d
        except Exception:  # noqa: BLE001
            pass

    async def on_push_frame(self, data):
        try:
            frame = data.frame
            k = self._kind(frame)
            if k is None:
                return
            t = data.timestamp
            self._last_t = t
            if k == "end" and self._end is not None and _name(data.destination) == self._end[2]:
                self._finish(t)     # the end frame left the pipeline: every frame before it is through
                return
            if k == "audio_in":
                self._audio_in(data, frame, t)
                return
            if k in ("tts_audio", "audio_out"):
                if k == "tts_audio" and self._first(frame):
                    self._bot_audio(frame, t)
                return
            if not self._first(frame):
                return
            getattr(self, "_on_" + k)(data, frame, t)
        except Exception:  # noqa: BLE001 - a log line must never break the call
            pass

    # -- audio --------------------------------------------------------------------------------

    def _audio_in(self, data, frame, t):
        fid = getattr(frame, "id", None)
        rec = self._audio_first.get(fid)
        if rec is None:
            if fid in self._seen:
                return
            self._first(frame)
            rec = (t, _name(data.source), [_name(data.source)])
            if data.destination is not None and data.destination is not self._svc:
                rec[2].append(_name(data.destination))
            self._audio_first[fid] = rec
            if len(self._audio_first) > _MAX_TRACKED:
                self._audio_first.popitem(last=False)
            if self._first_in is None:
                self._first_in = t
                self._log("first audio in", t, source=_name(data.source),
                          after_start_ms=_ms(t - self._t_start) if self._t_start is not None else None,
                          sample_rate=getattr(frame, "sample_rate", None),
                          channels=getattr(frame, "num_channels", None), bytes=len(frame.audio))
            w = self._win_in
            if w.t0 is not None and t - w.t0 >= _WINDOW_NS:
                self._flush_in()
            w.add(t, frame)
            self._tot["audio_in_s"] += _audio_s(frame)
        elif data.destination is not None and data.destination is not self._svc:
            if len(rec[2]) < 12:
                rec[2].append(_name(data.destination))

    def _flush_in(self):
        w = self._win_in
        if not w.frames:
            return
        kv = dict(frames=w.frames, audio_s=round(w.seconds, 2), sample_rate=w.rate, channels=w.ch,
                  reached_stt=w.reached,
                  transit_avg_ms=(round(w.transit_sum / w.reached / 1e6, 1) if w.reached else None),
                  transit_max_ms=(round(w.transit_max / 1e6, 1) if w.reached else None),
                  largest_gap_ms=_ms(w.gap_ns))
        if w.reached == 0:
            kv["warning"] = "no_audio_reached_the_STT"
        self._log("audio in (5 s)", w.last, **kv)
        w.reset(None)

    def _bot_audio(self, frame, t):
        w = self._win_out
        if w.t0 is not None and t - w.t0 >= _WINDOW_NS:
            self._flush_out()
        w.add(t, frame)
        s = _audio_s(frame)
        self._tot["bot_audio_s"] += s
        self._tts["audio_s"] = self._tts.get("audio_s", 0.0) + s
        if "first_audio" not in self._tts and "t" in self._tts:
            self._tts["first_audio"] = t
            self._log("TTS first audio", t, after_tts_start_ms=_ms(t - self._tts["t"]),
                      sample_rate=getattr(frame, "sample_rate", None))
        if "tts_first" not in self._turn and "llm_request" in self._turn:
            self._turn["tts_first"] = t

    def _flush_out(self):
        w = self._win_out
        if not w.frames:
            return
        self._log("bot audio produced (5 s)", w.last, frames=w.frames, audio_s=round(w.seconds, 2),
                  sample_rate=w.rate, largest_gap_ms=_ms(w.gap_ns))
        w.reset(None)

    # -- turns ----------------------------------------------------------------------------

    def _on_vad_start(self, data, frame, t):
        self._speech_end = None
        self._interims_after_end = 0

    def _on_vad_stop(self, data, frame, t):
        stop = getattr(frame, "stop_secs", None)
        self._speech_end = t - int(float(stop) * 1e9) if stop is not None else t
        self._interims_after_end = 0

    def _on_interim(self, data, frame, t):
        # Partial text from this STT after the VAD said speech ended. One or two are normal (already on their
        # way); more means the caller was still talking (quiet speech the VAD missed), so the time to the final
        # is speech, not waiting.
        if data.source is self._svc and self._speech_end is not None:
            self._interims_after_end += 1

    def _on_user_start(self, data, frame, t):
        self._user_speaking = True

    def _on_user_stop(self, data, frame, t):
        # pipecat 1.x sends it both ways as two frames: log the turn end once.
        if not self._user_speaking and self._turn_user_stop is not None:
            return
        self._user_speaking = False
        self._turn_user_stop = t
        tr = self._turn
        if tr.get("llm_request") is not None and tr.get("user_stop") is None and "bot_start" not in tr:
            tr["user_stop"] = t      # pipecat 1.7 sends the context to the LLM just before this frame
        self._log("user turn ended", t, source=_name(data.source),
                  after_speech_end_ms=_ms(t - self._speech_end) if self._speech_end is not None else None)

    def _on_transcription(self, data, frame, t):
        if data.source is self._svc:
            self._last_final = t
            self._log("transcription handed on", t, to=_name(data.destination),
                      chars=len(getattr(frame, "text", "") or ""))

    def _on_llm_request(self, data, frame, t):
        if data.direction == FrameDirection.DOWNSTREAM and "Assistant" in type(data.source).__name__:
            return      # the assistant aggregator handing the context on after a reply: not a request
        self._tot["llm_requests"] += 1
        ctx = getattr(frame, "context", None)
        msgs = getattr(frame, "messages", None)
        if msgs is None and ctx is not None:
            # get_messages() is on every pipecat's context; the messages property only from 1.0.
            try:
                getter = getattr(ctx, "get_messages", None)
                msgs = getter() if callable(getter) else getattr(ctx, "messages", None)
            except Exception:  # noqa: BLE001
                msgs = getattr(ctx, "messages", None)
            if callable(msgs):
                msgs = msgs()
        n = len(msgs) if isinstance(msgs, (list, tuple)) else None
        tr = self._turn
        if (tr.get("llm_request") is not None and "bot_start" not in tr and self._last_final is None
                and self._speech_end == tr.get("speech_end")):
            # Another request in the same turn (after a tool call): the turn keeps its start.
            tr["requests"] = tr.get("requests", 1) + 1
        else:
            us = self._turn_user_stop
            if us is not None and (self._speech_end is None or us < self._speech_end):
                us = None    # an earlier turn's end (pipecat 1.7 sends it after the request), not this one's
            self._turn = {"llm_request": t, "speech_end": self._speech_end, "final": self._last_final,
                          "user_stop": us, "requests": 1, "partials_after": self._interims_after_end}
        self._last_final = None
        self._turn_user_stop = None
        self._llm = {"t": t}
        self._log("LLM request", t, source=_name(data.source), to=_name(data.destination),
                  frame=type(frame).__name__, messages=n)

    def _on_llm_start(self, data, frame, t):
        self._llm.setdefault("t", t)
        self._llm.update(started=t, chars=0, chunks=0)
        self._log("LLM response started", t, source=_name(data.source),
                  after_request_ms=_ms(t - self._llm["t"]) if self._llm.get("t") is not None else None)

    def _on_llm_text(self, data, frame, t):
        n = len(getattr(frame, "text", "") or "")
        self._llm["chars"] = self._llm.get("chars", 0) + n
        self._llm["chunks"] = self._llm.get("chunks", 0) + 1
        if "first_text" not in self._llm:
            self._llm["first_text"] = t
            if "llm_first" not in self._turn and "llm_request" in self._turn:
                self._turn["llm_first"] = t
            self._log("LLM first text", t, source=_name(data.source),
                      after_request_ms=_ms(t - self._llm["t"]) if self._llm.get("t") is not None else None)

    def _on_llm_end(self, data, frame, t):
        self._log("LLM response ended", t, source=_name(data.source), chars=self._llm.get("chars"),
                  chunks=self._llm.get("chunks"),
                  after_request_ms=_ms(t - self._llm["t"]) if self._llm.get("t") is not None else None)

    def _on_tool_call(self, data, frame, t):
        self._tot["tool_calls"] += 1
        cid = getattr(frame, "tool_call_id", None)
        self._tools[cid] = t
        self._log("LLM tool call", t, name=getattr(frame, "function_name", None))

    def _on_tool_result(self, data, frame, t):
        t0 = self._tools.pop(getattr(frame, "tool_call_id", None), None)
        self._log("LLM tool result", t, name=getattr(frame, "function_name", None),
                  after_call_ms=_ms(t - t0) if t0 is not None else None)

    def _on_tts_start(self, data, frame, t):
        self._tts = {"t": t, "audio_s": 0.0}
        self._log("TTS started", t, source=_name(data.source),
                  after_llm_first_text_ms=(_ms(t - self._llm["first_text"])
                                           if self._llm.get("first_text") is not None else None))

    def _on_tts_stop(self, data, frame, t):
        self._log("TTS stopped", t, source=_name(data.source), audio_s=round(self._tts.get("audio_s", 0.0), 2),
                  after_tts_start_ms=_ms(t - self._tts["t"]) if self._tts.get("t") is not None else None)

    def _on_bot_start(self, data, frame, t):
        if self._bot_speaking:
            return
        self._bot_speaking = True
        tr = self._turn
        if tr.get("llm_request") is not None and "bot_start" not in tr:
            tr["bot_start"] = t
            self._tot["turns"] += 1
            base = tr.get("speech_end")
            ref = base if base is not None else tr["llm_request"]

            def at(key):
                v = tr.get(key)
                return _ms(v - ref) if v is not None else None
            self._log("turn", t, n=self._tot["turns"], measured_from=("speech_end" if base is not None else
                                                                       "llm_request"),
                      stt_final_ms=at("final"), user_turn_end_ms=at("user_stop"), llm_request_ms=at("llm_request"),
                      llm_first_text_ms=at("llm_first"), tts_first_audio_ms=at("tts_first"),
                      bot_speaking_ms=at("bot_start"),
                      llm_requests=(tr.get("requests") if (tr.get("requests") or 1) > 1 else None),
                      stt_partials_after_speech_end=(tr.get("partials_after") or None) if base is not None else None)

    def _on_bot_stop(self, data, frame, t):
        self._bot_speaking = False

    def _on_interruption(self, data, frame, t):
        # Sent both ways as two frames in pipecat 1.x: one line per interruption.
        if self._last_interruption is not None and t - self._last_interruption < 100_000_000:
            return
        self._last_interruption = t
        self._tot["interruptions"] += 1
        self._log("interruption", t, frame=type(frame).__name__, source=_name(data.source),
                  bot_speaking=self._bot_speaking)

    def _on_interruption_asked(self, data, frame, t):
        self._log("interruption asked", t, frame=type(frame).__name__, source=_name(data.source),
                  bot_speaking=self._bot_speaking)

    def _on_metrics(self, data, frame, t):
        for item in getattr(frame, "data", None) or []:
            kind = type(item).__name__.replace("MetricsData", "") or "metrics"
            kv = {"processor": getattr(item, "processor", None), "model": getattr(item, "model", None)}
            for f in ("value", "ttfa", "ttfb", "ttfat", "thinking_time", "leading_silence", "is_complete",
                      "probability", "inference_time_ms", "server_total_time_ms", "e2e_processing_time_ms"):
                v = getattr(item, f, None)
                if v is None or isinstance(v, str):
                    continue
                if isinstance(v, bool) or not isinstance(v, (int, float)):
                    if isinstance(v, bool):
                        kv[f] = v
                    else:   # token or STT usage: its numbers only
                        for sub in ("prompt_tokens", "completion_tokens", "total_tokens", "cache_read_input_tokens",
                                    "reasoning_tokens", "audio_seconds"):
                            sv = getattr(v, sub, None)
                            if isinstance(sv, (int, float)) and not isinstance(sv, bool):
                                kv[sub] = sv
                    continue
                if f in _SECONDS_FIELDS and isinstance(v, float) and kind not in ("TTSUsage",):
                    kv[f + "_ms"] = round(v * 1000, 1)
                elif kind == "TTSUsage" and f == "value":
                    kv["chars"] = v
                else:
                    kv[f] = round(v, 3) if isinstance(v, float) else v
            self._log("metrics " + kind, t, **kv)

    def _on_error(self, data, frame, t):
        self._tot["errors"] += 1
        err = str(getattr(frame, "error", "") or "").replace("\n", " ")[:160]
        self._log("error", t, source=_name(data.source), fatal=getattr(frame, "fatal", None) or None,
                  error=repr(err))

    def _on_start(self, data, frame, t):
        if self._t_start is None:
            self._t_start = t
            self._log("started", t, audio_in_sample_rate=getattr(frame, "audio_in_sample_rate", None),
                      audio_out_sample_rate=getattr(frame, "audio_out_sample_rate", None),
                      allow_interruptions=getattr(frame, "allow_interruptions", None),
                      metrics=getattr(frame, "enable_metrics", None))

    def _on_end(self, data, frame, t):
        """First sight of the end frame. The totals wait until it leaves the pipeline (the sink paired
        with the source that sent it), so audio still on its way to the STT is counted."""
        if self._end is not None:
            return
        src = _name(data.source)
        sink = src[: -len("::Source")] + "::Sink" if src.endswith("::Source") else None
        self._end = (type(frame).__name__, src, sink)
        if sink is None:
            self._finish(t)

    async def cleanup(self):
        """The pipeline is being torn down: log the totals if the end frame was never seen leaving."""
        try:
            self._finish(self._last_t)
        except Exception:  # noqa: BLE001
            pass
        await super().cleanup()

    def _finish(self, t):
        if self._ended:
            return
        self._ended = True
        if t is None:
            t = self._last_t
        self._flush_in()
        self._flush_out()
        frame_name, src = (self._end or ("none", None, None))[:2]
        tot = {k: (round(v, 1) if isinstance(v, float) else v) for k, v in self._tot.items()}
        self._log("ended", t, frame=frame_name, source=src,
                  after_start_s=(round((t - self._t_start) / 1e9, 1)
                                 if self._t_start is not None and t is not None else None),
                  first_audio_in_ms=(_ms(self._first_in - self._t_start)
                                     if self._first_in is not None and self._t_start is not None else None),
                  **tot)

    def _on_end_task(self, data, frame, t):
        self._log("end requested", t, frame=type(frame).__name__, source=_name(data.source))

    def _on_mute(self, data, frame, t):
        self._log("user mute " + ("started" if "Started" in type(frame).__name__ else "stopped"), t,
                  source=_name(data.source))

    def _on_switch(self, data, frame, t):
        self._log("service switch", t, to=_name(getattr(frame, "service", None)))
