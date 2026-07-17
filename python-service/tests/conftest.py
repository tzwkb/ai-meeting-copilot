import pytest

from tests.fakes.clock import FakeClock


@pytest.fixture
def fake_clock() -> FakeClock:
    return FakeClock()
