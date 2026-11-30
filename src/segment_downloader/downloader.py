"""Download the full leaderboard for a given Strava segment including the categorical
information and write the results in a CSV file.

Strava's segment page loads the leaderboard from a JSON endpoint. The logged-in
browser queries that endpoint directly, page by page and once per category, and
the results are joined into a single table.

Written by Dominik Rappaport, dominik@rappaport.at, 2024
"""

import csv
import json
import logging
import math
import os
import pickle
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlencode, urlsplit

from selenium import webdriver
from selenium.common.exceptions import WebDriverException
from selenium.webdriver.firefox.options import Options as FirefoxOptions

from .constants import (
    AGE_GROUP_FILTER_VALUES,
    CATEGORIES_AGE,
    CATEGORIES_SEX,
    CATEGORIES_WEIGHT,
    FILENAME_COOKIES,
    FILENAME_STATE,
    FILENAME_STATE_LEGACY,
    GENDER_FILTER_VALUES,
    WEIGHT_CLASS_FILTER_VALUES,
)
from .exceptions import SegmentDownloaderException

LeaderBoardType = List[Dict[str, Optional[str]]]
LeaderBoardFilterType = Tuple[Optional[str], Optional[str], Optional[str]]

STATE_VERSION = 2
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

# JavaScript fetching a URL with the browser's session (cookies) and returning the
# HTTP status and the response body. Used with execute_async_script: the last
# argument is the callback.
FETCH_SCRIPT = """
const url = arguments[0];
const done = arguments[arguments.length - 1];
fetch(url, {credentials: "same-origin", headers: {"Accept": "application/json"}})
    .then((response) => response.text().then((body) => done({status: response.status, body})))
    .catch((error) => done({status: 0, body: String(error)}));
"""

# JavaScript returning the page data Next.js embedded in the segment page, or null
PAGE_PROPS_SCRIPT = """
const element = document.getElementById("__NEXT_DATA__");
if (!element) {
    return null;
}
try {
    return JSON.stringify(JSON.parse(element.textContent).props.pageProps);
} catch (error) {
    return null;
}
"""

# JavaScript summarising the page structure for debugging. It lists tables,
# elements that look like parts of a leaderboard, buttons, links that look like
# pagination and frames, but no athlete names (links to athlete profiles are
# left out and table rows are only counted).
DEBUG_SUMMARY_SCRIPT = """
const describe = (el) => {
    const parts = [el.tagName.toLowerCase()];
    if (el.id) parts.push("#" + el.id);
    const cls = typeof el.className === "string" ? el.className.trim() : "";
    if (cls) parts.push("." + cls.split(/\\s+/).join("."));
    for (const attr of ["data-testid", "data-cy", "role", "aria-label"]) {
        const value = el.getAttribute(attr);
        if (value) parts.push(`[${attr}="${value}"]`);
    }
    return parts.join("");
};
const path = (el) => {
    const chain = [];
    for (let e = el; e && e !== document.body; e = e.parentElement) {
        chain.unshift(describe(e));
    }
    return chain.join(" > ");
};
const short = (text) => (text || "").trim().replace(/\\s+/g, " ").slice(0, 60);
const lines = [];
lines.push("URL: " + location.href);
lines.push("Title: " + document.title);
lines.push("");
const tables = document.querySelectorAll("table");
lines.push(`== Tables (${tables.length}) ==`);
tables.forEach((t) => {
    lines.push(path(t));
    const heads = Array.from(t.querySelectorAll("thead th, thead td"), (c) => short(c.innerText));
    lines.push("  header: " + JSON.stringify(heads));
    lines.push("  body rows: " + t.querySelectorAll("tbody tr").length);
});
lines.push("");
const pattern = /leaderboard|result|pagination|paging|filter|effort|rank/i;
const matches = Array.from(document.querySelectorAll("body *")).filter((el) =>
    pattern.test([el.id, typeof el.className === "string" ? el.className : "",
        el.getAttribute("data-testid") || "", el.getAttribute("data-cy") || ""].join(" "))
);
lines.push(`== Elements with leaderboard/result/pagination/filter/effort/rank in id, class or test id (${matches.length}, max. 200) ==`);
matches.slice(0, 200).forEach((el) => lines.push(path(el) + `  (${el.children.length} children)`));
lines.push("");
const buttons = document.querySelectorAll("button, [role=button], select, summary");
lines.push(`== Buttons and selects (${buttons.length}, max. 150) ==`);
Array.from(buttons).slice(0, 150).forEach((el) =>
    lines.push(describe(el) + "  text: " + JSON.stringify(short(el.innerText || el.value)))
);
lines.push("");
const links = Array.from(document.querySelectorAll("a")).filter((a) =>
    !/\\/athletes\\//.test(a.getAttribute("href") || "") &&
    (/page=|filter=|age_group|weight_class|gender/.test(a.getAttribute("href") || "") ||
     /^[\\u2190\\u2192<>\\d]+$|next|prev/i.test(short(a.innerText))));
lines.push(`== Pagination/filter-like links (${links.length}, max. 100) ==`);
links.slice(0, 100).forEach((a) =>
    lines.push(describe(a) + "  text: " + JSON.stringify(short(a.innerText)) + "  href: " + a.getAttribute("href"))
);
lines.push("");
const frames = document.querySelectorAll("iframe");
lines.push(`== Frames (${frames.length}) ==`);
frames.forEach((f) => lines.push(describe(f) + "  src: " + f.getAttribute("src")));
return lines.join("\\n");
"""


