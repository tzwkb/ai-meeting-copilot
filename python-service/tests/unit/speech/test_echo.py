from copilot_service.speech.echo import (
    EchoClassification,
    EchoClassifier,
    timed_envelope_correlation,
)
from tests.factories import me_final, remote_final


def overlapping_events(remote_text: str, microphone_text: str):
    remote = remote_final(
        text=remote_text,
        capture_start_monotonic_ns=100,
        capture_end_monotonic_ns=500,
    )
    microphone = me_final(
        text=microphone_text,
        capture_start_monotonic_ns=150,
        capture_end_monotonic_ns=480,
    )
    return remote, microphone


def test_simultaneous_matching_text_and_audio_is_duplicate() -> None:
    remote, microphone = overlapping_events("Can we ship Thursday", "can we ship Thursday")
    result = EchoClassifier().classify(
        remote,
        microphone,
        remote_envelope=(0.1, 0.3, 0.2, 0.4),
        microphone_envelope=(0.1, 0.3, 0.2, 0.4),
    )
    assert result is EchoClassification.DUPLICATE


def test_spoken_repetition_after_remote_finishes_is_independent() -> None:
    remote, microphone = overlapping_events("Ship Thursday", "Ship Thursday")
    microphone = microphone.model_copy(
        update={"capture_start_monotonic_ns": 600, "capture_end_monotonic_ns": 900}
    )
    result = EchoClassifier().classify(
        remote,
        microphone,
        remote_envelope=(0.1, 0.3, 0.2),
        microphone_envelope=(0.1, 0.3, 0.2),
    )
    assert result is EchoClassification.INDEPENDENT


def test_user_interruption_with_different_text_is_not_deleted() -> None:
    remote, microphone = overlapping_events("Ship Thursday", "No, Friday is safer")
    result = EchoClassifier().classify(
        remote,
        microphone,
        remote_envelope=(0.1, 0.3, 0.2),
        microphone_envelope=(0.1, 0.3, 0.2),
    )
    assert result is EchoClassification.INDEPENDENT


def test_close_but_not_conclusive_match_is_uncertain() -> None:
    remote, microphone = overlapping_events("Ship Thursday", "Ship on Thursday")
    result = EchoClassifier().classify(
        remote,
        microphone,
        remote_envelope=(0.1, 0.3, 0.2, 0.4),
        microphone_envelope=(0.1, 0.28, 0.21, 0.35),
    )
    assert result in {EchoClassification.UNCERTAIN, EchoClassification.INDEPENDENT}


def test_live_echo_matches_a_delayed_remote_envelope() -> None:
    remote = tuple(
        (index * 20_000_000, value)
        for index, value in enumerate((0.01, 0.02, 0.05, 0.03, 0.07, 0.02) * 4)
    )
    microphone = tuple(
        (100_000_000 + index * 20_000_000, value * 0.4)
        for index, value in enumerate((0.01, 0.02, 0.05, 0.03, 0.07, 0.02) * 4)
    )

    match = timed_envelope_correlation(remote, microphone)

    assert match.pair_count >= 20
    assert match.coverage >= 0.8
    assert match.correlation > 0.99
    assert (
        EchoClassifier().classify_live(
            remote_envelope=remote,
            microphone_envelope=microphone,
        )
        is EchoClassification.DUPLICATE
    )


def test_live_echo_keeps_independent_overlapping_microphone_speech() -> None:
    remote = tuple(
        (index * 20_000_000, value)
        for index, value in enumerate((0.01, 0.02, 0.05, 0.03, 0.07, 0.02) * 4)
    )
    microphone = tuple(
        (index * 20_000_000, value)
        for index, value in enumerate((0.06, 0.01, 0.04, 0.07, 0.02, 0.05) * 4)
    )

    assert (
        EchoClassifier().classify_live(
            remote_envelope=remote,
            microphone_envelope=microphone,
        )
        is EchoClassification.INDEPENDENT
    )
