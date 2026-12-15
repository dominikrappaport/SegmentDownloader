"""Tests for taking over the Strava login of the user's own Firefox."""

import importlib
import json
import sqlite3
from pathlib import Path

import pytest

from segment_downloader import firefox_import
from segment_downloader.constants import cookies_path
from segment_downloader.exceptions import AuthenticationError

# The package exports the function authenticate under the module's name
authenticate = importlib.import_module("segment_downloader.authenticate")

FUTURE = 4_000_000_000  # 2096, in seconds


def make_profile(path: Path, rows) -> Path:
    """Create a Firefox profile with a cookies.sqlite holding the given rows
    (name, value, host, path, expiry, isSecure, isHttpOnly)."""
    path.mkdir(parents=True)
    connection = sqlite3.connect(path / "cookies.sqlite")
    connection.execute(
        "CREATE TABLE moz_cookies (id INTEGER PRIMARY KEY, originAttributes TEXT, "
        "name TEXT, value TEXT, host TEXT, path TEXT, expiry INTEGER, "
        "lastAccessed INTEGER, creationTime INTEGER, isSecure INTEGER, "
        "isHttpOnly INTEGER, sameSite INTEGER)"
    )
    connection.executemany(
        "INSERT INTO moz_cookies (name, value, host, path, expiry, isSecure, "
        "isHttpOnly) VALUES (?, ?, ?, ?, ?, ?, ?)",
        rows,
    )
    connection.commit()
    connection.close()
    return path


STRAVA_ROWS = [
    ("_strava4_session", "abc", ".strava.com", "/", FUTURE, 1, 1),
    ("remember", "def", "www.strava.com", "/", FUTURE * 1000, 1, 0),  # milliseconds
    ("assets", "x", "web-assets.strava.com", "/", FUTURE, 1, 0),  # not usable
    ("other", "y", ".example.com", "/", FUTURE, 0, 0),
    ("fake", "z", ".notstrava.com", "/", FUTURE, 0, 0),
]


def test_reads_usable_strava_cookies(tmp_path):
    profile = make_profile(tmp_path / "p", STRAVA_ROWS)
    cookies = firefox_import.read_strava_cookies(profile)
    assert cookies == [
        {
            "name": "_strava4_session",
            "value": "abc",
            "domain": ".strava.com",
            "path": "/",
            "secure": True,
            "httpOnly": True,
            "expiry": FUTURE,
        },
        {
            "name": "remember",
            "value": "def",
            "domain": "www.strava.com",
            "path": "/",
            "secure": True,
            "httpOnly": False,
            "expiry": FUTURE,
        },
    ]


def test_reads_while_firefox_keeps_changes_in_the_log(tmp_path):
    profile = make_profile(tmp_path / "p", [])
    # Firefox writes in WAL mode; the latest rows are only in cookies.sqlite-wal
    writer = sqlite3.connect(profile / "cookies.sqlite")
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("PRAGMA wal_autocheckpoint=0")
    writer.execute(
        "INSERT INTO moz_cookies (name, value, host, path, expiry, isSecure, "
        "isHttpOnly) VALUES ('s', 'v', '.strava.com', '/', 0, 1, 1)"
    )
    writer.commit()
    try:
        assert (profile / "cookies.sqlite-wal").is_file()
        cookies = firefox_import.read_strava_cookies(profile)
    finally:
        writer.close()
    assert [c["name"] for c in cookies] == ["s"]
    assert "expiry" not in cookies[0]  # session cookie


def test_unreadable_database(tmp_path):
    profile = tmp_path / "p"
    profile.mkdir()
    (profile / "cookies.sqlite").write_bytes(b"not a database")
    with pytest.raises(AuthenticationError, match="Can't read the cookies"):
        firefox_import.read_strava_cookies(profile)


def test_finds_default_profile_first(tmp_path):
    firefox = tmp_path / "firefox"
    make_profile(firefox / "a.other", STRAVA_ROWS)
    make_profile(firefox / "b.default-release", STRAVA_ROWS)
    (firefox / "profiles.ini").write_text(
        "[Install123]\nDefault=b.default-release\n\n"
        "[Profile0]\nName=other\nIsRelative=1\nPath=a.other\n\n"
        "[Profile1]\nName=default-release\nIsRelative=1\nPath=b.default-release\n",
        encoding="utf-8",
    )
    profiles = firefox_import.find_profiles([firefox])
    assert profiles == [firefox / "b.default-release", firefox / "a.other"]


