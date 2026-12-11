"""End-to-end tests of the download, resume and CLI logic with a simulated browser."""

import csv
import importlib
import json
import os
import pickle
from pathlib import Path

import pytest

from segment_downloader import cli, downloader
from segment_downloader.constants import FILENAME_COOKIES_LEGACY
from segment_downloader.exceptions import SegmentDownloaderException

from .fake_driver import SEGMENT_ID, blocked_answer

# The package exports the function authenticate under the module's name
authenticate = importlib.import_module("segment_downloader.authenticate")


def run_cli(*args, segment_id=SEGMENT_ID):
    """Run the CLI and return its exit code."""
    try:
        cli.main([segment_id, *args])
    except SystemExit as exc:
        return exc.code
    return 0


def read_csv():
    with open(f"leaderboard_{SEGMENT_ID}.csv", newline="", encoding="utf-8") as file:
        return list(csv.DictReader(file))


def expected_categories(athlete):
    has_category = athlete["age"] or athlete["weight"]
    return (
        athlete["sex"] if has_category else "",
        athlete["age"] or "",
        athlete["weight"] or "",
    )


@pytest.mark.parametrize("snake_case", [False, True], ids=["camelCase", "snake_case"])
def test_full_download(fake_driver, snake_case):
    fake_driver.snake_case = snake_case
    assert run_cli() == 0

    rows = read_csv()
    athletes = sorted(fake_driver.athletes, key=lambda a: a["elapsed"])
    assert len(rows) == len(athletes)
    assert list(rows[0]) == downloader.FIELD_NAMES
    for i, (row, athlete) in enumerate(zip(rows, athletes, strict=True)):
        assert row["Position"] == row["Rank"] == str(i + 1)
        assert row["Name"] == athlete["name"]
        assert row["Athlete ID"] == (str(athlete["id"]) if athlete["id"] else "")
        assert (row["Sex"], row["Age group"], row["Weight group"]) == (
            expected_categories(athlete)
        ), row
        assert row["Date"] == "2026-06-23"
    assert not os.path.exists(downloader.FILENAME_STATE)


def test_values(fake_driver):
    assert run_cli() == 0
    first, second, third, *_ = read_csv()
    # Athlete 0: 800 s for 5893 m, no heart rate, estimated power (no power meter)
    assert first == {
        **first,
        "Name": "Athlete 0",
        "Time": "13:20",
        "Speed": "26.5",
        "Heart rate": "",
        "Power": "",
        "VAM": "1166",
    }
    # Athlete 1: power measured with a power meter, heart rate rounded
    assert (second["Heart rate"], second["Power"]) == ("141", "202")
    # Athlete 2: no power meter
    assert third["Power"] == "203"
    assert first["Activity ID"] == "19038022314"


def test_requests(fake_driver):
    assert run_cli("--filter-sex", "Women", "--filter-age", "75+") == 0
    queries = [r.split("?", 1)[1] for r in fake_driver.requests]
    assert queries[0] == "gender=overall&filter_type=all&page=1"
    assert "gender=female&filter_type=age_group&filter_value=75_plus&page=1" in queries
    assert (
        "gender=female&filter_type=weight_class&filter_value=115_plus&page=1" in queries
    )
    assert not any("gender=male" in q for q in queries)


@pytest.mark.parametrize(
    "filters",
    [
        [],
        ["--filter-sex", "Women", "--filter-age", "20 to 24,25 to 34"],
        ["--filter-weight", "65 to 74 kg"],
    ],
    ids=["no-filters", "sex-and-age", "weight"],
)
def test_resume_after_interrupt_at_every_request(fake_driver, filters):
    assert run_cli(*filters) == 0
    reference = read_csv()
    requests = fake_driver.leaderboard_request_count

    for interrupt_at in range(2, requests + 1):
        os.remove(f"leaderboard_{SEGMENT_ID}.csv")
        fake_driver.requests = []
        fake_driver.interrupt_at = interrupt_at
        assert run_cli(*filters) == 0
        assert os.path.exists(downloader.FILENAME_STATE)

        fake_driver.interrupt_at = None
        assert run_cli("--resume") == 0
        assert read_csv() == reference, f"interrupted at request {interrupt_at}"


