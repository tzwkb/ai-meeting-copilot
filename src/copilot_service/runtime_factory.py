from __future__ import annotations

import asyncio
import contextlib
import sys
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal, Protocol

from copilot_service.clock import SystemClock
from copilot_service.config import (
    DebugRuntimeProfileSelection,
    RuntimeConfiguration,
    RuntimeConfigurationError,
)
from copilot_service.debug_runtime import verify_debug_source_artifacts
from copilot_service.generation.generator import AnswerGenerator
from copilot_service.ipc.credential_pipe import CredentialVault
from copilot_service.knowledge.index_state import IndexState
from copilot_service.knowledge.indexer import (
    IndexPathResult,
    IndexScanResult,
    KnowledgeIndexer,
    PrioritizedEmbeddingQueue,
    derive_index_version,
)
from copilot_service.knowledge.markdown_loader import MarkdownLoader
from copilot_service.knowledge.rwlock import AsyncRWLock
from copilot_service.knowledge.sparse import SparseCorpus, SparseEncoder
from copilot_service.knowledge.watcher import KnowledgePathEvent, KnowledgeWatcher
from copilot_service.metrics.logger import MetricsLogger
from copilot_service.models.manifest import (
    ManifestError,
    VerifiedArtifact,
    VerifiedArtifactSet,
    VerifiedFile,
    load_release_manifest,
    verify_bundled_runtime_set,
    verify_installed_model_set,
)
from copilot_service.models.paths import bundled_resource_path, bundled_runtime_root
from copilot_service.providers._embedding_runtime import tokenizer_fingerprint
from copilot_service.providers.bge_m3_onnx import BgeM3OnnxProvider
from copilot_service.providers.e5_onnx import E5OnnxProvider
from copilot_service.providers.openai_compatible import (
    OpenAICompatibleConfig,
    OpenAICompatibleProvider,
)
from copilot_service.providers.sherpa_zipformer import (
    SherpaModelFiles,
    SherpaZipformerProvider,
)
from copilot_service.providers.whisper_cpp import WhisperCppProvider
from copilot_service.retrieval.hybrid import HybridRetriever
from copilot_service.runtime import RuntimeComponents
from copilot_service.speech.pipeline import SpeechPipeline
from copilot_service.vector.models import SparseVector
from copilot_service.vector.qdrant_edge import QdrantEdgeStore
from copilot_service.vector.qdrant_local import QdrantLocalStore, VersionedVectorStore


class _DenseOnlySparseEncoder:
    model_id = "none"

    def __init__(self, *, index_version: str, schema_version: int) -> None:
        self.index_version = index_version
        self.schema_version = schema_version

    def term_counts(self, text: str) -> Mapping[int, int]:
        del text
        return {}

    def encode_documents(self, texts: Sequence[str]) -> tuple[SparseVector, ...]:
        return tuple(SparseVector(indices=(), values=()) for _ in texts)

    def encode_query(self, text: str) -> SparseVector:
        del text
        return SparseVector(indices=(), values=())


def _first_draft_thinking_mode(
    provider_id: str,
    model_id: str,
) -> Literal["provider_default", "disabled"]:
    if (
        provider_id.casefold() == "deepseek"
        and model_id in {"deepseek-v4-flash", "deepseek-v4-pro"}
    ):
        return "disabled"
    return "provider_default"


class _StartupIndexer(Protocol):
    index_version: str

    @property
    def embedding_queue(self) -> object: ...

    def meeting_started(self) -> None: ...

    def meeting_ended(self) -> None: ...

    async def scan(self) -> IndexScanResult: ...

    async def apply_path(self, path: Path) -> IndexPathResult: ...

    async def aclose(self) -> None: ...


class _StartupWatcher(Protocol):
    async def wait_ready(self) -> None: ...

    def events(
        self, *, stop_event: asyncio.Event | None = None
    ) -> AsyncIterator[KnowledgePathEvent]: ...


