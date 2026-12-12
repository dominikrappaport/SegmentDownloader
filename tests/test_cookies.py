"""Tests of where the authentication cookies are saved to and loaded from."""

import importlib
import os
import pickle
from pathlib import Path

import pytest

from segment_downloader import downloader
from segment_downloader.constants import (
    FILENAME_COOKIES,
    FILENAME_COOKIES_LEGACY,
    cookies_path,
    find_cookies_file,
)
from segment_downloader.exceptions import SegmentDownloaderException

from .test_downloader import FakeFirefox

# The package exports the function authenticate under the module's name
authenticate = importlib.import_module("segment_downloader.authenticate")

COOKIES = [{"name": "session", "value": "x"}]


def _write_cookies(path, value="x"):
    with open(path, "wb") as file:
        pickle.dump([{"name": "session", "value": value}], file)


def _read_cookies(path):
    with open(path, "rb") as file:
        return pickle.load(file)


# --- Path of the cookie file ---


def test_cookies_path_is_hidden_in_home():
    path = cookies_path()
    assert path.parent == Path.home()
    assert path.name == FILENAME_COOKIES
    assert path.name.startswith(".")


def test_cookies_path_follows_home(tmp_path, monkeypatch):
    other_home = tmp_path / "other_home"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: other_home))
    assert cookies_path() == other_home / FILENAME_COOKIES


def test_cookies_path_does_not_depend_on_current_directory(tmp_path, monkeypatch):
    before = cookies_path()
    subdir = tmp_path / "somewhere" / "else"
    subdir.mkdir(parents=True)
    monkeypatch.chdir(subdir)
    assert cookies_path() == before


# --- Which cookie file is loaded ---


def test_find_cookies_file_none():
    assert find_cookies_file() is None


def test_find_cookies_file_home():
    _write_cookies(cookies_path())
    assert find_cookies_file() == cookies_path()


def test_find_cookies_file_legacy():
    _write_cookies(FILENAME_COOKIES_LEGACY)
    assert find_cookies_file() == Path(FILENAME_COOKIES_LEGACY)


def test_find_cookies_file_prefers_home():
    _write_cookies(FILENAME_COOKIES_LEGACY)
    _write_cookies(cookies_path())
    assert find_cookies_file() == cookies_path()


def test_find_cookies_file_ignores_directories():
    cookies_path().mkdir()
    Path(FILENAME_COOKIES_LEGACY).mkdir()
    assert find_cookies_file() is None


def test_legacy_file_only_in_current_directory(tmp_path, monkeypatch):
    _write_cookies(FILENAME_COOKIES_LEGACY)
    subdir = tmp_path / "subdir"
    subdir.mkdir()
    monkeypatch.chdir(subdir)
    assert find_cookies_file() is None


def test_hidden_name_in_current_directory_is_not_used():
    _write_cookies(FILENAME_COOKIES)  # current directory, not home
    assert find_cookies_file() is None


# --- Loading the cookies into the browser ---


@pytest.fixture
def firefox(monkeypatch):
    """Replace Firefox and record whether it was started."""
    started = []

    class RecordingFirefox(FakeFirefox):
        def __init__(self, options=None):
            super().__init__(options)
            started.append(self)

    monkeypatch.setattr(downloader.webdriver, "Firefox", RecordingFirefox)
    return started


def test_load_from_home(firefox):
    _write_cookies(cookies_path(), "new")
    driver = downloader.SegmentDownloader._create_driver()
    assert driver.cookies == [{"name": "session", "value": "new", "secure": True}]


def test_load_from_legacy(firefox):
    _write_cookies(FILENAME_COOKIES_LEGACY, "old")
    driver = downloader.SegmentDownloader._create_driver()
    assert driver.cookies == [{"name": "session", "value": "old", "secure": True}]


def test_home_wins_over_legacy(firefox):
    _write_cookies(FILENAME_COOKIES_LEGACY, "old")
    _write_cookies(cookies_path(), "new")
    driver = downloader.SegmentDownloader._create_driver()
    assert driver.cookies == [{"name": "session", "value": "new", "secure": True}]


def test_missing_file_names_new_path_and_skips_browser(firefox):
    with pytest.raises(SegmentDownloaderException) as exc:
        downloader.SegmentDownloader._create_driver()
    message = str(exc.value)
    assert "Can't load the cookies" in message
    assert str(cookies_path()) in message
    assert "segment_downloader_authenticate" in message
    assert firefox == []  # no browser started without cookies


def test_corrupt_file_quits_browser(firefox):
    cookies_path().write_bytes(b"not a pickle")
    with pytest.raises(SegmentDownloaderException, match="Can't load the cookies"):
        downloader.SegmentDownloader._create_driver()
    assert firefox[0].quit_called


