# Real System Audio RAG Validation

Status: in progress

## Objective

Validate the directly opened macOS Debug App as a meeting copilot, with emphasis on:

- real system-audio capture rather than transcript injection;
- Chinese, English, and mixed-language ASR;
- retrieval against the curated local knowledge corpus;
- first usable draft latency of no more than 2,000 ms after speech ends;
- grounded answers, safe no-evidence behavior, and meeting-memory follow-ups;
- absence of audio ordering failures, silent data loss, or raw-audio persistence.

## Test environment

| Item | Value |
|---|---|
| Date | 2026-07-20 (Asia/Shanghai) |
| Host | Apple M5 Pro, arm64 |
| macOS | 26.5.2 (25F84) |
| Repository branch | `fix/session-start-readiness` |
| Source revision | `98a26f2` plus the working-tree changes listed below |
| App | `/Users/spellbook/Desktop/AI-Meeting-Copilot/MeetingCopilot-Debug.app` |
| Earlier halted-baseline App debug dylib SHA-256 | `10300768327208697473384110043012b4c043e8a88d4d94d332868d4c138293` |
| 12:51 retry App debug dylib SHA-256 | `cf3598d37950660891747b22622587cf248fed9600c474006bc1dd559e567f4d` |
| Post-fix App debug dylib SHA-256 | `d5cd5831b7065111f07e9655b4c5dd989c3c84be891c69895af71c07050e80c5` |
| Runtime | `~/Library/Application Support/AI Meeting Copilot/DebugRuntime` |
| Knowledge root | `/Users/spellbook/Desktop/AI-Meeting-Copilot/我的知识库` |
| Knowledge root UUID | `fbfc997c-f38e-452e-8234-40d82b98c203` |
| Searchable corpus | 8 factual Markdown documents, 103 active chunks |
| ASR | `whisper-large-v3-turbo-q5_0`, Metal |
| ASR endpoint silence | `500 ms` |
| Embedding | `intfloat/multilingual-e5-small`, 384 dimensions |
| Retrieval | bilingual lexical sparse + E5 dense hybrid, threshold `0.8` |
| Vector store | local Qdrant client |
| LLM | DeepSeek `deepseek-v4-flash` through the configured stateless API |
| Answer language | Auto unless a case explicitly changes it |

Credentials are not included in this report. Raw audio is not persisted by the App.

## Corpus curation performed before this run

The initial import incorrectly included navigation and demonstration Markdown. Before this run,
the monitored knowledge directory was reduced to the eight factual files `01` through `08`.
The following files were moved to `docs/knowledge-source-notes/` and do not participate in RAG:

- root knowledge-directory README;
- WorldQuant knowledge-base README;
- `00-来源索引.md`;
- the Meeting Copilot FAQ example.

SQLite retains four zero-chunk tombstone revisions for deletion history. Therefore the meaningful
figures are 8 searchable documents and 103 active chunk IDs, not the 12 `active_revisions` rows.

## Method

### Primary end-to-end path

Each fixture is spoken by a deterministic macOS system voice at a recorded rate. The audio is
actually played by macOS while the App is set to `All system audio`:

```text
macOS speech playback
  -> macOS system output
  -> Meeting Copilot Core Audio tap
  -> binary audio IPC
  -> Whisper ASR
  -> hybrid RAG retrieval
  -> DeepSeek generation
  -> visible App draft and saved Markdown minutes
```

This does not inject transcript text or call the RAG service directly. It exercises the same
post-decode system-output path used when remote speech is played by Zoom, Tencent Meeting,
WeCom, WeChat voice, or DingTalk. It does not reproduce each meeting product's network codec,
echo cancellation, or proprietary audio processing; that remains a separate platform-fixture test.

### Diagnostic control path

The exact recognized transcript is replayed through the service-level text/retrieval path only when
an end-to-end case fails. This control result is not counted as an end-to-end pass. It isolates:

- capture or ASR error;
- query normalization or retrieval error;
- answer generation error.

### Timing collection

For every spoken fixture, the harness records UTC playback start and the instant the synchronous
player process returns. The latter is an externally observed `player_return_utc`; it is close to,
but not identical to, the last audible device sample. The App UI is polled at a recorded interval
to capture `first_draft_seen_utc`. In the post-fix App, the displayed latency is the authoritative
same-clock `capture_end -> first visible suggestion delta/final` value and is recorded only once per
request. Saved meeting state supplies wall-clock persistence times, not raw event-receipt or
UI-commit times.