@dataclass(frozen=True)
class Phase:
    """One pass over the leaderboard with a combination of filters applied.

    The overall leaderboard has no filters, the category leaderboards combine sex
    with either an age group or a weight group."""

    sex: Optional[str] = None
    age: Optional[str] = None
    weight: Optional[str] = None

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
    def query(self) -> Dict[str, str]:
        """The query parameters selecting this phase's leaderboard."""
        query = {"gender": GENDER_FILTER_VALUES.get(self.sex, "overall")}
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
    sex_filters: List[str], age_filters: List[str], weight_filters: List[str]
) -> List[Phase]:
    """Return the phases to scrape in order: overall, sex/age, sex/weight."""
    return (
        [Phase()]
        + [Phase(sex=s, age=a) for s in sex_filters for a in age_filters]
        + [Phase(sex=s, weight=w) for s in sex_filters for w in weight_filters]
    )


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


def format_number(value: Optional[float], decimals: int = 0) -> Optional[str]:
    """Format a number for the CSV file, or None if there is no value."""
    if value is None:
        return None
    return f"{value:.{decimals}f}"


def format_duration(seconds: Optional[float]) -> Optional[str]:
    """Format a duration like Strava does: "13:33" or "1:02:05"."""
    if seconds is None:
        return None
    seconds = int(round(seconds))
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def parse_effort(effort: Dict[str, Any]) -> Dict[str, Optional[str]]:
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