class _KnowledgeRuntime:
    def __init__(
        self,
        indexer: _StartupIndexer,
        watcher: _StartupWatcher,
        *,
        max_pending_paths: int = 4096,
        watcher_ready_timeout: float = 5.0,
    ) -> None:
        if max_pending_paths <= 0:
            raise ValueError("startup watcher buffer must be positive")
        self._indexer = indexer
        self._watcher = watcher
        self._max_pending_paths = max_pending_paths
        self._watcher_ready_timeout = watcher_ready_timeout
        self._stop_event = asyncio.Event()
        self._state_lock = asyncio.Lock()
        self._close_lock = asyncio.Lock()
        self._pending_paths: dict[Path, None] = {}
        self._pending_overflow = False
        self._live = False
        self._ready = False
        self._closed = False
        self._lifecycle_task: asyncio.Task[Any] | None = None
        self._watch_task: asyncio.Task[None] | None = None
        self.index_version = indexer.index_version

    @property
    def ready(self) -> bool:
        return self._ready

    @property
    def embedding_queue(self) -> object:
        return self._indexer.embedding_queue

    def meeting_started(self) -> None:
        self._indexer.meeting_started()

    def meeting_ended(self) -> None:
        self._indexer.meeting_ended()

    async def scan(self) -> IndexScanResult:
        if self._closed:
            raise RuntimeError("knowledge runtime is closed")
        current = asyncio.current_task()
        if current is None:
            raise RuntimeError("knowledge runtime requires an asyncio task")
        if self._lifecycle_task is not None:
            raise RuntimeError("knowledge runtime already has an active lifecycle")
        self._lifecycle_task = current
        watch_task = asyncio.create_task(
            self._watch_changes(),
            name="knowledge-change-watcher",
        )
        self._watch_task = watch_task
        completed = False
        try:
            await self._wait_for_watcher_ready(watch_task)
            result = await self._scan_while_watching(watch_task)
            if not result.activated:
                if not await self._prepare_full_reconciliation(
                    require_any_change=True
                ):
                    raise RuntimeError("knowledge index did not activate")
                result = await self._scan_while_watching(watch_task)
            elif await self._prepare_full_reconciliation(
                require_any_change=False
            ):
                result = await self._scan_while_watching(watch_task)
            if not result.activated:
                raise RuntimeError("knowledge index did not activate")

            async with self._state_lock:
                if self._pending_overflow:
                    raise RuntimeError(
                        "knowledge startup changes exceeded bounded reconciliation"
                    )
                pending = tuple(self._pending_paths)
                self._pending_paths.clear()
                self._live = True
            for path in pending:
                await self._apply_while_watching(path, watch_task)
            if watch_task.done():
                await self._raise_stopped_watcher(watch_task)
            self._ready = True
            completed = True
            # Initial scan finished. Return now and leave `watch_task` running
            # in the background to provide live reload until aclose() stops it.
            # Awaiting `watch_task` here would block forever (the watcher loops
            # until cancelled), which previously deadlocked `copilot listen`.
            return result
        finally:
            self._lifecycle_task = None
            if completed:
                # Success: the initial scan returned above. Leave `watch_task`
                # running for live reload until aclose() stops it. Do NOT cancel
                # it here, and do NOT return from finally (that would clobber
                # the IndexScanResult returned by the try block).
                pass
            else:
                # Scan failed or was closed before completion: tear it down.
                self._stop_event.set()
                if not watch_task.done():
                    watch_task.cancel()
                await asyncio.gather(watch_task, return_exceptions=True)
                if self._watch_task is watch_task:
                    self._watch_task = None

    async def aclose(self) -> None:
        async with self._close_lock:
            if self._closed:
                return
            self._closed = True
            self._ready = False
            self._stop_event.set()
            lifecycle = self._lifecycle_task
            if lifecycle is not None and lifecycle is not asyncio.current_task():
                lifecycle.cancel()
                await asyncio.gather(lifecycle, return_exceptions=True)
            watch = self._watch_task
            if watch is not None and not watch.done():
                watch.cancel()
                await asyncio.gather(watch, return_exceptions=True)
            await self._indexer.aclose()

    async def _watch_changes(self) -> None:
        async for event in self._watcher.events(stop_event=self._stop_event):
            async with self._state_lock:
                if not self._live:
                    self._buffer_path(event.path)
                    continue
            await self._indexer.apply_path(event.path)

    def _buffer_path(self, path: Path) -> None:
        if self._pending_overflow or path in self._pending_paths:
            return
        if len(self._pending_paths) >= self._max_pending_paths:
            self._pending_paths.clear()
            self._pending_overflow = True
            return
        self._pending_paths[path] = None

    async def _prepare_full_reconciliation(
        self,
        *,
        require_any_change: bool,
    ) -> bool:
        async with self._state_lock:
            needs_scan = self._pending_overflow or (
                require_any_change and bool(self._pending_paths)
            )
            if needs_scan:
                self._pending_paths.clear()
                self._pending_overflow = False
            return needs_scan

    async def _wait_for_watcher_ready(
        self,
        watch_task: asyncio.Task[None],
    ) -> None:
        ready_task = asyncio.create_task(
            self._watcher.wait_ready(),
            name="knowledge-watcher-ready",
        )
        try:
            done, _ = await asyncio.wait(
                {ready_task, watch_task},
                timeout=self._watcher_ready_timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if watch_task in done:
                await self._raise_stopped_watcher(watch_task)
            if ready_task in done:
                return
            print(
                f"warning: knowledge watcher not ready after "
                f"{self._watcher_ready_timeout:0.0f}s; continuing without "
                f"live reload",
                file=sys.stderr,
                flush=True,
            )
        finally:
            if not ready_task.done():
                ready_task.cancel()
                await asyncio.gather(ready_task, return_exceptions=True)

    async def _scan_while_watching(
        self,
        watch_task: asyncio.Task[None],
    ) -> IndexScanResult:
        scan_task = asyncio.create_task(
            self._indexer.scan(),
            name="knowledge-index-scan",
        )
        try:
            done, _ = await asyncio.wait(
                {scan_task, watch_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if watch_task in done:
                await self._raise_stopped_watcher(watch_task)
            return await scan_task
        finally:
            if not scan_task.done():
                scan_task.cancel()
                await asyncio.gather(scan_task, return_exceptions=True)

    async def _apply_while_watching(
        self,
        path: Path,
        watch_task: asyncio.Task[None],
    ) -> None:
        apply_task = asyncio.create_task(
            self._indexer.apply_path(path),
            name="knowledge-startup-path-reconciliation",
        )
        try:
            done, _ = await asyncio.wait(
                {apply_task, watch_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            if watch_task in done:
                await self._raise_stopped_watcher(watch_task)
            await apply_task
        finally:
            if not apply_task.done():
                apply_task.cancel()
                await asyncio.gather(apply_task, return_exceptions=True)

    @staticmethod
    async def _raise_stopped_watcher(watch_task: asyncio.Task[None]) -> None:
        await watch_task
        raise RuntimeError("knowledge watcher stopped unexpectedly")


class SelectedRuntimeComponentFactory:
    def __init__(
        self,
        *,
        artifact_loader: Callable[
            [RuntimeConfiguration],
            tuple[VerifiedArtifactSet, VerifiedArtifactSet],
        ]
        | None = None,
        require_release_runtime_roles: bool = True,
    ) -> None:
        self._artifact_loader = artifact_loader or _verified_artifacts
        self._require_release_runtime_roles = require_release_runtime_roles

    async def create(
        self,
        configuration: RuntimeConfiguration,
        credentials: CredentialVault,
        metrics: MetricsLogger,
    ) -> RuntimeComponents:
        resources: list[Any] = []
        try:
            models, runtime = self._artifact_loader(configuration)
            if self._require_release_runtime_roles:
                _require_runtime_roles(runtime, configuration)
            clock = SystemClock()
            embedding = _embedding_provider(models, configuration)
            resources.append(embedding)
            quality_embedding: PrioritizedEmbeddingQueue | None = None
            if configuration.adaptive_quality_enabled:
                quality_embedding_provider = _embedding_provider(models, configuration)
                resources.append(quality_embedding_provider)
                quality_embedding = PrioritizedEmbeddingQueue(
                    quality_embedding_provider,
                    max_pending=1,
                    batch_size=2,
                    workers=1,
                )
                resources.append(quality_embedding)
            asr = _asr_provider(models, runtime, configuration, clock)
            speech = SpeechPipeline(asr)
            resources.append(speech)

            state_root = _state_root(configuration)
            state_root.mkdir(mode=0o700, parents=True, exist_ok=True)
            state_path = state_root / "index-state.sqlite3"
            index_state = IndexState(
                state_path,
                root_uuid=configuration.knowledge_root_identity.root_uuid,
            )
            index_lock = AsyncRWLock()
            index_version = derive_index_version(
                root_uuid=configuration.knowledge_root_identity.root_uuid,
                document_normalization_schema_id=(
                    configuration.profile.embedding.document_normalization_schema_id
                ),
                chunk_schema_id=configuration.profile.embedding.chunk_schema_id,
                embedding_provider_id=embedding.provider_id,
                dimension=embedding.dimension,
                sparse_model_id=configuration.profile.embedding.sparse_encoder,
                sparse_schema_version=(
                    configuration.profile.embedding.sparse_schema_version
                ),
            )
            if configuration.profile.embedding.sparse_encoder == "none":
                sparse: Any = _DenseOnlySparseEncoder(
                    index_version=index_version,
                    schema_version=configuration.profile.embedding.sparse_schema_version,
                )
                retrieval_mode = "dense"
            else:
                sparse = SparseEncoder(
                    SparseCorpus(state_path, index_version=index_version)
                )
                retrieval_mode = "hybrid"

            backend: Any
            vector_root = state_root / "vectors"
            if configuration.profile.vector_store.provider == "qdrant-client-local":
                backend = QdrantLocalStore(vector_root)
            elif configuration.profile.vector_store.provider == "qdrant-edge-py":
                backend = QdrantEdgeStore(vector_root)
            else:
                raise RuntimeConfigurationError("runtime_profile_unsupported")
            vector_store = VersionedVectorStore(
                backend=backend,
                index_state=index_state,
                index_lock=index_lock,
            )
            resources.append(vector_store)
            indexer = KnowledgeIndexer(
                root=configuration.knowledge_root,
                root_identity=configuration.knowledge_root_identity,
                loader=MarkdownLoader(
                    meeting_output_directory=configuration.meeting_output_root
                ),
                embedding_provider=embedding,
                embedding_profile=configuration.profile.embedding,
                sparse_encoder=sparse,
                index_state=index_state,
                index_lock=index_lock,
                vector_store=vector_store,
            )
            knowledge = _KnowledgeRuntime(
                indexer,
                KnowledgeWatcher(configuration.knowledge_root),
            )
            resources.append(knowledge)
            retriever = HybridRetriever(
                vector_store=vector_store,
                index_state=index_state,
                index_lock=index_lock,
                sparse_encoder=sparse,
                index_version=index_version,
                embedding_model_id=embedding.provider_id,
                dimension=embedding.dimension,
                evidence_threshold=configuration.profile.embedding.evidence_threshold,
                mode=retrieval_mode,
            )

            if credentials.get(configuration.llm.credential_reference_id) is None:
                raise RuntimeConfigurationError("credential_unavailable")
            fast_thinking_mode = _first_draft_thinking_mode(
                configuration.llm.provider_id,
                configuration.llm.model_id,
            )
            llm = OpenAICompatibleProvider(
                OpenAICompatibleConfig(
                    provider_id=configuration.llm.provider_id,
                    base_url=configuration.llm.base_url,
                    model_id=configuration.llm.model_id,
                    credential_reference_id=configuration.llm.credential_reference_id,
                    connect_timeout_seconds=(
                        configuration.llm.connect_timeout_ms / 1_000
                    ),
                    total_timeout_seconds=configuration.llm.total_timeout_ms / 1_000,
                    thinking_mode=fast_thinking_mode,
                ),
                credentials,
            )
            resources.append(llm)
            total_deadline = configuration.llm.total_timeout_ms / 1_000
            generator = AnswerGenerator(
                llm,
                first_sentence_deadline_seconds=min(3.0, total_deadline),
                total_deadline_seconds=total_deadline,
                maximum_first_sentence_attempts=2,
            )
            quality_generator = None
            if (
                configuration.adaptive_quality_enabled
                and fast_thinking_mode == "disabled"
            ):
                quality_llm = OpenAICompatibleProvider(
                    OpenAICompatibleConfig(
                        provider_id=configuration.llm.provider_id,
                        base_url=configuration.llm.base_url,
                        model_id=configuration.llm.model_id,
                        credential_reference_id=(
                            configuration.llm.credential_reference_id
                        ),
                        connect_timeout_seconds=(
                            configuration.llm.connect_timeout_ms / 1_000
                        ),
                        total_timeout_seconds=total_deadline,
                    ),
                    credentials,
                )
                resources.append(quality_llm)
                quality_generator = AnswerGenerator(
                    quality_llm,
                    first_sentence_deadline_seconds=total_deadline,
                    total_deadline_seconds=total_deadline,
                )
            return RuntimeComponents(
                speech=speech,
                embedding_provider=indexer.embedding_queue,
                retriever=retriever,
                generator=generator,
                indexer=knowledge,
                clock=clock,
                closeables=tuple(resources),
                quality_generator=quality_generator,
                quality_embedding_provider=quality_embedding,
            )
        except asyncio.CancelledError:
            await _close_reverse(resources)
            raise
        except RuntimeConfigurationError:
            await _close_reverse(resources)
            raise
        except (ManifestError, OSError, ValueError, RuntimeError, ImportError) as error:
            await _close_reverse(resources)
            raise RuntimeConfigurationError("models_missing_or_invalid") from error


class DebugSourceRuntimeComponentFactory(SelectedRuntimeComponentFactory):
    def __init__(self, selection: DebugRuntimeProfileSelection) -> None:
        verify_debug_source_artifacts(selection)
        super().__init__(
            artifact_loader=lambda _: verify_debug_source_artifacts(selection),
            require_release_runtime_roles=False,
        )


def _verified_artifacts(
    configuration: RuntimeConfiguration,
) -> tuple[VerifiedArtifactSet, VerifiedArtifactSet]:
    model_manifest = load_release_manifest(
        bundled_resource_path("model-assets.lock.json"),
        expected_type="model_data",
    )
    runtime_manifest = load_release_manifest(
        bundled_resource_path("runtime-artifacts.lock.json"),
        expected_type="runtime_code",
    )
    expected_profile = configuration.profile.identity_sha256
    if (
        model_manifest["runtime_profile_sha256"] != expected_profile
        or runtime_manifest["runtime_profile_sha256"] != expected_profile
    ):
        raise ManifestError("runtime_profile_hash_mismatch")
    model_root = _model_set_root(configuration.model_root, expected_profile)
    return (
        verify_installed_model_set(model_manifest, model_root),
        verify_bundled_runtime_set(runtime_manifest, bundled_runtime_root()),
    )


def _model_set_root(configured: Path, profile_hash: str) -> Path:
    direct = configured.resolve(strict=True)
    nested = direct / profile_hash
    if direct.name != profile_hash and nested.is_dir() and not nested.is_symlink():
        return nested.resolve(strict=True)
    return direct


def _state_root(configuration: RuntimeConfiguration) -> Path:
    profile_hash = configuration.profile.identity_sha256
    model_set = _model_set_root(configuration.model_root, profile_hash)
    models_root = model_set.parent if model_set.name == profile_hash else model_set
    return (
        models_root.parent
        / "indexes"
        / profile_hash
        / str(configuration.knowledge_root_identity.root_uuid)
    )


def _require_runtime_roles(
    runtime: VerifiedArtifactSet,
    configuration: RuntimeConfiguration,
) -> None:
    for role in ("asr_runtime", "embedding_runtime", "vector_runtime"):
        if not runtime.by_role(role):
            raise ManifestError("artifact_set_omission")
    del configuration


def _role_files(
    artifacts: Sequence[VerifiedArtifact], role: str
) -> tuple[VerifiedFile, ...]:
    return tuple(
        file
        for artifact in artifacts
        for file in artifact.files
        if role in file.runtime_roles
    )


def _embedding_provider(
    models: VerifiedArtifactSet,
    configuration: RuntimeConfiguration,
) -> Any:
    artifacts = models.by_role("embedding_model")
    onnx_path = _only_path(_role_files(artifacts, "embedding_onnx"), "embedding ONNX")
    tokenizer_candidates = tuple(
        file
        for file in _role_files(artifacts, "embedding_tokenizer")
        if file.path.name == "tokenizer.json"
    )
    tokenizer_path = _only_path(tokenizer_candidates, "embedding tokenizer")
    from onnxruntime import (  # type: ignore[import-untyped]
        GraphOptimizationLevel,
        InferenceSession,
        SessionOptions,
    )
    from tokenizers import Tokenizer  # type: ignore[import-untyped]

    options = SessionOptions()
    options.intra_op_num_threads = 2
    options.inter_op_num_threads = 1
    options.graph_optimization_level = GraphOptimizationLevel.ORT_ENABLE_ALL
    tokenizer = Tokenizer.from_file(str(tokenizer_path))
    session = InferenceSession(
        str(onnx_path),
        sess_options=options,
        providers=["CPUExecutionProvider"],
    )
    tokenizer_hash = tokenizer_fingerprint(tokenizer)
    arguments = {
        "revision": configuration.profile.embedding.revision,
        "tokenizer_revision": configuration.profile.embedding.tokenizer_revision,
        "tokenizer_config_sha256": tokenizer_hash,
        "expected_chunk_schema_id": configuration.profile.embedding.chunk_schema_id,
    }
    provider = configuration.profile.embedding.provider
    if provider.startswith("e5-"):
        return E5OnnxProvider(tokenizer, session, **arguments)
    if provider.startswith("bge-m3"):
        return BgeM3OnnxProvider(tokenizer, session, **arguments)
    raise RuntimeConfigurationError("runtime_profile_unsupported")


def _asr_provider(
    models: VerifiedArtifactSet,
    runtime: VerifiedArtifactSet,
    configuration: RuntimeConfiguration,
    clock: SystemClock,
) -> Any:
    profile = configuration.profile.asr
    model_artifacts = models.by_role("asr_model")
    runtime_files = _role_files(runtime.by_role("asr_runtime"), "asr_runtime_file")
    if profile.provider == "whisper-cpp":
        library = _select_path(
            runtime_files,
            lambda path: path.name == "libamc_whisper_bridge.dylib",
            "whisper runtime",
        )
        weights = _select_path(
            _role_files(model_artifacts, "asr_weights"),
            lambda path: path.suffix.casefold() in {".bin", ".gguf"}
            and not any(part.casefold().endswith(".mlmodelc") for part in path.parts),
            "whisper weights",
        )
        coreml = _compiled_coreml_root(model_artifacts)
        return WhisperCppProvider(
            library_path=library,
            model_path=weights,
            coreml_model_path=coreml,
            revision=profile.revision,
            runtime_variant=profile.runtime_variant,
            endpoint_silence_ms=profile.endpoint_silence_ms,
            minimum_speech_ms=profile.minimum_speech_ms,
            confidence_threshold=profile.confidence_threshold,
            clock=clock,
        )
    if profile.provider == "sherpa-onnx":
        files = tuple(file.path for artifact in model_artifacts for file in artifact.files)
        return SherpaZipformerProvider(
            model_files=SherpaModelFiles(
                encoder=_named_model_file(files, "encoder", profile.runtime_variant),
                decoder=_named_model_file(files, "decoder", profile.runtime_variant),
                joiner=_named_model_file(files, "joiner", profile.runtime_variant),
                tokens=_select_raw_path(
                    files,
                    lambda path: "token" in path.name.casefold()
                    and path.suffix.casefold() in {".txt", ".json"},
                    "sherpa tokens",
                ),
            ),
            revision=profile.revision,
            runtime_variant=profile.runtime_variant,
            runtime_root=_sherpa_runtime_import_root(runtime_files),
            endpoint_silence_ms=profile.endpoint_silence_ms,
            minimum_speech_ms=profile.minimum_speech_ms,
            confidence_threshold=profile.confidence_threshold,
            clock=clock,
        )
    raise RuntimeConfigurationError("runtime_profile_unsupported")


def _sherpa_runtime_import_root(files: Sequence[VerifiedFile]) -> Path:
    roots = {
        parent.parent
        for file in files
        for parent in file.path.parents
        if parent.name == "sherpa_onnx"
    }
    if len(roots) != 1:
        raise ManifestError("sherpa runtime package root is invalid")
    root = roots.pop()
    if not (root / "sherpa_onnx/__init__.py").is_file():
        raise ManifestError("sherpa runtime package root is invalid")
    return root


def _only_path(files: Sequence[VerifiedFile], label: str) -> Path:
    if len(files) != 1:
        raise ManifestError(f"{label} artifact count is invalid")
    return files[0].path


def _select_path(
    files: Sequence[VerifiedFile], predicate: Any, label: str
) -> Path:
    return _select_raw_path(tuple(file.path for file in files), predicate, label)


def _select_raw_path(
    files: Sequence[Path], predicate: Any, label: str
) -> Path:
    selected = tuple(path for path in files if predicate(path))
    if len(selected) != 1:
        raise ManifestError(f"{label} artifact count is invalid")
    return selected[0]


def _named_model_file(files: Sequence[Path], name: str, variant: str) -> Path:
    candidates = tuple(
        path
        for path in files
        if name in path.name.casefold() and path.suffix.casefold() == ".onnx"
    )
    preferred = tuple(path for path in candidates if variant.casefold() in path.name.casefold())
    return _select_raw_path(preferred or candidates, lambda _: True, f"sherpa {name}")


def _compiled_coreml_root(artifacts: Sequence[VerifiedArtifact]) -> Path | None:
    candidates: set[Path] = set()
    for artifact in artifacts:
        for file in artifact.files:
            for parent in (file.path, *file.path.parents):
                if parent.name.casefold().endswith(".mlmodelc"):
                    candidates.add(parent)
                    break
                if parent == artifact.root.parent:
                    break
    if not candidates:
        return None
    if len(candidates) != 1:
        raise ManifestError("whisper Core ML artifact count is invalid")
    return candidates.pop()


async def _close_reverse(resources: Sequence[Any]) -> None:
    closed: set[int] = set()
    for resource in reversed(resources):
        if id(resource) in closed:
            continue
        closed.add(id(resource))
        close = getattr(resource, "aclose", None)
        if callable(close):
            with contextlib.suppress(Exception):
                await close()


__all__ = ["DebugSourceRuntimeComponentFactory", "SelectedRuntimeComponentFactory"]
