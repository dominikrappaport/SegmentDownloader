"""Download the full leaderboard for a given Strava segment including the categorical
information and write the results in a CSV file.

Strava's segment page loads the leaderboard from a JSON endpoint. The logged-in
browser queries that endpoint directly, page by page and once per category, and
the results are joined into a single table.

Written by Dominik Rappaport, dominik@rappaport.at, 2024
"""

import contextlib
import csv
import functools
import json
import logging
import math
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import urlencode, urlsplit

from selenium import webdriver
from selenium.common.exceptions import WebDriverException

from .browser import (
    DEBUG_SUMMARY_SCRIPT,
    FETCH_SCRIPT,
    PAGE_PROPS_SCRIPT,
    create_firefox,
)
from .constants import (
    AGE_GROUP_FILTER_VALUES,
    CATEGORIES_AGE,
    CATEGORIES_SEX,
    CATEGORIES_WEIGHT,
    FILENAME_STATE_LEGACY,
    FILENAME_STATE_PICKLE,
    GENDER_FILTER_VALUES,
    WEIGHT_CLASS_FILTER_VALUES,
    csv_path,
    state_path,
)
from .cookies import load_cookies
from .exceptions import (
    AccessBlockedException,
    SegmentDownloaderException,
    SessionExpiredException,
)

T = TypeVar("T")

LeaderBoardType = list[dict[str, str | None]]
LeaderBoardFilterType = tuple[str | None, str | None, str | None]

STATE_VERSION = 2
# Keys a state file must have ("output" is optional: older state files lack it)
STATE_KEYS = (
    "segment_id",
    "sex_filters",
    "age_filters",
    "weight_filters",
    "completed_phase",
    "completed_page",
    "leaderboard_data",
)

logger = logging.getLogger(__name__)

# The "hl" parameter makes Strava use English regardless of the account's or the
# browser's language.
SEGMENT_URL = "https://www.strava.com/segments/{segment_id}?hl=en-US"
LEADERBOARD_API_PATH = "/frontend/segments/{segment_id}/leaderboard"
# Logged-out users are redirected from this page to the login page.
LOGIN_CHECK_URL = "https://www.strava.com/dashboard"

# Seconds to wait between two requests to the leaderboard endpoint, to stay
# below Strava's rate limit
REQUEST_DELAY = 1.0

# HTTP status codes meaning that Strava temporarily refuses access: forbidden (bot
# protection), too many requests (rate limit) and server/gateway errors
BLOCKED_STATUSES = {403, 429, 500, 502, 503, 504}
# When waiting for Strava to allow access again (--wait): first pause and the
# maximum pause between two attempts, in seconds. The pause doubles each time.
BLOCK_RETRY_INITIAL = 300
BLOCK_RETRY_MAX = 3600
# Maximum time (in seconds) for one request to the leaderboard endpoint
TIMEOUT = 60

# The columns of the CSV file
FIELD_NAMES = [
    "Position",
    "Rank",
    "Name",
    "Date",
    "Speed",
    "Heart rate",
    "Power",
    "VAM",
    "Time",
    "Sex",
    "Age group",
    "Weight group",
    "Athlete ID",
    "Activity ID",
]


@dataclass(frozen=True)
class Phase:
    """One pass over the leaderboard with a combination of filters applied.

    The overall leaderboard has no filters, the category leaderboards combine sex
    with either an age group or a weight group."""

    sex: str | None = None
    age: str | None = None
    weight: str | None = None

    @property
    def key(self) -> LeaderBoardFilterType:
        """The key of this phase's data in SegmentDownloader.leaderboard_data."""
        return (self.sex, self.age, self.weight)

    @property
    def label(self) -> str:
        """A human-readable description of the phase's filters."""
        filters = [f for f in (self.sex, self.age, self.weight) if f is not None]
        return ", ".join(filters) if filters else "overall"

    @property
    def query(self) -> dict[str, str]:
        """The query parameters selecting this phase's leaderboard."""
        query = {"gender": GENDER_FILTER_VALUES[self.sex] if self.sex else "overall"}
        if self.age is not None:
            query["filter_type"] = "age_group"
            query["filter_value"] = AGE_GROUP_FILTER_VALUES[self.age]
        elif self.weight is not None:
            query["filter_type"] = "weight_class"
            query["filter_value"] = WEIGHT_CLASS_FILTER_VALUES[self.weight]
        else:
            query["filter_type"] = "all"
        return query


