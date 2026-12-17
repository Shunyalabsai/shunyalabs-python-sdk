"""Shunyalabs TTS service for Pipecat (v2 real-time gateway).

Streams synthesised speech over a single persistent WebSocket to the Shunya
Labs real-time TTS service (``ttsv2``). The handshake mints a short-lived
access token from your API key (never the raw key) and sends a JSON init frame
``{voice, language, model}``; the service replies ``{"type": "ready",
"sample_rate": ...}`` and the session is reused for every turn.

Per turn, each sentence is sent as ``{"type": "text", ...}`` followed by
``{"type": "flush"}`` so it starts speaking immediately (low first-audio
latency); the service answers with ``{"type": "speaking"}``, binary PCM
(24 kHz, 16-bit mono), and ``{"type": "done"}``. Audio is re-chunked into
fixed 40 ms frames emitted at wall-clock rate to prevent WebRTC encoder
starvation. The last ``lookahead_ms`` of each sentence is released early, so the
next sentence is synthesised while this one plays and follows it without a gap.
On barge-in the session sends ``cancel`` so no stale audio leaks into the
next turn, and the real-time service answers WebSocket pings so ``ping_interval``
keeps the socket alive on idle with no application-level keepalive.

Install::

    pip install pipecat-shunyalabsai

Usage::

    from pipecat_shunyalabs import ShunyalabsTTSService

    tts = ShunyalabsTTSService(
        api_key=os.environ["SHUNYALABS_API_KEY"],
        voice="Nisha",
        language="en",
    )
"""

from __future__ import annotations

import asyncio
import inspect
import os
import time
from typing import AsyncGenerator, Optional

from loguru import logger

from pipecat.frames.frames import (
    CancelFrame,
    EndFrame,
    ErrorFrame,
    Frame,
    InterruptionFrame,
    LLMFullResponseStartFrame,
    StartFrame,
    TTSAudioRawFrame,
    TTSStartedFrame,
    TTSStoppedFrame,
)
from pipecat.processors.frame_processor import FrameDirection
from pipecat.services.tts_service import TTSService

try:
    from pipecat.services.settings import TTSSettings as _TTSSettings
except ImportError:
    _TTSSettings = None

# pipecat 0.0.100 and later: a sentence aggregator yields Aggregation objects from an async
# generator. The kind of aggregation is TextType from 1.x, AggregationType before that.
try:
    from pipecat.utils.text.base_text_aggregator import Aggregation as _Aggregation
    try:
        from pipecat.utils.text.base_text_aggregator import TextType as _TextType
    except ImportError:
        from pipecat.utils.text.base_text_aggregator import AggregationType as _TextType
except ImportError:
    _Aggregation = _TextType = None

from shunyalabs._core._auth import TokenAuth, resolve_endpoint
from shunyalabs._core._exceptions import SynthesisError
from shunyalabs._core._models import WsConnectionConfig
from shunyalabs._core._ws_transport import WsTransport

from . import _CLIENT_ID


_DEFAULT_WS_URL = "wss://ttsv2.shunyalabs.ai/v1/realtime"
_CHUNK_PAYLOAD_TIMEOUT_S = 5.0

BYTES_PER_SAMPLE = 2
CHANNELS = 1
FRAME_MS = 40

# 8 × 40 ms = 320 ms pre-buffer, applied whenever playback starts from silence: a
# new session, after a barge-in, and (since 1.1.8) whenever playback has run dry.
# The service sends 200 ms PCM chunks, a whole sentence in one burst (measured on
# the ttsv2 box 2026-11-12, 18 turns: first chunk 210-320 ms after flush, every
# later chunk of the sentence within 7 ms). So the value only picks WHICH chunk
# playback starts on: anything up to 200 ms starts on the first, 240-400 ms on the
# second. Replayed with a 95 ms India-Singapore RTT, TCP slow start after idle and
# jitter, starting on the first chunk underran whenever a packet of the second
# chunk was lost (by about 0.2 s when recovery takes a retransmit timeout);
# starting on the second never underran. Going below 240 ms saves at most one
# round trip and costs that safety margin, so the default stays at 320 ms.
#
# Transports without an encoder -- a raw telephony WebSocket, where the carrier
# holds its own playback buffer -- may run lower: pass `min_buffer_frames=3`
# (120 ms). Both this and `frame_ms` are constructor args.
MIN_BUFFER_FRAMES = 8