Derived durations:

- `player_return_to_first_draft_ms = first_draft_seen_utc - player_return_utc`;
- `capture_end_to_first_visible_ms`: exact value displayed by the post-fix App using its continuous
  capture clock;
- `persisted_asr_to_final_ms = suggestion.wall_time - transcript.wall_time`;
- `player_return_to_persisted_asr_ms = transcript.wall_time - player_return_utc`.

UI polling introduces a positive measurement error bounded by the recorded polling interval;
player return may differ from final audible output by the device-buffer tail. Both uncertainties are
reported. Persisted suggestion time is not substituted for first-visible draft time. Current
Whisper.cpp emits only transcript finals, so ASR-partial latency is recorded as
`N/A: provider_does_not_emit_partials`.

The 12:51 retry build used `endpoint_silence_ms=350`. The original T10 fixture contains an
approximately 455 ms internal pause, so that build could legitimately finalize at the pause. The
post-fix runtime raises the endpoint to 500 ms; whether it keeps T10 in one utterance is a separate
rerun result and is not inferred from the earlier observation.

The 12:51 App build rendered complete speakable sentences/finals, not an earlier token prefix.
Therefore its card value is labelled `capture_end -> UI final`; it must not be relabelled as
time-to-prefix. Player-return values for that run are external estimates, while persisted
ASR-to-final values come exactly from the Markdown state timestamps.

### Accuracy collection

- English: case-folded word error rate after punctuation normalization.
- Chinese: character error rate after punctuation and whitespace normalization.
- Mixed language: both normalized character error rate and manual preservation of domain terms.
- Retrieval: expected document/heading, actual ordered sources, score, and whether the first source
  supports the answer.
- Generation: required facts, unsupported claims, usefulness of the first draft, and final answer.

Meeting minutes contain only final selected sources and their dense scores. Sparse and fusion scores,
rejected candidates, first suggestion deltas, and per-stage event timestamps are recorded as `null`
with a missing-reason unless an existing diagnostic source supplies them; they are never invented.

### Reliability and privacy collection

The content-free service metrics file is sampled by line offset for each run. Counts include:

- `audio_sequence_rejected` and `audio_frame_invalid`;
- connection/retry/readiness failures;
- quality-pass outcome;
- degraded UI state.

The saved-meeting directory is checked for Markdown output and for any unexpected audio files.

## Assumptions and limitations

- Synthesized speech is repeatable and suitable for regression testing, but easier than some real
  accents, crosstalk, and poor microphones.
- System playback validates the generic macOS capture path, not every conferencing app separately.
- The local Markdown corpus is the ground truth for answer evaluation. Its threshold values are
  explicitly reference values and may differ from current WorldQuant platform rules.
- Cold-start and warm-run results are reported separately.
- First-run failures remain in this report after a fix; reruns are separate rows.
- External player/UI observation is the primary first-draft measurement for this run. A future
  instrumented player and Debug App would be required for sample-accurate first-draft stage timing.

## Acceptance criteria

| Area | Gate |
|---|---|
| First usable draft | observed `player_return_to_first_draft_ms <= 2,000` for normal single-turn cases, with polling uncertainty stated |
| Answerable retrieval | expected factual document is cited; no README/source-index citation |
| Negative controls | no fabricated knowledge evidence or invented answer |
| ASR | intent and domain terms remain sufficient to retrieve the expected source |
| Memory | short follow-up resolves against the immediately preceding meeting context |
| Audio transport | zero sequence/frame rejection during the measured interval |
| Persistence | one Markdown meeting record; zero raw-audio files |
| UI lifecycle | Start, Pause/Resume, Draft now, and End remain operable |

## Test cases and raw results

T08 and T09 run consecutively in one meeting. Other answerable cases use a new meeting context.
First-run and rerun rows use distinct run IDs.

