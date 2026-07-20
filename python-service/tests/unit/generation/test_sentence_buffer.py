from copilot_service.generation.sentence_buffer import SentenceBuffer


def test_buffer_emits_only_complete_sentence() -> None:
    buffer = SentenceBuffer()
    assert buffer.push("We can ship") == []
    assert buffer.push(" Thursday. Next") == ["We can ship Thursday."]
    assert buffer.pending == "Next"


def test_buffer_handles_chinese_and_multiple_sentences() -> None:
    buffer = SentenceBuffer()
    assert buffer.push("可以周四交付。风险需要确认！未完成") == [
        "可以周四交付。",
        "风险需要确认！",
    ]
    assert buffer.pending == "未完成"


def test_buffer_keeps_streamed_numbered_prefix_with_its_sentence() -> None:
    buffer = SentenceBuffer()

    assert buffer.push("1") == []
    assert buffer.push(".") == []
    assert buffer.push(" Use rank to normalize a cross-section") == []
    assert buffer.push(".") == ["1. Use rank to normalize a cross-section."]
    assert buffer.finish() == []
    assert buffer.pending == ""


def test_buffer_does_not_split_streamed_decimals() -> None:
    buffer = SentenceBuffer()

    assert buffer.push("Delay 1 Sharpe should be > 1.") == []
    assert buffer.push("25 and self-correlation should be < 0.") == []
    assert buffer.push("7；这些只是参考规则。") == [
        "Delay 1 Sharpe should be > 1.25 and self-correlation should be < 0.7；"
        "这些只是参考规则。"
    ]
    assert buffer.pending == ""


def test_buffer_does_not_split_streamed_not_equal_operator() -> None:
    buffer = SentenceBuffer()

    assert buffer.push("用 `ts_std_dev(datafield, N)!") == []
    assert buffer.push("= 0` 比较 N=5、22、66 的非零比例。") == [
        "用 `ts_std_dev(datafield, N)!= 0` 比较 N=5、22、66 的非零比例。"
    ]
    assert buffer.pending == ""


def test_buffer_emits_a_normal_english_period_without_waiting_for_eof() -> None:
    buffer = SentenceBuffer()

    assert buffer.push("Ship Thursday.") == ["Ship Thursday."]
    assert buffer.awaiting_citation_tail is True
    assert buffer.finish() == []
    assert buffer.pending == ""


def test_buffer_ignores_exclamation_inside_inline_code() -> None:
    buffer = SentenceBuffer()

    assert buffer.push("Use `!flag` to negate it.") == ["Use `!flag` to negate it."]
    assert buffer.finish() == []


def test_buffer_does_not_split_query_marker_in_streamed_url() -> None:
    buffer = SentenceBuffer()

    assert buffer.push("Open https://x.test?") == []
    assert buffer.push("q=rank for details.") == [
        "Open https://x.test?q=rank for details."
    ]
    assert buffer.finish() == []


def test_buffer_does_not_split_streamed_leading_decimal() -> None:
    buffer = SentenceBuffer()

    assert buffer.push("Threshold is .") == []
    assert buffer.push("5 for this test.") == ["Threshold is .5 for this test."]
    assert buffer.finish() == []


def test_buffer_does_not_split_streamed_abbreviation() -> None:
    buffer = SentenceBuffer()

    assert buffer.push("Use e.g.") == []
    assert buffer.push(" rank for normalization.") == [
        "Use e.g. rank for normalization."
    ]
    assert buffer.finish() == []


def test_buffer_waits_for_ambiguous_single_letter_abbreviation_fragment() -> None:
    buffer = SentenceBuffer()

    assert buffer.push("Use e.") == []
    assert buffer.push("g. rank for normalization.") == [
        "Use e.g. rank for normalization."
    ]


def test_buffer_waits_for_streamed_i_e_abbreviation_fragment() -> None:
    buffer = SentenceBuffer()

    assert buffer.push("Use i.") == []
    assert buffer.push("e. rank for normalization.") == [
        "Use i.e. rank for normalization."
    ]


def test_buffer_emits_non_abbreviation_single_letter_sentence_endings() -> None:
    plan = SentenceBuffer()
    option = SentenceBuffer()

    assert plan.push("Plan A.") == ["Plan A."]
    assert option.push("choose option B.") == ["choose option B."]


def test_buffer_waits_for_non_inline_not_equal_prefix() -> None:
    buffer = SentenceBuffer()

    assert buffer.push("N!") == []
    assert buffer.push("= 0 is required.") == ["N!= 0 is required."]


def test_buffer_still_emits_normal_question_at_chunk_end() -> None:
    buffer = SentenceBuffer()

    assert buffer.push("Ready?") == ["Ready?"]
