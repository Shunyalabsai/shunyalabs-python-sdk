"""Shunyalabs STT service for Pipecat.

Maintains a persistent WebSocket connection to the Shunyalabs ASR gateway
for the lifetime of the pipeline.  Audio is streamed continuously; the
gateway's built-in VAD emits ``final_segment`` events at silence boundaries
which are surfaced as ``TranscriptionFrame``.

Uses the Shunyalabs Python SDK for transport and protocol handling.

Install::

    pip install pipecat-shunyalabs

Usage::

    from pipecat_shunyalabs import ShunyalabsSTTService

    stt = ShunyalabsSTTService(
        api_key=os.environ["SHUNYALABS_API_KEY"],
        language="auto",
    )

    pipeline = Pipeline([transport.input(), stt, ...])
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import threading
import os
import time
from typing import AsyncGenerator, Iterable, Optional, Sequence, Union

from pipecat.frames.frames import (
    CancelFrame,
    EndFrame,
    Frame,
    InterimTranscriptionFrame,
    StartFrame,
    TranscriptionFrame,
    UserStartedSpeakingFrame,
    UserStoppedSpeakingFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.processors.frame_processor import FrameDirection
from pipecat.services.stt_service import STTService
from pipecat.transcriptions.language import Language

try:
    from pipecat.services.settings import STTSettings as _STTSettings
except ImportError:
    _STTSettings = None

try:
    from pipecat.audio.turn.base_turn_analyzer import BaseTurnAnalyzer, EndOfTurnState
except ImportError:  # pipecat without turn analyzers; commit_on_turn_end then cannot be enabled
    BaseTurnAnalyzer = EndOfTurnState = None

# Turn proposals (pipecat 1.16+): a service that detects turns proposes them and the user turn
# strategies decide, emitting the turn frames AND the interruption. Emitting UserStarted/Stopped
# directly instead puts the service on the "adopt" path, where pipecat leaves the interruption to
# the service -- which this one never sent, so the bot could not be interrupted (measured live,
# 14 Nov: 0 interruptions in every emit_turn_frames session). Older pipecat: the direct frames.
try:
    from pipecat.frames.frames import ProposedUserStartedSpeakingFrame, ProposedUserStoppedSpeakingFrame
except ImportError:
    ProposedUserStartedSpeakingFrame = ProposedUserStoppedSpeakingFrame = None

# pipecat's turn-stop strategies end the wait for a transcript as soon as one arrives marked
# `finalized` ("nothing more is coming"). Older pipecat has no such field.
_HAS_FINALIZED = "finalized" in getattr(TranscriptionFrame, "__dataclass_fields__", {})

# Turn recommendation (pipecat 1.16+): an STT service may recommend the user turn strategies on the
# metadata frame it broadcasts at start, and the user aggregator applies them unless the bot passed its
# own `user_turn_strategies`. Sarvam, Deepgram Flux, AssemblyAI, Speechmatics, Soniox, Gladia and OpenAI
# all do; a service that recommends nothing leaves pipecat's defaults. Older pipecat has no such field.
try:
    from pipecat.frames.frames import ServiceMetadataFrame as _ServiceMetadataFrame
    _CAN_RECOMMEND_TURNS = (hasattr(STTService, "service_metadata_frame")
                            and "user_turn_strategies" in getattr(_ServiceMetadataFrame, "__dataclass_fields__", {}))
except ImportError:
    _CAN_RECOMMEND_TURNS = False

# Smart Turn's fallback silence when this service recommends the turn strategies. pipecat's default
# turn stop is Smart Turn v3 with a 3 s fallback: when the model calls a finished sentence unfinished,
# the turn waits 3 s of silence before the bot may answer, although the final transcript is already in.
# Measured 12 Dec 2026, pipecat 1.16 + 1.1.10 against asrv2prod, language auto, English / Hindi /
# Hinglish, clean and phone audio: that happened on 23, 6 and 25 of 72 turns (LLM turn about 3.4 s after
# the speaker stopped). A 1.5 s fallback took those turns to about 2.0 s and left everything else as it
# was: text identical on 81 of 81 turns, barge-in unchanged, no more sentences answered half-way. 1.0 s
# answered 7 of 27 sentences with a long thinking pause half-way; 2.0 s was safe but saved less.
_SMART_TURN_STOP_SECS = 1.5

from pydantic import field_validator

from shunyalabs._core._auth import TokenAuth, resolve_endpoint
from shunyalabs._core._models import WsConnectionConfig
from shunyalabs.asr._models import StreamingConfig, StreamingMessageType
from shunyalabs.asr._streaming import ASRStreamingConnection, AsyncStreamingASR

from . import _CLIENT_ID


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
    """The core's config plus ``client``, so the init frame says which plugin version is calling, and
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

logger = logging.getLogger(__name__)

_DEFAULT_WS_URL = "wss://asrv2prod.shunyalabs.ai/v1/realtime"


def _host_of(url) -> Optional[str]:
    """The host of a URL, for the connect log line (never the query string, which can carry a token)."""
    try:
        from urllib.parse import urlsplit
        return urlsplit(str(url)).hostname
    except Exception:  # noqa: BLE001
        return None

# 100 ms of 16 kHz mono int16. Was 4096 (256 ms), on the belief that the gateway
# needed ~4 KB blocks for its VAD; the opposite is true. The server computes one
# RMS reading per frame it is fed, so a *larger* frame gives it coarser silence
# resolution -- which is why it defensively chops anything over ~1 s into 100 ms
# sub-frames before feeding them. Small frames pass through untouched, and every
# byte held here is latency added in front of an ASR that finalises in 39 ms.
_MIN_SEND_BYTES = 3200

# P99 seconds from the transport VAD's stop to the final, when that stop commits the turn
# (commit_on_vad_stop). pipecat's turn-stop strategy waits this long for a transcript that is
# not marked finalized; its own default is a 1.0 s guess.
_TTFS_P99_S = 0.6

# The same safety net on the default path: how long pipecat waits after the VAD stop for a transcript
# before closing the turn with whatever text it has. Its own default is a 1.0 s guess, and the
# gateway's final lands about 1.0-1.1 s after speech ends at the 700 ms endpoint -- so long turns
# were closed a few milliseconds before their last final and split in two (measured live, 14 Nov:
# 1-2 of 11 long Hinglish turns, the bot answering only the tail). Finals that end an utterance are
# now marked `finalized`, which closes the wait the moment they arrive, so this only bounds the wait
# when no such final comes.
_TTFS_P99_DEFAULT_S = 1.5

# Continued silence after the VAD stop before committing. pipecat's VAD stops after 0.2 s, which a
# mid-sentence pause easily reaches -- and finalising there splits the sentence into segments the
# decoder sees apart. Measured: splitting at 300 ms pauses (endpoint_silence_ms=300) doubled Hindi
# CER (10.6% -> 23.2%), and a 0.4 s delay still cost English accuracy (CER 2.2% -> 2.6%, 30 clips).
# A VAD start inside the window cancels the commit, so a pause is not a cut.
_COMMIT_DELAY_S = 0.8

# vad=False: the silence a line waits before this service commits it, when endpoint_silence_ms is not
# set -- the server's own default, so turning the server's line ending off keeps line ends and latency.
_LINE_SILENCE_MS = 700

# Languages commit_on_turn_end runs for unless told otherwise: Smart Turn v3.2's training languages
# (pipecat-ai/smart-turn README: 23, among them English, Hindi, Bengali and Marathi) that the gateway
# serves. Tamil, Telugu, Kannada, Malayalam, Gujarati and Punjabi are not among them. Being trained on
# a language did not make the model safe to commit on: English, Hindi and Bengali split sentences and
# lost accuracy like the others (2026-10-25, 30 FLEURS clips each, plus the same clips with a 0.6 s
# pause inserted mid-sentence).
_SMART_TURN_LANGUAGES = frozenset({"en", "hi", "bn", "mr"})

# The ASR gateway may emit the detected language either as an ISO code
# (e.g. "en") or as a human-readable display name (e.g. "English"). Only
# ISO codes are accepted by ``pipecat.transcriptions.language.Language``,
# so we normalise common display names before constructing the enum and
# fall back to ``None`` if the value is still unrecognised — the frame
# itself is more valuable than a strict language tag.
_LANGUAGE_NAME_ALIASES = {
    "english": "en",
    "hindi": "hi",
    "spanish": "es",
    "french": "fr",
    "german": "de",
    "italian": "it",
    "portuguese": "pt",
    "russian": "ru",
    "japanese": "ja",
    "chinese": "zh",
    "korean": "ko",
    "arabic": "ar",
    "bengali": "bn",
    "tamil": "ta",
    "telugu": "te",
    "marathi": "mr",
    "gujarati": "gu",
    "kannada": "kn",
    "malayalam": "ml",
    "punjabi": "pa",
    "urdu": "ur",
}