def build_phases(
    sex_filters: list[str], age_filters: list[str], weight_filters: list[str]
) -> list[Phase]:
    """Return the phases to scrape in order: overall, sex/age, sex/weight."""
    return (
        [Phase()]
        + [Phase(sex=s, age=a) for s in sex_filters for a in age_filters]
        + [Phase(sex=s, weight=w) for s in sex_filters for w in weight_filters]
    )


def parse_retry_after(value: str | None) -> float | None:
    """Return the seconds a Retry-After header asks to wait, or None.

    The header holds either a number of seconds or an HTTP date."""
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        moment = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return max(0.0, (moment - datetime.now(timezone.utc)).total_seconds())


def check_response(result: dict[str, Any]) -> dict[str, Any]:
    """Check the result of FETCH_SCRIPT and return the parsed leaderboard.

    :param result: The result of FETCH_SCRIPT
    :return: The response with the keys "leaderboard" and "totalCount"

    :exception SessionExpiredException: If Strava redirected to the login page
    :exception AccessBlockedException: If Strava temporarily refuses access
    :exception SegmentDownloaderException: For any other unexpected answer"""
    status = result.get("status")
    body = result.get("body") or ""
    final_path = urlsplit(result.get("url") or "").path
    retry_after = parse_retry_after(result.get("retryAfter"))

    if status == 401 or final_path.startswith(("/login", "/session")):
        raise SessionExpiredException(
            "Strava no longer accepts the login. Please run "
            "segment_downloader_authenticate again and continue with --resume."
        )
    if status == 0:
        raise AccessBlockedException(f"request failed: {body[:200]}", retry_after)
    if status in BLOCKED_STATUSES:
        raise AccessBlockedException(f"HTTP status {status}", retry_after)
    if status != 200:
        raise SegmentDownloaderException(
            f"Strava answered the leaderboard request with HTTP status {status}."
        )

    try:
        data = camelize(json.loads(body))
    except ValueError as exc:
        if (
            "html" in (result.get("contentType") or "").lower()
            or body.lstrip()[:1] == "<"
        ):
            # Bot protection pages (challenges, CAPTCHAs) come back as HTML
            raise AccessBlockedException(
                "an HTML page instead of leaderboard data", retry_after
            ) from exc
        raise SegmentDownloaderException(
            f"Unexpected answer to the leaderboard request ({exc})."
        ) from exc
    if not isinstance(data, dict) or not isinstance(data.get("leaderboard"), list):
        raise SegmentDownloaderException(
            "Unexpected answer to the leaderboard request (no leaderboard in the "
            "response)."
        )
    return data


def format_wait(seconds: float) -> str:
    """Format a waiting time for messages: "45 s", "5 min" or "1 h 30 min"."""
    seconds = int(round(seconds))
    if seconds < 60:
        return f"{seconds} s"
    minutes = round(seconds / 60)
    if minutes < 60:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes} min" if minutes else f"{hours} h"


def camel_case(key: str) -> str:
    """Convert a snake_case key into camelCase ("avg_speed" -> "avgSpeed")."""
    head, *tail = key.split("_")
    return head + "".join(part[:1].upper() + part[1:] for part in tail)


def camelize(value: Any) -> Any:
    """Convert all keys of (nested) dictionaries to camelCase.

    The page embeds the leaderboard with camelCase keys; the endpoint may answer
    with snake_case keys. Normalising them accepts both."""
    if isinstance(value, dict):
        return {camel_case(k): camelize(v) for k, v in value.items()}
    if isinstance(value, list):
        return [camelize(v) for v in value]
    return value


def format_number(value: float | None, decimals: int = 0) -> str | None:
    """Format a number for the CSV file, or None if there is no value."""
    if value is None:
        return None
    return f"{value:.{decimals}f}"