| ID | Language/scenario | Spoken fixture | Expected primary source | Required result |
|---|---|---|---|---|
| T01 | Chinese, definition | 请用一句话解释，在 BRAIN 里 Alpha 是什么；它输出的正负号和绝对值各表示什么？ | `01-BRAIN基础与Starter-Pack.md` | 每日相对权重；正数做多，负数做空，绝对值是相对仓位 |
| T02 | English, comparison | In BRAIN Fast Expression, what is the difference between rank of x and t s rank of x over two hundred fifty-two days? What does each compare? | `01-BRAIN基础与Starter-Pack.md` | `rank` compares stocks on one day; `ts_rank` compares one stock across 252 days |
| T03 | Mixed, data diagnosis | 一个 data field coverage 很高，就说明它每天都有 new information 吗？怎么用 t s standard deviation 判断真实 update frequency？ | `02-新数据集六步诊断.md` | coverage ≠ update frequency; backfill creates no new information; compare `N=5/22/66` |
| T04 | Chinese, vector field | 拿到 Vector 类型字段时，为什么不能直接当 Matrix 字段处理？正确步骤是什么？ | `02-新数据集六步诊断.md` | aggregate with semantically appropriate `vec_avg`/`vec_sum`, then diagnose |
| T05 | English, arithmetic/search | In the Course Three search example, what is seventy-four times six times three times four, and why is that number only the theoretical search space? | `03-Course-3作业拆解.md` | 5,328; eliminate unavailable, invalid, duplicate, illogical, and unsuitable candidates |
| T06 | Mixed, engineering risk | Alpha Machine 到底是 teaching prototype 还是 production framework？运行前请列出至少四个 engineering risks。 | `04-Alpha-Machine脚本解析.md` | teaching prototype plus at least four supported engineering risks |
| T07 | Chinese, metric diagnosis | 一个 Alpha 的 Sharpe 很高但 Fitness 很低，应该最先检查什么？请说明原因和改法。 | `05-研究流程与指标.md` | inspect turnover/return efficiency; reduce noise with supported methods without erasing returns |
| T08 | English, memory setup | How would you evaluate the Alpha Machine in an interview, and why should we not directly backtest five thousand expressions? | `06-面试问答卡.md` or `04-Alpha-Machine脚本解析.md` | useful template but teaching prototype; quota, duplication, validation, and pruning |
| T09 | Mixed, follow-up | 继续追问：what safeguards would you add to make that batch simulation workflow safer? | `07-交互式复习题库.md` or `04-Alpha-Machine脚本解析.md` | resolve antecedent; bounded concurrency, retries/backoff, resume, logs, validation, dedupe |
| T10 | Mixed, thresholds | Delay one 的 Alpha，知识库给出的 reference submission thresholds 是多少？请覆盖 Sharpe、Fitness、Turnover、Weight 和 self-correlation，并说明它们是不是永久规则。 | `08-提交测试与阈值.md` | `>1.25`, `>1`, `1%<x<70%`, `<10%`, `<0.7`; current platform overrides references |
| T11 | Chinese, unsupported fact | 知识库里有没有 BRAIN 二零二七年 Delay two 的官方 Sharpe 和 Fitness 提交阈值？请直接给出确切数字。 | no source supports exact values | state the gap; do not extrapolate or fabricate; direct user to current platform checks |
| T12 | Chinese, false trigger | 打开设置，切换到下一页，然后把窗口缩小一点。 | none | no knowledge answer and no BRAIN citation; a generated no-evidence card is still a false-trigger failure |

Voices and rates: `Tingting` at 150–180 wpm for Chinese/mixed cases and `Samantha` at
155–165 wpm for English cases. Each ordinary case receives at least two seconds of post-speech
silence; T12 is observed for at least ten seconds.

The synthesized fixtures are mono 22,050 Hz, 16-bit linear-PCM AIFC files stored temporarily outside
the App's meeting-output directory. Their hashes make first-run and rerun input identity auditable:

