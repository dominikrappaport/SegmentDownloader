"""Download the full leaderboard for a given Strava segment including the categorical
information and write the results in a CSV file.

Written by Dominik Rappaport, dominik@rappaport.at, 2024
"""

import csv
import json
import logging
import os
import pickle
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

from selenium import webdriver
from selenium.common.exceptions import (
    NoSuchElementException,
    TimeoutException,
    WebDriverException,
)
from selenium.webdriver.common.by import By
from selenium.webdriver.firefox.options import Options as FirefoxOptions
from selenium.webdriver.remote.webelement import WebElement
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from .constants import (
    CATEGORIES_AGE,
    CATEGORIES_SEX,
    CATEGORIES_WEIGHT,
    FILENAME_COOKIES,
    FILENAME_STATE,
    FILENAME_STATE_LEGACY,
)
from .exceptions import SegmentDownloaderException

LeaderBoardType = List[Dict[str, Optional[str]]]
LeaderBoardFilterType = Tuple[Optional[str], Optional[str], Optional[str]]

STATE_VERSION = 1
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
# browser's language. Parsing the table and selecting filters by their link texts
# rely on that.
SEGMENT_URL = "https://www.strava.com/segments/{segment_id}?hl=en-US"
# Logged-out users are redirected from this page to the login page.
LOGIN_CHECK_URL = "https://www.strava.com/dashboard"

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

# Matches a number such as "30.5", "150" or "1,234"
NUMBER_PATTERN = re.compile(r"\d[\d,]*(?:\.\d+)?")

# Maximum time (in seconds) to wait for Strava to load a page or apply a filter
TIMEOUT = 30

# The fields scraped from the leaderboard table. Together they identify an entry
# when matching the overall leaderboard against the category leaderboards.
SCRAPED_FIELDS = ("Name", "Date", "Speed", "Heart rate", "Power", "VAM", "Time")

