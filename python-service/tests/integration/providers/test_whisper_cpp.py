import os

import pytest

from tests.integration.providers.helpers import run_provider_fixture


pytestmark = [pytest.mark.integration, pytest.mark.requires_models]


@pytest.mark.parametrize("provider_name", ["whisper-metal", "whisper-coreml"])
async def test_whisper_provider_transcribes_authorized_fixture(provider_name: str) -> None:
    if not os.environ.get("AMC_AUTHORIZED_ASR_FIXTURE_ROOT"):
        pytest.skip("authorized ASR fixture is not configured")
    result = await run_provider_fixture(sample_id="first_eligible", provider_name=provider_name)
    assert result.final_count == 1
    assert result.audio_files_written == 0