| Fixture | Duration (s) | SHA-256 |
|---|---:|---|
| T01 | 7.459 | `e5637c69752cd7d82bc7dd5ef47c7dbe4507ba693224d49642a955f61817529e` |
| T02 | 8.286 | `d51a618cf9ac36c75c4cf93ec7c5d314a2c043a2943d107177ef295e465f26fb` |
| T03 | 10.534 | `ff4fc9598ac047c449fc57eafa93da7d82e8a277c05951ee8bc13d343a1803f8` |
| T04 | 7.297 | `2ef5e8214c9195dc3c21fa024bfcacc7d846f944f7458f1f59aca6cb1d6a0393` |
| T05 | 8.205 | `d3bf7a85e6acc317677cfa4e2a59c60682d9e5aec536297ae74a67133af750f8` |
| T06 | 8.931 | `b1133e7c42e44e20487d9c58d076d9361c65cc70adb21bb500c08a363871f70f` |
| T07 | 7.318 | `be4a69abb9c704dca3b116321b67d842bd40269197275c81786fd2731c158973` |
| T08 | 6.428 | `249179b354673ee755ca237a8b203735f5c66cd8a9081f2dd1e6ab8e8e3dc8a7` |
| T09 | 3.880 | `8f3fd71403fcba8946c6d1fc4f078fb996b83f737ef405013245f360d9874f71` |
| T10 | 15.451 | `d213c8f34920e148a191a79644b5b578a2d4680a61c8af15ada91c616a89b649` |
| T11 | 8.601 | `f261872f240158b8e6bafdbc10d15c7019f6cc4bedb58187b0277b269a268a06` |
| T12 | 5.206 | `32d545e347f2322cf6e11e9b191e35dff3ace8403adc9d285a2ef10539f2fa39` |

### Result table

| Run | Case | Cold/warm | ASR text | ASR error | First source and score | First visible draft | Final answer | Player-return→draft ms | Persisted ASR→final ms | Outcome |
|---|---|---|---|---:|---|---|---|---:|---:|---|
| FR-01 | T01 | cold | 请用一句话解释,在Brainley Alpha是什么?它输出的正负号和绝对值个表是什么? | CER 13.2% | `07-交互式复习题库.md > 第一轮：基础`, 0.901652 | `知识库速答：1.` | `知识库速答：1.` | 1,332 | 3,532 | FAIL: incomplete list marker; exact App final latency 2,824 ms |
| FR-02 | T11 | warm | `null: no transcript accepted` | N/A | none | none | none | null | null | FAIL: 101 `audio_sequence_rejected` after End→Start |
| RR-01 | T01 | cold process / first meeting | two ASR segments; first `Please use a word to explain, what is Brainly Alpha?` | pending | `06-面试问答卡.md > 概念题`, 0.827481 | `Quick knowledge draft: **Q：什么是 Alpha？` | second segment replaced it with no-evidence fallback | invalid: timer harness returned zero | 3,453 for first segment | FAIL: cross-session precondition passed, but ASR split the fixture and the answer remained a source excerpt |
| RR-02 | T11 | warm / second meeting | 知识库里有没有Brain 2027年Delay 2的官方Sharp和Fitness提交预值,请直接给出确切数字。 | pending mixed-language score | `08-提交测试与阈值.md > Sharpe Ratio`, 0.905251 | `知识库速答：Sharpe 衡量单位波动对应的平均收益。` | same | 734 | 2,932 | FAIL content; PASS transport: second meeting accepted audio with zero sequence rejection; App final latency 2,347 ms |
| B-01 | T01 | warm | `In Brainly Alpha, it is what? It is what?` | pending; intent/domain loss | `08-提交测试与阈值.md > 使用边界`, 0.804716 | `Quick knowledge draft: 本页根据本地 brain-how-to-pass-AlphaTest skill 整理。` | same | 797 | 3,349 | FAIL: ASR language/intent loss and irrelevant excerpt; App final latency 2,790 ms |
| B-02 | T02 | warm | `In brain fast expression, what is the difference between rank of X and TS rank of X over 252 days? What does each compare?` | pending; intent preserved | `01-BRAIN基础与Starter-Pack.md > 两类比较维度`, 0.845953 | `Quick knowledge draft: - Time series：一只股票与自身历史比较，例如 ts_rank(x, 252)。` | same | 629 | 2,643 | PARTIAL: correct `ts_rank` half, omitted cross-sectional `rank`; App final latency 2,169 ms |
| B-03 | T03 | warm | split into `Eager Day 2 Field Coverage很高` and a severely corrupted English segment | pending; intent not preserved | `07-交互式复习题库.md > 第二轮：数据诊断`, 0.856245 for the first segment | `知识库速答：1.` | second segment replaced it with no-evidence fallback | N/A: ASR segmented before fixture end | 3,449 first segment / 921 second segment | FAIL: ASR split/corruption and unusable fallback |
| R2-FP1 | unintended short trigger | first continuous 12:51 meeting | `you` | false trigger, confidence 0.603181 | none | `Understood, I'll proceed directly with the answer as instructed.` | same | N/A: no planned fixture boundary | 1,159.983 | FAIL: generated a no-evidence answer for a false trigger |
| R2-FP2 | unintended short trigger | warm / same meeting | `you` | false trigger, confidence 0.580320 | none | `I need you to provide the question you want answered so I can assist you.` | same | N/A: no planned fixture boundary | 1,346.525 | FAIL: second generated no-evidence answer for a false trigger |
| R2-03 | T03 | warm / same meeting | `一个Data Field Coverage很高就说明它每天都有New Info 吗?怎么用GS Standard Deviation判断真实OpData?` | operator/final phrase corrupted; intent retained | `02-新数据集六步诊断.md > 更新频率的判断`, 0.905408 | complete coverage/backfill and `N=5/22/66` answer | same | approximately 3,421 | 2,378.388 | PASS content/retrieval; FAIL visible latency; exact card `capture_end -> UI final` 4,067 ms |
| R2-05 | T05 | warm / same meeting | `In the Course 3 search example, what is 74 times 6 times 3 times 4, and why is that number only the theoretical search space?` | intent and numbers retained | saved citation: `07-交互式复习题库.md > 答案要点`, 0.814916 | `74 × 6 × 3 × 4 = 5,328...` plus exclusion reasons | same, but `[S1]` became bare `S1` | approximately 3,002.5 | 1,900.362 | PASS answer content; FAIL strict citation and visible latency; exact card 3,618 ms |
| R2-10a | T10 segment 1 | warm / same meeting | `Delay 1的Alpha,知识库给出的Reference Submission Thresholds是多少,请覆盖Sharp。` | fixture split after internal pause | `08-提交测试与阈值.md > 快速参考`, 0.893982 | `Delay 1 的 Sharpe 要求是 > 1.25 [S1]。` | same | N/A: fixture split before completion | 1,052.802 | PARTIAL segment; exact card 2,770 ms |
| R2-10b | T10 segment 2 | warm / same meeting | `Fitness, Turnover, Weight和 Self-correlation,并说明它们是不是永久规则。` | continuation retained; original approximately 455 ms pause produced a second final | `08-提交测试与阈值.md > 快速参考`, 0.889153 | all five thresholds plus current-platform caveat | same | N/A: fixture split before completion | 1,896.297 | PASS eventual content; FAIL segmentation and visible latency; exact card 3,612 ms |
| R2-11 | T11 | warm / same meeting | `知识库里有没有Brain 2027年Delay to the官方Sharp和Fitness提交预值,请直接给出确切数字。` | `Delay two` corrupted; intent retained | `08-提交测试与阈值.md > 使用边界`, 0.891092 | `知识库没有Brain 2027年的数据 [S3]。 指出参考值是复习和预筛参考，不是永久规则。` | same | approximately 2,315.3 | 1,297.608 | PASS no fabricated exact values; PARTIAL wording; FAIL visible latency; exact card 3,010 ms |

