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
- Runtime composition selects `disabled` only for the DeepSeek V4 Flash/Pro
  first-draft path.
