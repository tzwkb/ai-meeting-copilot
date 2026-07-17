# DeepSeek first-draft fast-mode report

## Assumption

The first-draft path prioritizes the 1–2 second response target. For the explicit
`deepseek` provider with `deepseek-v4-flash` or `deepseek-v4-pro`, requests use
DeepSeek non-thinking mode. Other OpenAI-compatible providers and model IDs keep
their provider-default request shape. A later quality-upgrade interface can choose
a different mode without changing this first-draft contract.

## RED

`uv run --project python-service pytest python-service/tests/integration/generation/test_llm_stream.py -q`

Collection failed because `_first_draft_thinking_mode` and the typed
`thinking_mode` configuration did not exist.

## GREEN

- `10 passed` in the focused streaming/provider test.
- Ruff passed for both changed source files and the focused test.
- Mypy passed for both changed source files.

## Behavior

- Explicit `thinking_mode="disabled"` adds
  `{"thinking":{"type":"disabled"}}` to the OpenAI-format request body.
- `provider_default` emits no vendor-specific field.
- Runtime composition selects `disabled` only for the exact DeepSeek V4
  Flash/Pro first-draft path.
- When adaptive quality is enabled, runtime composition creates a distinct
  provider-default quality generator. The coordinator uses it only after the
  fast generator completes, so the first draft stays non-thinking without
  constraining the optional quality pass.

## Review follow-up

The first review rejected reuse of one disabled-thinking provider for both
stages. The follow-up introduced separate fast and quality generators, retained
case-sensitive exact model matching, and added:

- a coordinator test proving one fast call and one distinct quality call;
- a production-factory test proving `disabled` and `provider_default` configs
  reach their respective generators;
- an exact-model casing boundary test.

Follow-up validation: 21 focused/relevant tests passed, Ruff passed, strict
mypy passed across 93 source files, and `git diff --check` passed.

## Wiring review and correction

An independent follow-up review rejected the coordinator wiring: the initial
visible draft called the quality generator and the adaptive pass called the fast
generator. The existing test only counted one request per generator, so it did
not detect the semantic reversal.

Commit `041dbcf` swaps the two call sites. The regression test now gives each
generator a distinct result and proves the first visible suggestion is
`FAST_DISABLED` while the later material update is
`QUALITY_PROVIDER_DEFAULT`.

Correction validation: the new test failed against the reversed wiring, then
18 coordinator/generation/runtime-profile tests passed after the fix. Focused
Ruff and strict mypy checks also passed. Independent re-review accepted the
fix with no findings after a dynamic ordering probe, 19 focused tests, Ruff,
strict mypy, diff-check, and sensitive-data scanning all passed.