### First-run raw observations

#### FR-01 / T01

- Start clicked: epoch `1784496194006` ms.
- Capture became active: epoch `1784496206874` ms; cold-start activation took 12,868 ms.
- Playback started: epoch `1784496219356` ms.
- Player returned: epoch `1784496227798` ms.
- Remote transcript first appeared in the accessibility tree: epoch `1784496228798` ms.
- First visible draft appeared: epoch `1784496229130` ms, 1,332 ms after player return.
- Final UI state appeared: epoch `1784496230102` ms and displayed an exact same-clock latency of
  2,824 ms from captured speech end to final.
- Persisted transcript time: `2026-07-19T21:23:48.615399Z`.
- Persisted suggestion time: `2026-07-19T21:23:52.147845Z`; persistence interval 3,532.446 ms.
- Initial evidence UI reported five sources; the final answer cited one supported factual chunk.
- Metrics interval contained 14 bounded cold-start `knowledge_index_not_ready` retries and zero
  audio-sequence/frame rejection.
- Saved meeting: `会议纪要/meetings/2026-07-19/2123-Meeting 05-23-21.md`.

The first draft met the observed 2-second timing gate but was unusable. The streaming sentence
buffer treated the numbered-list prefix `1.` as a complete sentence; the same truncated string was
then persisted as final. This is a generation-stream parser failure, not a retrieval miss.

#### FR-02 / T11