# How much of the end of each utterance is released ahead of real time once the
# whole utterance has arrived. run_tts then returns early, pipecat hands over the
# next sentence, and the service synthesises it while this one is still playing.
# It must cover the next sentence's first audio: 0.21-0.31 s at the service
# (measured 2026-11-12, 26 sentences) plus the network round trip (~0.1 s from
# India). Replayed through this code with a 95 ms round trip, jitter and 5%
# chunk loss, the silence between sentences was 0 ms at 800 (max 0), 600 (max
# 49) and 400 (max 249), and 29 ms at 300 (max 349); 800 leaves room for a
# slower service. Downstream holds at most this much audio, and pipecat clears
# it on an interruption.
LOOKAHEAD_MS = 800

# How long to wait for the server's `cancelled` acknowledgement on barge-in
# before giving up and dropping the socket instead.
_CANCEL_ACK_TIMEOUT_S = 1.0

_SUPPORTS_CONTEXT = (
    "context_id" in inspect.signature(TTSStartedFrame.__init__).parameters
)

# A sentence this short (at most _SHORT_WORDS words and _SHORT_CHARS characters) is
# spoken together with the next sentence of the reply instead of on its own. The TTS
# model pads the length of anything under about 2 s and sometimes fills the padding
# with a laugh or garbled sound, so a one or two word sentence such as "Sure!" or
# "యువర్ వెల్కమ్!" can come out wrong when it is synthesised alone (measured on the
# service 2026-11-17: Telugu "అవును" alone was bad in 3-5 of 16 renders whatever the
# length budget or punctuation; joined to the next sentence it is a normal-length
# piece). A short sentence that ends the reply is still spoken, at the end.
_SHORT_WORDS = 3
_SHORT_CHARS = 20


def _is_short(text: str) -> bool:
    text = (text or "").strip()
    return bool(text) and len(text.split()) <= _SHORT_WORDS and len(text) <= _SHORT_CHARS


def _has_markup(text: str) -> bool:
    # SSML from an LLM is often cut into pieces that do not parse on their own ("<speak> Great!").
    # The service can refuse such a piece, and a plain sentence joined to it would go unspoken too,
    # so text with markup is never part of a join.
    return "<" in (text or "")


class _JoinShortSentences:
    """Pipecat's sentence aggregator, except that a very short sentence waits for the next one.

    Wraps the aggregator pipecat built (pipecat calls aggregate, flush,
    handle_interruption, reset, language and set_language on it); anything else
    is passed straight through. Only plain sentences are joined: any other kind of
    aggregation (a tag or pattern), or text with markup, releases a held sentence
    first, in order.
    """

    def __init__(self, inner):
        self._inner = inner
        self._held = ""

    def __getattr__(self, name):
        return getattr(self._inner, name)

    @property
    def text(self):
        inner = self._inner.text
        if not self._held:
            return inner
        rest = (getattr(inner, "text", "") or "").strip()
        return _Aggregation(text=f"{self._held} {rest}".strip(), type=_TextType.SENTENCE)

    async def aggregate(self, text: str):
        async for agg in self._inner.aggregate(text):
            if self._held and (agg.type != _TextType.SENTENCE or _has_markup(agg.text)):
                held, self._held = self._held, ""
                yield _Aggregation(text=held, type=_TextType.SENTENCE)
            if agg.type != _TextType.SENTENCE or _has_markup(agg.text):
                yield agg
                continue
            if not self._held:
                if _is_short(agg.text):
                    self._held = agg.text.strip()
                    continue
                yield agg
                continue
            joined = f"{self._held} {agg.text.strip()}"
            self._held = ""
            if _is_short(joined):
                self._held = joined
                continue
            yield _Aggregation(text=joined, type=_TextType.SENTENCE)
        buffered = self._inner.text
        if self._held and _has_markup(str(getattr(buffered, "text", buffered) or "")):
            # Markup has started in the next sentence: speak the held one now, on its own.
            held, self._held = self._held, ""
            yield _Aggregation(text=held, type=_TextType.SENTENCE)

    async def flush(self):
        rest = await self._inner.flush()
        held, self._held = self._held, ""
        if not held:
            return rest
        rest_text = (getattr(rest, "text", "") or "").strip() if rest is not None else ""
        return _Aggregation(text=f"{held} {rest_text}".strip(), type=_TextType.SENTENCE)

    async def handle_interruption(self):
        self._held = ""
        await self._inner.handle_interruption()

    async def reset(self):
        self._held = ""
        await self._inner.reset()


