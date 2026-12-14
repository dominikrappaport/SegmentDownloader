"""Tests of saving and loading the authentication cookies."""

import importlib
import json
import os
import pickle
from datetime import datetime, timezone
from pathlib import Path

import pytest
from selenium.common.exceptions import WebDriverException

from segment_downloader import browser, downloader
from segment_downloader.constants import (
    FILENAME_COOKIES,
    FILENAME_COOKIES_PICKLE,
    FILENAME_COOKIES_PICKLE_CWD,
    cookies_path,
)
from segment_downloader.cookies import cookies_expiry, load_cookies, save_cookies
from segment_downloader.exceptions import (
    AuthenticationError,
    InteractionRequiredError,
    SegmentDownloaderException,
)

from .test_downloader import FakeFirefox

# The package exports the function authenticate under the module's name
authenticate = importlib.import_module("segment_downloader.authenticate")

COOKIES = [
    {"name": "session", "value": "x", "expiry": 1_900_000_000},
    {"name": "remember", "value": "y", "expiry": 1_950_000_000},
    {"name": "consent", "value": "z"},
]


def _write_cookies(path, value="x"):
    Path(path).write_text(
        json.dumps([{"name": "session", "value": value}]), encoding="utf-8"
    )


def _read_cookies(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


class _Exploit:
    """Unpickling this object creates the file 'pwned'."""

    def __reduce__(self):
        return (open, ("pwned", "w"))


# --- Path of the cookie file ---


def test_cookies_path_is_hidden_in_home():
    path = cookies_path()
    assert path.parent == Path.home()
    assert path.name == FILENAME_COOKIES
    assert path.name.startswith(".")
    assert path.suffix == ".json"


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


# --- Saving and loading ---


def test_save_and_load_round_trip():
    assert save_cookies(COOKIES) == cookies_path()
    assert load_cookies() == COOKIES


@pytest.mark.skipif(os.name != "posix", reason="file modes are POSIX only")
def test_saved_file_only_readable_by_user():
    cookies_path().write_text("old content", encoding="utf-8")
    cookies_path().chmod(0o644)
    save_cookies(COOKIES)
    assert cookies_path().stat().st_mode & 0o777 == 0o600


def test_save_overwrites_longer_file():
    cookies_path().write_text("x" * 10000, encoding="utf-8")
    save_cookies(COOKIES)
    assert _read_cookies(cookies_path()) == COOKIES


def test_missing_file_names_path_and_command():
    with pytest.raises(SegmentDownloaderException) as exc:
        load_cookies()
    message = str(exc.value)
    assert "Can't load the cookies" in message
    assert str(cookies_path()) in message
    assert "segment_downloader_authenticate" in message


def test_directory_instead_of_file():
    cookies_path().mkdir()
    with pytest.raises(SegmentDownloaderException, match="no cookie file"):
        load_cookies()


@pytest.mark.parametrize("legacy_in_home", [True, False], ids=["home", "cwd"])
def test_pickled_cookies_of_older_versions_are_never_unpickled(legacy_in_home):
    path = (
        Path.home() / FILENAME_COOKIES_PICKLE
        if legacy_in_home
        else Path(FILENAME_COOKIES_PICKLE_CWD)
    )
    path.write_bytes(pickle.dumps(_Exploit()))

    with pytest.raises(SegmentDownloaderException) as exc:
        load_cookies()

    assert not Path("pwned").exists()
    assert str(path) in str(exc.value)
    assert "older version" in str(exc.value)


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"not json",
        b"\xff\xfe binary",
        pickle.dumps([{"name": "session", "value": "x"}]),
        b"{}",
        b"[]",
        b'["session"]',
        b'[{"name": "session"}]',
        b'[{"name": 1, "value": "x"}]',
    ],
    ids=[
        "empty",
        "not-json",
        "binary",
        "pickle",
        "object",
        "empty-list",
        "strings",
        "no-value",
        "name-not-string",
    ],
)
def test_invalid_cookie_file(content):
    cookies_path().write_bytes(content)
    with pytest.raises(SegmentDownloaderException, match="Can't load the cookies"):
        load_cookies()