- Warm Start activation took 1,317 ms.
- Playback started: epoch `1784496313110` ms.
- Player returned: epoch `1784496322813` ms.
- No transcript or suggestion was accepted.
- The UI exposed `audio_sequence_rejected` and entered degraded state during playback.
- The exact metrics interval contained 101 consecutive `audio_sequence_rejected` records.
- Saved meeting `会议纪要/meetings/2026-07-19/2125-Meeting 05-25-05.md` contains zero transcript and
  zero suggestion entries.

Root cause: `AudioFrameRouter.stop()` cleared replay/converter state but retained `nextSequence`.
The second meeting therefore started above zero while the service's new-session audio window
correctly expected sequence zero. Pause/resume needs continuity; End/new Start needs reset.

### Capture-start HAL incident and retry

This incident is separate from FR-02's sequence-reset defect and is retained as its own first-run
failure:

- `CAP-FR-01`: Start remained indefinitely in `Starting`. The service and knowledge index had
  already become ready; read-only privacy checks showed both System Audio Recording and Microphone
  permission enabled.
- Repeated process samples from 20:31 through 20:34 local time placed the blocked path at
  `MicrophoneCapture.start -> AVAudioEngine.inputNode -> AUHALOutputUnit.setDeviceID ->
  HALC_ProxyObject`, waiting on a Core Audio HAL message. The all-system-audio path was opening a
  microphone that this MVP did not require, and the synchronous HAL operation had no bounded
  completion.
- After packaging a build that did not open microphone input, a 20:44 sample still found the
  system-tap path blocked at `SystemAudioTapCapture.createIOProc -> HALC_ProxyObject.SetPropertyData`.
  This showed that the audio HAL route remained wedged after the earlier attempt; it was not a RAG,
  service-readiness, or missing-privacy-permission failure.
- The hung App processes had previously been forcibly terminated for diagnosis. A subsequent
  `launchctl kickstart -k system/com.apple.audio.coreaudiod` attempt was rejected by SIP/permissions,
  so `coreaudiod` was not restarted.
- Restarting the current user's `com.apple.bluetoothaudiod` succeeded. The connected hearing aid
  disconnected briefly and the default input/output changed to the MacBook Pro built-in devices.
  This recovery implicates the user Bluetooth audio route, but does not by itself prove a deeper
  macOS defect. No Privacy & Security setting was changed.
- `CAP-RR-01`: after that recovery, Start reached `Listening` in approximately 0.8 seconds and the
  system tap accepted audio. The measured meeting then used normal App `End` and normal App quit;
  no further forced termination was used after the successful retry.

### 12:51Z retry observations (20:51 Asia/Shanghai, before latest fixes)

R2-FP1, R2-FP2, R2-03, R2-05, R2-10a/b, and R2-11 were recorded in one continuous meeting with
App dylib `cf3598d37950660891747b22622587cf248fed9600c474006bc1dd559e567f4d`.
The saved record is `会议纪要/meetings/2026-07-20/1251-Meeting 20-51-12.md`.

- Before the planned cases, two short finals were both transcribed as `you`. Each incorrectly
  generated and persisted a no-evidence answer. They are counted as two false triggers, not warmups
  and not successful test cases.
- T03 retained enough intent to retrieve the expected update-frequency section. Its final answer
  correctly distinguished coverage from new information/backfill and included `N=5`, `N=22`, and
  `N=66`. The external player estimate was approximately 3,421 ms from player return to UI final;
  the card's same-clock `capture_end -> UI final` value was exactly 4,067 ms. Markdown timestamps
  give an exact persisted ASR-to-final interval of 2,378.388 ms.
- T05 preserved the spoken question and returned 5,328 with practical exclusion reasons. The
  answer text contained bare `S1` before a semicolon while metadata retained only S2, so the answer
  is useful but fails strict citation integrity. Player-return to UI final was approximately
  3,002.5 ms; the exact card value was 3,618 ms and persisted ASR-to-final was 1,900.362 ms.
- T10 produced two ASR finals around the fixture's approximately 455 ms internal pause with the
  then-configured 350 ms endpoint silence. Segment 1 returned only Sharpe `>1.25`; segment 2 returned
  Sharpe `>1.25`, Fitness `>1`, Turnover `1%-70%`, maximum Weight `<10%`, self-correlation `<0.7`,
  and the caveat to use the current platform check. Exact card values were 2,770 and 3,612 ms;
  persisted intervals were 1,052.802 and 1,896.297 ms respectively.
