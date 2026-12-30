# Changelog

All notable changes to the Shunyalabs Python SDK and plugins are documented here.

## [Unreleased]

### Fixed

- **Pipecat TTS: words of a stopped reply are no longer spoken with the next one.** When the caller interrupts and
  the bot still passes on a few words of the old reply, those words waited in the plugin and were spoken in front of
  the next reply. They are now dropped when the next reply starts. Nothing changes without an interruption.

## [shunyalabsai 1.1.3] - 2026-12-30

### Fixed

- **`TTSResult.sample_rate` is now the audio's real sample rate.** It always said 16000, while the audio is 24000 Hz
  (8000 Hz for `mulaw` and `alaw`), so audio played at that rate sounded slow and deep. The rate is now read from the
  audio itself. If your code replaced the wrong value with 24000 by hand, it keeps working.
- **`TTSResult.duration_seconds` is now the audio's real length.** It was always 0.
- **`play()` plays at the audio's own rate.** Without a `sample_rate` it played everything at 16000 Hz, and it played a
  WAV file's header as a click. `mulaw` and `alaw` now play correctly. For `mp3`, `ogg_opus` and `flac`, which it
  cannot decode, it now says so instead of playing noise. A `sample_rate` you pass is still used as given.
- `stream_to_file()` returns the sample rate of the audio it saved.
- The `extras` install now includes numpy, which `play()` needs, and the messages about missing packages name
  `shunyalabsai`, not the old package.

## [pipecat-shunyalabsai 1.1.15, livekit-plugins-shunyalabsai 1.1.9] - 2026-12-17

### Changed

- **The live call log is now off by default** (`log_timing=False`). The end-of-session summary stays on by default,
  so each call still logs one summary at the end. Pass `log_timing=True` to get the detailed log back while you
  debug a call. Nothing else changes: transcripts, timing and the settings sent to the server are the same.

## [shunyalabsai 1.1.2, pipecat-shunyalabsai 1.1.14, livekit-plugins-shunyalabsai 1.1.8] - 2026-12-16

### Added

- **End-of-session summary**: at the end of each call the plugins log one summary, so a slow call can be read
  line by line from your own logs: where each line ends in the call, when its audio reached our server, how far
  behind the clock the audio was by then, and our STT time (end of speech to final text), plus totals (STT time
  p50/p90/max, audio received against clock time, the largest gap between audio packets). Numbers only, never
  text. On by default (`session_summary=True`); pass `session_summary=False` to turn it off. The SDK gets
  `StreamingConfig(session_summary=True)`, the `session_summary` message type (`StreamingSessionSummary`) and
  `format_session_summary()`. Needs `shunyalabsai` 1.1.2; with an older core the plugins ask for nothing and
  behave exactly as before. Servers without the summary ignore the request.
- **Client-side checks in the summary**: the same log line also says how this machine did: whether audio reached
  the plugin on time and whether the plugin sent it on time (how far behind the clock each was at the end, and at
  worst), how fast each final was handed to the pipeline, and the event loop delay (p50/p90/max, and how often it
  went over 0.5 s). The SDK gets `ClientTiming`. These are logged even when the server sends no summary.
