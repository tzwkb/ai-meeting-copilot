import json
import unicodedata
from dataclasses import replace
from pathlib import Path
from uuid import UUID

import pytest

from copilot_service.knowledge.root_identity import (
    CanonicalRelativePath,
    KnowledgeRootIdentityRegistry,
    KnowledgeRootIdentityV1,
    RootIdentityConflict,
    canonical_path_sha256,
    canonical_relative_paths,
)
from copilot_service.knowledge.ids import document_id


ROOT_UUID = UUID("11111111-1111-1111-1111-111111111111")


def identity_for(
    root: Path,
    *,
    root_uuid: UUID = ROOT_UUID,
    identity_kind: str = "document_identifier",
    proof: str = "a" * 64,
) -> KnowledgeRootIdentityV1:
    return KnowledgeRootIdentityV1(
        schema_version=1,
        root_uuid=root_uuid,
        volume_uuid="volume-a" if identity_kind == "document_identifier" else None,
        identity_kind=identity_kind,
        identity_proof_sha256=proof,
        canonical_path_sha256=canonical_path_sha256(root),
    )


def test_golden_identity_round_trips_without_file_resource_identifier() -> None:
    fixture = Path(__file__).parents[2] / "fixtures/knowledge/root-identity-v1.json"
    value = json.loads(fixture.read_text(encoding="utf-8"))
    identity = KnowledgeRootIdentityV1.from_json(value)
    assert identity.to_json() == value
    assert "file_resource_identifier" not in identity.to_json()


def test_python_accepts_swift_identity_and_reuses_it_across_restarts_and_moves(
    tmp_path: Path,
) -> None:
    root = tmp_path / "knowledge"
    root.mkdir()
    state = tmp_path / "root-identities.json"
    identity = identity_for(root)
    first = KnowledgeRootIdentityRegistry(state).accept(identity, root)
    restarted = KnowledgeRootIdentityRegistry(state).accept(identity, root / ".")
    moved = tmp_path / "moved"
    root.rename(moved)
    moved_identity = replace(identity, canonical_path_sha256=canonical_path_sha256(moved))
    after_system_restart = KnowledgeRootIdentityRegistry(state).accept(moved_identity, moved)
    assert first.accepted and not first.preexisting
    assert restarted.accepted and restarted.preexisting
    assert after_system_restart.accepted and after_system_restart.preexisting
    assert after_system_restart.root_uuid == ROOT_UUID


def test_registry_rejects_conflicting_uuid_or_identity_proof(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    registry = KnowledgeRootIdentityRegistry(tmp_path / "registry.json")
    identity = identity_for(root)
    registry.accept(identity, root)
    with pytest.raises(RootIdentityConflict, match="root_identity_conflict"):
        registry.accept(replace(identity, identity_proof_sha256="b" * 64), root)
    with pytest.raises(RootIdentityConflict, match="root_identity_conflict"):
        registry.accept(
            replace(identity, root_uuid=UUID("22222222-2222-2222-2222-222222222222")),
            root,
        )


def test_copied_or_replaced_root_at_same_path_uses_a_new_swift_uuid(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    registry = KnowledgeRootIdentityRegistry(tmp_path / "registry.json")
    original = identity_for(root)
    replacement = identity_for(
        root,
        root_uuid=UUID("22222222-2222-2222-2222-222222222222"),
        proof="b" * 64,
    )
    registry.accept(original, root)
    accepted = registry.accept(replacement, root)
    assert not accepted.preexisting
    assert accepted.root_uuid == replacement.root_uuid


def test_fallback_launches_require_new_swift_owned_identity(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    registry = KnowledgeRootIdentityRegistry(tmp_path / "registry.json")
    first = identity_for(root, identity_kind="launch_fallback", proof="c" * 64)
    second = identity_for(
        root,
        root_uuid=UUID("22222222-2222-2222-2222-222222222222"),
        identity_kind="launch_fallback",
        proof="d" * 64,
    )
    accepted_first = registry.accept(first, root)
    accepted_second = registry.accept(second, root)
    assert accepted_first.warning == "root_identity_not_persistent"
    assert accepted_second.warning == "root_identity_not_persistent"
    assert accepted_first.root_uuid != accepted_second.root_uuid


def test_path_only_identity_and_wrong_canonical_path_are_rejected(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    with pytest.raises(ValueError, match="identity_kind"):
        identity_for(root, identity_kind="path")
    identity = replace(identity_for(root), canonical_path_sha256="f" * 64)
    with pytest.raises(RootIdentityConflict, match="canonical path"):
        KnowledgeRootIdentityRegistry(tmp_path / "registry.json").accept(identity, root)


def test_canonical_relative_path_rejects_traversal_symlink_and_normalization_collision(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    composed = root / "Café.md"
    decomposed = root / unicodedata.normalize("NFD", "Café.md")
    composed.write_text("one", encoding="utf-8")
    decomposed.write_text("two", encoding="utf-8")
    with pytest.raises(ValueError, match="normalization collision"):
        canonical_relative_paths(root, [composed, decomposed])
    outside = tmp_path / "outside.md"
    outside.write_text("outside", encoding="utf-8")
    link = root / "link.md"
    link.symlink_to(outside)
    with pytest.raises(ValueError, match="symlink"):
        CanonicalRelativePath.from_path(link, root)
    with pytest.raises(ValueError, match="beneath"):
        CanonicalRelativePath.from_path(outside, root)


def test_identical_relative_paths_under_different_roots_remain_distinct(tmp_path: Path) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    (first / "plan.md").write_text("same", encoding="utf-8")
    (second / "plan.md").write_text("same", encoding="utf-8")
    first_path = CanonicalRelativePath.from_path(first / "plan.md", first)
    second_path = CanonicalRelativePath.from_path(second / "plan.md", second)
    assert first_path.value == second_path.value == "plan.md"
    assert document_id(identity_for(first), first_path) != document_id(
        identity_for(
            second,
            root_uuid=UUID("22222222-2222-2222-2222-222222222222"),
            proof="b" * 64,
        ),
        second_path,
    )