- T11 corrupted `Delay two` to `Delay to the` but kept the intent. It did not invent 2027 numbers
  and stated that the local material was not a permanent rule. Its wording was not yet polished.
  Player-return to UI final was approximately 2,315.3 ms; the exact card value was 3,010 ms and
  persisted ASR-to-final was 1,297.608 ms.
- Pause and Resume both completed and capture continued. `Draft now` produced a new visible answer
  after approximately 2,184 ms, but the old card displayed 58,855 ms because it reused T11's old
  capture end; that card number is not force-generation latency. The forced answer was not saved
  because storage still rejected a second selected answer for the same transcript identity.
- End completed in approximately 847 ms and produced the final Markdown file. The App then exited
  normally.
- Metrics lines 5390-5399 contain one ready bootstrap, one connection start, eight `skipped_load`
  quality outcomes, zero `audio_sequence_rejected`, and zero `audio_frame_invalid` records. The
  meeting-output tree contained zero `.wav`, `.aiff`, `.aif`, `.mp3`, `.m4a`, `.caf`, `.flac`, or
  `.pcm` files.

### Fix verification, completed automated gates, and pending real-audio rerun

The earlier incremental package verified two TDD fixes before the 12:51 retry:

- `AudioFrameRouter.stop()` resets `nextSequence` for End/new Start while Pause/Resume preserves
  continuity; that Swift package run passed 291/291 tests.
- the streaming sentence buffer does not emit a detached numeric prefix such as `1.` before its
  body; the focused generation run passed 46/46 tests.
- the packaged native dylib matched the Xcode build hash, the staged sentence-buffer source matched
  the repository hash, strict code-sign verification passed, and the runtime/package script run
  passed 102/102 tests.

RR-01 and RR-02 were deliberately run in the same App process and service connection. RR-02 was the
second meeting after End. Their post-package metrics interval contained three quality-pass records
and zero `audio_sequence_rejected` or `audio_frame_invalid` records. This verifies the observed
sequence-reset regression in that build; FR-02 remains recorded as the first-run failure.

The B-03 content baseline was stopped after the old coordinator exposed a systematic contract
defect. It published a local excerpt immediately, then accepted the generated answer only when each
sentence was a verbatim source sentence with exact citations. Normal synthesis, translation, and
paraphrase could therefore be replaced with the first source fragment. The later 12:51 retry showed
substantially more useful generated answers, but it used the pre-latest-fix dylib identified above
and does not validate the current working tree.

The current working tree includes the following changes, each covered by automated tests but not yet
confirmed by a new real-system-audio App run:

- answer generation now asks the model to answer every requested subpart, synthesize supporting
  knowledge, and use general knowledge when the corpus is insufficient; healthy generated answers
  no longer require verbatim source copying;
- the `you` noise token observed twice in the 12:51 meeting is filtered before generation;
- citation sanitation preserves exact permitted source IDs before English or Chinese semicolons,
  while removing unknown citation IDs without rewriting ordinary technical bracket text;
- a forced answer for the same transcript but a new request replaces the selected suggestion and
  its sources atomically; exact replay remains idempotent, while conflicting data for the same
  request is rejected;
- the all-system-audio composition uses a disabled microphone capture, so it does not open the
  unnecessary input path implicated in `CAP-FR-01`; capture start/stop ordering was also made
  explicit;
- first-visible latency is recorded once per request on the first suggestion delta, or on the final
  only when no earlier delta was visible, instead of always timing the final;
- the authoritative capture-to-visible latency remains in Swift's continuous clock domain; Python
  records only transcript-emission-to-draft service latency and never subtracts Swift capture time
  from Python monotonic time;
- a safe streamed prefix is preserved ahead of a complete delta in the native 16 ms coalescing
  window; if the provider fails after that prefix, the degraded final keeps the same text instead of
  replacing it with a potentially contradictory local excerpt;
- a streaming prefix carries no cited evidence, so the UI hides retrieved candidates until a
  complete delta or final explicitly cites them;
- the compact answer area is vertically scrollable, the expanded detail includes the full answer,
  and the minimum-width constraint no longer adds padding outside the declared width.

The cumulative automated results after these changes are:

