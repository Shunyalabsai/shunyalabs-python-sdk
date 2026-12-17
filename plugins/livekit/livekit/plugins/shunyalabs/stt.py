"""Shunyalabs STT plugin for LiveKit Agents.

Supports both batch recognition (file/buffer) and real-time streaming
over WebSocket via the Shunyalabs ASR gateway, using the Shunyalabs
Python SDK for transport and protocol handling.

Install::

    pip install livekit-plugins-shunyalabsai

Usage::

    from livekit.plugins import shunyalabs

    session = AgentSession(
        stt=shunyalabs.STT(language="en"),
        vad=silero.VAD.load(),
    )
"""

from __future__ import annotations

import asyncio
import io
import logging
import os
import time
import wave
from typing import Optional, Sequence, Union

logger = logging.getLogger(__name__)

from livekit import rtc
from livekit.agents import (
    APIConnectOptions,
    DEFAULT_API_CONNECT_OPTIONS,
    NOT_GIVEN,
    NotGivenOr,
    stt,
    utils,
)
from livekit.agents.stt import (
    RecognizeStream,
    STT,
    STTCapabilities,
    SpeechData,
    SpeechEvent,
    SpeechEventType,
)

from pydantic import field_validator
from shunyalabs._core._auth import TokenAuth, resolve_endpoint
from shunyalabs._core._http_transport import AsyncHttpTransport
from shunyalabs._core._models import WsConnectionConfig
from shunyalabs.asr._batch import AsyncBatchASR
from shunyalabs.asr._models import StreamingConfig, StreamingMessageType, TranscriptionConfig
from shunyalabs.asr._streaming import ASRStreamingConnection, AsyncStreamingASR

from ._version import _CLIENT_ID, __version__

# End-of-session summary: needs shunyalabsai 1.1.2+, which knows the server's "session_summary"
# message (older cores drop it with an "Unknown streaming message type" warning, so the plugin
# only asks for it when the core can receive it).
try:
    from shunyalabs.asr._summary import ClientTiming as _ClientTiming
    from shunyalabs.asr._summary import format_session_summary as _format_session_summary
    _HAS_SUMMARY = hasattr(StreamingMessageType, "SESSION_SUMMARY")
except ImportError:
    _ClientTiming = None
    _format_session_summary = None
    _HAS_SUMMARY = False


try:   # shunyalabsai 1.1.2+ has the one shared implementation
    from shunyalabs.asr._models import normalize_boost_phrases as _normalize_boost_phrases
except ImportError:   # older shunyalabsai: same rules, kept here so the plugin needs no newer core
    _BOOST_MAX_TERMS = 10

    def _normalize_boost_phrases(value):
        """Boost terms as the server's ``"A||B||C"`` field, or ``None`` when there are none."""
        if value is None:
            return None
        if isinstance(value, str):
            raw = value.replace("||", "\n").splitlines()
        elif isinstance(value, (list, tuple)):
            raw = []
            for item in value:
                if not isinstance(item, str):
                    raise TypeError(f"boost_phrases items must be strings, got {type(item).__name__}")
                raw.extend(item.replace("||", "\n").splitlines())
        else:
            raise TypeError(f"boost_phrases must be a list of strings or a string, got {type(value).__name__}")
        terms, seen = [], set()
        for t in raw:
            t = " ".join(t.split())
            if t and t.lower() not in seen:
                seen.add(t.lower())
                terms.append(t)
        if len(terms) > _BOOST_MAX_TERMS:
            logging.getLogger(__name__).warning(
                "boost_phrases: %d terms given, keeping the first %d (the server's limit)", len(terms), _BOOST_MAX_TERMS)
            terms = terms[:_BOOST_MAX_TERMS]
        return "||".join(terms) if terms else None


class _PluginStreamingConfig(StreamingConfig):
    """The core's config plus ``client``, so the init message says which plugin version is calling, and
    ``boost_phrases`` and ``vad`` (defined here too, so ``vad=False`` and the terms work with a core
    that predates them)."""

    client: Optional[str] = None
    boost_phrases: Optional[str] = None
    vad: Optional[Union[bool, str]] = None
    session_summary: Optional[bool] = None

    @field_validator("boost_phrases", mode="before")
    @classmethod
    def _boost(cls, v):
        return _normalize_boost_phrases(v)