@pytest.mark.parametrize("legacy", [False, True])
def test_expired_cookies_name_the_loaded_file(firefox, monkeypatch, legacy):
    monkeypatch.setattr(FakeFirefox, "logged_in", False)
    path = Path(FILENAME_COOKIES_LEGACY) if legacy else cookies_path()
    _write_cookies(path)
    with pytest.raises(SegmentDownloaderException, match="authenticate again") as exc:
        downloader.SegmentDownloader._create_driver()
    assert str(path) in str(exc.value)


# --- Saving the cookies ---


class FakeLoginFirefox:
    """Stands in for webdriver.Firefox when testing where the cookies are saved."""

    instances = []

    def __init__(self, options=None):
        self.options = options
        self.quit_called = False
        FakeLoginFirefox.instances.append(self)

    def get(self, url):
        pass

    def get_cookies(self):
        return COOKIES

    def quit(self):
        self.quit_called = True


@pytest.fixture
def login(monkeypatch):
    """Let authenticate() log in without a browser."""
    monkeypatch.setenv("STRAVA_USERNAME", "user")
    monkeypatch.setenv("STRAVA_PASSWORD", "secret")
    FakeLoginFirefox.instances = []
    monkeypatch.setattr(authenticate.webdriver, "Firefox", FakeLoginFirefox)
    for step in ("_enter_email", "_enter_password", "_wait_until_logged_in"):
        monkeypatch.setattr(authenticate, step, lambda *args: None)
    monkeypatch.setattr(authenticate, "_wait_for_next_step", lambda *args: "password")


def test_authenticate_saves_in_home(login):
    authenticate.authenticate()
    assert _read_cookies(cookies_path()) == COOKIES
    assert not Path(FILENAME_COOKIES_LEGACY).exists()
    assert not Path(FILENAME_COOKIES).exists()


@pytest.mark.skipif(os.name != "posix", reason="file modes are POSIX only")
def test_authenticate_file_only_readable_by_user(login):
    authenticate.authenticate()
    assert cookies_path().stat().st_mode & 0o777 == 0o600


def test_authenticate_overwrites_existing_file(login):
    cookies_path().write_bytes(b"old content that is longer than the new pickle" * 10)
    if os.name == "posix":
        cookies_path().chmod(0o644)

    authenticate.authenticate()

    assert _read_cookies(cookies_path()) == COOKIES
    if os.name == "posix":
        assert cookies_path().stat().st_mode & 0o777 == 0o600


def test_authenticate_leaves_legacy_file_alone(login):
    _write_cookies(FILENAME_COOKIES_LEGACY, "old")
    authenticate.authenticate()
    assert _read_cookies(FILENAME_COOKIES_LEGACY)[0]["value"] == "old"
    # The new file is used from now on
    assert find_cookies_file() == cookies_path()


def test_authenticate_without_credentials_writes_nothing(monkeypatch):
    monkeypatch.delenv("STRAVA_USERNAME", raising=False)
    monkeypatch.delenv("STRAVA_PASSWORD", raising=False)
    with pytest.raises(ValueError):
        authenticate.authenticate()
    assert find_cookies_file() is None


def test_main_prints_new_path(login, capsys):
    authenticate.main([])
    assert str(cookies_path()) in capsys.readouterr().out


def test_saved_cookies_are_loaded(login, monkeypatch):
    authenticate.authenticate()
    # Both modules share selenium's webdriver, so swap the fake browser
    monkeypatch.setattr(downloader.webdriver, "Firefox", FakeFirefox)
    driver = downloader.SegmentDownloader._create_driver()
    assert driver.cookies == [{**COOKIES[0], "secure": True}]


# --- Automated logins (headless, no console) ---


def test_authenticate_shows_browser_by_default(login):
    authenticate.authenticate()
    assert "-headless" not in FakeLoginFirefox.instances[0].options.arguments


def test_authenticate_headless(login):
    authenticate.authenticate(headless=True)
    assert "-headless" in FakeLoginFirefox.instances[0].options.arguments


def test_main_headless(login):
    authenticate.main(["--headless"])
    assert "-headless" in FakeLoginFirefox.instances[0].options.arguments


def test_non_interactive_login_refuses_one_time_code(login, monkeypatch):
    monkeypatch.setattr(authenticate, "_wait_for_next_step", lambda *args: "otp")
    monkeypatch.setattr(
        "builtins.input", lambda *args: pytest.fail("must not ask for input")
    )
    with pytest.raises(authenticate.InteractionRequiredError, match="one-time code"):
        authenticate.authenticate(interactive=False)
    assert FakeLoginFirefox.instances[0].quit_called
    assert find_cookies_file() is None


def test_captcha_stops_login(login, monkeypatch):
    monkeypatch.setattr(authenticate, "_wait_for_next_step", lambda *args: "captcha")
    with pytest.raises(authenticate.InteractionRequiredError, match="captcha"):
        authenticate.authenticate()
    assert FakeLoginFirefox.instances[0].quit_called
    assert find_cookies_file() is None


def test_interaction_required_is_an_authentication_error():
    assert issubclass(
        authenticate.InteractionRequiredError, authenticate.AuthenticationError
    )