def test_cookies_expiry():
    assert cookies_expiry(COOKIES) == datetime.fromtimestamp(
        1_950_000_000, timezone.utc
    )
    assert cookies_expiry([{"name": "a", "value": "b"}]) is None
    assert (
        cookies_expiry([{"name": "a", "value": "b", "expiry": True}, COOKIES[2]])
        is None
    )
    assert cookies_expiry([{"name": "a", "value": "b", "expiry": "soon"}]) is None


# --- Loading the cookies into the browser ---


@pytest.fixture
def firefox(monkeypatch):
    """Replace Firefox and record the browsers started."""
    started = []

    class RecordingFirefox(FakeFirefox):
        def __init__(self, options=None):
            super().__init__(options)
            started.append(self)

    monkeypatch.setattr(browser.webdriver, "Firefox", RecordingFirefox)
    return started


def test_load_into_browser(firefox):
    _write_cookies(cookies_path(), "new")
    driver = downloader.SegmentDownloader._create_driver()
    assert driver.cookies == [{"name": "session", "value": "new", "secure": True}]


def test_missing_file_skips_browser(firefox):
    with pytest.raises(SegmentDownloaderException, match="Can't load the cookies"):
        downloader.SegmentDownloader._create_driver()
    assert firefox == []  # no browser started without cookies


def test_corrupt_file_skips_browser(firefox):
    cookies_path().write_bytes(b"")
    with pytest.raises(SegmentDownloaderException, match="Can't load the cookies"):
        downloader.SegmentDownloader._create_driver()
    assert firefox == []


@pytest.mark.parametrize("redirect", ["/login", "/session"])
def test_expired_cookies_quit_browser(firefox, monkeypatch, redirect):
    monkeypatch.setattr(FakeFirefox, "logged_in", False)
    monkeypatch.setattr(FakeFirefox, "login_path", redirect)
    _write_cookies(cookies_path())
    with pytest.raises(SegmentDownloaderException, match="authenticate again"):
        downloader.SegmentDownloader._create_driver()
    assert firefox[0].quit_called


def test_browser_does_not_start(monkeypatch):
    def fail(options=None):
        raise WebDriverException("geckodriver not found")

    monkeypatch.setattr(browser.webdriver, "Firefox", fail)
    _write_cookies(cookies_path())
    with pytest.raises(SegmentDownloaderException, match="geckodriver not found"):
        downloader.SegmentDownloader._create_driver()


def test_browser_error_after_start_quits_browser(firefox, monkeypatch):
    def fail(self, cookie):
        raise WebDriverException("invalid cookie domain")

    monkeypatch.setattr(FakeFirefox, "add_cookie", fail)
    _write_cookies(cookies_path())
    with pytest.raises(SegmentDownloaderException, match="invalid cookie domain"):
        downloader.SegmentDownloader._create_driver()
    assert firefox[0].quit_called


# --- Saving the cookies after the login ---


class FakeLoginFirefox:
    """Stands in for webdriver.Firefox when testing where the cookies are saved."""

    instances: list["FakeLoginFirefox"] = []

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
    monkeypatch.setattr(browser.webdriver, "Firefox", FakeLoginFirefox)
    for step in ("_enter_email", "_enter_password", "_wait_until_logged_in"):
        monkeypatch.setattr(authenticate, step, lambda *args: None)
    monkeypatch.setattr(authenticate, "_wait_for_next_step", lambda *args: "password")


def test_authenticate_saves_json_in_home(login):
    authenticate.authenticate()
    assert _read_cookies(cookies_path()) == COOKIES
    assert not Path(FILENAME_COOKIES).exists()  # not in the current directory


def test_authenticate_leaves_legacy_files_alone(login):
    legacy = Path(FILENAME_COOKIES_PICKLE_CWD)
    legacy.write_bytes(b"old")
    authenticate.authenticate()
    assert legacy.read_bytes() == b"old"


