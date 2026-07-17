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