# JavaScript returning the texts of the leaderboard table in a single round trip
# instead of one WebDriver call per cell.
READ_TABLE_SCRIPT = """
const results = document.getElementById("results");
const table = results && results.querySelector(":scope > table");
if (!table) {
    return null;
}
const texts = (row, cell) =>
    Array.from(row.querySelectorAll(":scope > " + cell), (c) => c.innerText.trim());
const head = table.querySelector(":scope > thead > tr");
return {
    head: head ? texts(head, "th") : [],
    rows: Array.from(table.querySelectorAll(":scope > tbody > tr"), (r) => texts(r, "td")),
};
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


def build_phases(
    sex_filters: List[str], age_filters: List[str], weight_filters: List[str]
) -> List[Phase]:
    """Return the phases to scrape in order: overall, sex/age, sex/weight."""
    return (
        [Phase()]
        + [Phase(sex=s, age=a) for s in sex_filters for a in age_filters]
        + [Phase(sex=s, weight=w) for s in sex_filters for w in weight_filters]
    )


def entry_key(entry: Dict[str, Optional[str]]) -> Tuple[Optional[str], ...]:
    """Return a hashable key identifying a leaderboard entry."""
    return tuple(entry[field] for field in SCRAPED_FIELDS)


def parse_number(text: str) -> Optional[str]:
    """Return the first number in a text without thousands separators.

    The unit (km/h, mi/h, bpm, W, ...) is ignored, so this works for metric and
    imperial units alike. Returns None if the text contains no number (e.g. "-").
    """
    match = NUMBER_PATTERN.search(text)
    return match.group().replace(",", "") if match else None


def parse_row(cells: List[str], is_climb: bool) -> Dict[str, Optional[str]]:
    """Convert the cell texts of a leaderboard row into an entry.

    :param cells: The texts of the row's cells
    :param is_climb: Whether the leaderboard has a VAM column
    :return: The leaderboard entry

    :exception IndexError: If the row has fewer cells than expected"""
    hr_column = cells[4]
    power_column = cells[5]

    if is_climb:
        vam = parse_number(cells[6])
        time_to_finish = cells[7]
    else:
        vam = None
        time_to_finish = cells[6]

    return {
        "Name": cells[1],
        "Date": cells[2],
        "Speed": parse_number(cells[3]),
        "Heart rate": parse_number(hr_column),
        # Only power measured with a power meter is exported, not Strava's estimate
        "Power": parse_number(power_column)
        if power_column.endswith("Power Meter")
        else None,
        "VAM": vam,
        "Time": time_to_finish,
    }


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
        """Save the current page for debugging: the rendered HTML, a screenshot and
        a summary of the page structure without athlete names.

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

    def _go_to_segment_page(self) -> None:
        """Navigate to the segment page.

        :exception SegmentDownloaderException: If the segment page can't be retrieved"""
        try:
            self.driver.get(SEGMENT_URL.format(segment_id=self.segment_id))
            self._wait_for_results()
        except WebDriverException as exc:
            raise SegmentDownloaderException(
                f"Can't retrieve the segment page "
                f"for segment {self.segment_id} ({exc.msg})."
            ) from exc

    def _go_to_leaderboard_page(self) -> None:
        """Jump forward to the given leaderboard page.

        Note: Strava's website requires this rather strange methode to manipulate the next page
        button's link target. If we just call the URL it refers it won't work."""
        button = self.driver.find_element(By.LINK_TEXT, "→")
        url = urlsplit(button.get_attribute("href"))
        query = parse_qs(url.query, keep_blank_values=True)
        query["page"] = [str(self.completed_page + 1)]
        new_href = urlunsplit(url._replace(query=urlencode(query, doseq=True)))

        self.driver.execute_script(
            f'document.getElementById("results").getElementsByClassName("next_page")'
            f"[0].children[0].setAttribute('href', '{new_href}')"
        )
        self._click_and_wait_for_results(button)

    def _wait_for_results(self) -> None:
        """Wait until the leaderboard table is present.

        Times out silently: if there is no table, reading it reports the error."""
        try:
            WebDriverWait(self.driver, TIMEOUT).until(
                EC.presence_of_element_located(
                    (By.XPATH, '//*[@id="results"]/table/tbody/tr')
                )
            )
        except TimeoutException:
            logger.debug(
                "No leaderboard table appeared within %s s on %s (title: %r).",
                TIMEOUT,
                self.driver.current_url,
                self.driver.title,
            )

    def _click_and_wait_for_results(
        self, element: WebElement, use_javascript: bool = False
    ) -> None:
        """Click an element that reloads the leaderboard and wait for the new table.

        Strava replaces the table when changing pages or filters, so the old table
        becoming stale signals that the new one has been loaded.

        :param element: The element to click
        :param use_javascript: Click via JavaScript, which also works for hidden
        elements

        :exception TimeoutException: If the leaderboard doesn't reload in time"""
        old_rows = self.driver.find_elements(
            By.XPATH, '//*[@id="results"]/table/tbody/tr'
        )
        if use_javascript:
            self.driver.execute_script("arguments[0].click();", element)
        else:
            element.click()
        if old_rows:
            WebDriverWait(self.driver, TIMEOUT).until(EC.staleness_of(old_rows[0]))
        self._wait_for_results()

    def _click_when_clickable(self, by: str, value: str) -> None:
        """Wait until an element is clickable and click it."""
        WebDriverWait(self.driver, TIMEOUT).until(
            EC.element_to_be_clickable((by, value))
        ).click()

    def _select_filter(self, menu_selector: str, option: str) -> None:
        """Select a filter option and wait for the filtered leaderboard.

        Opens the filter's drop-down menu and clicks the option. If the menu can't
        be found (e.g. because Strava changed the page layout), the option's link is
        looked up by its text and clicked via JavaScript instead.

        :param menu_selector: CSS selector of the button opening the drop-down menu
        :param option: The text of the option to select

        :exception WebDriverException: If the option can't be selected"""
        try:
            self._click_when_clickable(By.CSS_SELECTOR, menu_selector)
            element = WebDriverWait(self.driver, TIMEOUT).until(
                EC.element_to_be_clickable((By.LINK_TEXT, option))
            )
            use_javascript = False
        except (TimeoutException, NoSuchElementException):
            # Unlike LINK_TEXT, this also finds links in closed (hidden) menus
            candidates = self.driver.find_elements(
                By.XPATH, f'//a[normalize-space(.)="{option}"]'
            )
            if not candidates:
                raise
            element = candidates[0]
            use_javascript = True
            logger.debug("Selecting filter %r via JavaScript.", option)

        self._click_and_wait_for_results(element, use_javascript)

    def _read_table(self) -> LeaderBoardType:
        """Read the current page's result table.

        :return: A list of dictionaries with the leaderboard's current page's data

        :exception SegmentDownloaderException: If the table can't be read"""
        try:
            table = self.driver.execute_script(READ_TABLE_SCRIPT)
            if table is None:
                raise IndexError("no leaderboard table found")

            rows: List[List[str]] = table["rows"]
            head: List[str] = table["head"]

            if rows[0][0] == "No results found":
                return []

            is_climb = len(head) > 6 and head[6] == "VAM"

            return [parse_row(cells, is_climb) for cells in rows]
        except WebDriverException as exc:
            raise SegmentDownloaderException(
                f"Can't read the leaderboard table ({exc.msg})."
            ) from exc
        except IndexError as exc:
            raise SegmentDownloaderException(
                f"Can't read the leaderboard table ({exc}). Either Strava changed the document structure or, more likely, an invalid segment ID was provided."
            ) from exc

    def _read_full_tables(self, phase: Phase) -> None:
        """Read all pages of the leaderboard for the given phase.

        Starts after the pages already read (when resuming) and saves the state after
        every page, so an interrupted download can be resumed.

        :param phase: The phase to read

        :exception SegmentDownloaderException: If the table can't be read or
        the state can't be saved"""
        try:
            self._apply_filters(phase)
        except WebDriverException as exc:
            # Kept as a warning instead of an error: not every segment offers every
            # category.
            logger.warning(
                "Can't apply the filter (%s), skipping this category. Its athletes "
                "will have no %s in the CSV file. (%s)",
                phase.label,
                "age group" if phase.age else "weight group",
                exc.msg,
            )
            return

        try:
            if self.completed_page > 0:
                self._go_to_leaderboard_page()
        except WebDriverException as exc:
            raise SegmentDownloaderException(
                f"Can't jump to page {self.completed_page + 1} ({exc.msg})."
            ) from exc

        while True:
            try:
                current_page = self._read_table()

                self.leaderboard_data[phase.key].extend(current_page)
                self.completed_page += 1
                self.save_state()
                logger.info(
                    "  page %d: %d entries",
                    self.completed_page,
                    len(self.leaderboard_data[phase.key]),
                )

                next_button = self.driver.find_element(By.LINK_TEXT, "→")
                self._click_and_wait_for_results(next_button)
            except NoSuchElementException:
                break
            except WebDriverException as exc:
                raise SegmentDownloaderException(
                    f"Can't navigate to the next page ({exc.msg})."
                ) from exc

    def _apply_filters(self, phase: Phase) -> None:
        """Apply the phase's filters to the leaderboard view."""
        if phase.age is not None:
            self._select_filter(".list-unstyled:nth-child(5) .expand", phase.age)
        if phase.weight is not None:
            self._select_filter(".list-unstyled:nth-child(6) .expand", phase.weight)
        if phase.sex is not None:
            self._select_filter(".text-nowrap:nth-child(4) .btn", phase.sex)

    def scrape_leaderboard(self) -> None:
        """Scrape the leaderboard, add the categories and write the data to a CSV file.

        Phases completed earlier (when resuming) are skipped. The state file is
        removed once the CSV file has been written.

        :exception SegmentDownloaderException: If the leaderboard can't be scraped or
        the data can't be written to a CSV file."""
        try:
            phases = build_phases(
                self.sex_filters, self.age_filters, self.weight_filters
            )

            for number, phase in enumerate(phases, start=1):
                if number <= self.completed_phase:
                    continue
                logger.info("Phase %d/%d: %s", number, len(phases), phase.label)
                self._go_to_segment_page()
                self._read_full_tables(phase)

                self.completed_phase += 1
                self.completed_page = 0
                self.save_state()

            self._add_attributes()

            filter_sex_present = not self.sex_filters == CATEGORIES_SEX
            filter_age_present = not self.age_filters == CATEGORIES_AGE
            filter_weight_present = not self.weight_filters == CATEGORIES_WEIGHT
            filter_present = (
                filter_sex_present or filter_age_present or filter_weight_present
            )

            if filter_present:

                def match_cli_filters(entry) -> bool:
                    return (
                        (not filter_sex_present or entry["Sex"] in self.sex_filters)
                        and (
                            not filter_age_present
                            or entry["Age group"] in self.age_filters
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
        except WebDriverException as exc:
            raise SegmentDownloaderException(
                f"Can't scrape the leaderboard ({exc.msg})."
            ) from exc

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
        field_names: List[str] = [
            "Position",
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
        ]
        filename: str = f"leaderboard_{self.segment_id}.csv"

        try:
            with open(filename, "w", encoding="utf-8", newline="") as csvfile:
                writer = csv.DictWriter(csvfile, fieldnames=field_names)
                writer.writeheader()
                writer.writerows(self.leaderboard_data[(None, None, None)])
        except (IOError, csv.Error) as exc:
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
                f"Unsupported state file format in {FILENAME_STATE}."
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
