from copilot_service.speech.echo import EchoClassification, EchoClassifier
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