def test_saved_cookies_are_loaded(login, monkeypatch):
    authenticate.authenticate()
    monkeypatch.setattr(browser.webdriver, "Firefox", FakeFirefox)
    driver = downloader.SegmentDownloader._create_driver()
    assert driver.cookies == [{**cookie, "secure": True} for cookie in COOKIES]


def test_main_prints_path_and_expiry(login, capsys):
    authenticate.main([])
    out = capsys.readouterr().out
    assert str(cookies_path()) in out
    assert "expires on 2031-10-" in out  # 1_950_000_000


# --- Credentials ---


def test_without_credentials_writes_nothing(monkeypatch):
    monkeypatch.delenv("STRAVA_USERNAME", raising=False)
    monkeypatch.delenv("STRAVA_PASSWORD", raising=False)
    with pytest.raises(ValueError, match="STRAVA_PASSWORD"):
        authenticate.authenticate()
    assert not cookies_path().exists()


def test_asks_for_missing_credentials(login, monkeypatch):
    monkeypatch.delenv("STRAVA_USERNAME")
    monkeypatch.delenv("STRAVA_PASSWORD")
    monkeypatch.setattr(authenticate, "_can_prompt", lambda: True)
    monkeypatch.setattr("builtins.input", lambda prompt: " me@example.com ")
    monkeypatch.setattr(authenticate.getpass, "getpass", lambda prompt: "typed")
    assert authenticate._credentials(interactive=True) == ("me@example.com", "typed")


def test_environment_wins_over_asking(login, monkeypatch):
    monkeypatch.setattr(authenticate, "_can_prompt", lambda: True)
    monkeypatch.setattr("builtins.input", lambda *args: pytest.fail("asked"))
    monkeypatch.setattr(
        authenticate.getpass, "getpass", lambda *a: pytest.fail("asked")
    )
    assert authenticate._credentials(interactive=True) == ("user", "secret")


def test_non_interactive_never_asks(monkeypatch):
    monkeypatch.delenv("STRAVA_PASSWORD", raising=False)
    monkeypatch.setenv("STRAVA_USERNAME", "user")
    monkeypatch.setattr(authenticate, "_can_prompt", lambda: True)
    monkeypatch.setattr(
        authenticate.getpass, "getpass", lambda *a: pytest.fail("asked")
    )
    with pytest.raises(ValueError, match="must be set"):
        authenticate._credentials(interactive=False)


def test_main_without_credentials_exits_with_1(monkeypatch, capsys):
    monkeypatch.delenv("STRAVA_USERNAME", raising=False)
    monkeypatch.delenv("STRAVA_PASSWORD", raising=False)
    with pytest.raises(SystemExit) as exc:
        authenticate.main([])
    assert exc.value.code == 1
    captured = capsys.readouterr()
    assert "must be set" in captured.err
    assert captured.out == ""


def test_main_login_failure_exits_with_1(login, monkeypatch, capsys):
    def fail(*args):
        raise AuthenticationError("Strava says: wrong password")

    monkeypatch.setattr(authenticate, "_wait_until_logged_in", fail)
    with pytest.raises(SystemExit) as exc:
        authenticate.main([])
    assert exc.value.code == 1
    assert "Authentication failed: Strava says: wrong password" in (
        capsys.readouterr().err
    )
    assert not cookies_path().exists()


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
    with pytest.raises(InteractionRequiredError, match="one-time code"):
        authenticate.authenticate(interactive=False)
    assert FakeLoginFirefox.instances[0].quit_called
    assert not cookies_path().exists()


def test_captcha_stops_login(login, monkeypatch):
    monkeypatch.setattr(authenticate, "_wait_for_next_step", lambda *args: "captcha")
    with pytest.raises(InteractionRequiredError, match="captcha"):
        authenticate.authenticate()
    assert FakeLoginFirefox.instances[0].quit_called
    assert not cookies_path().exists()


def test_exception_hierarchy():
    assert issubclass(InteractionRequiredError, AuthenticationError)
    assert issubclass(AuthenticationError, SegmentDownloaderException)
    # Still importable from the module, as before
    assert authenticate.AuthenticationError is AuthenticationError