def test_rate_limit_then_resume(fake_driver, capsys):
    assert run_cli() == 0
    reference = read_csv()

    fake_driver.requests = []
    fake_driver.fail_at = 7
    assert run_cli() == cli.EXIT_BLOCKED
    assert "HTTP status 429" in capsys.readouterr().err
    assert os.path.exists(downloader.FILENAME_STATE)

    fake_driver.fail_at = None
    assert run_cli("--resume") == 0
    assert read_csv() == reference


def test_http_error_with_debug_dump(fake_driver, capsys):
    fake_driver.fail_at = 1
    fake_driver.failure = blocked_answer(404, "Not Found")
    assert run_cli("--debug") == 1
    assert "HTTP status 404" in capsys.readouterr().err
    with open(os.path.join("debug", "api_response.json"), encoding="utf-8") as file:
        response = json.load(file)
    assert response["status"] == 404
    assert response["request"].startswith(
        f"/frontend/segments/{SEGMENT_ID}/leaderboard"
    )
    for name in ("summary.txt", "page.html", "screenshot.png"):
        assert os.path.exists(os.path.join("debug", name))


def test_no_debug_dump_without_option(fake_driver):
    fake_driver.fail_at = 1
    assert run_cli() == cli.EXIT_BLOCKED
    assert not os.path.exists("debug")


def test_invalid_segment(fake_driver, capsys):
    fake_driver.no_leaderboard = True
    assert run_cli() == 1
    assert "has no leaderboard" in capsys.readouterr().err


def test_category_not_offered_is_skipped(fake_driver, caplog):
    fake_driver.available_age_groups = ["20_24", "25_34"]
    with caplog.at_level("INFO"):
        assert run_cli("--filter-age", "19 and under,20 to 24") == 0
    assert "Men, 19 and under (skipped" in caplog.text
    assert not any("0_19" in r for r in fake_driver.requests)
    assert all(r["Age group"] == "20 to 24" for r in read_csv())


def test_resume_rejects_other_segment_or_filters(fake_driver, capsys):
    fake_driver.interrupt_at = 5
    run_cli()

    assert run_cli("--resume", segment_id="43") == 1
    assert "not 43" in capsys.readouterr().err
    assert run_cli("--resume", "--filter-sex", "Men") == 1
    assert "can't be changed" in capsys.readouterr().err
    # Passing the saved filters again is fine
    fake_driver.interrupt_at = None
    assert run_cli("--resume", "--filter-sex", "Men,Women") == 0


def test_resume_with_old_or_broken_state(fake_driver, capsys):
    with open(downloader.FILENAME_STATE_LEGACY, "wb") as file:
        file.write(b"old pickle")
    assert run_cli("--resume") == 1
    assert "older version" in capsys.readouterr().err

    with open(downloader.FILENAME_STATE, "w", encoding="utf-8") as file:
        file.write("{broken")
    assert run_cli("--resume") == 1

    with open(downloader.FILENAME_STATE, "w", encoding="utf-8") as file:
        json.dump({"version": 1, "segment_id": SEGMENT_ID}, file)
    assert run_cli("--resume") == 1
    assert "another version" in capsys.readouterr().err

    with open(downloader.FILENAME_STATE, "w", encoding="utf-8") as file:
        json.dump({"version": downloader.STATE_VERSION, "segment_id": "42"}, file)
    assert run_cli("--resume") == 1
    assert "missing" in capsys.readouterr().err


def test_invalid_arguments(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["abc"])
    assert exc.value.code == 2
    assert "invalid segment ID" in capsys.readouterr().err

    with pytest.raises(SystemExit) as exc:
        cli.main(["42", "--filter-age", "20 to 24,99 to 100"])
    assert exc.value.code == 2
    assert "99 to 100" in capsys.readouterr().err


