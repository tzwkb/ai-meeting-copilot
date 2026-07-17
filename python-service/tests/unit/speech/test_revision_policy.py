from uuid import UUID

from copilot_service.speech.revision_policy import RevisionPolicy
from tests.factories import remote_final, remote_partial


def test_old_partial_cannot_replace_final() -> None:
    policy = RevisionPolicy()
    assert policy.accept(remote_partial(revision=1, text="can"))
    assert policy.accept(remote_final(revision=3, text="can we ship"))
    assert not policy.accept(remote_partial(revision=2, text="can we"))
    assert not policy.accept(remote_final(revision=3, text="duplicate"))


def test_revision_identity_is_scoped_to_capture_session() -> None:
    policy = RevisionPolicy()
    first = remote_final(revision=1)
    second = first.model_copy(
        update={"session_id": UUID("22222222-2222-2222-2222-222222222222")}
    )
    assert policy.accept(first)
    assert policy.accept(second)