def format_duration(seconds: float | None) -> str | None:
    """Format a duration like Strava does: "13:33" or "1:02:05"."""
    if seconds is None:
        return None
    seconds = int(round(seconds))
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def parse_effort(effort: dict[str, Any]) -> dict[str, str | None]:
    """Convert a leaderboard entry of Strava's endpoint into a row of the CSV file.

    Speed is converted from m/s into km/h. Power is only exported if it was
    measured with a power meter (as on Strava's page)."""
    avg_speed = effort.get("avgSpeed")
    start_date = effort.get("startDateLocal")
    athlete_id = effort.get("athleteIdStr") or effort.get("athleteId")
    activity_id = effort.get("activityIdStr") or effort.get("activityId")
    rank = effort.get("rank")
    name = effort.get("displayName")
    return {
        "Rank": str(rank) if rank is not None else None,
        "Name": name.strip() if name else name,
        "Date": start_date[:10] if start_date else None,
        "Speed": format_number(avg_speed * 3.6, 1) if avg_speed is not None else None,
        "Heart rate": format_number(effort.get("avgHr")),
        "Power": format_number(effort.get("avgWatts"))
        if effort.get("showWattsIcon")
        else None,
        "VAM": format_number(effort.get("vam")),
        "Time": format_duration(effort.get("elapsedTime")),
        "Athlete ID": str(athlete_id) if athlete_id is not None else None,
        "Activity ID": str(activity_id) if activity_id is not None else None,
    }


# Characters that make spreadsheet programs treat a cell as a formula
FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def escape_formula(value: str | None) -> str | None:
    """Keep a text cell from being run as a formula in a spreadsheet program.

    Athlete names are chosen by the athletes. Excel and LibreOffice treat a cell
    starting with =, +, - or @ as a formula, so such a name could run one (CSV
    injection). A leading apostrophe makes them show the text instead."""
    if value and value.startswith(FORMULA_PREFIXES):
        return "'" + value
    return value


def entry_key(entry: dict[str, str | None]) -> tuple[str | None, ...]:
    """Return a hashable key identifying a leaderboard entry.

    A leaderboard lists each athlete once, so the athlete ID identifies an entry.
    Entries without an athlete ID (hidden athletes) fall back to name, activity
    and time."""
    if entry.get("Athlete ID"):
        return ("athlete", entry["Athlete ID"])
    return ("entry", entry.get("Name"), entry.get("Activity ID"), entry.get("Time"))


