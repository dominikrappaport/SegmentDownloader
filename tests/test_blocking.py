"""Tests for recognising when Strava blocks access, saving the progress and waiting
until access is possible again."""

import csv
import json
import os
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import pytest

from segment_downloader import cli, downloader
from segment_downloader.constants import state_path
from segment_downloader.exceptions import (
    AccessBlockedException,
    SegmentDownloaderException,
    SessionExpiredException,
)

from .fake_driver import SEGMENT_ID, STRAVA, blocked_answer


def run_cli(*args):
    try:
        cli.main([SEGMENT_ID, "--force", *args])
    except SystemExit as exc:
        return exc.code
    return 0


def read_csv():
    with open(f"leaderboard_{SEGMENT_ID}.csv", newline="", encoding="utf-8") as file:
        return list(csv.DictReader(file))


def waits(sleeps):
    """The pauses for blocks, without the (zero) pauses between requests."""
    return [s for s in sleeps if s > 0]


# --- Recognising blocks ---------------------------------------------------------

LEADERBOARD = f"{STRAVA}/frontend/segments/42/leaderboard?page=1"


@pytest.mark.parametrize("status", [403, 429, 500, 502, 503, 504])
def test_blocking_status_codes(status):
    with pytest.raises(AccessBlockedException, match=f"HTTP status {status}"):
        downloader.check_response(blocked_answer(status, url=LEADERBOARD))


def test_html_page_instead_of_data_is_a_block():
    answer = blocked_answer(
        200, "<html><body>Checking your browser…</body></html>", "text/html"
    )
    with pytest.raises(AccessBlockedException, match="HTML page"):
        downloader.check_response({**answer, "url": LEADERBOARD})


def test_failed_request_is_a_block():
    with pytest.raises(AccessBlockedException, match="request failed"):
        downloader.check_response(
            {"status": 0, "body": "TypeError: NetworkError", "url": LEADERBOARD}
        )


@pytest.mark.parametrize(
    "answer",
    [
        blocked_answer(200, "<html>login</html>", "text/html", url=f"{STRAVA}/login"),
        blocked_answer(401, "Unauthorized", url=LEADERBOARD),
    ],
    ids=["redirect-to-login", "401"],
)
def test_logged_out_is_not_a_block(answer):
    with pytest.raises(SessionExpiredException, match="authenticate again"):
        downloader.check_response(answer)


def test_other_errors_are_not_blocks():
    with pytest.raises(SegmentDownloaderException) as exc:
        downloader.check_response(blocked_answer(404, "Not Found", url=LEADERBOARD))
    assert not isinstance(exc.value, AccessBlockedException)


def test_retry_after():
    assert downloader.parse_retry_after("120") == 120
    assert downloader.parse_retry_after(None) is None
    assert downloader.parse_retry_after("soon") is None
    in_ten_minutes = datetime.now(timezone.utc) + timedelta(minutes=10)
    seconds = downloader.parse_retry_after(format_datetime(in_ten_minutes, True))
    assert 590 <= seconds <= 600
    # A date without time zone ("-0000") in the past means: try again now
    assert downloader.parse_retry_after("Wed, 21 Oct 2015 07:28:00 -0000") == 0


# --- Stopping with a clean state ------------------------------------------------


def test_block_saves_progress_and_exits_with_code_3(fake_driver, capsys):
    assert run_cli() == 0
    reference = read_csv()
    os.remove(f"leaderboard_{SEGMENT_ID}.csv")

    fake_driver.requests = []
    fake_driver.fail_requests = set(range(8, 100))
    assert run_cli() == cli.EXIT_BLOCKED
    err = capsys.readouterr().err
    assert "Strava is blocking access (HTTP status 429)" in err
    assert "phases complete" in err
    assert f"segment_downloader {SEGMENT_ID} --resume" in err
    assert not os.path.exists(f"leaderboard_{SEGMENT_ID}.csv")

    # Still blocked: resuming stops again without losing anything
    fake_driver.requests = []
    fake_driver.fail_requests = {1}
    assert run_cli("--resume") == cli.EXIT_BLOCKED

    fake_driver.fail_requests = set()
    assert run_cli("--resume") == 0
    assert read_csv() == reference


def test_block_at_the_very_first_request_can_be_resumed(fake_driver):
    assert run_cli() == 0
    reference = read_csv()

    fake_driver.requests = []
    fake_driver.fail_at = 1
    assert run_cli() == cli.EXIT_BLOCKED
    with open(state_path(SEGMENT_ID), encoding="utf-8") as file:
        state = json.load(file)
    assert (state["completed_phase"], state["completed_page"]) == (0, 0)

    fake_driver.fail_at = None
    assert run_cli("--resume") == 0
    assert read_csv() == reference


def test_blocked_segment_page(fake_driver, capsys):
    """A blocked segment page has no leaderboard data: recognised as a block, not
    as an invalid segment ID."""
    fake_driver.no_leaderboard = True
    fake_driver.failure = blocked_answer(403, "Forbidden")
    fake_driver.fail_at = 1
    assert run_cli() == cli.EXIT_BLOCKED
    assert "HTTP status 403" in capsys.readouterr().err