def entry_key(entry: Dict[str, Optional[str]]) -> Tuple[Optional[str], ...]:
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
        sex_filters: Optional[List[str]] = None,
        age_filters: Optional[List[str]] = None,
        weight_filters: Optional[List[str]] = None,
        headless: bool = False,
    ):
        """Initialize the SegmentDownloader object.

        :param segment_id: The segment ID as a string
        :param sex_filters: List of sex categories to filter (None = all)
        :param age_filters: List of age categories to filter (None = all)
        :param weight_filters: List of weight categories to filter (None = all)
        :param headless: Run Firefox without a visible window

        :exception SegmentDownloaderException: If the driver can't be created."""
        self.segment_id: str = segment_id
        self.sex_filters: List[str] = sex_filters or CATEGORIES_SEX
        self.age_filters: List[str] = age_filters or CATEGORIES_AGE
        self.weight_filters: List[str] = weight_filters or CATEGORIES_WEIGHT
        self.completed_phase: int = 0
        self.completed_page: int = 0
        self.last_response: Optional[Dict[str, Any]] = None
        self.driver: Optional[webdriver.Firefox] = None
        self.driver = self._create_driver(headless)

        self.leaderboard_data: Dict[LeaderBoardFilterType, LeaderBoardType] = {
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

    def save_debug_info(self, directory: str = "debug") -> List[str]:
        """Save information for debugging: the last response of the leaderboard
        endpoint, the rendered HTML of the current page, a screenshot and a summary
        of the page structure without athlete names.

        Never raises: whatever can be saved is saved.

        :param directory: The directory to write the files to
        :return: The paths of the files written"""
        if self.driver is None:
            return []
        os.makedirs(directory, exist_ok=True)
        written: List[str] = []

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
            write_text(self.driver.execute_script(DEBUG_SUMMARY_SCRIPT))(path)

        def write_html(path: str) -> None:
            html = self.driver.execute_script(
                "return document.documentElement.outerHTML;"
            )
            write_text(html)(path)

        def write_screenshot(path: str) -> None:
            full_page = getattr(self.driver, "save_full_page_screenshot", None)
            if full_page is None or not full_page(path):
                if not self.driver.save_screenshot(path):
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
        driver: Optional[webdriver.Firefox] = None
        try:
            options = FirefoxOptions()
            if headless:
                options.add_argument("-headless")
            driver = webdriver.Firefox(options=options)
            driver.get("https://www.strava.com")

            with open(FILENAME_COOKIES, "rb") as file:
                cookies = pickle.load(file)
                for cookie in cookies:
                    cookie["secure"] = True
                    driver.add_cookie(cookie)

            driver.get(LOGIN_CHECK_URL)
            if urlsplit(driver.current_url).path.startswith("/login"):
                driver.quit()
                raise SegmentDownloaderException(
                    f"The cookies in {FILENAME_COOKIES} don't log in to Strava (any "
                    "more). Please run segment_downloader_authenticate again."
                )

            driver.set_script_timeout(TIMEOUT)
            return driver
        except WebDriverException as exc:
            if driver is not None:
                driver.quit()
            raise SegmentDownloaderException(
                f"Can't create the driver ({exc.msg})."
            ) from exc
        except (FileNotFoundError, IOError, pickle.PickleError) as exc:
            if driver is not None:
                driver.quit()
            raise SegmentDownloaderException(
                f"Can't load the cookies ({exc})."
            ) from exc

    def _open_segment_page(self) -> Dict[str, Any]:
        """Open the segment page and return the filters Strava offers for it.

        Opening the page also makes the browser's requests to the leaderboard
        endpoint same-origin requests with the session cookies.

        :return: The available filters with the keys "ageGroups" and
        "weightClasses" (lists of filter values such as "25_34")

        :exception SegmentDownloaderException: If the page can't be opened or isn't
        a segment page"""
        try:
            self.driver.get(SEGMENT_URL.format(segment_id=self.segment_id))
            page_props = self.driver.execute_script(PAGE_PROPS_SCRIPT)
        except WebDriverException as exc:
            raise SegmentDownloaderException(
                f"Can't open the page of segment {self.segment_id} ({exc.msg})."
            ) from exc

        try:
            filters = camelize(json.loads(page_props))["leaderboardFilters"]
        except (TypeError, ValueError, KeyError) as exc:
            raise SegmentDownloaderException(
                f"The page of segment {self.segment_id} has no leaderboard. Either "
                "the segment ID is invalid or Strava changed its page "
                f"({self.driver.current_url})."
            ) from exc
        return filters or {}

    def _fetch_leaderboard_page(self, phase: Phase, page: int) -> Dict[str, Any]:
        """Fetch one page of a leaderboard from Strava's endpoint.

        :param phase: The filters to apply
        :param page: The page number (starting at 1)
        :return: The response with the keys "leaderboard" (list of entries) and
        "totalCount" (number of entries of the whole leaderboard)

        :exception SegmentDownloaderException: If the request fails"""
        query = {**phase.query, "page": str(page)}
        url = (
            LEADERBOARD_API_PATH.format(segment_id=self.segment_id)
            + "?"
            + urlencode(query)
        )
        logger.debug("Fetching %s", url)
        try:
            result = self.driver.execute_async_script(FETCH_SCRIPT, url)
        except WebDriverException as exc:
            raise SegmentDownloaderException(
                f"Can't fetch the leaderboard ({exc.msg})."
            ) from exc

        status = result.get("status")
        body = result.get("body", "")
        self.last_response = {"url": url, "status": status, "body": body[:100000]}

        if status == 429:
            raise SegmentDownloaderException(
                "Strava's rate limit was exceeded. The progress is saved; continue "
                "later with --resume."
            )
        if status != 200:
            raise SegmentDownloaderException(
                f"Strava answered the leaderboard request with HTTP status {status}."
            )
        try:
            data = camelize(json.loads(body))
            if not isinstance(data.get("leaderboard"), list):
                raise ValueError("no leaderboard in the response")
        except (ValueError, AttributeError) as exc:
            raise SegmentDownloaderException(
                f"Unexpected answer to the leaderboard request ({exc})."
            ) from exc
        return data

    def _read_full_leaderboard(self, phase: Phase) -> None:
        """Read all pages of the leaderboard for the given phase.

        Starts after the pages already read (when resuming) and saves the state after
        every page, so an interrupted download can be resumed.

        :param phase: The phase to read

        :exception SegmentDownloaderException: If the leaderboard can't be read or
        the state can't be saved"""
        while True:
            if self.completed_page > 0 or self.completed_phase > 0:
                time.sleep(REQUEST_DELAY)

            data = self._fetch_leaderboard_page(phase, self.completed_page + 1)
            efforts = data["leaderboard"]
            total = data.get("totalCount") or 0

            entries = self.leaderboard_data[phase.key]
            entries.extend(parse_effort(effort) for effort in efforts)
            self.completed_page += 1
            self.save_state()

            if efforts:
                pages = math.ceil(total / len(efforts)) if total else "?"
                logger.info(
                    "  page %d/%s: %d of %d entries",
                    self.completed_page,
                    pages,
                    len(entries),
                    total,
                )
            if not efforts or len(entries) >= total:
                break

    @staticmethod
    def _is_available(phase: Phase, filters: Dict[str, Any]) -> bool:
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

        :exception SegmentDownloaderException: If the leaderboard can't be scraped or
        the data can't be written to a CSV file."""
        filters = self._open_segment_page()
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

        filter_sex_present = not self.sex_filters == CATEGORIES_SEX
        filter_age_present = not self.age_filters == CATEGORIES_AGE
        filter_weight_present = not self.weight_filters == CATEGORIES_WEIGHT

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
            "Wrote %d entries to leaderboard_%s.csv.",
            len(self.leaderboard_data[(None, None, None)]),
            self.segment_id,
        )

    def _add_attributes(self) -> None:
        """Add the attributes to the leaderboard data.

        The categories are looked up in dictionaries built once from the category
        leaderboards, so this runs in linear time."""
        age_index: Dict[Tuple[Optional[str], ...], Tuple[str, str]] = {}
        weight_index: Dict[Tuple[Optional[str], ...], Tuple[str, str]] = {}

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
                sex: Optional[str] = sex_weight[0]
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
        filename: str = f"leaderboard_{self.segment_id}.csv"

        try:
            with open(filename, "w", encoding="utf-8", newline="") as csvfile:
                writer = csv.DictWriter(csvfile, fieldnames=FIELD_NAMES)
                writer.writeheader()
                writer.writerows(self.leaderboard_data[(None, None, None)])
        except (OSError, csv.Error) as exc:
            raise SegmentDownloaderException(
                f"Can't write the leaderboard data to a CSV file ({exc})"
            ) from exc

    def save_state(self) -> None:
        """Save the progress and the data read so far to a JSON file.

        The file is replaced atomically, so an interruption while saving never
        leaves a broken state file behind.

        :exception SegmentDownloaderException: If the state can't be saved."""
        state: Dict[str, Any] = {
            "version": STATE_VERSION,
            "segment_id": self.segment_id,
            "sex_filters": self.sex_filters,
            "age_filters": self.age_filters,
            "weight_filters": self.weight_filters,
            "completed_phase": self.completed_phase,
            "completed_page": self.completed_page,
            "leaderboard_data": [
                {"sex": s, "age": a, "weight": w, "entries": entries}
                for (s, a, w), entries in self.leaderboard_data.items()
            ],
        }
        temp_file = f"{FILENAME_STATE}.tmp"
        try:
            with open(temp_file, "w", encoding="utf-8") as file:
                json.dump(state, file)
            os.replace(temp_file, FILENAME_STATE)
        except (OSError, TypeError, ValueError) as exc:
            raise SegmentDownloaderException(f"Can't save the state ({exc}).") from exc

    @staticmethod
    def read_state() -> Dict[str, Any]:
        """Read the saved state without creating a driver.

        :return: The saved state

        :exception SegmentDownloaderException: If the state can't be read."""
        if not os.path.exists(FILENAME_STATE) and os.path.exists(FILENAME_STATE_LEGACY):
            raise SegmentDownloaderException(
                f"Found a state file ({FILENAME_STATE_LEGACY}) from an older version, "
                "which can't be resumed. Please start the download again without "
                "--resume."
            )
        try:
            with open(FILENAME_STATE, encoding="utf-8") as file:
                state = json.load(file)
        except (OSError, ValueError) as exc:
            raise SegmentDownloaderException(f"Can't load the state ({exc}).") from exc

        if not isinstance(state, dict) or state.get("version") != STATE_VERSION:
            raise SegmentDownloaderException(
                f"The state file {FILENAME_STATE} is from another version of this "
                "program and can't be resumed. Please start the download again "
                "without --resume."
            )
        missing = [key for key in STATE_KEYS if key not in state]
        if missing:
            raise SegmentDownloaderException(
                f"Invalid state file {FILENAME_STATE} (missing {', '.join(missing)})."
            )
        return state

    @classmethod
    def load_state(cls, headless: bool = False) -> "SegmentDownloader":
        """Create a SegmentDownloader object from the saved state.

        :param headless: Run Firefox without a visible window
        :return: The SegmentDownloader object

        :exception SegmentDownloaderException: If the state can't be loaded or the
        driver can't be created."""
        state = cls.read_state()
        try:
            segment_id = state["segment_id"]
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
                f"Invalid state file {FILENAME_STATE} ({exc})."
            ) from exc

        downloader = cls(segment_id, headless=headless, **filters)
        downloader.completed_phase = completed_phase
        downloader.completed_page = completed_page
        downloader.leaderboard_data.update(leaderboard_data)
        return downloader

    @staticmethod
    def remove_state() -> None:
        """Remove the state file after a successful download."""
        try:
            os.remove(FILENAME_STATE)
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise SegmentDownloaderException(
                f"Can't remove the state file ({exc})."
            ) from exc