class SegmentDownloader:
    """Implements all methods to download the leaderboard from Strava.

    Use it as a context manager (or call close()) to quit the browser when done."""

    def __init__(
        self,
        segment_id: str,
        sex_filters: list[str] | None = None,
        age_filters: list[str] | None = None,
        weight_filters: list[str] | None = None,
        headless: bool = False,
        request_delay: float | None = None,
        max_wait: float = 0,
        output: str | os.PathLike | None = None,
        escape_formulas: bool = True,
    ):
        """Initialize the SegmentDownloader object.

        :param segment_id: The segment ID as a string
        :param sex_filters: List of sex categories to filter (None = all)
        :param age_filters: List of age categories to filter (None = all)
        :param weight_filters: List of weight categories to filter (None = all)
        :param headless: Run Firefox without a visible window
        :param request_delay: Seconds between two requests (None = REQUEST_DELAY)
        :param max_wait: When Strava blocks access, wait up to this many seconds in
        total and retry before giving up (0 = give up at once)
        :param output: The CSV file to write (default: leaderboard_<id>.csv)
        :param escape_formulas: Protect athlete names that start like a formula
        (see escape_formula)

        :exception SegmentDownloaderException: If the driver can't be created."""
        self.segment_id: str = segment_id
        self.output: Path = Path(output) if output else csv_path(segment_id)
        self.escape_formulas: bool = escape_formulas
        self.state_file: Path = state_path(segment_id)
        self.sex_filters: list[str] = sex_filters or CATEGORIES_SEX
        self.age_filters: list[str] = age_filters or CATEGORIES_AGE
        self.weight_filters: list[str] = weight_filters or CATEGORIES_WEIGHT
        self.completed_phase: int = 0
        self.completed_page: int = 0
        self.last_response: dict[str, Any] | None = None
        self.request_delay: float = (
            REQUEST_DELAY if request_delay is None else request_delay
        )
        self.max_wait: float = max_wait
        self.total_phases: int = len(
            build_phases(self.sex_filters, self.age_filters, self.weight_filters)
        )
        self.driver: webdriver.Firefox | None = None
        self.driver = self._create_driver(headless)

        self.leaderboard_data: dict[LeaderBoardFilterType, LeaderBoardType] = {
            (None, None, None): []
        }

        for s in CATEGORIES_SEX:
            for a in CATEGORIES_AGE:
                self.leaderboard_data[(s, a, None)] = []

        for s in CATEGORIES_SEX:
            for w in CATEGORIES_WEIGHT:
                self.leaderboard_data[(s, None, w)] = []

    def __enter__(self) -> "SegmentDownloader":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    def save_debug_info(self, directory: str = "debug") -> list[str]:
        """Save information for debugging: the last response of the leaderboard
        endpoint, the rendered HTML of the current page, a screenshot and a summary
        of the page structure without athlete names.

        Never raises: whatever can be saved is saved.

        :param directory: The directory to write the files to
        :return: The paths of the files written"""
        driver = self.driver
        if driver is None:
            return []
        os.makedirs(directory, exist_ok=True)
        written: list[str] = []

        def save(name: str, write) -> None:
            path = os.path.join(directory, name)
            try:
                write(path)
                written.append(path)
            except Exception as exc:  # noqa: BLE001 - best effort
                logger.warning("Can't save %s (%s).", path, exc)

        def write_text(text: str):
            def write(path: str) -> None:
                with open(path, "w", encoding="utf-8") as file:
                    file.write(text)

            return write

        def write_summary(path: str) -> None:
            write_text(driver.execute_script(DEBUG_SUMMARY_SCRIPT))(path)

        def write_html(path: str) -> None:
            html = driver.execute_script("return document.documentElement.outerHTML;")
            write_text(html)(path)

        def write_screenshot(path: str) -> None:
            full_page = getattr(driver, "save_full_page_screenshot", None)
            if (full_page is None or not full_page(path)) and not (
                driver.save_screenshot(path)
            ):
                raise OSError("screenshot failed")

        if self.last_response is not None:
            save(
                "api_response.json",
                write_text(json.dumps(self.last_response, indent=2)),
            )
        save("summary.txt", write_summary)
        save("page.html", write_html)
        save("screenshot.png", write_screenshot)
        return written

    @property
    def browser(self) -> webdriver.Firefox:
        """The browser, as long as it hasn't been closed.

        :exception SegmentDownloaderException: If the browser was closed"""
        if self.driver is None:
            raise SegmentDownloaderException("The browser has already been closed.")
        return self.driver

    def close(self) -> None:
        """Quit the browser. Errors while quitting are logged, not raised."""
        driver, self.driver = self.driver, None
        if driver is not None:
            try:
                driver.quit()
            except WebDriverException as exc:
                logger.warning("Can't close the browser (%s).", exc.msg)

    @staticmethod
    def _create_driver(headless: bool = False) -> webdriver.Firefox:
        """Login to Strava using the cookies and return the driver.

        :param headless: Run Firefox without a visible window
        :return: The driver

        :exception SegmentDownloaderException: If the driver can't be created, the
        cookies can't be loaded or they don't log in to Strava (any more)"""
        # Load the cookies before starting the browser
        cookies = load_cookies()
        driver: webdriver.Firefox | None = None
        try:
            driver = create_firefox(headless)
            driver.get("https://www.strava.com")
            for cookie in cookies:
                driver.add_cookie({**cookie, "secure": True})

            driver.get(LOGIN_CHECK_URL)
            if urlsplit(driver.current_url).path.startswith(("/login", "/session")):
                raise SessionExpiredException(
                    "The saved cookies don't log in to Strava (any more). Please "
                    "run segment_downloader_authenticate again."
                )

            driver.set_script_timeout(TIMEOUT)
            return driver
        except WebDriverException as exc:
            if driver is not None:
                driver.quit()
            raise SegmentDownloaderException(
                f"Can't create the driver ({exc.msg})."
            ) from exc
        except SegmentDownloaderException:
            if driver is not None:
                driver.quit()
            raise

    def _open_segment_page(self) -> dict[str, Any]:
        """Open the segment page and return the filters Strava offers for it.

        Opening the page also makes the browser's requests to the leaderboard
        endpoint same-origin requests with the session cookies.

        :return: The available filters with the keys "ageGroups" and
        "weightClasses" (lists of filter values such as "25_34")

        :exception AccessBlockedException: If Strava refuses access
        :exception SessionExpiredException: If Strava no longer accepts the login
        :exception SegmentDownloaderException: If the page can't be opened or isn't
        a segment page"""
        try:
            self.browser.get(SEGMENT_URL.format(segment_id=self.segment_id))
            page_props = self.browser.execute_script(PAGE_PROPS_SCRIPT)
        except WebDriverException as exc:
            raise SegmentDownloaderException(
                f"Can't open the page of segment {self.segment_id} ({exc.msg})."
            ) from exc

        try:
            filters = camelize(json.loads(page_props))["leaderboardFilters"]
        except (TypeError, ValueError, KeyError) as exc:
            # A blocked or logged-out page has no leaderboard either: ask the
            # endpoint, which raises the matching exception in that case.
            try:
                self._fetch_leaderboard_page(Phase(), 1)
            except (AccessBlockedException, SessionExpiredException):
                raise
            except SegmentDownloaderException:
                pass
            raise SegmentDownloaderException(
                f"The page of segment {self.segment_id} has no leaderboard. Either "
                "the segment ID is invalid or Strava changed its page "
                f"({self.browser.current_url})."
            ) from exc
        return filters or {}

    def _fetch_leaderboard_page(self, phase: Phase, page: int) -> dict[str, Any]:
        """Fetch one page of a leaderboard from Strava's endpoint.

        :param phase: The filters to apply
        :param page: The page number (starting at 1)
        :return: The response with the keys "leaderboard" (list of entries) and
        "totalCount" (number of entries of the whole leaderboard)

        :exception AccessBlockedException: If Strava refuses access
        :exception SessionExpiredException: If Strava no longer accepts the login
        :exception SegmentDownloaderException: If the request fails"""
        query = {**phase.query, "page": str(page)}
        url = (
            LEADERBOARD_API_PATH.format(segment_id=self.segment_id)
            + "?"
            + urlencode(query)
        )
        logger.debug("Fetching %s", url)
        try:
            result = self.browser.execute_async_script(FETCH_SCRIPT, url)
        except WebDriverException as exc:
            raise SegmentDownloaderException(
                f"Can't fetch the leaderboard ({exc.msg})."
            ) from exc

        result = result or {}
        self.last_response = {
            "request": url,
            **{k: v for k, v in result.items() if k != "body"},
            "body": (result.get("body") or "")[:100000],
        }
        return check_response(result)

    def _read_full_leaderboard(self, phase: Phase) -> None:
        """Read all pages of the leaderboard for the given phase.

        Starts after the pages already read (when resuming) and saves the state after
        every page, so an interrupted download can be resumed.

        :param phase: The phase to read

        :exception AccessBlockedException: If Strava refuses access or stops
        delivering new data (see _fetch_new_entries)
        :exception SegmentDownloaderException: If the leaderboard can't be read or
        the state can't be saved"""
        entries = self.leaderboard_data[phase.key]
        seen = {entry_key(entry) for entry in entries}

        while True:
            if self.completed_page > 0 or self.completed_phase > 0:
                time.sleep(self.request_delay)

            page = self.completed_page + 1
            new_entries, total = self._wait_until_accessible(
                functools.partial(
                    self._fetch_new_entries, phase, page, len(entries), seen
                )
            )

            entries.extend(new_entries)
            seen.update(entry_key(entry) for entry in new_entries)
            self.completed_page = page
            self.save_state()

            if new_entries:
                logger.info(
                    "  page %d: %d of %s entries",
                    page,
                    len(entries),
                    total if total is not None else "?",
                )
            if not new_entries or (total is not None and len(entries) >= total):
                break

    def _fetch_new_entries(
        self, phase: Phase, page: int, read: int, seen: set
    ) -> tuple[LeaderBoardType, int | None]:
        """Fetch a page and return the entries not read yet and the total count.

        Strava sometimes stops delivering data without an error: the next page is
        empty although the leaderboard has more entries, or it repeats entries
        already read. Both are treated as a block, so nothing is lost and the page
        is requested again later. Single repeated entries (the leaderboard shifted
        because someone set a new time meanwhile) are dropped.

        :param phase: The filters to apply
        :param page: The page number
        :param read: The number of entries read so far in this phase
        :param seen: The keys of the entries read so far in this phase
        :return: The new entries (empty at the end of the leaderboard) and the total
        number of entries (None if Strava doesn't say)

        :exception AccessBlockedException: If Strava refuses access or delivers no
        new data before the end of the leaderboard"""
        data = self._fetch_leaderboard_page(phase, page)
        total = data.get("totalCount")
        total = int(total) if isinstance(total, (int, float)) else None
        efforts = data["leaderboard"]

        if not efforts:
            if total is not None and read < total:
                # The page size is at least the average of the pages read so far.
                # A page beyond the last one is legitimately empty even if a few
                # entries are missing: new times pushed them onto pages already
                # read.
                page_size = math.ceil(read / (page - 1)) if page > 1 else 0
                last_page = math.ceil(total / page_size) if page_size else 0
                if page <= last_page or page == 1:
                    raise AccessBlockedException(
                        f"no data on page {page} although only {read} of {total} "
                        "entries have been read"
                    )
                logger.debug(
                    "Page %d is empty after %d of %d entries: the leaderboard "
                    "grew while reading it.",
                    page,
                    read,
                    total,
                )
            return [], total

        new_entries = []
        keys = set(seen)
        for entry in map(parse_effort, efforts):
            key = entry_key(entry)
            if key not in keys:
                keys.add(key)
                new_entries.append(entry)
        if not new_entries:
            raise AccessBlockedException(
                f"page {page} only repeats entries that have already been read"
            )
        if len(new_entries) < len(efforts):
            logger.debug(
                "Page %d repeats %d entries already read (the leaderboard shifted).",
                page,
                len(efforts) - len(new_entries),
            )
        return new_entries, total

    def _wait_until_accessible(self, action: Callable[[], T]) -> T:
        """Run an action; while Strava blocks access, wait and retry.

        Waits as long as Strava asks (Retry-After) or, if it doesn't say, starts
        with BLOCK_RETRY_INITIAL seconds and doubles the pause up to
        BLOCK_RETRY_MAX. Gives up once max_wait seconds would be exceeded. The
        state is saved before, so Ctrl+C while waiting loses nothing.

        :exception AccessBlockedException: If access is still blocked after
        waiting max_wait seconds (immediately if max_wait is 0)"""
        waited = 0.0
        pause = float(BLOCK_RETRY_INITIAL)
        while True:
            try:
                return action()
            except AccessBlockedException as exc:
                delay = exc.retry_after if exc.retry_after is not None else pause
                delay = max(delay, 1.0)
                if waited + delay > self.max_wait:
                    raise
                resume_at = datetime.now() + timedelta(seconds=delay)
                logger.warning(
                    "%s Waiting %s (until %s) before trying again; waited %s of at "
                    "most %s so far. The progress is saved: Ctrl+C stops, continue "
                    "later with --resume.",
                    exc,
                    format_wait(delay),
                    resume_at.strftime("%H:%M"),
                    format_wait(waited),
                    format_wait(self.max_wait),
                )
                time.sleep(delay)
                waited += delay
                pause = min(pause * 2, BLOCK_RETRY_MAX)

    def progress_description(self) -> str:
        """Describe the saved progress, e.g. for messages after an interruption."""
        if self.completed_phase >= self.total_phases:
            return "all phases complete"
        return (
            f"{self.completed_phase} of {self.total_phases} phases complete, "
            f"{self.completed_page} page(s) of phase {self.completed_phase + 1}"
        )

    @staticmethod
    def _is_available(phase: Phase, filters: dict[str, Any]) -> bool:
        """Check whether Strava offers the phase's filter for this segment."""
        if phase.age is not None:
            available = filters.get("ageGroups")
            value = AGE_GROUP_FILTER_VALUES[phase.age]
        elif phase.weight is not None:
            available = filters.get("weightClasses")
            value = WEIGHT_CLASS_FILTER_VALUES[phase.weight]
        else:
            return True
        # If the page doesn't list the filters, try anyway
        return available is None or value in available

    def scrape_leaderboard(self) -> None:
        """Scrape the leaderboard, add the categories and write the data to a CSV file.

        Phases completed earlier (when resuming) are skipped. The state file is
        removed once the CSV file has been written.

        :exception AccessBlockedException: If Strava refuses access (the progress is
        saved and the download can be resumed)
        :exception SessionExpiredException: If Strava no longer accepts the login
        :exception SegmentDownloaderException: If the leaderboard can't be scraped or
        the data can't be written to a CSV file."""
        # Save right away, so the download can be resumed even if Strava blocks
        # the very first request
        self.save_state()
        filters = self._wait_until_accessible(self._open_segment_page)
        if filters.get("weightClassUnit") not in (None, "kg"):
            logger.warning(
                "Your Strava account uses %s for weight classes; only the kg "
                "classes are supported, so weight groups will be missing.",
                filters.get("weightClassUnit"),
            )

        phases = build_phases(self.sex_filters, self.age_filters, self.weight_filters)

        for number, phase in enumerate(phases, start=1):
            if number <= self.completed_phase:
                continue
            if self._is_available(phase, filters):
                logger.info("Phase %d/%d: %s", number, len(phases), phase.label)
                self._read_full_leaderboard(phase)
            else:
                logger.info(
                    "Phase %d/%d: %s (skipped: Strava doesn't offer this category "
                    "for this segment)",
                    number,
                    len(phases),
                    phase.label,
                )

            self.completed_phase += 1
            self.completed_page = 0
            self.save_state()

        self._add_attributes()

        filter_sex_present = self.sex_filters != CATEGORIES_SEX
        filter_age_present = self.age_filters != CATEGORIES_AGE
        filter_weight_present = self.weight_filters != CATEGORIES_WEIGHT

        if filter_sex_present or filter_age_present or filter_weight_present:

            def match_cli_filters(entry) -> bool:
                return (
                    (not filter_sex_present or entry["Sex"] in self.sex_filters)
                    and (
                        not filter_age_present or entry["Age group"] in self.age_filters
                    )
                    and (
                        not filter_weight_present
                        or entry["Weight group"] in self.weight_filters
                    )
                )

            self.leaderboard_data[(None, None, None)] = list(
                filter(match_cli_filters, self.leaderboard_data[(None, None, None)])
            )

        self._write_to_csv()
        self.remove_state()
        logger.info(
            "Wrote %d entries to %s.",
            len(self.leaderboard_data[(None, None, None)]),
            self.output,
        )

    def _add_attributes(self) -> None:
        """Add the attributes to the leaderboard data.

        The categories are looked up in dictionaries built once from the category
        leaderboards, so this runs in linear time."""
        age_index: dict[tuple[str | None, ...], tuple[str, str]] = {}
        weight_index: dict[tuple[str | None, ...], tuple[str, str]] = {}

        for s in CATEGORIES_SEX:
            for a in CATEGORIES_AGE:
                for entry in self.leaderboard_data[(s, a, None)]:
                    age_index.setdefault(entry_key(entry), (s, a))
            for w in CATEGORIES_WEIGHT:
                for entry in self.leaderboard_data[(s, None, w)]:
                    weight_index.setdefault(entry_key(entry), (s, w))

        for i, entry in enumerate(self.leaderboard_data[(None, None, None)]):
            key = entry_key(entry)
            sex_age = age_index.get(key)
            sex_weight = weight_index.get(key)

            if sex_weight is not None:
                sex: str | None = sex_weight[0]
            elif sex_age is not None:
                sex = sex_age[0]
            else:
                sex = None

            entry["Age group"] = sex_age[1] if sex_age is not None else None
            entry["Weight group"] = sex_weight[1] if sex_weight is not None else None
            entry["Sex"] = sex
            entry["Position"] = str(i + 1)

    def _write_to_csv(self) -> None:
        """Write the data to a CSV file.

        :exception SegmentDownloaderException: If the data can't be written to a CSV file."""
        rows = self.leaderboard_data[(None, None, None)]
        if self.escape_formulas:
            rows = [{**row, "Name": escape_formula(row.get("Name"))} for row in rows]

        try:
            with open(self.output, "w", encoding="utf-8", newline="") as csvfile:
                writer = csv.DictWriter(csvfile, fieldnames=FIELD_NAMES)
                writer.writeheader()
                writer.writerows(rows)
        except (OSError, csv.Error) as exc:
            raise SegmentDownloaderException(
                f"Can't write the leaderboard data to {self.output} ({exc})"
            ) from exc

    def save_state(self) -> None:
        """Save the progress and the data read so far to a JSON file.

        The file is replaced atomically, so an interruption while saving never
        leaves a broken state file behind.

        :exception SegmentDownloaderException: If the state can't be saved."""
        state: dict[str, Any] = {
            "version": STATE_VERSION,
            "segment_id": self.segment_id,
            "sex_filters": self.sex_filters,
            "age_filters": self.age_filters,
            "weight_filters": self.weight_filters,
            "completed_phase": self.completed_phase,
            "completed_page": self.completed_page,
            "output": str(self.output),
            "leaderboard_data": [
                {"sex": s, "age": a, "weight": w, "entries": entries}
                for (s, a, w), entries in self.leaderboard_data.items()
            ],
        }
        temp_file = self.state_file.with_name(self.state_file.name + ".tmp")
        try:
            with open(temp_file, "w", encoding="utf-8") as file:
                json.dump(state, file)
            os.replace(temp_file, self.state_file)
        except (OSError, TypeError, ValueError) as exc:
            with contextlib.suppress(OSError):
                os.remove(temp_file)
            raise SegmentDownloaderException(f"Can't save the state ({exc}).") from exc

    @staticmethod
    def read_state(segment_id: str) -> dict[str, Any]:
        """Read the saved state of a segment's download without creating a driver.

        A state file of version 0.4.x or older (state.json) is taken over if it
        belongs to this segment.

        :param segment_id: The segment ID
        :return: The saved state

        :exception SegmentDownloaderException: If there is no saved download of the
        segment or the state can't be read."""
        path = state_path(segment_id)
        if not path.exists():
            SegmentDownloader._take_over_legacy_state(segment_id, path)
        if not path.exists():
            if os.path.exists(FILENAME_STATE_PICKLE):
                raise SegmentDownloaderException(
                    f"Found a state file ({FILENAME_STATE_PICKLE}) from an older "
                    "version, which can't be resumed. Please start the download "
                    "again without --resume."
                )
            raise SegmentDownloaderException(
                f"There is no saved download of segment {segment_id} ({path} "
                "doesn't exist). Please start the download without --resume."
            )
        try:
            with open(path, encoding="utf-8") as file:
                state = json.load(file)
        except (OSError, ValueError) as exc:
            raise SegmentDownloaderException(f"Can't load the state ({exc}).") from exc

        if not isinstance(state, dict) or state.get("version") != STATE_VERSION:
            raise SegmentDownloaderException(
                f"The state file {path} is from another version of this program "
                "and can't be resumed. Please start the download again without "
                "--resume."
            )
        missing = [key for key in STATE_KEYS if key not in state]
        if missing:
            raise SegmentDownloaderException(
                f"Invalid state file {path} (missing {', '.join(missing)})."
            )
        if state["segment_id"] != segment_id:
            raise SegmentDownloaderException(
                f"The state file {path} is for segment {state['segment_id']}, "
                f"not {segment_id}."
            )
        return state

    @staticmethod
    def _take_over_legacy_state(segment_id: str, path: Path) -> None:
        """Rename the state file of an older version (state.json) to the segment's
        state file, but only if it is a download of this segment."""
        try:
            with open(FILENAME_STATE_LEGACY, encoding="utf-8") as file:
                state = json.load(file)
        except (OSError, ValueError):
            return  # Missing or not ours
        if (
            isinstance(state, dict)
            and state.get("version") == STATE_VERSION
            and state.get("segment_id") == segment_id
        ):
            os.replace(FILENAME_STATE_LEGACY, path)
            logger.info("Continuing the download saved in %s.", FILENAME_STATE_LEGACY)

    @classmethod
    def load_state(
        cls,
        segment_id: str,
        headless: bool = False,
        request_delay: float | None = None,
        max_wait: float = 0,
        output: str | os.PathLike | None = None,
        escape_formulas: bool = True,
    ) -> "SegmentDownloader":
        """Create a SegmentDownloader object from the saved state.

        :param segment_id: The segment ID
        :param headless: Run Firefox without a visible window
        :param request_delay: Seconds between two requests (None = REQUEST_DELAY)
        :param max_wait: Seconds to wait in total while Strava blocks access
        :param output: The CSV file to write (default: the one saved in the state)
        :param escape_formulas: See __init__
        :return: The SegmentDownloader object

        :exception SegmentDownloaderException: If the state can't be loaded or the
        driver can't be created."""
        state = cls.read_state(segment_id)
        try:
            filters = {
                "sex_filters": state["sex_filters"],
                "age_filters": state["age_filters"],
                "weight_filters": state["weight_filters"],
            }
            completed_phase = int(state["completed_phase"])
            completed_page = int(state["completed_page"])
            leaderboard_data = {
                (item["sex"], item["age"], item["weight"]): item["entries"]
                for item in state["leaderboard_data"]
            }
        except (KeyError, TypeError, ValueError) as exc:
            raise SegmentDownloaderException(
                f"Invalid state file {state_path(segment_id)} ({exc})."
            ) from exc

        downloader = cls(
            segment_id,
            headless=headless,
            request_delay=request_delay,
            max_wait=max_wait,
            output=output or state.get("output"),
            escape_formulas=escape_formulas,
            **filters,
        )
        downloader.completed_phase = completed_phase
        downloader.completed_page = completed_page
        downloader.leaderboard_data.update(leaderboard_data)
        return downloader

    def remove_state(self) -> None:
        """Remove the state file after a successful download."""
        try:
            os.remove(self.state_file)
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise SegmentDownloaderException(
                f"Can't remove the state file ({exc})."
            ) from exc