class FakeFirefox:
    """Stands in for webdriver.Firefox when testing the cookie login check."""

    logged_in = True

    def __init__(self, options=None):
        self.cookies = []
        self.current_url = "https://www.strava.com/"
        self.quit_called = False

    def get(self, url):
        if url == downloader.LOGIN_CHECK_URL and not self.logged_in:
            self.current_url = "https://www.strava.com/login"
        else:
            self.current_url = url

    def add_cookie(self, cookie):
        self.cookies.append(cookie)

    def set_script_timeout(self, seconds):
        pass

    def quit(self):
        self.quit_called = True


@pytest.mark.parametrize("logged_in", [True, False])
def test_cookie_login_check(monkeypatch, logged_in):
    monkeypatch.setattr(downloader.webdriver, "Firefox", FakeFirefox)
    monkeypatch.setattr(FakeFirefox, "logged_in", logged_in)
    with open(downloader.cookies_path(), "wb") as file:
        pickle.dump([{"name": "session", "value": "x"}], file)

    if logged_in:
        driver = downloader.SegmentDownloader._create_driver()
        assert driver.cookies == [{"name": "session", "value": "x", "secure": True}]
    else:
        with pytest.raises(SegmentDownloaderException, match="authenticate again"):
            downloader.SegmentDownloader._create_driver()


def test_missing_cookie_file(monkeypatch):
    monkeypatch.setattr(downloader.webdriver, "Firefox", FakeFirefox)
    with pytest.raises(SegmentDownloaderException, match="Can't load the cookies"):
        downloader.SegmentDownloader._create_driver()


def _write_cookies(path, value):
    with open(path, "wb") as file:
        pickle.dump([{"name": "session", "value": value}], file)


def test_cookies_path_is_hidden_in_home():
    path = downloader.cookies_path()
    assert path.parent == Path.home()
    assert path.name.startswith(".")


def test_legacy_cookie_file_is_used(monkeypatch):
    monkeypatch.setattr(downloader.webdriver, "Firefox", FakeFirefox)
    _write_cookies(FILENAME_COOKIES_LEGACY, "old")

    driver = downloader.SegmentDownloader._create_driver()
    assert driver.cookies == [{"name": "session", "value": "old", "secure": True}]


def test_home_cookie_file_wins_over_legacy(monkeypatch):
    monkeypatch.setattr(downloader.webdriver, "Firefox", FakeFirefox)
    _write_cookies(FILENAME_COOKIES_LEGACY, "old")
    _write_cookies(downloader.cookies_path(), "new")

    driver = downloader.SegmentDownloader._create_driver()
    assert driver.cookies == [{"name": "session", "value": "new", "secure": True}]


class FakeLoginFirefox:
    """Stands in for webdriver.Firefox when testing where the cookies are saved."""

    def get(self, url):
        pass

    def get_cookies(self):
        return [{"name": "session", "value": "x"}]

    def quit(self):
        pass


def test_authenticate_saves_cookies_in_home(monkeypatch):
    monkeypatch.setenv("STRAVA_USERNAME", "user")
    monkeypatch.setenv("STRAVA_PASSWORD", "secret")
    monkeypatch.setattr(authenticate.webdriver, "Firefox", FakeLoginFirefox)
    for step in ("_enter_email", "_enter_password", "_wait_until_logged_in"):
        monkeypatch.setattr(authenticate, step, lambda *args: None)
    monkeypatch.setattr(authenticate, "_wait_for_next_step", lambda *args: "password")

    authenticate.authenticate()

    path = downloader.cookies_path()
    with open(path, "rb") as file:
        assert pickle.load(file) == [{"name": "session", "value": "x"}]
    assert not Path(FILENAME_COOKIES_LEGACY).exists()
    if os.name == "posix":
        assert path.stat().st_mode & 0o777 == 0o600