def test_finds_profiles_without_profiles_ini(tmp_path):
    firefox = tmp_path / "Firefox"
    make_profile(firefox / "Profiles" / "x.default", [])
    (firefox / "Profiles" / "no-profile").mkdir()
    assert firefox_import.find_profiles([firefox]) == [
        firefox / "Profiles" / "x.default"
    ]
    assert firefox_import.find_profiles([tmp_path / "missing"]) == []


def test_import_skips_profiles_without_strava_cookies(tmp_path, monkeypatch):
    empty = make_profile(tmp_path / "empty", [("o", "v", ".example.com", "/", 0, 0, 0)])
    strava = make_profile(tmp_path / "strava", STRAVA_ROWS)
    monkeypatch.setattr(firefox_import, "find_profiles", lambda: [empty, strava])
    cookies, profile = firefox_import.import_from_firefox()
    assert profile == strava
    assert len(cookies) == 2


def test_import_without_strava_cookies(tmp_path, monkeypatch):
    empty = make_profile(tmp_path / "empty", [])
    monkeypatch.setattr(firefox_import, "find_profiles", lambda: [empty])
    with pytest.raises(AuthenticationError, match="not a private one"):
        firefox_import.import_from_firefox()


def test_import_without_profiles(monkeypatch):
    monkeypatch.setattr(firefox_import, "find_profiles", lambda: [])
    with pytest.raises(AuthenticationError, match="No Firefox profile"):
        firefox_import.import_from_firefox()


def test_import_given_directory_is_no_profile(tmp_path):
    with pytest.raises(AuthenticationError, match="no Firefox profile"):
        firefox_import.import_from_firefox(tmp_path)


# --- Checking the cookies and the command line ---


class FakeStrava:
    """Firefox on Strava: /dashboard redirects to /login unless logged in."""

    def __init__(self, valid_value="abc"):
        self.valid_value = valid_value
        self.cookies = []
        self.current_url = "about:blank"
        self.quit_called = False

    def get(self, url):
        logged_in = any(c["value"] == self.valid_value for c in self.cookies)
        if url.endswith("/dashboard") and not logged_in:
            url = "https://www.strava.com/login"
        self.current_url = url

    def add_cookie(self, cookie):
        self.cookies.append(cookie)

    def quit(self):
        self.quit_called = True


@pytest.fixture
def strava(tmp_path, monkeypatch):
    fake = FakeStrava()
    monkeypatch.setattr(firefox_import, "create_firefox", lambda headless: fake)
    profile = make_profile(tmp_path / "profile", STRAVA_ROWS)
    monkeypatch.setattr(firefox_import, "find_profiles", lambda: [profile])
    return fake


def test_take_over_login(strava):
    cookies, _ = firefox_import.take_over_login()
    assert len(cookies) == 2
    assert all(cookie["secure"] for cookie in strava.cookies)
    assert strava.quit_called


def test_take_over_logged_out_session(strava):
    strava.valid_value = "something else"
    with pytest.raises(AuthenticationError, match="don't log in"):
        firefox_import.take_over_login()
    assert strava.quit_called


def test_main_from_firefox_saves_cookies(strava, capsys):
    authenticate.main(["--from-firefox"])
    saved = json.loads(cookies_path().read_text(encoding="utf-8"))
    assert [cookie["name"] for cookie in saved] == ["_strava4_session", "remember"]
    out = capsys.readouterr().out
    assert "Took over the Strava login" in out
    assert "Authentication successful" in out


def test_main_from_firefox_with_profile(strava, tmp_path):
    authenticate.main(["--from-firefox", str(tmp_path / "profile")])
    assert cookies_path().is_file()


def test_main_from_firefox_failure_keeps_old_cookies(strava, capsys):
    cookies_path().write_text("[]", encoding="utf-8")
    strava.valid_value = "something else"
    with pytest.raises(SystemExit) as exc:
        authenticate.main(["--from-firefox"])
    assert exc.value.code == 1
    assert cookies_path().read_text(encoding="utf-8") == "[]"
    err = capsys.readouterr().err
    assert "don't log in" in err
    assert "--from-firefox" not in err  # no hint to the option just used


def test_main_rejects_from_firefox_with_headless():
    with pytest.raises(SystemExit) as exc:
        authenticate.main(["--from-firefox", "--headless"])
    assert exc.value.code == 2