_DEFAULT_API_URL = "https://asrv2prod.shunyalabs.ai"
_DEFAULT_WS_URL = "wss://asrv2prod.shunyalabs.ai/v1/realtime"


class STT(stt.STT):
    """LiveKit Agents STT plugin backed by the Shunyalabs ASR gateway.

    Uses the Shunyalabs Python SDK for WebSocket streaming transport.

    Args:
        api_key: Shunyalabs API key. Falls back to ``SHUNYALABS_API_KEY`` env var.
        language: Language code (e.g. ``"en"``, ``"hi"``), ``"hinglish"`` for
            Hindi-English mixed speech, or ``"auto"`` for auto-detection.
        api_url: REST endpoint base URL.
        ws_url: WebSocket streaming endpoint URL.
        endpoint_silence_ms: Silence before the gateway emits a final, and so the
            dominant control over how long a speaker waits after finishing.
            ``None`` takes the server default (700 ms on asrv2prod since 2026-11-12); clamped to 200-5000.
        decode_every_ms: Interim-result cadence. ``None`` takes the server
            default (1280 ms on asrv2prod); clamped to 320-5000. Raising it lowers per-stream
            GPU cost at the price of coarser interim transcripts.
        vad: Leave unset to let the server end each line on silence (the default).
            ``False`` turns the server's line ending off: a line then ends when the stream is
            flushed (``RecognizeStream.flush()``, which this plugin turns into a commit), or
            at the server's length cap. Use it only when your agent flushes the stream at the
            end of each utterance.
        codeswitch: With ``"hinglish"`` (or ``"hi"``/``"en"``), the gateway picks the
            language per final, so Hindi comes back in Devanagari and English in Latin
            script, with no ``final_refined``. With other languages, a ``final_refined``
            with corrected scripts follows each final and is delivered as its own
            final transcript.
        model: Explicit model/tier. ``None`` lets the gateway route on language.
        boost_phrases: Up to 10 domain terms the caller is likely to say -- names, brands, exam
            and product names, for example ``["NEET", "JEE", "Aakash Digital"]`` -- that the
            recognizer should favour on streams. A list, or one ``"A||B"`` string; blanks and
            repeats are dropped and only the first 10 are kept. ``None`` (default) sends nothing,
            so the stream is exactly as before.
        session_summary: Log one end-of-session summary per stream (default ``True``): per line,
            where it ends in the call, when its audio reached the server, how far behind the
            clock the audio was, the STT time and how fast the final was handed on; plus totals,
            and this machine's side: whether audio reached the plugin on time, whether the plugin
            sent it on time, and the event loop delay. Numbers only, never text. Needs
            ``shunyalabsai`` 1.1.2 or later; with an older core nothing is asked for.
        log_timing: Off by default; the end-of-session summary does not need it. Pass ``True`` to log
            timings as the stream runs: once a second, the audio the plugin
            sent in that second; once per final, when it came back and how fast it was handed on. With
            the summary on, its table also shows per line when the plugin sent the end of that speech,
            when the final came back, and the round trip. INFO level; numbers only, never text.
    """

    def __init__(
        self,
        *,
        api_key: Optional[str] = None,
        language: str = "auto",
        api_url: Optional[str] = None,
        ws_url: Optional[str] = None,
        endpoint_silence_ms: Optional[int] = None,
        decode_every_ms: Optional[int] = None,
        vad: Optional[Union[bool, str]] = None,
        codeswitch: Optional[bool] = None,
        model: Optional[str] = None,
        boost_phrases: Optional[Union[Sequence[str], str]] = None,
        session_summary: bool = True,
        log_timing: bool = False,
    ) -> None:
        super().__init__(
            capabilities=STTCapabilities(
                streaming=True,
                interim_results=True,
                offline_recognize=True,
            )
        )
        self._api_key = api_key or os.environ.get("SHUNYALABS_API_KEY", "")
        if not self._api_key:
            raise ValueError(
                "Shunyalabs API key required. Pass api_key= or set SHUNYALABS_API_KEY."
            )
        self._language = language
        if str(language).strip().lower() in ("", "auto"):
            # See the pipecat plugin: streaming detection must decide from the opening
            # seconds of audio, so it is best-effort. Warn, do not refuse -- `auto` is
            # legitimate when the language genuinely is unknown.
            logger.warning(
                "Shunyalabs STT: language=%r. Streaming language detection is "
                "best-effort because it must decide from the first seconds of audio. "
                "Pass an explicit language code for reliable results.", language
            )
        # explicit arg -> env var -> built-in default (repoint without a code change)
        self._api_url_arg = api_url
        self._ws_url_arg = ws_url
        self._api_url = resolve_endpoint(arg=api_url, server=None,
                                         env_var="SHUNYALABS_ASR_URL", default=_DEFAULT_API_URL).rstrip("/")
        self._ws_url = resolve_endpoint(arg=ws_url, server=None,
                                        env_var="SHUNYALABS_ASR_WS_URL", default=_DEFAULT_WS_URL)
        self._auth = TokenAuth(self._api_key)
        self._endpoint_silence_ms = endpoint_silence_ms
        self._decode_every_ms = decode_every_ms
        self._vad = vad
        if vad is False or str(vad).strip().lower() in ("false", "off", "no", "0"):
            logger.info("shunyalabs STT: vad=False, the server will not end lines on silence; each line "
                        "ends when the stream is flushed, or at the server's length cap.")
        self._codeswitch = codeswitch
        self._model = model
        # Normalised (and checked) now, so a wrong type fails when the STT is built, not mid-call.
        self._boost_phrases = _normalize_boost_phrases(boost_phrases)
        self._session_summary = bool(session_summary) and _HAS_SUMMARY
        self._log_timing = bool(log_timing) and _HAS_SUMMARY
        self._log_events = bool(log_timing)     # the event lines need nothing from the core
        if (session_summary or log_timing) and not _HAS_SUMMARY:
            logger.info("shunyalabs STT: the end-of-session summary and the timing log need shunyalabsai 1.1.2 "
                        "or later; continuing without them.")

    @property
    def model(self) -> str:
        return self._model or "vak-v3"

    @property
    def provider(self) -> str:
        return "shunyalabs"

    def stream(
        self,
        *,
        language: NotGivenOr[str] = NOT_GIVEN,
        conn_options: APIConnectOptions = DEFAULT_API_CONNECT_OPTIONS,
    ) -> "STTStream":
        lang = self._language if language is NOT_GIVEN else language
        return STTStream(
            stt=self,
            conn_options=conn_options,
            language=lang,
        )

    async def _resolve_urls(self) -> None:
        """arg -> token-provided endpoint -> env var -> default (folded in at use time)."""
        eps = await self._auth.aget_endpoints()
        self._api_url = resolve_endpoint(arg=self._api_url_arg, server=eps.get("asr_http"),
                                         env_var="SHUNYALABS_ASR_URL", default=_DEFAULT_API_URL).rstrip("/")
        self._ws_url = resolve_endpoint(arg=self._ws_url_arg, server=eps.get("asr_ws"),
                                        env_var="SHUNYALABS_ASR_WS_URL", default=_DEFAULT_WS_URL)

    async def _recognize_impl(
        self,
        buffer: utils.AudioBuffer,
        *,
        language: NotGivenOr[str] = NOT_GIVEN,
        conn_options: APIConnectOptions,
    ) -> SpeechEvent:
        """Batch transcription via the SDK's AsyncBatchASR."""
        frames = buffer if isinstance(buffer, list) else [buffer]
        pcm = b"".join(f.data.tobytes() for f in frames)
        sample_rate = frames[0].sample_rate if frames else 16000
        lang = self._language if language is NOT_GIVEN else language

        wav_buf = io.BytesIO()
        with wave.open(wav_buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)  # int16
            wf.setframerate(sample_rate)
            wf.writeframes(pcm)
        wav_buf.seek(0)
        wav_buf.name = "audio.wav"

        await self._resolve_urls()
        transport = AsyncHttpTransport(
            url=self._api_url,
            auth=self._auth,
        )
        batch = AsyncBatchASR(auth=self._auth, transport=transport)
        try:
            config = TranscriptionConfig(
                model="zero-indic",
                language_code=lang,
            )
            result = await batch.transcribe(audio=wav_buf, config=config)
        finally:
            await batch.close()

        audio_duration = result.audio_duration or 0.0
        return SpeechEvent(
            type=SpeechEventType.FINAL_TRANSCRIPT,
            alternatives=[
                SpeechData(
                    language=result.detected_language or lang,
                    text=result.text,
                    confidence=1.0,
                )
            ],
            recognition_usage=stt.RecognitionUsage(audio_duration=audio_duration),
        )