def test_session_expired_during_download(fake_driver, capsys):
    fake_driver.failure = blocked_answer(
        200, "<html>Log in</html>", "text/html", url=f"{STRAVA}/login"
    )
    fake_driver.fail_at = 5
    assert run_cli() == 1
    assert "authenticate again" in capsys.readouterr().err
    assert os.path.exists(state_path(SEGMENT_ID))


# --- Waiting until access is possible again (--wait) ----------------------------


def test_wait_and_retry_with_backoff(fake_driver, sleeps, caplog):
    assert run_cli() == 0
    reference = read_csv()

    fake_driver.requests = []
    fake_driver.fail_requests = {6, 7, 8}  # blocked three times in a row
    assert run_cli("--wait", "2") == 0
    assert read_csv() == reference
    # 5, 10 and 20 minutes
    assert waits(sleeps) == [300, 600, 1200]
    assert "Waiting 5 min" in caplog.text


def test_wait_uses_retry_after(fake_driver, sleeps):
    fake_driver.failure = blocked_answer(429, retry_after="90")
    fake_driver.fail_at = 3
    assert run_cli("--wait", "1") == 0
    assert waits(sleeps) == [90]


def test_wait_gives_up_after_the_limit(fake_driver, sleeps, capsys):
    fake_driver.fail_requests = set(range(4, 1000))  # blocked for good
    assert run_cli("--wait", "1") == cli.EXIT_BLOCKED
    # 5 + 10 + 20 = 35 min; another 40 min would exceed the hour
    assert waits(sleeps) == [300, 600, 1200]
    assert "--resume" in capsys.readouterr().err


def test_backoff_is_capped(fake_driver, sleeps):
    fake_driver.fail_requests = set(range(2, 9))  # blocked 7 times
    assert run_cli("--wait", "10") == 0
    assert waits(sleeps) == [300, 600, 1200, 2400, 3600, 3600, 3600]


def test_without_wait_there_is_no_waiting(fake_driver, sleeps):
    fake_driver.fail_at = 2
    assert run_cli() == cli.EXIT_BLOCKED
    assert waits(sleeps) == []


def test_delay_option(fake_driver, sleeps):
    assert run_cli("--delay", "2.5", "--filter-sex", "Men", "--filter-age", "75+") == 0
    assert sleeps
    assert set(sleeps) == {2.5}


@pytest.mark.parametrize("option", ["--wait", "--delay"])
def test_negative_values_are_rejected(option, capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main([SEGMENT_ID, option, "-1"])
    assert exc.value.code == 2


# --- Silent blocks: no new data instead of an HTTP error ------------------------


@pytest.mark.parametrize("kind", ["empty_requests", "repeat_requests"])
def test_no_new_data_is_a_block(fake_driver, capsys, kind):
    assert run_cli() == 0
    reference = read_csv()
    os.remove(f"leaderboard_{SEGMENT_ID}.csv")

    fake_driver.requests = []
    setattr(fake_driver, kind, set(range(3, 100)))
    assert run_cli() == cli.EXIT_BLOCKED
    err = capsys.readouterr().err
    expected = "no data on page 3" if kind == "empty_requests" else "only repeats"
    assert expected in err
    assert not os.path.exists(f"leaderboard_{SEGMENT_ID}.csv")
    with open(state_path(SEGMENT_ID), encoding="utf-8") as file:
        state = json.load(file)
    # Pages 1 and 2 of the first phase are saved, nothing of the bad answers
    assert (state["completed_phase"], state["completed_page"]) == (0, 2)
    assert len(state["leaderboard_data"][0]["entries"]) == 50

    setattr(fake_driver, kind, set())
    fake_driver.requests = []
    assert run_cli("--resume") == 0
    assert read_csv() == reference


def test_no_new_data_with_wait(fake_driver, sleeps):
    assert run_cli() == 0
    reference = read_csv()

    fake_driver.requests = []
    fake_driver.empty_requests = {3, 4}
    assert run_cli("--wait", "1") == 0
    assert waits(sleeps) == [300, 600]
    assert read_csv() == reference


def test_shifted_leaderboard_has_no_duplicates(fake_driver):
    """Someone sets a new best time after page 1 was read: everyone moves down one
    place, so page 2 starts with an entry already read."""
    original = len(fake_driver.athletes)
    fake_driver.shift_before = 2
    assert run_cli() == 0
    rows = read_csv()
    ids = [row["Athlete ID"] for row in rows if row["Athlete ID"]]
    assert len(ids) == len(set(ids))
    # The new leader is on page 1, which had already been read
    assert len(rows) == original
    assert "New Leader" not in {row["Name"] for row in rows}


def test_end_of_leaderboard_without_total_count(fake_driver):
    assert run_cli() == 0
    reference = read_csv()

    fake_driver.omit_total = True
    assert run_cli() == 0
    assert read_csv() == reference


def test_empty_last_page_is_still_a_block(fake_driver, capsys):
    """130 entries = 6 pages: an empty page 6 is a block, not the end."""
    fake_driver.empty_requests = {6}
    assert run_cli() == cli.EXIT_BLOCKED
    assert "no data on page 6 although only 125 of 130" in capsys.readouterr().err


def test_empty_first_page_is_a_block(fake_driver, capsys):
    fake_driver.empty_requests = {1}
    assert run_cli() == cli.EXIT_BLOCKED
    assert "no data on page 1" in capsys.readouterr().err