def _to_language(value: Optional[str]) -> Optional[Language]:
    """Best-effort conversion of a gateway language string to ``Language``.

    Returns ``None`` for missing, ``"auto"``, or unrecognised values so
    callbacks never crash on a new / unexpected language tag.
    """
    if not value or value == "auto":
        return None
    candidate = _LANGUAGE_NAME_ALIASES.get(value.lower(), value)
    try:
        return Language(candidate)
    except ValueError:
        logger.debug(
            "ShunyalabsSTTService: unrecognised language %r from gateway", value
        )
        return None


class ShunyalabsSTTService(STTService):
    """Pipecat STT service backed by the Shunyalabs ASR gateway.

    Maintains one persistent WebSocket per pipeline run. Audio arriving from the
    pipeline is buffered into ``min_send_bytes`` blocks and forwarded.
    Transcription events are pushed back as ``TranscriptionFrame`` /
    ``InterimTranscriptionFrame``.

    **Finalized transcripts.** A final that ends an utterance goes out with
    ``finalized=True``, so pipecat's turn-stop strategy stops waiting for text the
    moment it arrives. A final cut at the gateway's segment length cap is held
    until the rest of the utterance arrives or the gateway's ``utterance_end``
    says it ended. The service also tells pipecat the transcript latency it should
    wait for at most (``ttfs_p99_latency``, 1.5 s; pass your own to override).

    **Turn-taking defaults (pipecat 1.16+).** Like other STT services, this one
    recommends the user turn strategies to pipecat, so a bot that sets none needs
    no turn code of its own. The recommendation is pipecat's own default, Smart
    Turn v3 after the bot's VAD, with one change: when the model calls a finished
    sentence unfinished, the turn ends after 1.5 s of silence instead of 3 s
    (``smart_turn_stop_secs``). Measured with pipecat 1.16 against asrv2prod, that
    3 s wait hit about 1 turn in 4 in English and Hinglish; at 1.5 s those turns
    reach the LLM about 1.4 s sooner, with transcripts, barge-in and half-answered
    sentences unchanged. A bot that passes its own ``user_turn_strategies`` keeps
    them; ``smart_turn_stop_secs=None`` leaves pipecat's defaults.

    **Turn-taking (opt-in).** With ``emit_turn_frames=True`` the first partial of
    an utterance proposes a turn start and the gateway's ``utterance_end`` proposes
    its end (``ProposedUserStartedSpeakingFrame`` / ``ProposedUserStoppedSpeakingFrame``
    on pipecat 1.16+, where the user turn strategies then announce the turn and
    interrupt the bot; ``UserStartedSpeakingFrame`` / ``UserStoppedSpeakingFrame``
    on older pipecat), so turn boundaries come from the ASR's own endpointing
    instead of a second VAD guessing at the same thing from the same audio.

    **It must be paired with pipecat's external turn strategies**, because only
    those consume these frames. On pipecat 1.16+ this service recommends them
    itself when ``emit_turn_frames=True``, so a bot that sets no
    ``user_turn_strategies`` gets them without code; older pipecat needs them
    passed::

        from pipecat.processors.aggregators.llm_response_universal import (
            LLMContextAggregatorPair, LLMUserAggregatorParams,
        )
        from pipecat.turns.user_turn_strategies import ExternalUserTurnStrategies

        stt = ShunyalabsSTTService(api_key=..., language="en", emit_turn_frames=True)

        agg = LLMContextAggregatorPair(
            context,
            user_params=LLMUserAggregatorParams(
                user_turn_strategies=ExternalUserTurnStrategies(),
            ),
        )

    Neither half works alone, which is why this is off by default:

    * ``emit_turn_frames=True`` with the *default* strategies double-counts.
      Those consume ``VADUserStartedSpeakingFrame`` from the transport, not the
      public frame, so the aggregator broadcasts its own turn frame and ours
      passes through as well -- measured at two ``UserStartedSpeakingFrame`` per
      turn instead of one.
    * ``ExternalUserTurnStrategies`` with ``emit_turn_frames=False`` yields no
      turn signal at all, since nothing is left to produce one.

    Left at the default, this service emits no speaking frames and turn detection
    is entirely the VAD's and turn model's job, as in 1.0.x (see "Turn-taking
    defaults" for the fallback this service recommends on pipecat 1.16+).

    **Latency.** ``endpoint_silence_ms`` is the dominant control: it is pure
    wall-clock delay after the speaker stops before a final can be emitted. The
    gateway default is 700 ms on asrv2prod since 2026-11-12 (1000 ms before): the
    transcript reaches the pipeline about 0.29 s sooner than at 1000 ms, where it
    took English 1.01 s, Hindi 0.99 s and Hinglish 1.25 s (median, 30 clips each);
    WER was flat on FLEURS Hindi and English. ``commit_on_vad_stop`` can end the
    turn from the transport VAD instead; measured against the 1000 ms default it
    saved under 0.1 s and cost Hinglish accuracy, so it is off unless asked for.
    ``commit_on_turn_end`` ends it when a turn model says the speaker finished:
    about 0.6 s faster, but the model calls many mid-sentence pauses finished, so it
    splits sentences and costs accuracy in every language measured -- also off.
    ``min_send_bytes`` is the other control worth knowing about -- it is buffering
    added in front of the gateway.

    Args:
        api_key: Shunyalabs API key. Falls back to ``SHUNYALABS_API_KEY``.
        language: Language code (e.g. ``"en"``, ``"hi"``), ``"hinglish"`` for
            Hindi-English mixed speech (the gateway works out which leads), or
            ``"auto"``. Speech that is only English should go as ``"en"``.
        url: WebSocket endpoint URL.
        sample_rate: Audio sample rate in Hz (default 16 000).
        min_send_bytes: Bytes to accumulate before forwarding. Default is 100 ms
            at 16 kHz; lower it proportionally for 8 kHz telephony.
        endpoint_silence_ms: Silence before the gateway emits a final. ``None``
            takes the server default -- 700 ms on asrv2prod since 2026-11-12 (the
            ``ready`` echo reports it). Server clamps to 200-5000. Below about
            300 ms a mid-sentence pause splits the sentence and costs accuracy.
        decode_every_ms: Interim-result cadence. ``None`` takes the server
            default (1280 ms on asrv2prod). Raising it cuts per-stream GPU cost at the price of
            coarser partials. Server clamps to 320-5000.
        vad: Leave unset to let the server end each line on silence (the default).
            ``False`` turns the server's line ending off, for a bot whose own VAD should decide
            where each line ends: this service then commits at each VAD stop (``commit_on_vad_stop``
            is switched on unless ``commit_on_turn_end`` is set), after the same silence the server
            would have waited (``endpoint_silence_ms``, 700 ms by default, counting the VAD's own
            ``stop_secs``), so line ends and latency stay as they were. Needs a VAD in the
            pipeline: without one, a line ends only at the server's length cap.
        codeswitch: With ``"hi"`` or ``"en"``, selects the Hinglish model, which
            writes Hindi in Devanagari and English in Latin script itself (no
            ``final_refined``). With other languages, a ``final_refined`` with
            corrected scripts follows each ``final``.
        model: Explicit model/tier. ``None`` lets the gateway route on language.
        boost_phrases: Up to 10 domain terms the caller is likely to say -- names, brands, exam
            and product names, for example ``["NEET", "JEE", "Aakash Digital"]`` -- that the
            recognizer should favour. A list, or one ``"A||B"`` string; blanks and repeats are
            dropped and only the first 10 are kept. ``None`` (default) sends nothing, so the
            stream is exactly as before.
        session_summary: Log one end-of-session summary per call (default ``True``): per line,
            where it ends in the call, when its audio reached the server, how far behind the
            clock the audio was, the STT time and how fast the final was handed to the pipeline;
            plus totals, and this machine's side: whether audio reached the plugin on time, whether
            the plugin sent it on time, and the event loop delay. Numbers only, never text. Needs
            ``shunyalabsai`` 1.1.2 or later; with an older core nothing is asked for.
        log_timing: Off by default. Pass ``True`` to log the whole call as it runs, so it can be debugged from
            the bot's own logs. The end-of-session summary does not need it. Each line carries this machine's clock time to the millisecond:
            connecting (time to open, the session id, the settings the server applied); every message
            from the server (partials, finals with language, confidence, audio length and whether they
            end the utterance, utterance ends, refined finals, errors); every commit and end the plugin
            sends and why; the pipeline's VAD start and stop, user and bot speaking, interruptions, and
            for each turn the time from the end of speech (VAD stop less its ``stop_secs``) to the final
            coming back, which is what pipecat's own STT latency metric measures; once a second the audio
            sent (packets, seconds of audio, how far behind the clock, the largest gap); any event loop
            stall over 0.5 s; reconnects, send failures and the disconnect with totals. It also adds one
            observer to the pipeline (pipecat's own mechanism, off the frame path) that logs the rest of
            the bot: audio entering the pipeline and how long it takes to reach this service, LLM requests,
            first text and end of response, tool calls, TTS start, first audio and stop, bot audio,
            interruptions, user mute, service switches, errors, pipecat's metrics frames, one line per turn
            from the end of speech to the bot speaking, and totals at the end. With the summary
            on, its table also shows per line when the plugin sent the end of that speech, when the
            final came back, and the round trip. INFO level on the ``pipecat_shunyalabs.stt`` logger.
            Numbers and lengths only, never transcript text. The per-second audio lines and the summary
            columns need ``shunyalabsai`` 1.1.2.
        emit_turn_frames: Propose turn starts and ends from the gateway's own
            endpointing (see above).
            Default ``False``; requires ``ExternalUserTurnStrategies`` on the
            user aggregator, which this service recommends itself on pipecat
            1.16+. See the note above.
        smart_turn_stop_secs: On pipecat 1.16+, when the bot sets no
            ``user_turn_strategies`` of its own, this service recommends
            pipecat's default turn handling (Smart Turn v3) with this fallback
            silence instead of pipecat's 3 s. Default 1.5 s (see "Turn-taking
            defaults" above). ``None`` recommends nothing and leaves pipecat's
            defaults. Ignored with ``emit_turn_frames``.
        commit_on_vad_stop: After ``VADUserStoppedSpeakingFrame`` and
            ``commit_delay_s`` of continued silence, send the buffered audio and
            :meth:`commit`, and mark the answering final ``finalized``. Default
            ``False``: at the gateway's former 1000 ms endpoint it measured under 0.1 s
            faster on English and Hindi and less accurate on Hinglish. Needs a
            VAD in the pipeline; without one nothing changes.
        commit_delay_s: Silence after the VAD stop before committing (default
            0.8 s; with ``vad=False``, the rest of ``endpoint_silence_ms`` after the VAD's
            ``stop_secs``). A VAD start inside it cancels the commit, so a mid-sentence
            pause does not split the sentence -- splitting at short pauses costs
            accuracy (Hindi CER doubled at 300 ms; English worse at 0.4 s).
        commit_on_turn_end: At each ``VADUserStoppedSpeakingFrame``, ask a turn
            model whether the speaker has finished, and if it says so commit at
            once and mark the answering final ``finalized``; otherwise do nothing
            and the gateway's endpoint ends the segment as before. Default
            ``False``. Needs a VAD in the pipeline. Only for ``language`` in
            ``turn_commit_languages``; an alternative to ``commit_on_vad_stop``.
            Measured live with Smart Turn v3.2 and the pipeline's VAD (stop 0.2 s), 30 clips
            per language: the final arrives 0.4-0.7 s after the speaker stops
            instead of about 1.0 s (gateway default then 1000 ms), but the model called 58-89% of the pauses
            inside a clip finished, so sentences are split and accuracy drops
            in all ten languages tested (English CER 1.8% -> 5.5%, Hindi
            5.4% -> 6.1%, Hinglish 22.8% -> 28.0%). Not recommended.
        turn_analyzer: The turn model for ``commit_on_turn_end``. ``None`` loads
            pipecat's ``LocalSmartTurnAnalyzerV3`` (ONNX, CPU, ~40 ms a verdict).
            It needs its own instance: an analyzer holds one stream's audio.
        turn_commit_languages: Languages ``commit_on_turn_end`` may run for.
            ``None`` means Smart Turn v3.2's training languages that the gateway
            serves (en, hi, bn, mr); any other ``language`` keeps the gateway's
            endpoint and logs a warning.
        **kwargs: Forwarded to ``STTService.__init__``.
    """

    def __init__(
        self,
        *,
        api_key: Optional[str] = None,
        language: str = "auto",
        url: Optional[str] = None,
        sample_rate: int = 16000,
        min_send_bytes: int = _MIN_SEND_BYTES,
        endpoint_silence_ms: Optional[int] = None,
        decode_every_ms: Optional[int] = None,
        vad: Optional[Union[bool, str]] = None,
        codeswitch: Optional[bool] = None,
        model: Optional[str] = None,
        boost_phrases: Optional[Union[Sequence[str], str]] = None,
        session_summary: bool = True,
        log_timing: bool = False,
        emit_turn_frames: bool = False,
        commit_on_vad_stop: bool = False,
        commit_delay_s: Optional[float] = None,
        commit_on_turn_end: bool = False,
        turn_analyzer: Optional[BaseTurnAnalyzer] = None,
        turn_commit_languages: Optional[Iterable[str]] = None,
        smart_turn_stop_secs: Optional[float] = _SMART_TURN_STOP_SECS,
        **kwargs,
    ) -> None:
        if commit_on_vad_stop and commit_on_turn_end:
            raise ValueError("commit_on_vad_stop and commit_on_turn_end are alternatives; pass one.")
        # vad=False: the server no longer ends lines on silence, so this service must. Commit at the
        # VAD stop unless the bot chose commit_on_turn_end.
        vad_off = vad is False or str(vad).strip().lower() in ("false", "off", "no", "0")
        if vad_off and not commit_on_turn_end:
            commit_on_vad_stop = True
        if smart_turn_stop_secs is not None and not float(smart_turn_stop_secs) > 0:
            raise ValueError("smart_turn_stop_secs must be above 0, or None for pipecat's own default.")
        # Initialize settings for pipecat >=0.0.95 (backward-compatible)
        if _STTSettings is not None:
            kwargs.setdefault("settings", _STTSettings(model=None, language=language))
        # A committed final is measured, not guessed: tell the turn-stop strategy so it does not
        # wait its 1.0 s default for one. Only pipecat versions that know the knob get it.
        if "ttfs_p99_latency" in inspect.signature(STTService.__init__).parameters:
            # vad=False commits after the server's usual silence, so its finals land when the default
            # path's do and keep the default path's safety net.
            kwargs.setdefault("ttfs_p99_latency",
                              _TTFS_P99_S if (commit_on_vad_stop and not vad_off) else _TTFS_P99_DEFAULT_S)
        super().__init__(sample_rate=sample_rate, **kwargs)
        self._api_key = api_key or os.environ.get("SHUNYALABS_API_KEY", "")
        if not self._api_key:
            raise ValueError(
                "Shunyalabs API key required. Pass api_key= or set SHUNYALABS_API_KEY."
            )
        self._language = language
        # `auto` is accepted, but a live stream must commit to a language from the opening
        # seconds of audio -- well before the detector has enough signal to be sure. A voice
        # agent almost always knows its language up front, and passing it removes a real
        # source of wrong-script transcripts on the first turns. Warn rather than refuse:
        # `auto` is legitimate when the language genuinely is unknown.
        if str(language).strip().lower() in ("", "auto"):
            logger.warning(
                "ShunyalabsSTTService: language=%r. Streaming language detection is "
                "best-effort because it must decide from the first seconds of audio. "
                "Pass language='hi' (or the relevant code) for reliable results.", language
            )
        # explicit arg -> env var -> built-in default; the token-provided endpoint
        # (if the service returns one) is folded in at connect time.
        self._url_arg = url
        self._ws_url = resolve_endpoint(arg=url, server=None,
                                        env_var="SHUNYALABS_ASR_WS_URL", default=_DEFAULT_WS_URL)
        self._sample_rate = sample_rate
        self._auth = TokenAuth(self._api_key)
        self._conn: Optional[ASRStreamingConnection] = None
        # Set when the call has ended (EndFrame, CancelFrame or teardown): audio that still
        # arrives must not open a new connection. Cleared by the next StartFrame.
        self._ended = False
        self._audio_buffer = bytearray()
        self._min_send_bytes = min_send_bytes
        self._endpoint_silence_ms = endpoint_silence_ms
        self._decode_every_ms = decode_every_ms
        self._vad = vad
        self._codeswitch = codeswitch
        self._model = model
        # Normalised (and checked) now, so a wrong type fails when the service is built, not mid-call.
        self._boost_phrases = _normalize_boost_phrases(boost_phrases)
        self._session_summary = bool(session_summary) and _HAS_SUMMARY
        self._log_timing = bool(log_timing) and _HAS_SUMMARY
        self._log_events = bool(log_timing)   # the event lines need nothing from the core
        self._timing_sid = None
        self._ev_counts = {"partial": 0, "final": 0, "since_ue": 0, "idle_ue": 0}
        self._ev_vad_stop = None        # (perf time of the last VAD stop, its stop_secs) until a final answers it
        self._ev_after_stop = [0, None]  # partials with text since that VAD stop, and the last one's perf time
        self._ev_t_connect = None
        self._next_commit_reason = None
        self._pipeline_log = None       # the pipeline observer (log_timing), added at setup
        self._pipeline_in_rate = None   # the StartFrame's audio_in_sample_rate
        self._recommended_analyzer = None   # the Smart Turn analyzer this service recommended, if any
        self._ct = None                 # ClientTiming for the call, when the summary or the timing log is on
        self._ct_meta = {}              # id(final frame) -> (seg, time it reached the plugin)
        self._server_summary = None     # the server's session_summary message, logged at disconnect
        if (session_summary or log_timing) and not _HAS_SUMMARY:
            logger.info("ShunyalabsSTTService: the end-of-session summary and the per-second audio log need "
                        "shunyalabsai 1.1.2 or later; continuing without them.")
        self._emit_turn_frames = emit_turn_frames
        self._smart_turn_stop_secs = None if smart_turn_stop_secs is None else float(smart_turn_stop_secs)
        self._commit_on_vad_stop = commit_on_vad_stop
        # None: with vad=False, wait out the rest of the server's silence (see _delayed_commit);
        # otherwise the measured default.
        if commit_delay_s is not None:
            self._commit_delay_s = max(0.0, float(commit_delay_s))
        else:
            self._commit_delay_s = None if vad_off else _COMMIT_DELAY_S
        self._vad_off = vad_off
        self._line_silence_s = (endpoint_silence_ms if endpoint_silence_ms else _LINE_SILENCE_MS) / 1000.0
        self._commit_task = None       # the pending delayed commit, cancelled by a VAD start
        # Set when a VAD stop committed the turn; the next raw final is that commit's answer and
        # is marked finalized. Cleared on VAD start.
        self._awaiting_commit_final = False
        # commit_on_turn_end: the turn model, fed every audio frame labelled with the VAD's state, and
        # asked at each VAD stop. None when the option is off or the language is not in the list, and
        # then nothing below touches it -- the service behaves exactly as without the option.
        self._turn_analyzer = None
        self._vad_speaking = False
        if commit_on_turn_end:
            allowed = (_SMART_TURN_LANGUAGES if turn_commit_languages is None
                       else frozenset(str(x).strip().lower() for x in turn_commit_languages))
            if EndOfTurnState is None:
                logger.warning("ShunyalabsSTTService: commit_on_turn_end needs a pipecat with turn "
                               "analyzers; it is off.")
            elif str(language).strip().lower() not in allowed:
                logger.warning(
                    "ShunyalabsSTTService: commit_on_turn_end is off for language=%r (enabled for %s). "
                    "The gateway's endpoint ends each segment, as without the option.",
                    language, sorted(allowed),
                )
            else:
                if turn_analyzer is None:
                    from pipecat.audio.turn.smart_turn.local_smart_turn_v3 import LocalSmartTurnAnalyzerV3
                    turn_analyzer = LocalSmartTurnAnalyzerV3()
                self._turn_analyzer = turn_analyzer
        # True between the first partial of an utterance and its utterance_end,
        # so the start/stop frames are emitted as matched pairs.
        self._speaking = False
        # The latch is read-then-written from gateway callbacks that do not run
        # on the event loop, and `final` and `utterance_end` arrive about a
        # millisecond apart in an order the gateway does not guarantee. A plain
        # `if self._speaking:` guard is therefore not atomic: both handlers can
        # observe True and both close the turn, which produced one start frame
        # and TWO stop frames on roughly 60% of short utterances. Compare and
        # set instead, so exactly one caller can open or close a turn whatever
        # the interleaving.
        self._turn_lock = threading.Lock()
        # Serialize reconnects so a burst of audio frames arriving while the
        # socket is down cannot spawn several concurrent reconnect attempts.
        self._reconnect_lock = asyncio.Lock()
        # Sockets being closed after a failed send; held so their close tasks are not garbage collected.
        self._retiring = set()
        # Ordered frame dispatch, created on connect. Declared here so a
        # disconnect that runs before any connect cannot AttributeError.
        self._dispatch_q = None
        self._dispatch_task = None
        # Finals cut at the gateway's segment length cap (end_of_utterance false), held until the
        # rest of the utterance arrives (the next final) or the gateway says it ended
        # (utterance_end), so the frame that is marked finalized is the one that really ends it.
        self._held: list = []
        # The gateway sends final_refined only on plans that re-render a final's scripts. The raw
        # final it refines must then not be marked finalized (more text is coming), so the first
        # refinement seen on a connection turns the marking off for that connection.
        self._refine_seen = False

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def setup(self, setup) -> None:
        await super().setup(setup)
        if self._log_events:
            self._attach_pipeline_log(getattr(setup, "observer", None))

    def _attach_pipeline_log(self, observer) -> None:
        """log_timing: add one observer to this pipeline so the log shows the whole call, not only the STT.

        pipecat's own observer mechanism: it runs on pipecat's observer task, off the frame path. One per
        pipeline, whichever Shunyalabs STT is set up first. Never fails the call."""
        try:
            if observer is None or not hasattr(observer, "add_observer"):
                self._ev("pipeline log off", reason="no_observer_in_this_pipecat")
                return
            if getattr(observer, "_shunyalabs_pipeline_log", None) is not None:
                return
            from ._pipeline_log import PipelineLog
            plog = PipelineLog(self)
            observer.add_observer(plog)
            observer._shunyalabs_pipeline_log = plog
            self._pipeline_log = plog
        except Exception as exc:  # noqa: BLE001
            self._ev("pipeline log off", reason=type(exc).__name__)

    async def start(self, frame: StartFrame) -> None:
        self._ended = False
        self._pipeline_in_rate = getattr(frame, "audio_in_sample_rate", None)
        await super().start(frame)
        if self._turn_analyzer is not None:
            self._turn_analyzer.set_sample_rate(self.sample_rate)
        self._rate_recommended_analyzer()
        await self._connect()

    def _rate_recommended_analyzer(self) -> None:
        """Give the recommended Smart Turn analyzer the pipeline's input sample rate.

        The user aggregator applies a recommendation after the StartFrame has passed it. pipecat 1.8+ then
        sets the analyzer's rate itself; pipecat up to 1.7 sets it only from the StartFrame, so the analyzer
        stayed at 0 Hz and failed on every silent frame after speech ("float division by zero"): the
        silence fallback never counted, and a turn the model called unfinished waited for more speech."""
        a = self._recommended_analyzer
        rate = self._pipeline_in_rate
        if a is None or not rate:
            return
        try:
            if not getattr(a, "sample_rate", 0):
                a.set_sample_rate(int(rate))
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------------
    # Turn strategies this service recommends (pipecat 1.16+)
    # ------------------------------------------------------------------

    def service_metadata_frame(self):
        """The metadata frame broadcast at start, with the turn strategies this service recommends.

        pipecat's user aggregator applies them unless the bot passed its own ``user_turn_strategies``,
        which always win. With ``emit_turn_frames`` that is ``ExternalUserTurnStrategies``, the only
        strategies that consume this service's turn proposals. Otherwise it is pipecat's own default,
        Smart Turn v3 after a VAD, with the fallback silence set to ``smart_turn_stop_secs``.
        """
        frame = super().service_metadata_frame()
        if frame is not None and _CAN_RECOMMEND_TURNS:
            strategies = self._recommended_turn_strategies()
            if strategies is not None:
                frame.user_turn_strategies = strategies
        return frame

    def _recommended_turn_strategies(self):
        """Build the recommendation, or None to leave pipecat's defaults. Never raises."""
        try:
            if self._emit_turn_frames:
                from pipecat.turns.user_turn_strategies import ExternalUserTurnStrategies
                return ExternalUserTurnStrategies()
            if self._smart_turn_stop_secs is None:
                return None
            from pipecat.audio.turn.smart_turn.base_smart_turn import SmartTurnParams
            from pipecat.audio.turn.smart_turn.local_smart_turn_v3 import LocalSmartTurnAnalyzerV3
            from pipecat.turns.user_stop import TurnAnalyzerUserTurnStopStrategy
            from pipecat.turns.user_turn_strategies import UserTurnStrategies
            analyzer = LocalSmartTurnAnalyzerV3(params=SmartTurnParams(stop_secs=self._smart_turn_stop_secs))
            self._recommended_analyzer = analyzer
            self._rate_recommended_analyzer()
            # start left unset: pipecat fills in its default start strategies (VAD, then transcription),
            # so barge-in is exactly as without the recommendation.
            return UserTurnStrategies(stop=[TurnAnalyzerUserTurnStopStrategy(turn_analyzer=analyzer)])
        except Exception as e:  # a missing optional dependency must not stop the call
            logger.warning("ShunyalabsSTTService: not recommending turn strategies (%s: %s); "
                           "pipecat's defaults apply.", type(e).__name__, e)
            return None

    async def stop(self, frame: EndFrame) -> None:
        self._ended = True
        await self._disconnect()
        self._finish_pipeline_log_soon()
        await super().stop(frame)

    async def cancel(self, frame: CancelFrame) -> None:
        self._ended = True
        await self._disconnect()
        self._finish_pipeline_log_soon()
        await super().cancel(frame)

    def _finish_pipeline_log_soon(self) -> None:
        """The pipeline totals are logged when the end frame leaves the pipeline. pipecat stops its observer
        tasks right after that and can drop the event, so log them from here too, half a second on; the
        line is written once, whichever comes first."""
        plog = self._pipeline_log
        if plog is None:
            return
        try:
            asyncio.get_running_loop().call_later(0.5, lambda: plog._finish(None))
        except Exception:  # noqa: BLE001
            pass

    async def cleanup(self) -> None:
        # Teardown also closes the connection: pipecat runs cleanup even when no EndFrame or
        # CancelFrame reached this service (a cancel that timed out upstream, say), and the socket
        # must not outlive the call.
        self._ended = True
        try:
            await super().cleanup()
            if self._turn_analyzer is not None:
                await self._turn_analyzer.cleanup()
        finally:
            if self._conn is not None or self._dispatch_task is not None:
                await self._disconnect()

    def _open_turn(self) -> bool:
        """Claim the turn. True only for the caller that actually opened it."""
        with self._turn_lock:
            if self._speaking:
                return False
            self._speaking = True
            return True

    def _close_turn(self) -> bool:
        """Release the turn. True only for the caller that actually closed it."""
        with self._turn_lock:
            if not self._speaking:
                return False
            self._speaking = False
            return True

    def _queue(self, coro) -> None:
        """Queue a frame push on the ordered dispatcher (called on the event loop)."""
        if self._dispatch_q is None:
            coro.close()                # not connected: nothing will consume it
            return
        self._dispatch_q.put_nowait(coro)

    def _flush_held(self, finalized: bool, closing: Optional[TranscriptionFrame] = None) -> None:
        """Deliver finals held back at the segment cap, with ``closing`` (the final that ended the
        utterance) when there is one, as ONE transcription, marked finalized if asked.

        One frame, not one per segment: pushed one after another, the pieces of a capped utterance
        reach pipecat's turn-stop strategy as separate transcriptions, and a turn already judged
        complete (Smart Turn's fallback silence, or its transcript wait, ran out while the pieces were
        in flight) ends on the FIRST piece; the rest then opens a second turn and the bot answers
        twice. Measured 12 Dec 2026 with pipecat 1.16 and a 1.5 s Smart Turn fallback: a 6 s English
        sentence capped at 5 s, both pieces arriving 2.5 s after the speaker stopped, became two LLM
        turns (1 of 216 turns). Joined, the turn gets the whole sentence whatever the timing.
        """
        held, self._held = self._held, []
        if closing is not None:
            held.append(closing)
        if not held:
            return
        frame = held[-1]
        if len(held) > 1:
            frame = TranscriptionFrame(
                text=" ".join(t for t in (f.text.strip() for f in held) if t),
                user_id=frame.user_id,
                timestamp=frame.timestamp,
                language=frame.language,
            )
            if self._ct_meta:
                # The joined frame is timed from the final that closed the utterance.
                metas = [self._ct_meta.pop(id(f), None) for f in held]
                if metas[-1] is not None:
                    self._ct_meta[id(frame)] = metas[-1]
        self._queue(self._push_transcription(frame, refined=False, finalized=finalized))

    def _turn_started(self):
        """The turn-start signal: a proposal where pipecat has them, so it also interrupts the bot."""
        if ProposedUserStartedSpeakingFrame is not None:
            return self.broadcast_frame(ProposedUserStartedSpeakingFrame)
        return self.push_frame(UserStartedSpeakingFrame())

    def _turn_stopped(self):
        """The turn-stop signal. The proposal is a control frame, so it stays behind the transcripts
        queued before it; the old UserStoppedSpeakingFrame is a system frame and overtook them."""
        if ProposedUserStoppedSpeakingFrame is not None:
            return self.broadcast_frame(ProposedUserStoppedSpeakingFrame)
        return self.push_frame(UserStoppedSpeakingFrame())

    async def _connect(self) -> None:
        """Open a streaming ASR connection via the SDK."""
        _t_open = time.perf_counter()
        self._ev("connecting", language=self._language, model=self._model, codeswitch=self._codeswitch,
                 sample_rate=self._sample_rate, vad=self._vad, endpoint_silence_ms=self._endpoint_silence_ms,
                 commit_on_vad_stop=self._commit_on_vad_stop or None)
        try:
            # arg -> token-provided endpoint -> env var -> default (re-resolved each connect).
            self._ws_url = resolve_endpoint(
                arg=self._url_arg, server=(await self._auth.aget_endpoints()).get("asr_ws"),
                env_var="SHUNYALABS_ASR_WS_URL", default=_DEFAULT_WS_URL)
            streaming = AsyncStreamingASR(
                auth=self._auth,
                ws_url=self._ws_url,
                ws_config=WsConnectionConfig(
                    open_timeout=10,
                    ping_interval=20,
                    ping_timeout=20,
                ),
            )

            config = _PluginStreamingConfig(
                client=_CLIENT_ID,
                language=self._language,
                sample_rate=self._sample_rate,
                dtype="int16",
                endpoint_silence_ms=self._endpoint_silence_ms,
                decode_every_ms=self._decode_every_ms,
                vad=self._vad,
                codeswitch=self._codeswitch,
                model=self._model,
                boost_phrases=self._boost_phrases,
                session_summary=(True if self._session_summary else None),
            )

            self._conn = await streaming.stream(config=config)
            self._timing_sid = getattr(self._conn, "session_id", None)
            self._ev_counts = {"partial": 0, "final": 0, "since_ue": 0, "idle_ue": 0}
            self._ev_t_connect = time.perf_counter()
            _applied = getattr(self._conn, "effective_config", None) or {}
            self._ev("connected", open_ms=round((self._ev_t_connect - _t_open) * 1000),
                     host=_host_of(self._ws_url),
                     applied=",".join(f"{k}:{_applied[k]}" for k in (
                         "language", "sample_rate", "endpoint_silence_ms", "decode_every_ms", "vad", "codeswitch",
                         "boost_phrases", "session_summary", "detect_language") if k in _applied) or None)
            if self._session_summary or self._log_timing:
                # One ClientTiming per call: a reconnect mid-call keeps counting the same call.
                if self._ct is None:
                    self._ct = _ClientTiming(bytes_per_s=int(self._sample_rate) * 2,
                                             live_log=(self._timing_log if self._log_timing else None))
                self._ct.start_loop_probe()

            # The gateway clamps the tuning knobs and echoes the applied values.
            # Log when what took effect differs from what was asked for -- a
            # silently clamped latency setting is the kind of thing that gets
            # diagnosed as "the ASR is slow".
            applied = self._conn.effective_config
            for name, requested in (
                ("endpoint_silence_ms", self._endpoint_silence_ms),
                ("decode_every_ms", self._decode_every_ms),
            ):
                got = applied.get(name)
                if requested is not None and got is not None and int(got) != int(requested):
                    logger.warning(
                        "ShunyalabsSTTService: %s=%s was clamped to %s by the gateway.",
                        name, requested, got,
                    )

            # Capture the running event loop so callbacks fired from
            # background threads can safely schedule coroutines.
            loop = asyncio.get_running_loop()

            # ORDERED dispatch. This was `call_soon_threadsafe(ensure_future,
            # coro)`, which preserves the order frames are SCHEDULED in but not
            # the order they are DELIVERED in: `ensure_future` spawns a task per
            # frame, the tasks run concurrently, and two that suspend inside
            # `push_frame` can finish in either order.
            #
            # That lost whole clauses of a caller's sentence. The gateway is
            # strict -- it awaits a segment's `final` and only then sends
            # `utterance_end` (ws.py, same loop iteration, one socket) -- and the
            # callbacks fire in that order too. But `TranscriptionFrame` and the
            # `UserStoppedSpeakingFrame` that `utterance_end` produces became two
            # racing tasks, so the stop could land first. The aggregator then
            # closed the turn and handed the LLM everything EXCEPT that segment.
            #
            # Measured on a 28-word Hindi sentence with a 600 ms breath in it:
            # batch transcribed 28/28 words, this path delivered 17 and the agent
            # answered without the rate it had just been told. One queue, one
            # consumer, FIFO: frames reach the pipeline in the order the gateway
            # sent them. No added latency -- the work is the same, only serialised
            # -- and it fixes every event type rather than this one symptom.
            if self._dispatch_q is not None:
                # A reconnect: the previous connection's dispatcher delivers what it already
                # holds, then stops, instead of waiting forever on a queue nothing feeds.
                self._dispatch_q.put_nowait(None)
            self._dispatch_q = asyncio.Queue()

            async def _dispatch_worker():
                while True:
                    coro = await self._dispatch_q.get()
                    if coro is None:            # shutdown sentinel
                        break
                    try:
                        await coro
                    except Exception:           # noqa: BLE001
                        # One bad frame must not stop the queue; a dead worker
                        # silently freezes every later turn on the call.
                        logger.exception(
                            "ShunyalabsSTTService: dispatch failed for a frame")

            self._dispatch_task = loop.create_task(_dispatch_worker())

            # The handlers below are coroutines on purpose. The SDK runs a plain-function
            # handler in its thread pool, one job per message, so a `final` and the
            # `utterance_end` sent right behind it could reach the queue in either order
            # (measured live, 14 Nov: stop, start, stop, then the transcript -- the tail of
            # a sentence became a turn of its own). A coroutine handler runs on this loop,
            # one task per message in arrival order, and none of them awaits before
            # queueing, so the queue sees exactly the gateway's order.
            _schedule = self._queue

            @self._conn.on(StreamingMessageType.PARTIAL)
            async def on_partial(msg):
                self._ev_msg("partial", msg)
                if not msg.text:
                    return
                # First partial of an utterance is the earliest speech evidence the
                # gateway gives us, so it doubles as the turn-start signal. It is
                # only as prompt as `decode_every_ms` (1280 ms by default), which is
                # fine for turn-taking but too slow to drive barge-in on its own.
                if self._emit_turn_frames and self._open_turn():
                    _schedule(self._turn_started())
                _schedule(self.push_frame(
                    InterimTranscriptionFrame(
                        text=msg.text,
                        user_id="",
                        timestamp=str(time.time()),
                        language=_to_language(msg.language),
                    )
                ))

            # NOTE: there is deliberately no FINAL_SEGMENT handler. /v1/realtime
            # never sends that event -- it belonged to the older gateway -- so the
            # handler that used to live here could not fire. The real per-utterance
            # event is FINAL, below.

            @self._conn.on(StreamingMessageType.UTTERANCE_END)
            async def on_utterance_end(msg):
                # The server repeats utterance_end through a long silence. Log the one that closes a
                # line; count the rest and report them at the disconnect.
                if self._ev_counts.get("since_ue"):
                    self._ev_counts["since_ue"] = 0
                    self._ev("server utterance_end", seg=getattr(msg, "segment_id", None))
                elif self._log_events:
                    self._ev_counts["idle_ue"] = self._ev_counts.get("idle_ue", 0) + 1
                # The speaker stopped. Sent after every real endpoint, never after a
                # segment cut at the length cap mid-speech -- which is what makes it a
                # turn boundary where a bare `final` is not. It is also the ONLY end
                # signal when the cap landed at the end of speech: that final says
                # end_of_utterance=false and no further final comes (measured live).
                # A final held for that reason is complete now: deliver it finalized.
                self._flush_held(finalized=True)
                if self._emit_turn_frames and self._close_turn():
                    _schedule(self._turn_stopped())

            @self._conn.on(StreamingMessageType.FINAL)
            async def on_final(msg):
                self._ev_msg("final", msg)
                if not msg.text:
                    # An empty final is the gateway re-endpointing on continued
                    # silence (only sent with suppress_empty_finals off). Not speech,
                    # not a turn -- but it does end an utterance a held final was in.
                    if getattr(msg, "end_of_utterance", None) is not False and self._held:
                        self._flush_held(finalized=True)
                    return

                # A final carrying text is definitive evidence of speech, and it
                # can arrive with NO partial before it: a short utterance never
                # reaches a decode tick. Measured on an 8 kHz telephony render
                # of "Five." -- 1.16 s of audio, ZERO partials, and a final with
                # text. Arming the latch only on partials therefore dropped the
                # whole turn: no start frame, so utterance_end found the latch
                # closed and emitted no stop frame either, so the aggregator
                # never released the transcript and the LLM was never called.
                #
                # Short answers are exactly the ones that matter -- "five",
                # "yes", "no", "tomorrow" -- so this is not an edge case.
                # `_open_turn` returns False when a partial already opened
                # this turn, which is the same decision the old `had_partials`
                # read made -- but taken atomically.
                opened = self._emit_turn_frames and self._open_turn()
                if opened:
                    _schedule(self._turn_started())

                frame = TranscriptionFrame(
                    text=msg.text,
                    user_id="",
                    timestamp=str(time.time()),
                    language=_to_language(msg.language),
                )
                if self._ct is not None:
                    self._ct_meta[id(frame)] = (getattr(msg, "segment_id", None), time.perf_counter())
                if getattr(msg, "end_of_utterance", None) is False:
                    # Cut at the segment length cap: the speaker may still be talking.
                    # Held, not pushed, until the final that ends the utterance (then
                    # both go out joined as one transcription) or utterance_end (then
                    # it is the end). Pushed now, a turn-stop strategy could take it as
                    # the whole turn.
                    self._held.append(frame)
                    return

                # This final ends the utterance: it goes out marked finalized, joined
                # with any piece held at the segment cap, so pipecat's turn-stop
                # strategy gets the whole utterance at once and stops waiting for text
                # the moment it arrives instead of running out a fixed timer first.
                self._flush_held(finalized=True, closing=frame)

                if opened and self._close_turn():
                    # Nothing preceded this final, so it IS the entire turn. Close
                    # it here; the utterance_end behind it finds the turn closed and
                    # does not emit a second stop.
                    _schedule(self._turn_stopped())

            @self._conn.on(StreamingMessageType.FINAL_REFINED)
            async def on_final_refined(msg):
                self._ev_msg("final_refined", msg)
                # Code-switch refinement of a segment already delivered as FINAL. Raw finals
                # are never held back waiting for this, so it arrives afterwards and is pushed
                # as its own transcription rather than being dropped. Its existence means raw
                # finals on this connection are not the last word: stop marking them.
                self._refine_seen = True
                if msg.text:
                    _schedule(self._push_transcription(
                        TranscriptionFrame(
                            text=msg.text,
                            user_id="",
                            timestamp=str(time.time()),
                            language=_to_language(msg.language),
                        ),
                        refined=True,
                    ))

            @self._conn.on(StreamingMessageType.ERROR)
            async def on_error(msg):
                logger.error("ShunyalabsSTTService gateway error: %s", msg.message)
                self._ev("server error", code=getattr(msg, "code", None))

            if self._session_summary:
                @self._conn.on(StreamingMessageType.SESSION_SUMMARY)
                async def on_session_summary(msg):
                    # Logged at disconnect, with this machine's timings, once the last final is out.
                    self._server_summary = msg
                    self._ev("server session_summary", lines=len(getattr(msg, "lines", None) or []))

            logger.info("ShunyalabsSTTService connected (session=%s)", self._conn.session_id)
        except Exception as exc:
            logger.error("ShunyalabsSTTService connection failed: %s", exc)
            self._ev("connect failed", after_ms=round((time.perf_counter() - _t_open) * 1000),
                     error=type(exc).__name__)
            raise

    def _retire_conn(self, conn) -> None:
        """Close a connection that is being replaced, in the background so audio never waits on it.

        Up to 1.1.13 a failed send opened a new socket and left the old one open: the old session
        kept running on the server, and its receiver kept handing results to this service.
        """
        if conn is None or conn.is_closed:
            return
        sid = getattr(conn, "session_id", None)
        t0 = time.perf_counter()

        async def _close():
            try:
                await asyncio.wait_for(conn.close(), timeout=5.0)
                self._ev("old connection closed", old_session=sid,
                         close_ms=round((time.perf_counter() - t0) * 1000))
            except Exception as exc:  # noqa: BLE001
                self._ev("old connection close failed", old_session=sid, error=type(exc).__name__)

        task = asyncio.get_running_loop().create_task(_close())
        self._retiring.add(task)
        task.add_done_callback(self._retiring.discard)

    async def _disconnect(self) -> None:
        """Flush remaining audio, send END, and close the connection."""
        await self._cancel_pending_commit()
        _sid = getattr(self._conn, "session_id", None) if self._conn is not None else None
        if self._conn and not self._conn.is_closed:
            if self._audio_buffer:
                try:
                    await self._conn.send_audio(bytes(self._audio_buffer))
                except Exception:
                    pass
                self._audio_buffer.clear()
            try:
                await self._conn.end()
                self._ev("end sent")
            except Exception as exc:
                self._ev("end failed", error=type(exc).__name__)
            try:
                await self._conn.close()
            except Exception:
                pass
        self._conn = None

        # Stop the ordered dispatcher AFTER the socket is gone, so no further
        # frames can be queued, and drain what is already queued first: the
        # final of the last turn is often the newest thing on the queue, and
        # cancelling here would drop the caller's closing words.
        if self._dispatch_q is not None and self._dispatch_task is not None:
            # A final still held at the segment cap is the caller's last words: deliver it.
            self._flush_held(finalized=True)
            try:
                self._dispatch_q.put_nowait(None)      # shutdown sentinel
                await asyncio.wait_for(self._dispatch_task, timeout=2.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                # A frame wedged downstream must not hold the call open.
                self._dispatch_task.cancel()
            except Exception:  # noqa: BLE001
                logger.exception("ShunyalabsSTTService: dispatcher shutdown failed")
        self._dispatch_q = None
        self._dispatch_task = None
        self._log_session_summary(_sid)
        self._held = []
        self._refine_seen = False
        self._audio_buffer.clear()
        # Clear the speaking latch. A reconnect mid-utterance would otherwise
        # leave it stuck True, and every subsequent turn-start frame would be
        # suppressed for the life of the pipeline.
        if self._close_turn():
            if self._emit_turn_frames:
                try:
                    await self._turn_stopped()
                except Exception:
                    pass
        logger.info("ShunyalabsSTTService disconnected")
        self._ev("disconnected", after_s=(round(time.perf_counter() - self._ev_t_connect, 1)
                                          if self._ev_t_connect is not None else None),
                 partials=self._ev_counts.get("partial"), finals=self._ev_counts.get("final"),
                 idle_utterance_ends=self._ev_counts.get("idle_ue") or None)
        self._ev_t_connect = None

    def _ev(self, what: str, _at: Optional[float] = None, **kv) -> None:
        """log_timing: one event line with this machine's clock time to the millisecond. Never text.

        ``_at`` is the wall time the event happened, when it is logged a little later (pipeline lines)."""
        if not self._log_events:
            return
        try:
            conn = self._conn
            sid = (getattr(conn, "session_id", None) if conn is not None else None) or self._timing_sid
            now = _at if _at is not None else time.time()
            ts = time.strftime("%H:%M:%S", time.localtime(now)) + ".%03d" % int((now % 1) * 1000)
            extra = " ".join(f"{k}={v}" for k, v in kv.items() if v is not None)
            logger.info("ShunyalabsSTTService event session=%s %s %s%s", sid or "?", ts, what,
                        (" " + extra) if extra else "")
        except Exception:  # noqa: BLE001 - a log line must never break the call
            pass

    def _ev_msg(self, kind: str, msg) -> None:
        """A server message: its numbers, and for the first final after a VAD stop, the time from the end of
        speech (VAD stop less stop_secs, as pipecat's STT latency metric counts it) to this final."""
        if not self._log_events:
            return
        try:
            if kind in self._ev_counts:
                self._ev_counts[kind] += 1
                self._ev_counts["since_ue"] = self._ev_counts.get("since_ue", 0) + 1
            text = getattr(msg, "text", None) or ""
            kv = {"seg": getattr(msg, "segment_id", None), "chars": len(text),
                  "lang": getattr(msg, "language", None),
                  "confidence": getattr(msg, "confidence", None),
                  "audio_s": getattr(msg, "audio_duration_sec", None),
                  "end_of_utterance": getattr(msg, "end_of_utterance", None) if kind == "final" else None,
                  "server_ms": getattr(msg, "elapsed_ms", None)}
            if kind == "partial" and text and self._ev_vad_stop is not None:
                self._ev_after_stop = [self._ev_after_stop[0] + 1, time.perf_counter()]
            if kind == "final" and text and self._ev_vad_stop is not None:
                t_stop, stop_secs = self._ev_vad_stop
                self._ev_vad_stop = None
                now = time.perf_counter()
                kv["after_vad_stop_ms"] = round((now - t_stop) * 1000)
                if stop_secs is not None:
                    kv["after_speech_end_ms"] = round((now - t_stop + float(stop_secs)) * 1000)
                n_after, t_last = self._ev_after_stop
                if n_after:
                    # One or two are normal (a partial already on its way when speech stopped). More means the
                    # server still heard speech (quiet speech the VAD missed): the wait to this final is mostly
                    # the caller talking. The final came this long after the last partial.
                    kv["partials_after_vad_stop"] = n_after
                    kv["after_last_partial_ms"] = round((now - t_last) * 1000)
                self._ev_after_stop = [0, None]
            self._ev("server " + kind, **kv)
        except Exception:  # noqa: BLE001
            pass

    _EV_FRAMES = ("VADUserStartedSpeakingFrame", "VADUserStoppedSpeakingFrame", "UserStartedSpeakingFrame",
                  "UserStoppedSpeakingFrame", "InterruptionFrame", "StartInterruptionFrame", "StopInterruptionFrame",
                  "BotStartedSpeakingFrame", "BotStoppedSpeakingFrame", "BotInterruptionFrame",
                  "StartFrame", "EndFrame", "CancelFrame", "STTMuteFrame")

    def _ev_frame(self, frame, direction=None) -> None:
        """Pipeline frames that explain a turn: VAD, user and bot speaking, interruptions, start and end."""
        try:
            name = type(frame).__name__
            if name not in self._EV_FRAMES:
                return
            kv = {}
            if name == "VADUserStoppedSpeakingFrame":
                stop_secs = getattr(frame, "stop_secs", None)
                self._ev_vad_stop = (time.perf_counter(), stop_secs)
                self._ev_after_stop = [0, None]
                kv["stop_secs"] = stop_secs
            elif name == "VADUserStartedSpeakingFrame":
                self._ev_vad_stop = None
                self._ev_after_stop = [0, None]
                kv["start_secs"] = getattr(frame, "start_secs", None)
            elif name == "STTMuteFrame":
                kv["mute"] = getattr(frame, "mute", None)
            if direction == FrameDirection.UPSTREAM:
                kv["dir"] = "up"
            self._ev("pipeline " + name.replace("Frame", ""), **kv)
        except Exception:  # noqa: BLE001
            pass

    def _timing_log(self, line: str) -> None:
        """log_timing: one line as the call runs (audio sent each second, each final coming back)."""
        # The connection is gone by the time the last line is written at disconnect; keep its id.
        conn = self._conn
        sid = (getattr(conn, "session_id", None) if conn is not None else None) or getattr(self, "_timing_sid", None)
        logger.info("ShunyalabsSTTService timing session=%s: %s", sid or "?", line)

    def _log_session_summary(self, session_id) -> None:
        """Log the end-of-session summary once per call: the server's lines and this machine's checks."""
        ct, server, self._ct, self._server_summary = self._ct, self._server_summary, None, None
        self._ct_meta.clear()
        if ct is None:
            return
        ct.stop_loop_probe()
        if not self._session_summary:
            ct.result()                 # the timing log only: logs the last partial second of audio sent
            return
        if server is None and ct.t0 is None:
            return                      # no audio and nothing from the server: nothing to say
        try:
            lines = (server.get("lines") if isinstance(server, dict) else getattr(server, "lines", None)) if server else None
            logger.info("ShunyalabsSTTService session summary %s", _format_session_summary(
                server, client=ct.result(lines=lines), session_id=session_id or None))
        except Exception as exc:  # noqa: BLE001 - a summary must never break teardown
            logger.debug("ShunyalabsSTTService: could not format the session summary: %s", exc)

    # ------------------------------------------------------------------
    # Turn control
    # ------------------------------------------------------------------

    async def commit(self) -> None:
        """Force a turn boundary now, without waiting out ``endpoint_silence_ms``.

        Call this from your own endpointing -- a transport VAD, a push-to-talk
        release, a semantic turn detector -- when you know the speaker is done.
        The gateway finalises the current utterance immediately and keeps the
        socket open, so the resulting ``final`` / ``utterance_end`` arrive on the
        normal event path and the next turn reuses the same connection.

        Combining this with a high ``endpoint_silence_ms`` makes the gateway's own
        timer a backstop rather than the primary signal, which is usually what a
        voice agent wants: turn-end becomes a decision you control, and it can use
        cues a silence timer cannot see.

        No-op when the connection is not open.
        """
        conn = self._conn
        reason, self._next_commit_reason = self._next_commit_reason or "called", None
        if conn is None or conn.is_closed:
            self._ev("commit skipped", reason=reason, why="not connected")
            return
        try:
            await conn.commit()
            self._ev("commit sent", reason=reason)
        except Exception as exc:  # noqa: BLE001 - never break the audio path
            logger.warning("ShunyalabsSTTService commit failed: %s", exc)
            self._ev("commit failed", reason=reason, error=type(exc).__name__)

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if self._log_events:
            self._ev_frame(frame, direction)
        if self._turn_analyzer is not None:
            await self._track_turn_end(frame)
            return
        if not self._commit_on_vad_stop:
            return
        if isinstance(frame, VADUserStartedSpeakingFrame):
            await self._cancel_pending_commit()
            self._awaiting_commit_final = False
        elif isinstance(frame, VADUserStoppedSpeakingFrame):
            await self._cancel_pending_commit()
            self._start_commit_task(self._delayed_commit(getattr(frame, "stop_secs", None)))

    def _start_commit_task(self, coro) -> None:
        make = getattr(self, "create_task", None)
        self._commit_task = make(coro) if make else asyncio.ensure_future(coro)

    async def _track_turn_end(self, frame: Frame) -> None:
        """commit_on_turn_end: ask the turn model at each VAD stop; a VAD start withdraws the question.

        VAD frames arrive downstream from a VAD in front of this service, or upstream from one in the
        user aggregator; either way they land here.
        """
        if isinstance(frame, VADUserStartedSpeakingFrame):
            self._vad_speaking = True
            # Pipecat before 1.0 (e.g. 0.0.98) has neither the frame's start_secs nor the
            # analyzer's update_vad_start_secs; reading them there raised AttributeError.
            start_secs = getattr(frame, "start_secs", None)
            update = getattr(self._turn_analyzer, "update_vad_start_secs", None)
            if start_secs is not None and update is not None:
                update(start_secs)
            await self._cancel_pending_commit()
            self._awaiting_commit_final = False
        elif isinstance(frame, VADUserStoppedSpeakingFrame):
            self._vad_speaking = False
            await self._cancel_pending_commit()
            self._start_commit_task(self._commit_if_turn_complete())

    async def _commit_if_turn_complete(self) -> None:
        """Commit now if the turn model says the speaker has finished; otherwise leave it to the gateway.

        A wrong "finished" at a mid-sentence pause splits the sentence, and the gateway decodes the two
        pieces apart -- the accuracy cost ``_COMMIT_DELAY_S`` describes. A wrong "not finished" costs
        nothing but time: the gateway's endpoint ends the segment as it would have anyway.
        """
        state, _ = await self._turn_analyzer.analyze_end_of_turn()
        if state == EndOfTurnState.COMPLETE:
            await self._commit_on_vad()

    async def _cancel_pending_commit(self) -> None:
        task, self._commit_task = self._commit_task, None
        if task is None or task.done():
            return
        cancel = getattr(self, "cancel_task", None)
        if cancel:
            await cancel(task)
        else:
            task.cancel()

    async def _delayed_commit(self, stop_secs: Optional[float] = None) -> None:
        delay = self._commit_delay_s
        if delay is None:
            # vad=False: end the line after the silence the server's own line ending waits, of
            # which the VAD has already counted its stop_secs (0.2 s on pipecat 1.x). A pipecat
            # whose frame does not say waits the whole of it after the stop, never less.
            try:
                counted = max(0.0, float(stop_secs or 0.0))
            except (TypeError, ValueError):
                counted = 0.0
            delay = max(0.0, self._line_silence_s - counted)
        if delay:
            await asyncio.sleep(delay)
        await self._commit_on_vad()

    async def _commit_on_vad(self) -> None:
        """The speaker stopped and stayed silent: finalise now, not after the silence timer.

        The same audio reaches the same decoder; it is only finalised sooner. The tail held in
        ``_audio_buffer`` goes first, or the last words could miss the segment being finalised.
        """
        conn = self._conn
        if conn is None or conn.is_closed:
            return
        if self._audio_buffer:
            tail = bytes(self._audio_buffer)
            self._audio_buffer.clear()
            try:
                await conn.send_audio(tail)
            except Exception as exc:  # noqa: BLE001 - the gateway's timer still ends the turn
                logger.warning("ShunyalabsSTTService: tail send before commit failed: %s", exc)
                return
        if hasattr(self, "request_finalize"):
            self.request_finalize()
        self._awaiting_commit_final = True
        self._next_commit_reason = "turn model" if self._turn_analyzer is not None else "vad stop"
        await self.commit()

    async def _push_transcription(self, frame: TranscriptionFrame, refined: bool,
                                  finalized: bool = False) -> None:
        """Push a final from the ordered dispatch queue, marking it finalized when it ends the utterance.

        ``finalized`` comes from the gateway: the final ended the utterance (end_of_utterance), or an
        utterance_end closed one held at the segment cap. It is not set on connections that have
        shown a final_refined, since the raw final is then not the last text for its segment.
        A commit's answer is marked as well, through pipecat's own finalize handshake:

        Runs on the queue, so the mark lands on the frame that answers the commit and never on an
        earlier final still waiting to be delivered. The answer is the first raw final after the
        commit, code-switch or not: a refinement only follows on plans that include it, and the
        ``ready`` echo does not say whether this one does, so waiting for it would hold every
        turn on the plans without it. A refinement that does arrive is pushed as before.
        """
        if finalized and _HAS_FINALIZED and not refined and not self._refine_seen:
            frame.finalized = True
        if self._awaiting_commit_final and not refined:
            self._awaiting_commit_final = False
            if hasattr(self, "confirm_finalize"):
                self.confirm_finalize()
        meta = self._ct_meta.pop(id(frame), None) if (self._ct_meta and not refined) else None
        await self.push_frame(frame)
        if meta is not None and self._ct is not None:
            self._ct.final_handed_on(meta[1], meta[0])

    # ------------------------------------------------------------------
    # Audio ingestion
    # ------------------------------------------------------------------

    async def run_stt(self, audio: bytes) -> AsyncGenerator[Frame, None]:
        """Buffer and forward raw PCM bytes to the gateway.

        Small audio frames from the pipeline are accumulated until at
        least ``min_send_bytes`` are available, then sent as a single
        chunk. Every byte held here is latency in front of the gateway, so the
        block is deliberately small (100 ms at 16 kHz by default); the gateway
        reads silence per frame it is fed and handles small frames fine.

        Transcription results arrive asynchronously via the event
        handlers registered in :meth:`_connect`.
        """
        if self._turn_analyzer is not None:
            # The audio the gateway gets, labelled with the VAD's view of it. Its own silence
            # timeout (append_audio returning COMPLETE) is ignored: by then the gateway has ended
            # the segment.
            self._turn_analyzer.append_audio(audio, self._vad_speaking)
        # Proactively re-open a dropped socket before buffering more audio,
        # so a mid-call disconnect (e.g. a transient network blip) recovers
        # transparently instead of silently dropping the rest of the utterance.
        if self._ended:
            yield  # the call has ended: no new connection for audio still arriving
            return
        if self._ct is not None:
            self._ct.audio_in(len(audio))
        if not self._conn or self._conn.is_closed:
            async with self._reconnect_lock:
                if not self._conn or self._conn.is_closed:
                    try:
                        await self._connect()
                    except Exception as exc:
                        logger.error("ShunyalabsSTTService reconnect failed: %s", exc)
                        self._ev("reconnect failed", error=type(exc).__name__)
                        yield
                        return

        self._audio_buffer.extend(audio)
        while len(self._audio_buffer) >= self._min_send_bytes:
            chunk = bytes(self._audio_buffer[:self._min_send_bytes])
            del self._audio_buffer[:self._min_send_bytes]
            try:
                await self._conn.send_audio(chunk)
            except Exception as exc:
                logger.warning("ShunyalabsSTTService send failed (%s); reconnecting", type(exc).__name__)
                self._ev("send failed, reconnecting", error=type(exc).__name__, bytes=len(chunk))
                failed = self._conn
                async with self._reconnect_lock:
                    if self._conn is failed:
                        # Close the broken socket, then open a new one. A reconnect that fails
                        # keeps this chunk at the front of the buffer for the next attempt.
                        self._retire_conn(failed)
                        try:
                            await self._connect()
                        except Exception as exc2:  # noqa: BLE001
                            logger.error("ShunyalabsSTTService reconnect failed: %s", exc2)
                            self._ev("reconnect failed", error=type(exc2).__name__)
                            self._audio_buffer[:0] = chunk
                            yield
                            return
                await self._conn.send_audio(chunk)
            if self._ct is not None:
                self._ct.audio_sent(len(chunk))
        yield  # async generator — no frames yielded synchronously