class STTStream(RecognizeStream):
    """Streaming recognition via Shunyalabs SDK's AsyncStreamingASR.

    Uses the SDK's WsTransport for WebSocket connection management,
    authentication, and protocol handling. The SDK's event-based API
    is mapped to LiveKit's channel-based SpeechEvent model.
    """

    def __init__(
        self,
        *,
        stt: STT,
        conn_options: APIConnectOptions,
        language: str = "auto",
    ) -> None:
        super().__init__(stt=stt, conn_options=conn_options, sample_rate=16000)
        self._stt = stt
        self._language = language
        # True between START_OF_SPEECH and END_OF_SPEECH. Kept on the stream, not in
        # _run, so a reconnect in the middle of a turn neither repeats the start nor
        # loses the end.
        self._in_speech = False

    def _start_of_speech(self) -> None:
        """Open the turn on the first evidence of speech, once per turn.

        Only LiveKit's ``turn_detection="stt"`` mode reads this event; with VAD turn
        detection it is ignored, so those sessions behave exactly as before.
        """
        if not self._in_speech:
            self._in_speech = True
            self._event_ch.send_nowait(SpeechEvent(type=SpeechEventType.START_OF_SPEECH))

    def _end_of_speech(self) -> None:
        if self._in_speech:
            self._in_speech = False
            self._event_ch.send_nowait(SpeechEvent(type=SpeechEventType.END_OF_SPEECH))

    async def _run(self) -> None:
        await self._stt._resolve_urls()
        streaming = AsyncStreamingASR(
            auth=self._stt._auth,
            ws_url=self._stt._ws_url,
            ws_config=WsConnectionConfig(
                open_timeout=10,
                ping_interval=20,
                ping_timeout=20,
            ),
        )

        config = _PluginStreamingConfig(
            client=_CLIENT_ID,
            language=self._language,
            sample_rate=16000,
            dtype="int16",
            endpoint_silence_ms=self._stt._endpoint_silence_ms,
            decode_every_ms=self._stt._decode_every_ms,
            vad=self._stt._vad,
            codeswitch=self._stt._codeswitch,
            model=self._stt._model,
            boost_phrases=self._stt._boost_phrases,
            session_summary=(True if self._stt._session_summary else None),
        )

        _t_open = time.perf_counter()
        _counts = {"partial": 0, "final": 0}
        _scope = {}

        def _ev(what: str, **kv) -> None:
            """log_timing: one event line with this machine's clock time to the millisecond. Never text."""
            if not self._stt._log_events:
                return
            try:
                # `conn` is bound only once the stream is open; before that there is no session id.
                sid = getattr(conn, "session_id", None) if _scope.get("conn") else None
                now = time.time()
                ts = time.strftime("%H:%M:%S", time.localtime(now)) + ".%03d" % int((now % 1) * 1000)
                extra = " ".join(f"{k}={v}" for k, v in kv.items() if v is not None)
                logger.info("shunyalabs STT event session=%s %s %s%s", sid or "?", ts, what,
                            (" " + extra) if extra else "")
            except Exception:  # noqa: BLE001 - a log line must never break the stream
                pass

        def _ev_msg(kind: str, msg) -> None:
            if kind in _counts:
                _counts[kind] += 1
                _counts["since_ue"] = _counts.get("since_ue", 0) + 1
            text = getattr(msg, "text", None) or ""
            _ev("server " + kind, seg=getattr(msg, "segment_id", None), chars=len(text),
                lang=getattr(msg, "language", None), confidence=getattr(msg, "confidence", None),
                audio_s=getattr(msg, "audio_duration_sec", None),
                end_of_utterance=(getattr(msg, "end_of_utterance", None) if kind == "final" else None))

        _ev("connecting", language=self._language, model=self._stt._model, codeswitch=self._stt._codeswitch,
            vad=self._stt._vad, endpoint_silence_ms=self._stt._endpoint_silence_ms)
        try:
            conn = await streaming.stream(config=config)
        except Exception as exc:
            _ev("connect failed", after_ms=round((time.perf_counter() - _t_open) * 1000), error=type(exc).__name__)
            raise
        _scope["conn"] = True
        _t_conn = time.perf_counter()
        _applied = getattr(conn, "effective_config", None) or {}
        _ev("connected", open_ms=round((_t_conn - _t_open) * 1000),
            applied=",".join(f"{k}:{_applied[k]}" for k in (
                "language", "sample_rate", "endpoint_silence_ms", "decode_every_ms", "vad", "codeswitch",
                "boost_phrases", "session_summary", "detect_language") if k in _applied) or None)

        def _timing_log(line: str) -> None:
            logger.info("shunyalabs STT timing session=%s: %s", getattr(conn, "session_id", None) or "?", line)

        ct = (_ClientTiming(bytes_per_s=32000, live_log=(_timing_log if self._stt._log_timing else None))
              if (self._stt._session_summary or self._stt._log_timing) else None)
        server_summary = []
        if ct is not None:
            ct.start_loop_probe()

        # The gateway clamps these and echoes the applied values; a silently
        # clamped latency setting otherwise gets diagnosed as "the ASR is slow".
        applied = conn.effective_config
        for _name, _requested in (
            ("endpoint_silence_ms", self._stt._endpoint_silence_ms),
            ("decode_every_ms", self._stt._decode_every_ms),
        ):
            _got = applied.get(_name)
            if _requested is not None and _got is not None and int(_got) != int(_requested):
                logger.warning(
                    "Shunyalabs STT: %s=%s was clamped to %s by the gateway.",
                    _name, _requested, _got,
                )

        try:
            # The handlers are coroutines on purpose. The core runs a plain function
            # handler in the default thread pool (run_in_executor), one job per message,
            # so a partial and the final 1 ms behind it could reach the event channel in
            # either order, and send_nowait() was called off the event loop, which the
            # channel does not allow. A coroutine handler is awaited on the loop, and
            # since none of them awaits anything, each runs to completion in the order
            # the gateway sent its message (pipecat's ordered dispatch, for LiveKit).
            @conn.on(StreamingMessageType.PARTIAL)
            async def on_partial(msg):
                _ev_msg("partial", msg)
                if msg.text:
                    # The first partial of a turn is the earliest speech evidence the
                    # gateway gives, so it opens the turn (as in the pipecat plugin).
                    self._start_of_speech()
                    self._event_ch.send_nowait(
                        SpeechEvent(
                            type=SpeechEventType.INTERIM_TRANSCRIPT,
                            alternatives=[SpeechData(
                                language=msg.language or self._language,
                                text=msg.text,
                            )],
                        )
                    )

            # NOTE: FINAL_SEGMENT is not handled. /v1/realtime never sends it --
            # it belonged to the older gateway.
            #
            # How a turn ends (one END_OF_SPEECH per START_OF_SPEECH):
            #
            #  - A final WITH text and end_of_utterance closes it, right after its
            #    transcript, so an agent never acts before it has the text.
            #  - Otherwise `utterance_end` closes it. The service sends that after
            #    every real endpoint, but NOT always after a final with text:
            #      * a final cut at the segment length cap (end_of_utterance false)
            #        that happens to land at the end of speech is followed only by
            #        utterance_end messages (measured live: a 4.5 s Hinglish clip,
            #        then utterance_end every ~0.7 s and no further final);
            #      * empty finals are suppressed by default (suppress_empty_finals),
            #        so a dropped unsure final (a cough, a click) or a filtered one
            #        leaves only the utterance_end.
            #    1.1.6 ignored utterance_end, so such a turn stayed open until the
            #    caller's NEXT utterance and the two were merged (1.1.5 sent no
            #    START_OF_SPEECH, and LiveKit committed the turn from the transcript).
            #  - utterance_end also repeats every ~0.7 s on a quiet line; with no
            #    turn open it does nothing, so silence produces no events.
            #
            # Ordering: the service sends `final` before its `utterance_end` on one
            # socket, and the handlers run on the loop in arrival order (1.1.5), so
            # utterance_end can no longer overtake the transcript.

            @conn.on(StreamingMessageType.FINAL_REFINED)
            async def on_final_refined(msg):
                _ev_msg("final_refined", msg)
                # Code-switch refinement of a segment already delivered as FINAL,
                # re-rendered in the correct scripts. Delivered as its own
                # transcript rather than dropped.
                if msg.text:
                    self._event_ch.send_nowait(
                        SpeechEvent(
                            type=SpeechEventType.FINAL_TRANSCRIPT,
                            alternatives=[SpeechData(
                                language=msg.language or self._language,
                                text=msg.text,
                                confidence=1.0,
                            )],
                        )
                    )

            @conn.on(StreamingMessageType.FINAL)
            async def on_final(msg):
                _ev_msg("final", msg)
                if not msg.text:
                    # Only reaches us with suppress_empty_finals off. No transcript
                    # and no usage (usage would tick once per ~0.7 s of quiet); it
                    # closes an open turn the same way utterance_end does.
                    if msg.end_of_utterance is not False:
                        self._end_of_speech()
                    return

                # A short answer ("Yes.", "Five.") can arrive as a final with no
                # partial before it, so a final with text opens the turn too.
                _t_final = time.perf_counter()
                self._start_of_speech()
                self._event_ch.send_nowait(
                    SpeechEvent(
                        type=SpeechEventType.FINAL_TRANSCRIPT,
                        alternatives=[SpeechData(
                            language=msg.language or self._language,
                            text=msg.text,
                            confidence=1.0,
                        )],
                    )
                )
                if ct is not None:
                    ct.final_handed_on(_t_final, getattr(msg, "segment_id", None))
                audio_dur = msg.audio_duration_sec or 0.0
                self._event_ch.send_nowait(
                    SpeechEvent(
                        type=SpeechEventType.RECOGNITION_USAGE,
                        recognition_usage=stt.RecognitionUsage(audio_duration=audio_dur),
                    )
                )
                # `end_of_utterance is not False` rather than `is True`: a gateway
                # that does not send the field at all should still close the turn,
                # since a final with text is the best endpoint signal available.
                if msg.end_of_utterance is not False:
                    self._end_of_speech()

            @conn.on(StreamingMessageType.UTTERANCE_END)
            async def on_utterance_end(msg):
                # Repeated through a long silence: log the one that closes a line, count the rest.
                if _counts.get("since_ue"):
                    _counts["since_ue"] = 0
                    _ev("server utterance_end", seg=getattr(msg, "segment_id", None))
                else:
                    _counts["idle_ue"] = _counts.get("idle_ue", 0) + 1
                # Closes a turn that no final with end_of_utterance closed (see above).
                self._end_of_speech()

            if ct is not None:
                @conn.on(StreamingMessageType.SESSION_SUMMARY)
                async def on_session_summary(msg):
                    server_summary.append(msg)      # logged after the stream ends, with this machine's checks
                    _ev("server session_summary", lines=len(getattr(msg, "lines", None) or []))

            # Send audio from LiveKit's input channel to the SDK connection
            async for data in self._input_ch:
                if isinstance(data, rtc.AudioFrame):
                    pcm = data.data.tobytes()
                    if ct is not None:
                        ct.audio_in(len(pcm))
                    await conn.send_audio(pcm)
                    if ct is not None:
                        ct.audio_sent(len(pcm))
                elif isinstance(data, self._FlushSentinel):
                    # `RecognizeStream.flush()` marks the end of a segment. It used to be dropped
                    # here, so the segment waited out the gateway's silence timer (endpoint_silence_ms).
                    # `commit` finalises it now and keeps the socket open for the next one.
                    await conn.commit()
                    _ev("commit sent", reason="flush")

            # Input exhausted — signal end of stream
            await conn.end()
            _ev("end sent")

        finally:
            await conn.close()
            _ev("disconnected", after_s=round(time.perf_counter() - _t_conn, 1), partials=_counts["partial"],
                finals=_counts["final"], idle_utterance_ends=_counts.get("idle_ue") or None)
            if ct is not None:
                ct.stop_loop_probe()
                if not self._stt._session_summary:
                    ct.result()         # the timing log only: logs the last partial second of audio sent
                elif server_summary or ct.t0 is not None:
                    try:
                        _srv = server_summary[-1] if server_summary else None
                        _lines = ((_srv.get("lines") if isinstance(_srv, dict) else getattr(_srv, "lines", None))
                                  if _srv is not None else None)
                        logger.info("shunyalabs STT session summary %s", _format_session_summary(
                            _srv, client=ct.result(lines=_lines),
                            session_id=getattr(conn, "session_id", None) or None))
                    except Exception as exc:  # noqa: BLE001 - a summary must never break teardown
                        logger.debug("shunyalabs STT: could not format the session summary: %s", exc)
