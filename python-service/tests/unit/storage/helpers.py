from datetime import UTC, datetime
from pathlib import Path

from copilot_service.storage.meeting_store import MeetingStore
from tests.fakes.clock import FakeClock


MEETING_ID = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
STARTED_AT = datetime(2026, 7, 17, 12, 0, 0, tzinfo=UTC)


def fixed_clock() -> FakeClock:
    return FakeClock(start_wall=STARTED_AT)


def make_store(root: Path, fake_clock: FakeClock) -> MeetingStore:
    return MeetingStore(
        output_root=root,
        clock=fake_clock,
        meeting_id=MEETING_ID,
        answer_language="auto",
        knowledge_index_version="knowledge-v1",
        asr_model="asr-v1",
        llm_model="llm-v1",
    )
