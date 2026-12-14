"""End-to-end test against the real Strava website.

Downloads the leaderboard of the segment STRAVA_TEST_SEGMENT_ID with the session
cookies from STRAVA_COOKIES (the cookie file written by
segment_downloader_authenticate, base64-encoded) and checks the CSV file.
Without STRAVA_COOKIES, it logs in with STRAVA_USERNAME and STRAVA_PASSWORD
first. From GitHub's servers, Strava's reCAPTCHA rejects that login, so the
workflow e2e.yml uses the cookies and runs this test once a month.

It isn't part of the normal test run because it needs Firefox, network access and
a Strava account. To run it locally:

    STRAVA_USERNAME=... STRAVA_PASSWORD=... STRAVA_TEST_SEGMENT_ID=... uv run pytest e2e

The test uses a temporary home directory, so it doesn't touch your cookie file.
Choose a segment with few efforts: the test downloads the whole leaderboard.
"""

import base64
import binascii
import csv
import json
import logging
import os
import sys
import warnings
from datetime import datetime, timedelta, timezone

import pytest

from segment_downloader import cli
from segment_downloader.authenticate import (
    AuthenticationError,
    InteractionRequiredError,
    authenticate,
)
from segment_downloader.constants import cookies_path
from segment_downloader.cookies import cookies_expiry, is_valid_cookie_list
from segment_downloader.downloader import FIELD_NAMES

# Warn when the cookies in STRAVA_COOKIES expire within this many days
EXPIRY_WARNING_DAYS = 30


@pytest.fixture
def segment_id() -> str:
    missing = []
    if not os.getenv("STRAVA_TEST_SEGMENT_ID"):
        missing.append("STRAVA_TEST_SEGMENT_ID")
    if not os.getenv("STRAVA_COOKIES"):
        missing += [
            n for n in ("STRAVA_USERNAME", "STRAVA_PASSWORD") if not os.getenv(n)
        ]
    if missing:
        pytest.fail(
            "Missing environment variable(s): "
            + ", ".join(missing)
            + " (STRAVA_USERNAME and STRAVA_PASSWORD aren't needed with "
            "STRAVA_COOKIES)",
            pytrace=False,
        )
    value = os.environ["STRAVA_TEST_SEGMENT_ID"].strip()
    if not value.isdigit():
        pytest.fail(
            f"STRAVA_TEST_SEGMENT_ID must be a number, not {value!r}", pytrace=False
        )
    return value


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    """Run in an empty directory with an empty home directory (for the cookies)."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(tmp_path)
    return tmp_path


def install_cookies(encoded: str) -> None:
    """Write the base64-encoded cookie file where the downloader looks for it."""
    try:
        data = base64.b64decode("".join(encoded.split()), validate=True)
        cookies = json.loads(data)
    except (binascii.Error, ValueError):
        pytest.fail(
            "STRAVA_COOKIES isn't a base64-encoded JSON cookie file. Since version "
            "0.5.0 the cookies are saved as JSON: run segment_downloader_authenticate "
            "locally and update the secret.",
            pytrace=False,
        )
    if not is_valid_cookie_list(cookies):
        pytest.fail("STRAVA_COOKIES contains no list of cookies", pytrace=False)
    warn_if_expiring(cookies)
    fd = os.open(cookies_path(), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as file:
        file.write(data)


def warn_if_expiring(cookies) -> None:
    """Warn if the login cookie expires soon, so the secret can be renewed before
    the test fails."""
    expiry = cookies_expiry(cookies)
    if expiry is None:
        return
    if expiry - datetime.now(timezone.utc) < timedelta(days=EXPIRY_WARNING_DAYS):
        message = (
            f"The cookies in STRAVA_COOKIES expire on {expiry:%Y-%m-%d}. Run "
            "segment_downloader_authenticate locally and update the secret."
        )
        warnings.warn(message, stacklevel=2)
        if os.getenv("GITHUB_ACTIONS"):
            # Shown as a warning on the workflow run's summary page
            sys.__stdout__.write(f"::warning title=Cookies expire soon::{message}\n")


def login() -> None:
    """Log in with STRAVA_USERNAME and STRAVA_PASSWORD."""
    try:
        authenticate(headless=True, interactive=False)
    except InteractionRequiredError as exc:
        pytest.fail(
            f"LOGIN NEEDS A PERSON: {exc} This is Strava's bot protection, not "
            "necessarily a bug. Run the workflow again later.",
            pytrace=False,
        )
    except AuthenticationError as exc:
        pytest.fail(f"LOGIN FAILED: {exc}", pytrace=False)

    assert cookies_path().is_file(), "The login didn't save a cookie file"


def test_download(segment_id, isolated, capsys, caplog):
    # Shown if the test fails, e.g. which way the cookie banner was answered and
    # the state of the login page
    caplog.set_level(logging.DEBUG, logger="segment_downloader")

    # --- Session cookies ---
    if os.getenv("STRAVA_COOKIES"):
        install_cookies(os.environ["STRAVA_COOKIES"])
    else:
        login()

    # --- Download ---
    try:
        cli.main([segment_id, "--headless"])
    except SystemExit as exc:
        if exc.code not in (0, None):
            output = capsys.readouterr().err
            if "don't log in to Strava" in output or "no longer accepts" in output:
                pytest.fail(
                    "COOKIES EXPIRED: Strava no longer accepts the session. Run "
                    "segment_downloader_authenticate locally and update the "
                    f"secret STRAVA_COOKIES. Output:\n{output}",
                    pytrace=False,
                )
            reason = (
                "Strava blocked access (rate limit or bot protection)"
                if exc.code == cli.EXIT_BLOCKED
                else "the download failed"
            )
            pytest.fail(
                f"DOWNLOAD FAILED: {reason}, exit code {exc.code}. Output:\n{output}",
                pytrace=False,
            )

    # --- Check the CSV file ---
    csv_file = isolated / f"leaderboard_{segment_id}.csv"
    assert csv_file.is_file(), f"{csv_file.name} wasn't written"
    with open(csv_file, encoding="utf-8", newline="") as file:
        reader = csv.DictReader(file)
        assert reader.fieldnames == FIELD_NAMES
        rows = list(reader)

    assert rows, "The leaderboard is empty"
    assert [row["Position"] for row in rows] == [
        str(i) for i in range(1, len(rows) + 1)
    ]
    for row in rows:
        assert row["Rank"], f"Missing rank: {row}"
        assert row["Time"], f"Missing time: {row}"
        assert row["Name"], f"Missing name in row {row['Position']}"
    # The category leaderboards were read and joined with the overall one
    assert any(row["Sex"] for row in rows), "No entry has a category"
