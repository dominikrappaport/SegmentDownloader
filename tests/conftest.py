import pytest

from segment_downloader import downloader

from .fake_driver import FakeDriver, make_athletes


@pytest.fixture(autouse=True)
def in_tmp_path(tmp_path, monkeypatch):
    """Run every test in its own directory (state, cookie and CSV files), with
    its own home directory (cookie file)."""
    monkeypatch.chdir(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))


@pytest.fixture
def fake_driver(monkeypatch):
    """Replace the browser with a simulated Strava leaderboard of 130 athletes."""
    driver = FakeDriver(make_athletes(130))
    monkeypatch.setattr(
        downloader.SegmentDownloader,
        "_create_driver",
        staticmethod(lambda headless=False: driver),
    )
    monkeypatch.setattr(downloader, "REQUEST_DELAY", 0)
    return driver


@pytest.fixture
def sleeps(monkeypatch):
    """Record the pauses instead of sleeping."""
    recorded = []
    monkeypatch.setattr(downloader.time, "sleep", recorded.append)
    return recorded
