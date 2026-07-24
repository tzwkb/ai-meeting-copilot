from pathlib import Path

from copilot_service.speech.terminology import build_asr_initial_prompt


def test_prompt_extracts_domain_terms_and_identifiers_from_markdown(
    tmp_path: Path,
) -> None:
    knowledge = tmp_path / "knowledge"
    knowledge.mkdir()
    (knowledge / "01-WorldQuant-BRAIN.md").write_text(
        "# FastExpression workflow\n"
        "The project identifier is ORION. Alpha, Sharpe, and SuperAlpha are reviewed.\n",
        encoding="utf-8",
    )

    prompt = build_asr_initial_prompt(knowledge)

    assert prompt.startswith("术语 / Terms: ")
    assert "WorldQuant-BRAIN" in prompt
    assert "FastExpression" in prompt
    assert "ORION" in prompt
    assert "SuperAlpha" in prompt
    assert len(prompt) <= 512


def test_prompt_excludes_notes_output_and_hidden_tool_directories(
    tmp_path: Path,
) -> None:
    knowledge = tmp_path / "knowledge"
    notes = knowledge / "meeting-notes"
    hidden = knowledge / ".obsidian"
    notes.mkdir(parents=True)
    hidden.mkdir()
    (knowledge / "facts.md").write_text("# BRAIN\nAlpha uses FastExpression.\n")
    (notes / "private.md").write_text("# SHOULDNOTAPPEAR\n")
    (hidden / "config.md").write_text("# HIDDENTERM\n")

    prompt = build_asr_initial_prompt(
        knowledge,
        meeting_output_directory=notes,
    )

    assert "BRAIN" in prompt
    assert "FastExpression" in prompt
    assert "SHOULDNOTAPPEAR" not in prompt
    assert "HIDDENTERM" not in prompt


def test_prompt_is_deterministic_and_bounded(tmp_path: Path) -> None:
    knowledge = tmp_path / "knowledge"
    knowledge.mkdir()
    for index in range(100):
        (knowledge / f"{index:03}-Term{index}.md").write_text(
            f"# Term{index}\nTOKEN{index} " * 20,
            encoding="utf-8",
        )

    first = build_asr_initial_prompt(knowledge)
    second = build_asr_initial_prompt(knowledge)

    assert first == second
    assert len(first) <= 512
