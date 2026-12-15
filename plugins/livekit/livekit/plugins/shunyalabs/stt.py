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
    ``boost_phrases`` (defined here too, so it works with a core that predates it)."""

    client: Optional[str] = None
    boost_phrases: Optional[str] = None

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
        vad: ``"silero"`` to opt into model-based endpointing. Worth it on noisy
            telephony audio, where energy thresholding can fail to register
            silence at all and natural endpointing then never fires.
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
        vad: Optional[str] = None,
        codeswitch: Optional[bool] = None,
        model: Optional[str] = None,
        boost_phrases: Optional[Union[Sequence[str], str]] = None,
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
        self._codeswitch = codeswitch
        self._model = model
        # Normalised (and checked) now, so a wrong type fails when the STT is built, not mid-call.
        self._boost_phrases = _normalize_boost_phrases(boost_phrases)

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
        )

        conn = await streaming.stream(config=config)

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
                if not msg.text:
                    # Only reaches us with suppress_empty_finals off. No transcript
                    # and no usage (usage would tick once per ~0.7 s of quiet); it
                    # closes an open turn the same way utterance_end does.
                    if msg.end_of_utterance is not False:
                        self._end_of_speech()
                    return

                # A short answer ("Yes.", "Five.") can arrive as a final with no
                # partial before it, so a final with text opens the turn too.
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
                # Closes a turn that no final with end_of_utterance closed (see above).
                self._end_of_speech()

            # Send audio from LiveKit's input channel to the SDK connection
            async for data in self._input_ch:
                if isinstance(data, rtc.AudioFrame):
                    pcm = data.data.tobytes()
                    await conn.send_audio(pcm)
                elif isinstance(data, self._FlushSentinel):
                    # `RecognizeStream.flush()` marks the end of a segment. It used to be dropped
                    # here, so the segment waited out the gateway's silence timer (endpoint_silence_ms).
                    # `commit` finalises it now and keeps the socket open for the next one.
                    await conn.commit()

            # Input exhausted — signal end of stream
            await conn.end()

        finally:
            await conn.close()