class ShunyalabsTTSService(TTSService):
    """Pipecat TTS service backed by the Shunyalabs ``/v1/realtime`` gateway.

    Holds one persistent WebSocket across turns, paces audio out at ~realtime,
    and recovers from barge-in without reconnecting.

    **Latency knobs, in the order they are worth reaching for:**

    ``min_buffer_frames``
        Frames to accumulate before audio starts from silence: the first turn,
        after a barge-in, and whenever playback has run dry. Defaults to 8
        (320 ms at the default ``frame_ms``), sized for WebRTC
        transports where an encoder starves audibly. A telephony WebSocket has no
        encoder and the carrier buffers for you, so 3 (120 ms) is usually safe
        there -- but measure, because an underrun is audible too.

    ``clause_first``
        Release the first piece on a clause boundary instead of waiting for the
        opening sentence to terminate. Cuts first-audio noticeably on long
        replies and does nothing for short ones. Off by default: splitting a
        sentence means synthesising it in two pieces, which can be audible at the
        join, so it is your call rather than ours.

    ``quality``
        ``"low"`` | ``"medium"`` | ``"high"``. ``"low"`` roughly halves the
        diffusion work and is the single biggest lever on first-audio -- but it
        drops a word in a measurable fraction of short clips, so it does not
        belong anywhere a number, date or reference code is being read out.
        Sensible for throwaway acknowledgements, not for content.

        Note this is a **session** setting, not per utterance: the gateway reads
        it from the init frame. Mixing qualities in one call means two service
        instances, one per quality.

    Args:
        api_key: Shunyalabs API key. Falls back to ``SHUNYALABS_API_KEY``.
        url: WebSocket endpoint URL.
        model: TTS model (default ``"zero-indic"``).
        voice: Voice name (default ``"Rajesh"``).
        style: Optional style tag, prepended to each utterance's text.
        language: Language code (default ``"en"``).
        sample_rate: Overridden by whatever the server reports in ``ready``.
        output_format: Accepted for API compatibility; inert on the realtime path.
        speed: Speaking rate for the session; 1.0 is natural pace, above 1.0 is
            faster. Sent in the init frame when not 1.0, so it applies for the
            life of the socket (like ``quality``). The service clamps it to the
            same range as the batch API and keeps the pitch. A service without
            speed support ignores the field and speaks at natural pace.
        quality: See above. ``None`` takes the server default (medium).
        clause_first: See above. ``None`` takes the server default (off).
        min_buffer_frames: See above.
        frame_ms: Size of each emitted audio frame, in ms (default 40).
        lookahead_ms: How much of the end of each utterance is released ahead
            of real time once it has fully arrived (default 800). ``run_tts``
            then returns, pipecat hands over the next sentence, and its audio
            is ready when this one ends. It must cover the next sentence's
            first audio plus the network round trip; 0 turns it off (each
            sentence then waits for the previous one to finish playing).
        join_short_sentences: Speak a sentence of one to three words ("Sure!",
            "You're welcome!") together with the next sentence of the reply
            instead of on its own (default True). Synthesised alone, such a
            sentence sometimes comes out as a laugh or garbled sound. The cost is
            that a short opening sentence starts playing once the sentence after
            it has arrived. A short sentence that ends the reply is still spoken.
            Needs pipecat 0.0.100 or later; with older pipecat, or with token
            aggregation, sentences are spoken as before.
        **kwargs: Forwarded to ``TTSService.__init__``. ``base_url`` is not a
            parameter of this service: it is ignored with a warning, and the
            endpoint comes from ``url`` (see above).
    """

    # The caller interrupted and no new reply has started yet; a class default, as below.
    _interrupted = False
    # Bumped on barge-in and close; a class default so it exists however the instance was made.
    _pace_epoch: int = 0

    def __init__(
        self,
        *,
        api_key: Optional[str] = None,
        url: Optional[str] = None,
        model: str = "zero-indic",
        voice: str = "Rajesh",
        style: Optional[str] = None,
        language: str = "en",
        sample_rate: Optional[int] = None,
        output_format: str = "pcm",
        speed: float = 1.0,
        quality: Optional[str] = None,
        clause_first: Optional[bool] = None,
        min_buffer_frames: int = MIN_BUFFER_FRAMES,
        frame_ms: int = FRAME_MS,
        lookahead_ms: int = LOOKAHEAD_MS,
        join_short_sentences: bool = True,
        **kwargs,
    ) -> None:
        # `base_url` (the batch REST base, e.g. "https://ttsv2.shunyalabs.ai/v1") is
        # passed by some callers but means nothing here. Take it out of kwargs so it is
        # never handed to pipecat, and say so below instead of dropping it silently.
        base_url = kwargs.pop("base_url", None)
        if _TTSSettings is not None:
            kwargs.setdefault(
                "settings", _TTSSettings(model=model, voice=voice, language=language)
            )
        super().__init__(sample_rate=sample_rate, **kwargs)

        self._api_key = api_key or os.environ.get("SHUNYALABS_API_KEY", "")
        if not self._api_key:
            raise ValueError("Missing SHUNYALABS_API_KEY")

        # explicit arg -> env var -> built-in default; the token-provided endpoint
        # (if the service returns one) is folded in at connect time.
        self._url_arg = url
        self._ws_url = resolve_endpoint(arg=url, server=None,
                                        env_var="SHUNYALABS_TTS_WS_URL", default=_DEFAULT_WS_URL)
        if base_url is not None:
            logger.warning(
                f"ShunyalabsTTSService: base_url={base_url!r} is not used; the stream "
                f"connects to {self._ws_url}. Pass url= to choose the endpoint."
            )
        self._model = model
        self._voice = voice
        self._style = style
        self._language = language
        self._output_format = output_format
        self._speed = 1.0 if speed is None else float(speed)
        self._quality = quality
        self._clause_first = clause_first
        self._min_buffer_frames = int(min_buffer_frames)
        self._frame_ms = int(frame_ms)
        self._lookahead_ms = max(0, int(lookahead_ms))
        self._join_short = bool(join_short_sentences)
        self._install_short_sentence_join()

        # ASR/TTS v2 services accept only a minted short-lived JWT, never the raw
        # key. TokenAuth mints and refreshes it transparently.
        self._auth = TokenAuth(self._api_key)
        self._transport: Optional[WsTransport] = None
        self._transport_lock = asyncio.Lock()
        self._session_ready = False   # init frame sent + "ready" received for the current transport
        # Set once the pipeline has ended (EndFrame handled, CancelFrame, or teardown): from then
        # on no socket is opened, so nothing can outlive the call. Cleared by the next StartFrame.
        self._ended = False

        # Pacing state persists across run_tts so a sentence that arrives while the
        # previous one is still playing continues it without a gap. `_pace_next_time`
        # is when everything released so far finishes playing; the pre-buffer is paid
        # again only once playback has run dry. Reset on barge-in and on close, which
        # also bump `_pace_epoch` so an utterance in progress stops speaking.
        self._pace_buffer: bytearray = bytearray()
        self._pace_next_time: Optional[float] = None
        self._pace_started: bool = False

    def _install_short_sentence_join(self) -> None:
        """Wrap pipecat's sentence aggregator so a very short sentence waits for the next one."""
        agg = getattr(self, "_text_aggregator", None)
        if not getattr(self, "_join_short", False) or agg is None or isinstance(agg, _JoinShortSentences):
            return
        if _Aggregation is None or not inspect.isasyncgenfunction(getattr(type(agg), "aggregate", None)):
            return  # older pipecat aggregates differently: sentences are spoken as before
        mode = getattr(agg, "aggregation_type", None)            # pipecat 1.x
        if mode is None:                                         # 0.0.100-0.0.10x
            if getattr(self, "_aggregate_sentences", True) is False:
                return
        elif mode != _TextType.SENTENCE:
            return  # token aggregation: nothing is cut into sentences here
        self._text_aggregator = _JoinShortSentences(agg)

    async def setup(self, setup):
        # pipecat may swap in its own aggregator here (expressive conversation). Hand it the
        # aggregator it built, then wrap whatever it ends up with.
        if isinstance(getattr(self, "_text_aggregator", None), _JoinShortSentences):
            self._text_aggregator = self._text_aggregator._inner
        await super().setup(setup)
        self._install_short_sentence_join()

    def _frame_bytes(self) -> int:
        return int(self.sample_rate * (self._frame_ms / 1000) * BYTES_PER_SAMPLE * CHANNELS)

    def _format_text(self, text: str) -> str:
        return f"{self._style} {text}" if self._style else text

    async def _open_transport(self) -> WsTransport:
        # arg -> token-provided endpoint -> env var -> default (re-resolved each
        # connect so a control-plane endpoint change is picked up with no release).
        self._ws_url = resolve_endpoint(
            arg=self._url_arg, server=(await self._auth.aget_endpoints()).get("tts_ws"),
            env_var="SHUNYALABS_TTS_WS_URL", default=_DEFAULT_WS_URL)
        transport = WsTransport(
            url=self._ws_url,
            auth=self._auth,
            conn_config=WsConnectionConfig(
                open_timeout=10,
                ping_interval=20,
                ping_timeout=20,
            ),
            sdk_component="tts",
        )
        await transport.connect(ws_headers={"User-Agent": _CLIENT_ID})
        return transport

    async def _ensure_transport(self) -> WsTransport:
        if self._transport is not None and not self._transport._closed and self._session_ready:
            return self._transport
        if self._ended:
            raise SynthesisError("the pipeline has ended; not opening a new session")
        if self._transport is not None:
            # A socket whose handshake never finished. It used to be replaced without being
            # closed, which left it open on the server.
            await self._close_transport()

        t0 = time.monotonic()
        self._transport = await self._open_transport()
        # /v1/realtime handshake: the FIRST frame is a JSON init object; the server replies with
        # {"type":"ready","sample_rate":...}. The session then stays open for many text/flush turns.
        init = {"voice": self._voice, "language": self._language, "model": self._model,
                "client": _CLIENT_ID}
        # These are session-level on the service, so they go in the init frame and
        # apply for the life of the socket. Omitted when unset so the server's own
        # defaults apply. A server that does not know a field ignores it.
        if self._speed != 1.0:
            init["speed"] = self._speed
        if self._quality is not None:
            init["quality"] = self._quality
        if self._clause_first is not None:
            init["clause_first"] = self._clause_first
        try:
            await self._transport.send_message(init)
            ready = await asyncio.wait_for(self._transport.receive_message(), timeout=15.0)
            if not isinstance(ready, dict) or ready.get("type") != "ready":
                if isinstance(ready, dict) and ready.get("type") == "error":
                    raise SynthesisError(ready.get("error"))
                raise SynthesisError(f"expected 'ready', got {ready}")
        except BaseException:
            await self._close_transport()
            raise
        rate = ready.get("sample_rate")
        if rate:
            self._sample_rate = rate
        self._session_ready = True
        logger.info(
            f"WS opened + ready in {(time.monotonic() - t0) * 1000:.0f}ms (rate={self.sample_rate})"
        )
        return self._transport

    async def _close_transport(self) -> None:
        if self._transport:
            try:
                # Orderly close: the bare-string "end" frame tells the server to finish and close.
                if self._session_ready and self._transport.is_connected:
                    await self._transport.send_message("end")
            except Exception:
                pass
            try:
                await self._transport.close()
            except Exception:
                pass
            self._transport = None
        self._session_ready = False
        self._pace_buffer = bytearray()
        self._pace_next_time = None
        self._pace_started = False
        self._pace_epoch += 1

    def _build_audio_frame(
        self, audio: bytes, context_id: Optional[str]
    ) -> TTSAudioRawFrame:
        kwargs = dict(audio=audio, sample_rate=self.sample_rate, num_channels=CHANNELS)
        if _SUPPORTS_CONTEXT:
            kwargs["context_id"] = context_id
        return TTSAudioRawFrame(**kwargs)

    async def start(self, frame: StartFrame):
        self._ended = False
        await super().start(frame)
        try:
            await self._ensure_transport()
        except Exception:
            pass

    # The socket is closed on every way a call can end, and only then; within a call it stays
    # open. 1.1.10 closed it in stop(), but pipecat (1.x) calls stop() BEFORE it speaks the text
    # still in its sentence aggregator for that EndFrame, so that text opened a second socket
    # that nothing closed. It is now closed once the EndFrame has been fully handled, and again
    # on CancelFrame and at teardown (cleanup), which pipecat runs even when a CancelFrame never
    # reached this service.
    async def process_frame(self, frame: Frame, direction: FrameDirection):
        if isinstance(frame, LLMFullResponseStartFrame) and self._interrupted:
            # A bot can pass on a few more words of the reply the caller has just stopped. They arrive after
            # the interruption has cleared the aggregator, and were spoken in front of the next reply
            # ("ठीक है, आपकायह प्लान..."). A new reply starts here, so whatever is still held is old.
            self._interrupted = False
            aggregator = getattr(self, "_text_aggregator", None)
            if aggregator is not None:
                await aggregator.handle_interruption()
        try:
            await super().process_frame(frame, direction)
        finally:
            if isinstance(frame, EndFrame):
                await self._end_session()

    async def cancel(self, frame: CancelFrame):
        await self._end_session()
        await super().cancel(frame)

    async def cleanup(self):
        try:
            await super().cleanup()
        finally:
            await self._end_session()

    async def _end_session(self) -> None:
        self._ended = True
        await self._close_transport()

    async def _resync_after_error(self, transport: WsTransport) -> None:
        """Leave the socket with nothing of a failed utterance still to come.

        A rejected sentence gets an ``error`` and no ``done``; other failures send an ``error``
        and then the ``done``. Either way ``cancel`` and its ``cancelled`` acknowledgement
        (as on barge-in) leave the session clean for the next sentence. If the acknowledgement
        does not come in time the socket is dropped, and the next sentence reconnects.
        """
        try:
            await transport.send_message({"type": "cancel"})
            deadline = time.monotonic() + _CANCEL_ACK_TIMEOUT_S
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise asyncio.TimeoutError
                msg = await asyncio.wait_for(transport.receive_message(), timeout=remaining)
                if isinstance(msg, dict) and msg.get("type") == "cancelled":
                    return
        except Exception:  # noqa: BLE001 - any doubt about socket state -> rebuild
            await self._close_transport()

    async def _handle_interruption(self, frame: InterruptionFrame, direction: FrameDirection):
        """Barge-in: discard the interrupted synthesis but keep the session.

        An interruption cancels the in-flight ``run_tts`` generator mid-stream,
        leaving unread binary and ``done`` frames buffered on the shared socket.
        Reusing it blindly would desync the next turn -- it would read the stale
        ``done`` and stop early.

        Previously this dropped the socket, which is always correct but costs a
        full reconnect: TCP+TLS, a fresh ``ready`` handshake, and re-paying the
        pre-buffer on the next turn. On a barge-in-heavy call that is the most
        expensive thing the service does, and it lands exactly when the user is
        waiting to be answered.

        The protocol already has the right primitive: ``{"type": "cancel"}``
        discards buffered text and in-flight audio, and the server acknowledges
        with ``cancelled`` after bumping its generation counter -- so anything
        from the interrupted turn is suppressed at the source rather than left
        for us to untangle. Draining up to that ack leaves the socket clean and
        reusable.

        Falls back to the old drop-the-socket behaviour whenever the fast path
        cannot be taken safely -- notably if ``run_tts`` still holds the
        transport lock, since two concurrent readers on one socket would be worse
        than a reconnect.
        """
        self._interrupted = True
        await super()._handle_interruption(frame, direction)
        await self.discard_current_turn()

    async def discard_current_turn(self) -> None:
        """Throw away the in-flight utterance, keeping the session if possible.

        Called on barge-in. Public because the same operation is useful directly:
        a caller that detects an interruption before pipecat does (its own VAD on
        the inbound leg, say) can stop the bot talking without waiting for the
        frame to propagate.

        Never raises -- any uncertainty about socket state ends in a clean
        reconnect instead.
        """
        # STOP SPEAKING FIRST, before anything here can block.
        #
        # This is the signal that reaches a `run_tts` which is mid-utterance,
        # and it has to be sent without waiting for a lock that `run_tts`
        # itself is holding. It used to sit at the END of this function,
        # behind the acquire below, and that ordering cost ten seconds of
        # silence on a live call:
        #
        #   * `run_tts` holds `_transport_lock` for the whole generator, and
        #     the generator PACES its audio in real time -- a 7.75s utterance
        #     holds the lock for 7.75s.
        #   * the acquire below therefore timed out, this function closed the
        #     transport and RETURNED EARLY, never reaching the reset.
        #   * the pacing loop's bail-out tests `_pace_next_time is None`,
        #     which nothing had set, so it kept pacing and kept the lock.
        #   * the next turn blocked on that lock until the interrupted
        #     utterance would have finished speaking.
        #
        # Measured on the live agent: of 15 turns slower than two seconds, 14
        # were within twenty seconds of a barge-in; the worst waited 12.1s and
        # then produced 11ms of audio.
        #
        # Written without the lock deliberately. These three fields are set
        # here and only READ by the pacing loop, which uses them to decide
        # whether to stop -- so an unsynchronised write is not a race, it is
        # the whole mechanism.
        self._pace_buffer = bytearray()
        self._pace_next_time = None
        self._pace_started = False
        self._pace_epoch += 1

        transport = self._transport
        if transport is None or not self._session_ready:
            await self._close_transport()
            return

        # Do not read from the socket while run_tts may still be reading it.
        try:
            await asyncio.wait_for(
                self._transport_lock.acquire(), timeout=_CANCEL_ACK_TIMEOUT_S
            )
        except Exception:  # noqa: BLE001 - includes the acquire timeout
            await self._close_transport()
            return

        try:
            await transport.send_message({"type": "cancel"})
            deadline = time.monotonic() + _CANCEL_ACK_TIMEOUT_S
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise asyncio.TimeoutError
                msg = await asyncio.wait_for(
                    transport.receive_message(), timeout=remaining
                )
                # Everything still arriving belongs to the interrupted turn:
                # trailing PCM, and its `speaking`/`done`. Drop it all.
                if isinstance(msg, dict) and msg.get("type") == "cancelled":
                    break
        except Exception:  # noqa: BLE001 - any doubt about socket state -> rebuild
            self._transport_lock.release()
            await self._close_transport()
            return

        # Session is clean and stays open. Pacing was already reset at the top
        # of this function -- see the note there for why it cannot wait until
        # here -- and the fields are left alone now so that a `run_tts` which
        # started again while we were draining is not clobbered.
        #
        # So the next turn re-pays the pre-buffer but NOT the reconnect. That is
        # the expensive half: a TCP+TLS dial plus a fresh `ready` handshake to a
        # remote endpoint, all of it while the caller waits. Pair this with a
        # lower `min_buffer_frames` on transports that do not need 320 ms and
        # barge-in recovery costs almost nothing.
        self._transport_lock.release()

    async def run_tts(
        self, text: str, context_id: Optional[str] = None
    ) -> AsyncGenerator[Frame, None]:
        yield (
            TTSStartedFrame(context_id=context_id)
            if _SUPPORTS_CONTEXT
            else TTSStartedFrame()
        )

        # Nothing here raises to pipecat. pipecat speaks a sentence from inside its loop over the
        # characters of the LLM token that completed it, and an exception out of run_tts ends that
        # loop: the rest of the token was lost, so the NEXT sentence lost its first letters ("Is
        # this a good time" was sent as "Igood time" after a rejected sentence, live on 3 Dec). A
        # failure now ends this utterance only: a non-fatal ErrorFrame says so and the turn goes on.
        failure: Optional[str] = None
        async with self._transport_lock:
            epoch: Optional[int] = None
            try:
                # Speak this text now: append it, then flush. `flush` speaks the buffer and returns
                # a `done`, leaving the session open for the next turn. Style tags ride inline in
                # the text. A persistent socket can be closed server-side (idle/token expiry); the
                # client-side `_closed` flag would not reflect that, so the first send is the
                # earliest place we learn the session is dead — rebuild once and retry so a dropped
                # session is recovered transparently rather than surfacing mid-conversation.
                async def _send_turn():
                    t = await self._ensure_transport()
                    await t.send_message({"type": "text", "text": self._format_text(text)})
                    await t.send_message({"type": "flush"})
                    return t

                try:
                    transport = await _send_turn()
                except Exception:  # noqa: BLE001
                    await self._close_transport()
                    transport = await _send_turn()

                # A barge-in bumps the epoch (see discard_current_turn): from then on nothing more
                # of this utterance is spoken.
                epoch = self._pace_epoch
                async for frame in self._receive_utterance(transport, epoch, context_id):
                    if isinstance(frame, str):
                        failure = frame       # the service's error for this utterance
                    else:
                        yield frame
                if failure is not None and self._pace_epoch == epoch:
                    await self._resync_after_error(transport)
            except Exception as exc:  # noqa: BLE001 - see above: never raise to pipecat
                # A barge-in or the end of the call closes the socket under us: not a failure.
                if not self._ended and (epoch is None or self._pace_epoch == epoch):
                    failure = f"{type(exc).__name__}: {exc}"
                await self._close_transport()

        if failure is not None:
            logger.warning(f"{self}: sentence not spoken ({failure}): [{text[:200]}]")
            yield ErrorFrame(error=f"Shunyalabs TTS did not speak a sentence: {failure}")

        yield (
            TTSStoppedFrame(context_id=context_id)
            if _SUPPORTS_CONTEXT
            else TTSStoppedFrame()
        )

    async def _receive_utterance(
        self, transport: WsTransport, epoch: int, context_id: Optional[str]
    ) -> AsyncGenerator:
        """Pace out one utterance's audio until its ``done`` (or an ``error``) has arrived.

        Yields audio frames, and the service's error text (a ``str``) if it sends one: a sentence
        the service rejects gets an ``error`` and never a ``done``, so the error ends the
        utterance. Audio that arrived before it is still played.
        """
        lookahead_s = self._lookahead_ms / 1000
        frame_s = self._frame_ms / 1000
        completed = False
        error: Optional[str] = None

        def _take(msg) -> bool:
            """Buffer audio / note the end of the utterance. True once `done` or `error` has arrived."""
            nonlocal error
            if isinstance(msg, (bytes, bytearray)):
                self._pace_buffer.extend(msg)
                return False
            if not isinstance(msg, dict):
                return False
            kind = msg.get("type")
            if kind == "speaking":
                reported_rate = msg.get("sample_rate")
                if reported_rate and reported_rate != self.sample_rate:
                    self._sample_rate = reported_rate
            elif kind == "done":
                return True
            elif kind == "error":
                error = str(msg.get("code") or "error") + ": " + str(msg.get("error") or "")
                return True
            return False

        while self._pace_epoch == epoch:
            frame_bytes = self._frame_bytes()
            buf = self._pace_buffer
            now = time.monotonic()
            if self._pace_started and self._pace_next_time is None:
                self._pace_next_time = now

            # Start once the pre-buffer is in. This runs at the start of a session, after a
            # barge-in, and whenever playback has run dry (below), so a turn that starts from
            # silence always has the pre-buffer's margin against a late second chunk. An
            # utterance shorter than the pre-buffer starts once it is complete.
            if not self._pace_started and (
                len(buf) >= frame_bytes * self._min_buffer_frames or (completed and buf)
            ):
                self._pace_started = True
                self._pace_next_time = now

            if self._pace_started and buf and (completed or len(buf) >= frame_bytes):
                # When this utterance's audio would finish playing if paced out from here.
                end_time = self._pace_next_time + len(buf) / (frame_bytes / frame_s)
                if completed and (now >= end_time - lookahead_s or len(buf) < frame_bytes):
                    # The whole utterance is in and its end is within the lookahead (or only
                    # a part-frame is left): release the rest now and return, so pipecat
                    # hands over the next sentence and
                    # the service synthesises it while this one is still playing. The pacing
                    # clock moves to the end of this audio, and the next utterance continues
                    # from there without a gap. Downstream holds at most `lookahead_ms`.
                    while buf and self._pace_epoch == epoch:
                        chunk = bytes(buf[:frame_bytes])
                        del buf[:frame_bytes]
                        yield self._build_audio_frame(chunk, context_id)
                    if self._pace_epoch == epoch:
                        self._pace_next_time = end_time
                    break

                if len(buf) >= frame_bytes:
                    due = self._pace_next_time
                    if completed:
                        due = min(due, end_time - lookahead_s)
                    if due > now:
                        # Not due yet. Keep reading meanwhile, so `done` is seen as soon
                        # as it arrives rather than after this audio has been paced out.
                        # Waits are at most one frame, so a barge-in is noticed as fast
                        # as before (the next sentence can be up to the lookahead away).
                        wait = min(due - now, frame_s)
                        if completed:
                            await asyncio.sleep(wait)
                        else:
                            try:
                                msg = await asyncio.wait_for(
                                    transport.receive_message(), timeout=wait
                                )
                            except asyncio.TimeoutError:
                                pass
                            else:
                                completed = _take(msg)
                        continue
                    # Due. Only when a whole frame late does the clock restart from now rather than
                    # bursting: resetting on any lateness added each sleep's ~1 ms overshoot to every
                    # frame, so audio went out every ~41 ms instead of 40 (measured from a laptop).
                    if self._pace_next_time < now - frame_s:
                        self._pace_next_time = now
                    chunk = bytes(buf[:frame_bytes])
                    del buf[:frame_bytes]
                    yield self._build_audio_frame(chunk, context_id)
                    # The yield hands control to pipecat; a barge-in there resets the clock.
                    if self._pace_next_time is not None:
                        self._pace_next_time += frame_s
                    continue

            if completed:
                # Nothing buffered and nothing more coming.
                break

            # Need more audio. (websockets' recv is safe to cancel: a timed-out wait
            # loses no message.)
            had_frame = len(buf) >= frame_bytes
            try:
                msg = await asyncio.wait_for(transport.receive_message(), timeout=frame_s)
            except asyncio.TimeoutError:
                continue
            if self._pace_epoch != epoch:
                break
            completed = _take(msg)
            # Ran dry: everything already released has finished playing and there was no
            # whole frame left to send. Pay the pre-buffer again before resuming, instead
            # of restarting on a single 200 ms chunk that a lost packet can outrun.
            if (
                isinstance(msg, (bytes, bytearray))
                and self._pace_started
                and not had_frame
                and (self._pace_next_time is None or time.monotonic() > self._pace_next_time)
            ):
                self._pace_started = False

        if error is not None:
            yield error