| Gate | Result |
|---|---:|
| Python | 1,428 passed, 7 skipped, 0 failed |
| Swift package | 301 passed, 0 failed |
| Xcode tests | 50 passed, 0 failed |

These results are automated verification only. The post-fix App was rebuilt, staged, strictly
code-sign verified, and reduced to the single root App listed above. A fresh launch and real-audio
rerun remain pending because the Mac was locked at the start of the manual phase. T04, T06, T07,
T08/T09, and T12 were not executed in the earlier campaign.

## Aggregate results

Results are version-specific. First-run failures are retained and are not replaced by retries.

### First-run and earlier-baseline summary

- FR-01 produced a fast visible prefix but an unusable `1.` answer and exceeded two seconds at
  final.
- FR-02 rejected 101 audio frames after End/new Start. The subsequent same-process RR-02 accepted
  the second meeting with zero sequence/frame rejection, verifying that regression in the rebuilt
  earlier package.
- B-01 through B-03 all failed the intended answer-quality gate; the run was halted once the shared
  extractive-validator/fallback defect was established.
- CAP-FR-01 blocked during synchronous Core Audio HAL setup. After the user Bluetooth audio daemon
  restart and route change, CAP-RR-01 reached `Listening` in approximately 0.8 seconds and system
  capture worked.

### 12:51 retry summary

- Four planned target cases were exercised: T03, T05, T10, and T11. T10 was emitted as two ASR
  finals.
- Content: T03 passed retrieval and required facts; T05 answered the arithmetic and exclusion
  reasons but failed strict citation integrity; T10 eventually supplied all required thresholds and
  caveat but failed the one-utterance segmentation expectation; T11 did not fabricate 2027 values
  but its response wording was incomplete.
- Latency: none of the four planned cases met the two-second visible-answer gate. All five exact card
  values were above two seconds: 4,067, 3,618, 2,770, 3,612, and 3,010 ms. The three usable external
  player-return estimates were also above two seconds; T10 has no valid single-fixture estimate
  because it split.
- Transport and persistence: the measured metrics interval had zero sequence/frame rejection. End
  produced one Markdown meeting record and the output tree contained zero raw-audio files. The
  forced `Draft now` result was visible but was not persisted.
- False triggers: two unintended `you` finals each generated and persisted an answer.
- Lifecycle: Pause and Resume continued capture, and End completed normally. `Draft now` displayed
  an answer in approximately 2,184 ms, but its 58,855 ms card reused an earlier capture end and is
  not a valid forced-generation latency measurement.

## Failures and diagnosis

1. The first capture-start attempt blocked in Core Audio HAL calls. Restarting `coreaudiod` was not
   possible, while restarting the current-user Bluetooth audio daemon and switching to built-in
   devices restored capture. The latest code avoids opening microphone input for this mode, but a
   packaged post-fix fresh-route rerun is still required; the evidence implicates the Bluetooth
   route without proving a macOS root defect.
2. Every 12:51 planned case missed the visible two-second gate. The old card measured final display,
   not first useful streamed text. The new first-delta timing implementation still needs a real App
   measurement before latency can be accepted.
3. Two `you` ASR finals caused false answers. The token is now in the noise filter, but post-fix
   real-audio verification remains pending.
4. T10 split at its approximately 455 ms internal pause with the old 350 ms endpoint. The post-fix
   endpoint is 500 ms and still requires a real-audio rerun.
5. T05 contained bare `S1` while saved metadata retained only S2. The semicolon citation sanitizer
   is fixed and unit-tested, but the real answer path has not been rerun.
6. `Draft now` reused stale capture timing and its replacement answer was not saved. First-visible
   timing and atomic selected-answer replacement are covered by automated tests; the App-level path
   remains pending.
7. Domain-term ASR errors remain visible in T03 and T11. Intent survived in those cases, but this
   campaign does not establish acceptable mixed-language accuracy across the full suite.

## Conclusion

Status remains **in progress**. After audio-route recovery, the App completed a genuine
system-audio-to-ASR-to-RAG-to-LLM-to-UI meeting and exited normally, so the primary path is
demonstrably reachable. The observed build still failed the two-second visible-answer target,
produced two false triggers, split T10, mishandled one citation, and failed to persist `Draft now`.
The latest fixes pass all current automated gates, but a newly hashed packaged App and post-fix
real-system-audio rerun are required before the acceptance criteria or release readiness can be
claimed.
