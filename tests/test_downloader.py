"""End-to-end tests of the download, resume and CLI logic with a simulated browser."""

import csv
import json
import logging
import os
import pickle

import pytest

from segment_downloader import cli, downloader
from segment_downloader.exceptions import SegmentDownloaderException

from .fake_driver import SEGMENT_ID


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


def test_full_download(fake_driver):
    assert run_cli() == 0

    rows = read_csv()
    assert len(rows) == len(fake_driver.athletes)
    for i, (row, athlete) in enumerate(zip(rows, fake_driver.athletes, strict=True)):
        assert row["Position"] == str(i + 1)
        assert row["Name"] == athlete["name"]
        assert row["Age group"] == (athlete["age"] or "")
        assert row["Weight group"] == (athlete["weight"] or "")
        has_category = athlete["age"] or athlete["weight"]
        assert row["Sex"] == (athlete["sex"] if has_category else "")
        assert (row["Speed"], row["Heart rate"], row["Power"]) == (
            "30.5",
            "150",
            "1050",
        )
    assert not os.path.exists(downloader.FILENAME_STATE)


@pytest.mark.parametrize(
    "filters",
    [
        [],
        ["--filter-sex", "Women", "--filter-age", "20 to 24,25 to 34"],
        ["--filter-weight", "65 to 74 kg"],
    ],
    ids=["no-filters", "sex-and-age", "weight"],
)
def test_resume_after_interrupt_at_every_page(fake_driver, filters):
    assert run_cli(*filters) == 0
    reference = read_csv()
    reads = fake_driver.table_reads

    for interrupt_at in range(2, reads + 1):
        os.remove(f"leaderboard_{SEGMENT_ID}.csv")
        fake_driver.table_reads = 0
        fake_driver.interrupt_at = interrupt_at
        assert run_cli(*filters) == 0
        assert os.path.exists(downloader.FILENAME_STATE)

        fake_driver.interrupt_at = None
        assert run_cli("--resume") == 0
        assert read_csv() == reference, f"interrupted at table read {interrupt_at}"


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


def test_resume_with_legacy_or_broken_state(fake_driver, capsys):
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
    assert "Invalid state file" in capsys.readouterr().err


def test_filter_fallback_when_menus_are_missing(fake_driver):
    """If the drop-down menus can't be found, the options are clicked directly."""
    fake_driver.menus_missing = True
    assert run_cli("--filter-sex", "Men", "--filter-age", "35 to 44") == 0
    assert "35 to 44" in fake_driver.javascript_clicks
    rows = read_csv()
    assert rows and all(
        r["Sex"] == "Men" and r["Age group"] == "35 to 44" for r in rows
    )


def test_unavailable_filter_is_skipped_with_warning(fake_driver, caplog):
    fake_driver.missing_options = ["75+"]
    with caplog.at_level(logging.WARNING):
        assert run_cli("--filter-age", "75+,20 to 24") == 0
    assert "Can't apply the filter (Men, 75+)" in caplog.text
    assert "Can't apply the filter (Women, 75+)" in caplog.text


def test_debug_dump_when_table_is_missing(fake_driver, capsys, caplog):
    fake_driver.no_table = True
    assert run_cli("--debug") == 1

    err = capsys.readouterr().err
    assert "Can't read the leaderboard table" in err
    assert "No leaderboard table appeared" in caplog.text
    assert "Saved debug information" in err
    with open(os.path.join("debug", "summary.txt"), encoding="utf-8") as file:
        assert file.read().startswith("URL: https://www.strava.com/segments/42")
    assert os.path.exists(os.path.join("debug", "page.html"))
    assert os.path.exists(os.path.join("debug", "screenshot.png"))


def test_no_debug_dump_without_option(fake_driver):
    fake_driver.no_table = True
    assert run_cli() == 1
    assert not os.path.exists("debug")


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

    def quit(self):
        self.quit_called = True


@pytest.mark.parametrize("logged_in", [True, False])
def test_cookie_login_check(monkeypatch, logged_in):
    monkeypatch.setattr(downloader.webdriver, "Firefox", FakeFirefox)
    monkeypatch.setattr(FakeFirefox, "logged_in", logged_in)
    with open(downloader.FILENAME_COOKIES, "wb") as file:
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