- **Live call log** (`log_timing`, on by default), so a call can be debugged from the bot's own logs. Every line
  carries the client's clock time to the millisecond: connecting (time to open, session id, the settings the server
  applied); every message from the server (partials, finals with language, confidence, audio length and whether
  they end the utterance, utterance ends, refined finals, errors); every commit and end the plugin sends, and why;
  in Pipecat, the pipeline's VAD start and stop, user and bot speaking and interruptions, and per turn the time from
  the end of speech to the final coming back (what Pipecat's own STT latency metric measures); once a second, the
  audio sent (packets, seconds of audio, how far behind the clock, the largest gap between packets); any event loop
  stall over 0.5 s; reconnects, send failures, and the disconnect with totals. The end-of-session table gains, per
  line, when the plugin sent the end of that speech, when its final came back, and the round trip. INFO level,
  numbers and lengths only, never transcript text. `log_timing=False` turns it off.
- **The whole Pipecat pipeline in the same log** (part of `log_timing`): the STT service adds one observer to its
  pipeline (Pipecat's own observer mechanism, off the frame path), so the log shows the rest of the bot too, with
  no change to the bot's code: when audio first enters the pipeline and the path it takes to the STT; every 5 s
  the audio that came in, how much of it reached the STT, how long it took to get there and the largest gap (a
  warning if none reached the STT, for example a muted or switched STT); each LLM request (number of messages),
  first LLM text, end of response (characters), tool calls and results; TTS started, first audio and stopped
  (seconds of audio); bot audio produced every 5 s; interruptions, user mute, service switches and errors;
  Pipecat's metrics frames (TTFB, processing time, token and character usage, turn model) when the bot has metrics
  on; one line per turn from the end of the user's speech to the final, the LLM request, the first LLM text, the
  first TTS audio and the bot speaking (voice to voice); and totals when the call ends. Numbers only, never
  transcript, prompt or reply text. Works on Pipecat 0.0.90 to 1.18.
  The final's line and the turn line also count the partials that arrived after the VAD stop
  (`partials_after_vad_stop`, `stt_partials_after_speech_end`) and give the time from the last partial to the
  final. One or two are normal (a partial already on its way when speech stopped). More means the caller kept
  talking quietly and the VAD missed it, so a long wait from the VAD stop is speech, not STT delay.
- **`vad=False`**: turns our server's line ending off, for bots whose own VAD should decide where each line ends.
  The server then never ends a line on silence. The Pipecat plugin commits at each VAD stop, after the same
  silence the server would have waited (`endpoint_silence_ms`, 700 ms by default, counting the VAD's own
  `stop_secs`), so line ends and latency stay the same; `commit_delay_s` overrides the wait. The LiveKit plugin
  ends a line on each `flush()`. Without a commit, a line ends only at the server's length cap. Leaving `vad`
  unset keeps the server's line ending exactly as before. `StreamingConfig(vad=False)` in the SDK.
- The connect log line now shows the session id ("connected (session=...)") once the server sends it.
- **`boost_phrases` for streaming**: up to 10 names or terms the caller is likely to say (people, brands, exam
  and product names). The recognizer favours them. `StreamingConfig(boost_phrases=...)` in the SDK,
  `ShunyalabsSTTService(boost_phrases=...)` in the Pipecat plugin and `STT(boost_phrases=...)` in the LiveKit
  plugin. A list, or one `"A||B"` string; blanks and repeats are dropped, the first 10 are kept (with a warning
  past 10, the server's own limit). Sent as the server's existing `boost_phrases` field.
- Unset (the default) sends nothing new: the config frame is exactly as before.
- The plugins carry the option themselves, so they work with `shunyalabsai` 1.1.0 and later; 1.1.2 is not required.

### Fixed

- **A failed send left the old socket open** (Pipecat plugin, 1.1.13 and earlier). After a send failed, the
  plugin opened a new connection without closing the old one, so the old session kept running on our server and
  its receiver kept handing results to the service. The old socket is now closed (in the background, so audio
  never waits on it), its frame dispatcher is stopped, and if the reconnect itself fails the audio is kept for the
  next attempt instead of being dropped.
- **Turns waited up to ~6 s on Pipecat 1.5 to 1.7** (Pipecat plugin 1.1.12 and 1.1.13). When the bot passes no
  `user_turn_strategies`, the plugin recommends Smart Turn with a 1.5 s fallback. Pipecat applies that after the
  StartFrame has passed, and up to 1.7 the new analyzer never got the sample rate, so it failed on every silent
  frame after speech ("float division by zero") and the silence fallback never counted: a turn the model called
  unfinished waited for more speech. The plugin now gives the analyzer the pipeline's input rate. Measured from a
  laptop on Pipecat 1.7 against live, 10 sessions: pipeline errors 2462 -> 0; the LLM asked after the end of speech
  p90 5.9 s -> 1.7 s, worst 6.1 s -> 3.0 s; transcripts identical. Pipecat 1.8+ set the rate itself and is
  unchanged.
- The server repeats `utterance_end` every ~0.7 s through a long silence. The live log now shows only the one
  that closes a line and reports the rest as a count in the disconnect line.

### Measured

- Hindi-led Hinglish streams with names and terms (64 sentences, clean and phone audio, Hinglish model on
  asrv2prod settings): names found 67% -> 83% (clean) and 50% -> 67% (phone); all terms 81% -> 87% and
  75% -> 81%. No list term appeared where it was not spoken, and an unrelated list did not hurt 106 natural
  Hinglish clips.

## [pipecat-shunyalabsai 1.1.13] - 2026-12-12

Pipecat plugin only. Older pipecat support; no behaviour change on pipecat 1.x.

### Fixed

- **The plugin did not import on pipecat before 1.0 (seen on 0.0.98).** `import pipecat_shunyalabs` failed
  with `No module named 'pipecat.turns'`, because the package imported `ShunyaUserTurnStrategies`, which needs
  pipecat's user turn strategies. That helper now loads only where pipecat has them; elsewhere calling it
  raises a clear `ImportError`, and the STT and TTS services work as before. Live check 12 Dec on pipecat
  0.0.98 against asrv2prod and ttsv2: 8 of 8 sentences voiced, 3 of 3 utterances transcribed.
- **`commit_on_turn_end=True` raised `AttributeError` on pipecat before 1.0** at the first VAD start: the VAD
  frames there carry no `start_secs`. The timing hint is now passed only when pipecat has it.
- The `pipecat-ai` lower bound was 0.0.30, never tested. It is now 0.0.90, the oldest version tested.

### Tests

- The plugin tests now pass on every pipecat tested: 0.0.90, 0.0.95, 0.0.98, 1.0.0, 1.8.1, 1.16.0, 1.17.0
  and 1.18.0, 0 failures. The failures listed on 1.0.0 and 1.8.1 for 1.1.12 were in the tests, not the
  plugin, and 1.1.12 passes the corrected tests there too:
  - pipecat 1.0 to 1.8 split sentences with nltk's `punkt_tab`, which pipecat downloads when it is imported.
    The test containers had no network, so the short-sentence tests failed. A client with network, or with
    the data installed, is not affected.
  - The `ShunyaUserTurnStrategies` tests drove pipecat's stop strategy without opening a turn, which pipecat
    1.8 needs before its timer fires. A pipeline always has the turn open at that point.
  - On pipecat 0.0.98, `run_test` returns frames only when their expected types are given, its
    `TranscriptionFrame` has no `finalized`, its VAD frames no timings, and a markup test fed "Okay." and
    "Got" with no space between them, which that pipecat reads as one sentence. A model streams " Got".

## [pipecat-shunyalabsai 1.1.12] - 2026-12-12

Pipecat plugin only. STT turn-taking; TTS unchanged.

### Fixed

- **A bot moving to this service from another STT provider could wait 3 s before answering, on about 1 turn
  in 4.** Since pipecat 1.16 an STT service can recommend the user turn strategies, and the user aggregator
  applies them when the bot passes none. Sarvam, Deepgram Flux, AssemblyAI, Speechmatics, Soniox, Gladia and
  OpenAI do; this service did not, so such a bot fell back to pipecat's defaults: Smart Turn v3 with a 3 s
  silence fallback. Whenever the model called a finished sentence unfinished, the turn waited those 3 s
  although the final transcript was already in. The service now recommends pipecat's own default with a
  1.5 s fallback (`smart_turn_stop_secs`, default 1.5; `None` recommends nothing). Start strategies and
  barge-in are pipecat's defaults, unchanged. A bot that passes its own `user_turn_strategies` keeps them.
  Measured 12 Dec against asrv2prod with a bot built as EnableX builds theirs (pipecat 1.16, the pipeline's VAD on
  the user aggregator, no turn strategies, language auto), English, Hindi and Hinglish, clean and phone
  audio, 81 sessions (243 turns) per version: turns waiting 2.5 s or more 59 -> 0; slowest tenth of LLM
  turns English 3.44 -> 1.91 s and Hinglish 3.46 -> 1.96 s, Hindi unchanged at 1.45 s; transcripts,
  barge-in and the turns that reach the LLM whole unchanged (0 broken, 2 fixed). With the recommendation
  off (`smart_turn_stop_secs=None`) 1.1.12 behaved as 1.1.11 on every turn.
- **A long sentence could reach the LLM as two turns.** The gateway cuts a segment at its length cap
  (about 5 s); the plugin held the cut piece and then pushed it and the closing final as two
  transcriptions. A turn pipecat had already judged complete ended on the first piece, and the second
  opened another turn, so the bot answered half a sentence and then the rest (1 of 216 turns with a 1.5 s
  Smart Turn fallback, 12 Dec; possible with the 3 s default when the final comes later still). The pieces
  of an utterance now go out joined as ONE transcription, marked finalized.
- With `emit_turn_frames=True` the service now also recommends `ExternalUserTurnStrategies`, the only
  strategies that consume its turn proposals, so that option no longer needs them passed by hand on
  pipecat 1.16+.
- Checked on pipecat 1.18.0, 1.17.0, 1.16.0 and 1.8.1 (recommendation applied) and 1.0.0 (no turn
  recommendations there, so nothing is recommended and behaviour is as in 1.1.11). The plugin tests pass and
  fail exactly as with 1.1.11 on every one of them.

## [pipecat-shunyalabsai 1.1.11] - 2026-12-03

Pipecat plugin only.

### Fixed

- **A sentence the TTS service refused cut the start off the next sentence.** On an `error` event
  `run_tts` raised `SynthesisError`. pipecat speaks a sentence from inside its loop over the LLM token that
  completed it, so the raise also dropped the rest of that token and the next sentence lost its first
  letters: "Is this a good time" went out as "Igood time" (a customer call, 3 Dec, pipecat 1.16, SSML the
  service could not parse). A refused sentence now ends only its own utterance: a warning and a non-fatal
  `ErrorFrame` name it, and the next sentence is spoken whole on the same socket. A refused sentence gets no
  `done`, so none is awaited: a `cancel` puts the socket back in step, and if the service does not confirm
  within 1 s the socket is dropped and the next sentence opens a new one. A socket that fails mid-sentence
  is handled the same way.
- **The TTS socket could stay open for 30 minutes after a call.** 1.1.10 closed it in `stop()`, which
  pipecat runs before it speaks the text still waiting at `EndFrame`, so that text opened a new socket that
  nothing closed. A teardown that reached the service without a `CancelFrame` (a cancel held up by a slower
  processor ahead of it) never closed it either. The service closed such sockets at its 30 minute idle
  timeout (two customer calls on 3 Dec, 31 minutes each, while their STT sessions closed with the call).
  The socket now closes once the `EndFrame` has been handled, on `CancelFrame` and in `cleanup()`, and no
  socket opens after that. Within a call the one socket is kept as before. The STT connection also closes
  in `cleanup()` and does not reconnect for audio that arrives after the end; STT is otherwise unchanged.
- **A one or two word sentence could come out as a laugh or a garbled sound.** pipecat hands the service
  one sentence at a time, so "Hello!" or "Sure!" at the start of a reply was synthesised on its own. The
  model pads the length of anything under about 2 s and sometimes fills the padding with a laugh or noise;
  a customer heard a laugh before "యువర్ వెల్కమ్!". Measured on the service, 16 renders each: alone, "Sure!"
  came out clipped ("Shor") 7 times and Telugu "అవును" and "యువర్ వెల్కమ్" turned into noise; joined to the
  next sentence there was no laugh or noise in 64 renders, and "Sure, let me check that for you." was right
  16 times out of 16. A sentence of up to three words (and 20 characters) is now spoken together with the
  next sentence of the reply. A short sentence that ends the reply, or a reply that is only a short
  sentence, is still spoken on its own. Text with markup (SSML) is never part of a join: an LLM's SSML
  often reaches the service in pieces that do not parse on their own ("<speak> Great!"), and a sentence
  joined to a piece the service refuses would go unspoken with it.
- New option `join_short_sentences` (default `True`); `False` keeps the 1.1.10 behaviour. Works with
  pipecat 0.0.100 and later; with older pipecat, or with token aggregation, sentences are spoken as before.

### Changed

- The `client` tag in the STT and TTS init frames (and the TTS socket's User-Agent) now also names the
  pipecat version, e.g. `pipecat-shunyalabsai/1.1.11 pipecat-ai/1.16.0`, so the services can tell which
  pipecat a session runs on.

### Measured

Real pipecat 1.16 pipeline next to a copy of the TTS service: scripted LLM streaming tokens, the STT fed
recorded Hinglish turns in real time, a fake speaker. 1.1.10 and 1.1.11 the same day, one run at a time.

- A customer's real replies of 3 Dec (48 sentences, 5 refused by the service as it was before its SSML
  fix): 1.1.10 lost 80 characters from the start of the sentences after the refused ones, and three replies
  never finished (no end of reply within 90 s). 1.1.11 lost nothing, no reply stalled, one socket for the
  whole call.
- Refused sentences in the middle of replies: 1.1.10 sent "Igood time" and "I you were looking" (9
  characters lost); 1.1.11 none. Three refused sentences in a row, then normal ones: 1.1.10 lost 25
  characters, 1.1.11 none, and every sentence after them was spoken.
- End of call, from the service's session records. `EndFrame` while text was still waiting: 1.1.10 closed
  its socket, then opened a new one for that text and left it open; 1.1.11 closed its one socket 5.7 s
  later, when the pipeline finished. A processor ahead of the TTS that holds the `CancelFrame` past
  pipecat's 20 s cancel timeout: 1.1.10 left the TTS socket open while the STT closed, the pattern seen on
  the customer's calls; 1.1.11 closed both at 20.0 s, when the pipeline ended. A plain `EndFrame`, a
  `CancelFrame` and a cancelled runner: both versions closed at once.
- A TTS service worker restarted in the middle of a call: 1.1.11 opened a new socket and the call went on,
  nothing lost.
- Eight short replies: 14 clips became 8, one to three word clips 9 became 3, 4 s less audio (the padding
  of one-word clips). First audio median 0.18 s before, 0.31 s now (a short opening sentence waits for the
  sentence after it). A short sentence before a refused SSML piece: joined, it went unspoken too; with the
  markup rule it is spoken.
- Barge-in: no audio of the interrupted reply after the interruption, in either version.
- A call of 11.5 minutes with 6 minutes of speech (60 replies): one socket for the whole call in both
  versions, closed when the call ended, nothing lost; 129 clips became 102.
- Against the live TTS service, after its SSML fix: the sentence after a refused one went out from 1.1.10
  as "S" and "D" ("Shall we talk about the budget?", "Does that work for you?"), from 1.1.11 whole.
  `EndFrame` with text still waiting: 1.1.10 left a second socket open, 1.1.11 closed its one socket when
  the pipeline finished. The customer's replies of 3 Dec (no longer refused), plain `EndFrame`,
  `CancelFrame` and barge-in: the same in both versions, and every session closed as the call ended.
- The STT and TTS services accept and log the new client tag. Plugin unit tests: 78 passed on pipecat 1.16.

Earlier, 17 Nov, short sentence join only:

- Six real customer replies, five of them opening with "Hello!": "Hello!" now goes out with the sentence
  after it. The five replies are 0.1 to 2.5 s shorter in total (no padded one-word pieces), nothing is
  dropped (speech recognition of both versions scores the same). First audio 0.22-0.25 s before, 0.26-0.37 s now.
- Five Telugu and English replies streamed token by token: short opening sentences joined. First audio
  0.30-0.41 s before, 0.48-0.85 s now: a short opening sentence waits until the sentence after it arrives.
- An interruption while a short sentence was waiting: it is dropped and the next reply plays normally.
- Token aggregation is unchanged. Unit tests: 196 passed on pipecat 1.16; on pipecat 0.0.100 the new tests
  pass and the other results match 1.1.10.

## [pipecat-shunyalabsai 1.1.10] - 2026-11-14

Pipecat plugin only. Found by a real pipecat 1.16 pipeline test from a laptop against the live services
(fake microphone and speaker, the pipeline's VAD, scripted LLM), 1.1.6 and 1.1.9 in both turn setups.

### Fixed

- **Default setup (transport VAD + pipecat's turn strategies): long turns could be split.** pipecat waits a
  fixed time after the VAD stop for a transcript not marked `finalized` (its own guess, 1.0 s), and the
  gateway's final lands about 1.0-1.1 s after speech ends at the 700 ms endpoint. Measured: 1 of 11 (1.1.6)
  and 2 of 11 (1.1.9) long Hinglish turns closed 18 ms to 0.13 s before their last final; the bot answered
  only that tail. A final that ends an utterance is now marked `finalized`, which ends the wait when it
  arrives, and the service declares `ttfs_p99_latency=1.5` for the cases where none comes.
- **A final cut at the segment length cap** (end_of_utterance false) is held until the rest of the utterance
  arrives or `utterance_end` says it ended, so it is never taken as a whole turn.
- **Message order.** The SDK ran the plugin's plain-function callbacks in its thread pool, one job per
  message, so `utterance_end` could be handled before the `final` sent ahead of it (measured: stop, start,
  stop, then the transcript). The callbacks are now coroutines, run on the loop in arrival order (as in
  livekit-plugins-shunyalabsai 1.1.5).
- **`emit_turn_frames=True`: the bot could not be interrupted** (0 interruptions in every such session,
  with or without a VAD), and the stop frame could overtake the transcript. On pipecat 1.16+ the service
  now proposes turns (`ProposedUserStartedSpeakingFrame` / `ProposedUserStoppedSpeakingFrame`); the user
  turn strategies announce them and broadcast the interruption, and the stop proposal stays behind the
  transcripts queued before it. Older pipecat gets the direct frames as before.

### Not changed

- TTS. 1.1.9's sentence-gap fix measured again: 1.1.6 left 0.14-0.29 s of silence between sentences (81
  gaps, 26 s, over 13 real customer replies), 1.1.9 none.

## [livekit-plugins-shunyalabsai 1.1.7] - 2026-11-14

LiveKit plugin only. Found by running a real LiveKit `AgentSession` with `turn_detection="stt"` against the live
services after 1.1.6 shipped.

### Fixed

- **Regression in 1.1.6 with `turn_detection="stt"`: a turn could stay open until the caller spoke again.** A
  final cut at the service's segment length cap that lands at the end of speech says `end_of_utterance: false`,
  and the service then sends only `utterance_end`. Up to 1.1.5 LiveKit committed that turn from the transcript
  alone; 1.1.6's `START_OF_SPEECH` reopened the turn, so LiveKit waited for an `END_OF_SPEECH` that never came,
  and merged the turn with the caller's next one (measured live: a 4.5 s Hinglish clip, user shown as speaking
  for 24 s). The plugin now also ends an open turn on `utterance_end`. Measured live on the same clip: 1.1.5
  committed 0.50 s after the final, 1.1.7 0.87 s after it; turns that end on a normal final are unchanged.
- **1.1.6's noise fix now works on the real service.** It closed the turn on an empty final, but the service
  suppresses empty finals by default, so a dropped noise final leaves only `utterance_end`, which now closes it.

### Documentation

- `clause_first` helps only when the opening clause has at least 12 words (the service's
  `TTS_REALTIME_FIRST_WORDS`) and the text is still arriving. Measured live with an 18-word opening clause at
  ~20 words/s: first audio 2.50 s to 1.31 s (Hinglish) and 2.55 s to 1.38 s (Hindi); with a 7-word opening
  clause, no change.
- LiveKit's `aec_warmup_duration` (default 3 s) hides the caller's audio from the STT during the start of every
  agent reply; with `turn_detection="stt"` and no VAD, speech in that window is lost and cannot interrupt.

## [livekit-plugins-shunyalabsai 1.1.6] - 2026-11-14

LiveKit plugin only; core stays at 1.1.1, Pipecat at 1.1.9. Closes the two gaps left after 1.1.5. With
`quality` and `clause_first` unset and VAD turn detection, the plugin behaves as 1.1.5.

### Added

- **TTS `quality`** (`"low"` / `"medium"` / `"high"`), sent in the real-time session's init and in the batch
  request when set. Same meaning as the Pipecat option.
- **TTS `clause_first`**, sent in the real-time session's init when set. Same meaning as the Pipecat option.
- **STT `START_OF_SPEECH`.** Sent once per turn, on the first partial with text, or on a final with text
  when no partial came first (a short "Yes." can arrive as a final alone). LiveKit uses it only with
  `turn_detection="stt"`, where it marks the user as speaking, records when the turn started and stops a
  pending end-of-turn from firing while the user is still talking.

### Changed

- **An empty final now closes a turn that partials opened.** The service drops a short unsure final (a
  cough, a click) and sends an empty one instead; without this, `START_OF_SPEECH` from the partials would
  have left the user marked as speaking. With no turn open, an empty final still produces no events.

## [livekit-plugins-shunyalabsai 1.1.5] - 2026-11-13

LiveKit plugin only; core stays at 1.1.1, Pipecat at 1.1.9. Brings over the Pipecat changes since 1.1.0
that apply to LiveKit. With `speed` left at 1.0 the plugin behaves as 1.1.4.

### Changed

- **`speed` now reaches the real-time stream.** It was sent only on the batch path, so every streamed
  reply spoke at 1.0. It is now in the session's init message when not 1.0. Measured on the live service
  (Hinglish, voice Meera, a four-sentence reply): 18.3 s at 1.0 and 16.7 s at 1.1 (9% shorter), the last
  word of every sentence intact when transcribed; 1.1.4 gave 18.4 s at both.
- **STT events reach LiveKit on the event loop, in the order the service sent them.** The handlers were
  plain functions, which the core runs in a thread pool, one job per message, so a partial and the final
  right behind it could arrive in either order and the event channel was written from a worker thread.
  They are now coroutines. Live, 8 caller clips (Hindi, English, mixed, short answers) with
  `codeswitch=True`: the same transcripts as 1.1.4 on all 8, final within 20 ms of 1.1.4's timing.

### Added

- **The plugin names itself to the services.** The STT and TTS init messages carry
  `"client": "livekit-plugins-shunyalabsai/<version>"` (from the package version), and the TTS socket sends
  the same string as its User-Agent. Both services' session logs show it.

### Documentation

- The ASR default `endpoint_silence_ms` is 700 ms (since 2026-11-12); `language="hinglish"` and what
  `codeswitch` does with it; `pip install livekit-plugins-shunyalabsai` in the module docstrings.

### Not brought over

- Pipecat's pacing loop, pre-buffer, look-ahead, frame queue, turn strategies and turn-commit options.
  LiveKit plays the audio itself, already sends text as it arrives and keeps its socket on barge-in
  (1.1.4), and has no turn latch. Measured live: no gap between sentences, barge-in reuses the socket.

## [pipecat-shunyalabsai 1.1.9] - 2026-11-13

Pipecat plugin only; core stays at 1.1.1, LiveKit at 1.1.4. No change in behaviour.

### Added

- **The plugin names itself to the services.** The STT and TTS init frames carry
  `"client": "pipecat-shunyalabsai/<version>"` (read from the package version), and the TTS socket sends
  the same string as its User-Agent, so the services can log which plugin version a customer runs.
  Services that do not read the field ignore it (checked on the live TTS service: `ready` and audio as
  before).

## [pipecat-shunyalabsai 1.1.8] - 2026-11-12

Pipecat plugin only; core stays at 1.1.1, LiveKit at 1.1.4. 1.1.7 was not published, so 1.1.8 carries it.

### Fixed

- **No more silence between sentences.** pipecat calls `run_tts` once per sentence and waits for it to
  return, and `run_tts` used to return only after the sentence had been paced out, so the next sentence
  was sent only then and every sentence boundary waited for its first audio plus the round trip. Once a
  sentence has fully arrived, the last `lookahead_ms` (new, default 800) is now released at once and
  `run_tts` returns, so the next sentence is synthesised while this one plays and continues from where
  it ends. Pacing is unchanged otherwise; downstream holds at most `lookahead_ms`, which pipecat clears
  on an interruption, and a barge-in still sends `cancel`, which drops queued and in-flight audio on the
  service. Replayed through the plugin code with the measured service timings (26 sentences in 8
  replies) and a 95 ms India-Singapore round trip: silence at each sentence boundary 274 ms median (312
  max) -> 0 ms; with jitter and 5% chunk loss 275 ms (599 max) -> 0 ms.
- **The pre-buffer is paid again whenever playback has run dry**, not only at the start of a session
  and after a barge-in. A new reply used to start on the first 200 ms chunk, which a lost packet in the
  second chunk outran: with a 300 ms retransmit in the second chunk of every sentence, 125 audible gaps
  (worst 116 ms) in 1.1.7, none in 1.1.8. First audio of a reply is unchanged with normal delivery
  (318 -> 318 ms median, 5% chunk loss 324 -> 328 ms); it waits for the second chunk instead of stuttering
  when that chunk is late (+95 ms or +300 ms in those loss cases).

### Changed

- Docstrings: asrv2prod's default `endpoint_silence_ms` is 700 ms since 2026-11-12 (was 1000 ms), about
  0.29 s faster per turn with WER flat on FLEURS Hindi and English.

### Note on `speed`

- The service started honouring `speed` on 2026-11-12, but it currently cuts the last word of each
  sentence (a fix is in progress on the service). Leave `speed` at 1.0 until that fix is live.

## [pipecat-shunyalabsai 1.1.7] - 2026-11-12

Pipecat plugin only; core stays at 1.1.1, LiveKit at 1.1.4. With `speed` left at 1.0 and the new turn
option off, the plugin behaves as 1.1.6.

### Changed

- **`speed` now reaches the TTS service.** It was documented as inert on the real-time path. When not 1.0 it
  is sent in the init message, so it applies for the whole session; the service clamps it like the batch
  API and keeps the pitch. Checked on the live service: an init with `speed` gets `ready` and audio as
  before, and a service without speed support ignores the field.
- **`base_url` is reported instead of silently dropped.** It is not a parameter of
  `ShunyalabsTTSService` (the stream endpoint is `url`), so it is now taken out of the arguments handed to
  pipecat and logged as unused. The connection is unchanged: `wss://ttsv2.shunyalabs.ai/v1/realtime`.

### Documentation

- The TTS pre-buffer default is 320 ms (8 frames), not 480 ms as the docstring said, and stays 320 ms.
  Measured on the TTS host, 18 turns: the service sends 200 ms chunks, a whole sentence in one burst
  (first chunk 0.21-0.32 s after flush, the rest within 7 ms), so any value up to 200 ms starts on the
  first chunk and 240-400 ms on the second. Replayed with a 95 ms India-Singapore round trip, TCP slow
  start after idle and jitter, starting on the first chunk underran whenever a packet of the second chunk
  was lost (by up to 0.22 s); starting on the second never underran, and costs at most one round trip.
- `pip install pipecat-shunyalabsai` in the module docstring (it named the old `pipecat-shunyalabs`).

### Added (off by default; measured, not recommended)

- **`commit_on_turn_end`, with `turn_analyzer` and `turn_commit_languages`.** At each VAD stop the plugin
  asks a turn model (pipecat's Smart Turn v3.2 by default) whether the speaker has finished; if so it
  commits the segment at once and marks the answering final `finalized`, otherwise the gateway's 1000 ms
  endpoint ends the segment as before. Measured live against 1.1.6 with the pipeline's VAD in front (stop 0.2 s),
  30 clips per language in ten languages, plus the same clips with 0.6 s of silence inserted mid-sentence:
  the final arrives about 0.6 s sooner (English p50 1.00 -> 0.41 s, Hindi 1.01 -> 0.40 s, Hinglish 1.28 ->
  0.69 s), but the model called 58-89% of the pauses inside a clip finished, so sentences were split and
  WER/CER rose in every language on both sets (English CER 1.8% -> 5.5%, Hindi 5.4% -> 6.2%, Hinglish
  folded CER 22.8% -> 28.0%; split clips English 0 -> 7, Hindi 2 -> 13). Restricting it to Smart Turn's
  training languages does not help: English, Hindi and Bengali fail like the rest. Default stays off.

## [livekit-plugins-shunyalabsai 1.1.4, shunyalabsai 1.1.1] - 2026-10-24

LiveKit plugin and core; Pipecat stays at 1.1.6.

### Fixed

- **Hinglish TTS works through the SDK.** `TTSConfig.language` was capped at 3 characters, so
  `"hinglish"` was rejected on both batch and streaming. The cap is now 16 (core 1.1.1).

### Changed

- **LiveKit TTS streams keep their connection and start speaking while the LLM is still writing.**
  Each segment used to open a new `/v1/realtime` socket (connect + ready ~0.6 s before any text) and
  held all text until flush. A `TTS` now keeps a pool of open sessions (`prewarm()` opens one before the
  first turn; `aclose()` closes the pool), each pushed delta goes to the gateway at once, LiveKit's flush
  becomes the gateway's `flush`, and its `done` ends the segment. Interruption sends `cancel` and drains
  to `cancelled` before a session is reused; a socket found dead before any audio is replaced and the
  turn replayed. `synthesize()` (batch) is unchanged. Measured against the live gateway, 3 multi-sentence
  replies x 2 voices, first audio p50: whole reply English 0.61 -> 0.22 s, Hindi 0.63 -> 0.25 s, Hinglish
  (was failing) 0.26 s; LLM-streamed reply (20 words/s) English 1.94 -> 0.47 s, Hindi 2.02 -> 0.51 s,
  Hinglish 0.51 s. No audio frame late by more than 40 ms; round-trip CER unchanged within noise.

## [livekit-plugins-shunyalabsai 1.1.3] - 2026-10-24

LiveKit plugin only; core stays at 1.1.0, Pipecat at 1.1.6.

### Fixed

- **`RecognizeStream.flush()` now finalises the segment immediately.** It was dropped, so a flushed
  segment waited out the gateway's `endpoint_silence_ms`. It now sends `commit`, which finalises at once
  and keeps the socket open for the next turn. Measured from a laptop against the live gateway, 30 real
  clips per language, flush 0.3 s after speech: final after the end of speech English 1.11 -> 1.01 s,
  Hindi 1.03 -> 0.91 s, Tamil 1.08 -> 1.03 s, Marathi 1.09 -> 1.00 s, Hinglish 1.40 -> 1.29 s; accuracy
  equal or better (Hinglish script-agnostic CER 29.6% -> 26.6%). Without a flush, 1.1.3 gives the
  same transcripts as 1.1.2 on all 150 clips.
- Docstrings: the gateway's `endpoint_silence_ms` default is 1000 ms (since 2026-10-23) and
  `decode_every_ms` 1280 ms.

## [pipecat-shunyalabsai 1.1.6] - 2026-10-23

Pipecat plugin only; core stays at 1.1.0, LiveKit at 1.1.2. Default behaviour is unchanged from 1.1.5
(verified on the live gateway: identical transcripts and timing, 10 of 10 clips).

### Changed

- **Documented the gateway as it now behaves.** asrv2prod's default `endpoint_silence_ms` is 1000 ms
  since 2026-10-23 (it was 3000; this plugin said 700). At that default the transcript reaches the
  pipeline about 1 s after the speaker stops: measured on 30 clips each, English 1.01 s, Hindi 0.99 s,
  Hinglish 1.25 s median (3.0 s, 3.0 s and 2.5 s before the gateway change).
- `language="hinglish"` documented for Hindi-English speech; `codeswitch=True` with `hi`/`en` documented
  as selecting the Hinglish model (no `final_refined`), not a refinement pass.

### Added

- **`commit_on_vad_stop` (off by default) and `commit_delay_s` (0.8 s).** When on, the transport VAD's
  stop, followed by `commit_delay_s` of continued silence, commits the turn and marks the answering
  final `finalized`, so pipecat ends the turn on its arrival. Measured against the 1000 ms gateway
  default it saves under 0.1 s on English and Hindi and costs Hinglish accuracy (folded CER 35.1% ->
  37.5%), which is why it is opt-in; at 0.4 s English accuracy also dropped (CER 2.2% -> 2.6%).

## [livekit-plugins-shunyalabsai 1.1.1] - 2026-09-14

LiveKit plugin only; core and pipecat stay at 1.1.0.

### Fixed

- **`END_OF_SPEECH` fired more than once per utterance, and before the
  transcript.** Both caused by driving it off `utterance_end`, and both found by
  testing 1.1.0 against the live gateway:

  1. **Ordering between `final` and `utterance_end` is not guaranteed.** They
     arrive in either order, about 1 ms apart. So `END_OF_SPEECH` could precede
     `FINAL_TRANSCRIPT` — inverting LiveKit's convention and letting an agent act
     on a finished turn before it has the text.
  2. **The gateway re-endpoints on continued silence**, emitting an empty `final`
     with `end_of_utterance: true` plus an `utterance_end` roughly every 800 ms
     for as long as the line stays quiet. Measured: 6 s of trailing silence
     produced four of them. A caller who simply stopped talking generated a
     stream of end-of-speech events.

  `END_OF_SPEECH` is now emitted from the `final` handler when the final
  actually carries text, which is immune to both. Measured before and after, on
  the same 6 s-of-silence input: `END_OF_SPEECH` x2 (one of them early) → x1, in
  the order `FINAL_TRANSCRIPT` → `RECOGNITION_USAGE` → `END_OF_SPEECH`.

- **Empty finals no longer emit `RECOGNITION_USAGE`.** They carry no transcript
  and are not turn boundaries, so a quiet line was ticking a usage event every
  ~800 ms. Pre-existing, not introduced in 1.1.0.

The Pipecat plugin is unaffected: its turn-frame latch is set only by a partial
carrying text, so empty finals cannot re-arm it. Verified on the same input —
one `UserStartedSpeakingFrame`, one `UserStoppedSpeakingFrame`.

## [shunyalabsai 1.1.0 · pipecat-shunyalabsai 1.1.0 · livekit-plugins-shunyalabsai 1.1.0] - 2026-09-14

A latency release. `/v1/realtime` grew per-connection tuning and a turn-end
signal some time ago; the SDK had no way to reach any of it, so every consumer
was running server defaults and doing its own turn detection. This closes that
gap.

**The short version for a voice agent:** set `endpoint_silence_ms`, drive turns
from `utterance_end`, finalise with `commit()` instead of `end()`, and pass a
lower `min_buffer_frames` if your transport is not WebRTC.

**`pipecat-shunyalabsai` 1.1.0 and `livekit-plugins-shunyalabsai` 1.1.0 require
`shunyalabsai>=1.1.0`** — both use config fields and a message type that older
cores do not define.

### Added — core (`shunyalabsai` 1.1.0)

- **`StreamingConfig` live tuning.** `endpoint_silence_ms`, `decode_every_ms`,
  `vad`, `codeswitch` and `model`. `endpoint_silence_ms` is the one that matters
  most: it is pure wall-clock delay after the speaker stops, before a `final` can
  be emitted. Unset fields are omitted from the wire so server defaults apply.
- **`StreamingMessageType.UTTERANCE_END`** and `StreamingUtteranceEnd`. The
  turn-end signal, emitted after a `final` whose `end_of_utterance` is true.
  Previously this event arrived, failed to match the enum, and was logged as
  `Unknown streaming message type: utterance_end` on every turn.
- **`StreamingFinal.end_of_utterance`.** Distinguishes a real endpoint from the
  server hitting its maximum segment length and cutting mid-speech. A `final`
  alone does not tell you the turn is over.
- **`ASRStreamingConnection.commit()`** (and `flush()`, an alias). Finalises the
  current utterance and **keeps the socket open**. `end()` finalises and closes,
  so using it per turn costs a TCP+TLS handshake every turn — measured at ~300 ms
  from India, against an ASR that finalises in 39 ms.
- **`ASRStreamingConnection.effective_config`.** The tuning values from the
  server's `ready` frame, after clamping. Out-of-range requests are clamped
  silently, not rejected, so this is how you confirm what took effect.
- **`reset_token_cache()`** for tests and credential rotation.

### Changed — core

- **Token state is now shared per credential, not per instance.** A pipeline
  builds one service object per stream, so 50 concurrent calls used to mean 100
  mint requests, all on the critical path of call setup. Now one mint per
  credential, refreshed once for everyone. The `TokenAuth` API is unchanged.
- **`StreamingConfig` rejects unknown fields.** Pydantic's default silently
  dropped them, which is the worst possible behaviour for a tuning knob: the
  setting appears applied and is not. `StreamingConfig(endpoint_silence=250)`
  now raises instead of doing nothing. Nothing in the documented surface changes.

### Fixed — core

- **`final_refined` was unusable.** It was missing from the message map, so it
  fell through to the unknown-type branch and subscribers received a
  `StreamingError` — which has no `.text`. 1.0.1 started subscribing to this
  event but could not read it.
- **Streaming result fields were never populated.** `/v1/realtime` sends `seg`,
  `delta` and `elapsed_ms`; the models declared `segment_id`, `latency_ms` and
  `inference_time_ms`, so in practice only `text` ever arrived. Both spellings
  now populate the same field, and `delta` is exposed.
- **`__version__` said 1.0.0 in all three packages** while the distributions said
  1.0.1. That string is reported to the gateway as `sm-sdk`, so our own telemetry
  attributed traffic to the wrong version. Now asserted by a test.

### Added — Pipecat plugin (`pipecat-shunyalabsai` 1.1.0)

- **Turn frames, behind `emit_turn_frames=True` (default off).** `utterance_end`
  becomes `UserStoppedSpeakingFrame` and the first partial of an utterance
  becomes `UserStartedSpeakingFrame`, so turn boundaries come from the ASR's own
  endpointing instead of a transport VAD guessing from the same audio. The
  service previously emitted neither.

  **This must be paired with `ExternalUserTurnStrategies` on the user
  aggregator**, and it is off by default because neither half works alone.
  Measured, with one turn driven through a real pipeline:

  | strategies | `emit_turn_frames` | `UserStartedSpeakingFrame` seen |
  | ---------- | ------------------ | ------------------------------- |
  | default    | `False` (1.0.x)    | 1                               |
  | default    | `True`             | **2 — duplicated**              |
  | external   | `True`             | 1                               |
  | external   | `False`            | **0 — no turn signal**          |

  The default strategies consume `VADUserStartedSpeakingFrame` from the
  transport, not the public frame, so the aggregator broadcasts its own and ours
  passes through as well.

  Note the start frame is only as prompt as `decode_every_ms`, so keep a
  transport VAD for barge-in — that needs to be faster than turn-taking does.
- **`ShunyalabsSTTService.commit()`** — force a turn boundary from your own
  endpointing.
- **STT tuning arguments**: `endpoint_silence_ms`, `decode_every_ms`, `vad`,
  `codeswitch`, `model`. A clamped value is logged rather than left to be
  discovered as "the ASR is slow".
- **TTS arguments** `quality`, `clause_first`, `min_buffer_frames`, `frame_ms`.
  `quality="low"` roughly halves synthesis time but drops a word in a measurable
  fraction of short clips — fine for acknowledgements, not for reading out a
  number or a reference code. It is a session setting, not per utterance.
- **`ShunyalabsTTSService.discard_current_turn()`** — stop the bot mid-utterance
  without waiting for an interruption frame to propagate.

### Changed — Pipecat plugin

- **`min_send_bytes` default 4096 → 3200** (256 ms → 100 ms at 16 kHz). The old
  value rested on the gateway needing ~4 KB blocks for its VAD; the opposite is
  true. The server takes one silence reading per frame it is fed, so larger
  frames give it *coarser* resolution — which is why it defensively chops
  anything over ~1 s into 100 ms sub-frames. Every buffered byte was latency in
  front of an ASR that finalises in 39 ms.
- **Barge-in no longer reconnects.** It now sends `{"type": "cancel"}` and drains
  to the server's `cancelled` acknowledgement, leaving the session reusable.
  Previously it dropped the socket — always correct, but it paid a full TCP+TLS
  dial and `ready` handshake on the next turn, precisely while the caller was
  waiting to be answered. Falls back to the old behaviour if the fast path is not
  safe, so recovery is never worse than before.
- `MIN_BUFFER_FRAMES` and `FRAME_MS` are now instance settings. **Defaults are
  unchanged**: the 480 ms pre-buffer is sized for WebRTC, where an encoder
  starves audibly, and Daily and LiveKit users should keep it.

### Fixed — Pipecat plugin

- Removed the `final_segment` handler, which could never fire on
  `/v1/realtime`, and corrected the docstrings and README table that described
  it as the source of `TranscriptionFrame`.
- A reconnect mid-utterance no longer strands the speaking latch, which would
  otherwise have suppressed every subsequent turn-start frame for the life of the
  pipeline.

### Fixed — LiveKit plugin (`livekit-plugins-shunyalabsai` 1.1.0)

- **`END_OF_SPEECH` was never emitted.** Its only emission sat inside the
  `final_segment` handler, which `/v1/realtime` never triggers — so this plugin
  produced no end-of-speech event at all on the current gateway. It now comes
  from `utterance_end`.
- `final_refined` is now delivered as a final transcript instead of being
  dropped.
- Added the same STT tuning arguments as the Pipecat plugin. `STT.model` now
  reflects an explicitly configured model rather than always reporting
  `vak-v3`.

## [shunyalabsai 1.0.1 · pipecat-shunyalabsai 1.0.1 · livekit-plugins-shunyalabsai 1.0.1] - 2026-09-08

A correctness fix in the Pipecat plugin, plus documentation that stops three settings
looking like something they are not. **`pipecat-shunyalabsai` 1.0.1 requires
`shunyalabsai>=1.0.1`** — it subscribes to an event the older core does not define.

### Fixed — Pipecat (`pipecat-shunyalabsai` 1.0.1)

- **Code-switch refinements were being discarded.** When the service re-renders a
  finalized segment in the correct scripts it sends a separate `final_refined` event.
  The plugin had no handler for it, so the improved text was dropped — while it *did*
  register a handler for `final_segment`, which `/v1/realtime` never sends and which
  therefore could never fire. Refinements now arrive as their own transcription.

### Changed — core (`shunyalabsai` 1.0.1)

- **`StreamingMessageType.FINAL_REFINED` added.** The service emits it; the enum did
  not list it, so it could not be subscribed to.
- `FINAL_SEGMENT` and `DONE` are documented as legacy. They remain importable, but
  `/v1/realtime` never sends them and a handler on either can never fire.
- **`dtype`, `chunk_size_sec` and `silence_threshold_sec` are documented as inert.**
  They are accepted and ignored — the real-time endpoint endpoints on its own VAD.
  They read like latency controls and are not; nothing about them has changed, only
  the docstring that now says so.
- `StreamingConfig` was headed `WS /ws`; corrected to `/v1/realtime`.

### Changed — both plugins

- **`language="auto"` now warns once at construction.** It stays the default and stays
  supported, but a live stream must commit to a language from the opening seconds of
  audio, so detection there is best-effort in a way batch transcription is not. For a
  voice agent the language is nearly always known in advance, and passing it removes an
  avoidable source of wrong-script transcripts on the first turns of a call. The LiveKit
  example previously annotated it `# auto-detects language`, which oversold it; both
  examples now pass an explicit language.

`livekit-plugins-shunyalabsai` still requires only `shunyalabsai>=1.0.0` — its change
uses nothing new from the core.


## [shunyalabsai 1.0.0 · pipecat-shunyalabsai 1.0.0 · livekit-plugins-shunyalabsai 1.0.0] - 2026-08-28

Real-time services cutover. ASR and TTS now run on the v2 real-time gateways
with token-based authentication. **Upgrade all three packages together** — the
plugins require `shunyalabsai>=1.0.0`.

### Changed — core (`shunyalabsai` 1.0.0)

- **Token authentication.** You still provide only your API key; the SDK now
  exchanges it for a short-lived access token automatically and keeps it
  refreshed. The raw API key is never sent to the STT/TTS services.
  `AsyncShunyaClient` / `ShunyaClient` mint tokens on your behalf.
- **New default endpoints.** ASR → `asrv2prod.shunyalabs.ai`, TTS →
  `ttsv2.shunyalabs.ai`; real-time streaming on `/v1/realtime` for both. Override
  with `asr_url` / `asr_ws_url` / `tts_url` / `tts_ws_url` (or the matching
  `SHUNYALABS_*` env vars) as before.
- **Streaming TTS** speaks over the `/v1/realtime` protocol and delivers raw PCM
  (24 kHz, 16-bit mono).
- **Configurable endpoints.** URLs resolve by precedence: explicit arg → endpoint
  returned by the token service (an `endpoints` object, used automatically if present)
  → `SHUNYALABS_{ASR,TTS}_URL` / `_WS_URL` env vars → built-in default.

### Fixed — core

- **Batch TTS** now targets `POST /v1/audio/speech` (previously returned 404).
- **Batch ASR** now returns `detected_language` **and** `detected_language_name`,
  and correctly parses the transcription response.

### Changed — Pipecat (`pipecat-shunyalabsai` 1.0.0)

First release of the `pipecat-shunyalabsai` distribution (fresh package name;
functionally identical to the tested cutover build).

- New real-time endpoints and token auth (via the core SDK).
- TTS runs over a **persistent** WebSocket session — each turn speaks with a
  flush on the shared connection rather than reconnecting.
- **Frame-paced streaming**: gateway audio is re-chunked into fixed 40 ms frames
  emitted at wall-clock rate to prevent WebRTC encoder starvation/jitter.
- **Barge-in**: an interruption resets the streaming session so audio from the
  interrupted turn cannot leak into the next one.
- **STT reconnect hardening**: a dropped socket is re-opened before more audio
  is buffered, with reconnects serialized so a burst can't spawn several.
- `TTSAudioRawFrame`s are PCM at **24 kHz** (was documented as 16 kHz).
- `output_format` / `speed` are retained for compatibility but the real-time
  stream is always PCM at natural rate; container formats and speed control are
  batch REST API features.

### Fixed — LiveKit (`livekit-plugins-shunyalabsai` 1.0.0)

- New real-time endpoints and token auth (via the core SDK).
- **TTS `sample_rate` default is now 24000** (was 16000). The gateway emits
  24 kHz PCM on both the streaming and batch paths; the previous default caused
  pitch/tempo-shifted playback.

## [pipecat-shunyalabs 1.0.2] - 2026-04-16

### Fixed

- **Pipecat STT — display-name language crash**: `ShunyalabsSTTService` no
  longer raises `ValueError: 'English' is not a valid Language` in its
  `on_partial` / `on_final_segment` / `on_final` callbacks when the ASR
  gateway reports the detected language as a human-readable display name
  (e.g. `"English"`, `"Hindi"`) rather than the ISO code passed in
  `StreamingConfig`. Display names are now normalised to ISO codes and
  unrecognised values fall back to `None`, so transcription frames are
  always delivered to the pipeline.

## [3.0.3] - 2026-04-11

### Breaking Changes (TTS)

- **`language` is now required** in `TTSConfig`. The TTS gateway returns HTTP 422
  if `language` is omitted. Pass an ISO 639-1/639-2 code such as `"en"`, `"hi"`,
  `"ta"`, etc.
- **Either `voice` or `reference_wav` is now required** in `TTSConfig`. The
  validator rejects requests with neither.
- **`reference_text` requires `reference_wav`**. The validator now enforces this
  pairing rather than silently sending unused data.
- **Removed `volume_normalization`** from `TTSConfig`. The gateway no longer
  supports this option.
- **Removed `max_tokens`** from `TTSConfig`. The gateway computes token caps
  internally based on input text length.

### Changed

- `TTSConfig.model` remains optional with default `"zero-indic"`. It is now a
  plain `str` (no longer a `Literal`) so future model names can be passed.
- `TTSConfig.response_format` default changed from `"mp3"` to `"wav"` to match
  the gateway default.

### Plugins

- **LiveKit plugin (`shunyalabs[livekit]` 1.0.1)**:
  - Removed redundant `speaker` parameter (use `voice` instead).
  - `style` is now optional — the gateway injects a default `<Conversational>`
    tag when none is provided.
- **Pipecat plugin (`pipecat-shunyalabs` 1.0.1)**:
  - Removed redundant `speaker` parameter (use `voice` instead).
  - **Fixed double-prefix bug**: `_format_text` no longer prepends the speaker
    name (e.g. `"Rajesh: ..."`); the gateway prepends it server-side, so
    sending it from the client produced `"Rajesh: Rajesh: ..."` and corrupted
    the prompt.
  - `style` is now optional — the gateway injects a default `<Conversational>`
    tag when none is provided.

### Migration

```python
# Before (3.0.2)
config = TTSConfig(voice="Rajesh", volume_normalization="peak", max_tokens=1024)

# After (3.0.3)
config = TTSConfig(language="en", voice="Rajesh")  # both required
```
