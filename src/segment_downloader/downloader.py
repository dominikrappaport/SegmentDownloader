"""Download the full leaderboard for a given Strava segment including the categorical
information and write the results in a CSV file.

Written by Dominik Rappaport, dominik@rappaport.at, 2024
"""

import csv
import pickle
from typing import Dict, List, Optional, Tuple

from selenium import webdriver
from selenium.common.exceptions import (
    NoSuchElementException,
    TimeoutException,
    WebDriverException,
)
from selenium.webdriver.common.by import By
from selenium.webdriver.remote.webelement import WebElement
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from .constants import (
    CATEGORIES_AGE,
    CATEGORIES_SEX,
    CATEGORIES_WEIGHT,
    FILENAME_COOKIES,
    FILENAME_STATE,
)
from .exceptions import SegmentDownloaderException

LeaderBoardType = List[Dict[str, Optional[str]]]
LeaderBoardFilterType = Tuple[Optional[str], Optional[str], Optional[str]]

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


def entry_key(entry: Dict[str, Optional[str]]) -> Tuple[Optional[str], ...]:
    """Return a hashable key identifying a leaderboard entry."""
    return tuple(entry[field] for field in SCRAPED_FIELDS)


def parse_row(cells: List[str], is_climb: bool) -> Dict[str, Optional[str]]:
    """Convert the cell texts of a leaderboard row into an entry.

    :param cells: The texts of the row's cells
    :param is_climb: Whether the leaderboard has a VAM column
    :return: The leaderboard entry

    :exception IndexError: If the row has fewer cells than expected"""
    hr_column = cells[4]
    power_column = cells[5]

    if is_climb:
        vam: Optional[str] = cells[6].replace(",", "")
        time_to_finish = cells[7]
    else:
        vam = None
        time_to_finish = cells[6]

    return {
        "Name": cells[1],
        "Date": cells[2],
        "Speed": cells[3][:-5],
        "Heart rate": hr_column[:-4] if hr_column != "-" else None,
        "Power": power_column[:-14] if power_column.endswith("Power Meter") else None,
        "VAM": vam,
        "Time": time_to_finish,
    }


class SegmentDownloader:
    """Implements all methods to download the leaderboard from Strava."""

    def __init__(
        self,
        segment_id: str,
        sex_filters: Optional[List[str]] = None,
        age_filters: Optional[List[str]] = None,
        weight_filters: Optional[List[str]] = None,
    ):
        """Initialize the SegmentDownloader object.

        :param segment_id: The segment ID as a string
        :param sex_filters: List of sex categories to filter (None = all)
        :param age_filters: List of age categories to filter (None = all)
        :param weight_filters: List of weight categories to filter (None = all)

        :exception SegmentDownloaderException: If the driver can't be created."""
        self.segment_id: str = segment_id
        self.sex_filters: List[str] = sex_filters or CATEGORIES_SEX
        self.age_filters: List[str] = age_filters or CATEGORIES_AGE
        self.weight_filters: List[str] = weight_filters or CATEGORIES_WEIGHT
        self.completed_phase: int = 0
        self.completed_page: int = 0
        self.driver = None
        self.driver: webdriver.Firefox = self.__create_driver()

        self.leaderboard_data: Dict[LeaderBoardFilterType, LeaderBoardType] = {
            (None, None, None): []
        }

        for s in CATEGORIES_SEX:
            for a in CATEGORIES_AGE:
                self.leaderboard_data[(s, a, None)] = []

        for s in CATEGORIES_SEX:
            for w in CATEGORIES_WEIGHT:
                self.leaderboard_data[(s, None, w)] = []

    def __del__(self):
        """Close the driver.

        :exception SegmentDownloaderException: If the driver can't be closed."""
        try:
            if self.driver is not None:
                self.driver.quit()
        except WebDriverException as exc:
            raise SegmentDownloaderException(
                f"Can't close the driver ({exc.msg})."
            ) from exc

    def __getstate__(self):
        """Return the state of the object for pickling. We need to override this methode to
        exclude the driver object from the state."""
        state = self.__dict__.copy()
        del state["driver"]
        return state

    def __setstate__(self, state):
        """Set the state of the object for unpickling. We need to override this method to
        recreate the driver object."""
        self.__dict__.update(state)
        self.driver = self.__create_driver()

    @staticmethod
    def __create_driver() -> webdriver.Firefox:
        """Login to Strava using the cookies and return the driver.

        :return: The driver

        :exception SegmentDownloaderException: If the driver can't be created or"""
        driver: Optional[webdriver.Firefox] = None
        try:
            driver = webdriver.Firefox()
            driver.get("https://www.strava.com")

            with open(FILENAME_COOKIES, "rb") as file:
                cookies = pickle.load(file)
                for cookie in cookies:
                    cookie["secure"] = True
                    driver.add_cookie(cookie)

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

    def __go_to_segment_page(self) -> None:
        """Navigate to the segment page.

        :exception SegmentDownloaderException: If the segment page can't be retrieved"""
        try:
            self.driver.get(f"https://www.strava.com/segments/{self.segment_id}")
            self.__wait_for_results()

            if self.completed_page > 0:
                self.__go_to_leaderboard_page()
        except WebDriverException as exc:
            raise SegmentDownloaderException(
                f"Can't retrieve the segment page "
                f"for segment {self.segment_id} ({exc.msg})."
            ) from exc

    def __go_to_leaderboard_page(self) -> None:
        """Jump forward to the given leaderboard page.

        Note: Strava's website requires this rather strange methode to manipulate the next page
        button's link target. If we just call the URL it refers it won't work."""
        button = self.driver.find_element(By.LINK_TEXT, "→")
        old_href = button.get_attribute("href")

        left = old_href.find("page=") + 5
        right = old_href[left:].find("&")

        new_href = (
            old_href[:left] + str(self.completed_page + 1) + old_href[left:][right:]
        )

        self.driver.execute_script(
            f'document.getElementById("results").getElementsByClassName("next_page")'
            f"[0].children[0].setAttribute('href', '{new_href}')"
        )
        self.__click_and_wait_for_results(button)

    def __wait_for_results(self) -> None:
        """Wait until the leaderboard table is present.

        Times out silently: if there is no table, reading it reports the error."""
        try:
            WebDriverWait(self.driver, TIMEOUT).until(
                EC.presence_of_element_located(
                    (By.XPATH, '//*[@id="results"]/table/tbody/tr')
                )
            )
        except TimeoutException:
            pass

    def __click_and_wait_for_results(self, element: WebElement) -> None:
        """Click an element that reloads the leaderboard and wait for the new table.

        Strava replaces the table when changing pages or filters, so the old table
        becoming stale signals that the new one has been loaded.

        :exception TimeoutException: If the leaderboard doesn't reload in time"""
        old_rows = self.driver.find_elements(
            By.XPATH, '//*[@id="results"]/table/tbody/tr'
        )
        element.click()
        if old_rows:
            WebDriverWait(self.driver, TIMEOUT).until(EC.staleness_of(old_rows[0]))
        self.__wait_for_results()

    def __click_when_clickable(self, by: str, value: str) -> None:
        """Wait until an element is clickable and click it."""
        WebDriverWait(self.driver, TIMEOUT).until(
            EC.element_to_be_clickable((by, value))
        ).click()

    def __click_filter(self, by: str, value: str) -> None:
        """Wait until a filter option is clickable, click it and wait for the
        filtered leaderboard."""
        element = WebDriverWait(self.driver, TIMEOUT).until(
            EC.element_to_be_clickable((by, value))
        )
        self.__click_and_wait_for_results(element)

    def __read_table(self) -> LeaderBoardType:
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

    def __read_full_tables(self, filters: Dict[str, str]) -> None:
        """Read the full table

        :param filters: The filters to apply to the table

        :exception SegmentDownloaderException: If the table can't be read or
        the filters can't be applied"""
        sex: Optional[str] = filters["sex"] if "sex" in filters else None
        age: Optional[str] = filters["age"] if "age" in filters else None
        weight: Optional[str] = filters["weight"] if "weight" in filters else None

        try:
            self.__apply_filters(filters)
        except WebDriverException as exc:
            return

        while True:
            try:
                current_page = self.__read_table()

                self.leaderboard_data[(sex, age, weight)].extend(current_page)

                self.completed_page += 1

                next_button = self.driver.find_element(By.LINK_TEXT, "→")
                self.__click_and_wait_for_results(next_button)
            except NoSuchElementException:
                break
            except WebDriverException as exc:
                raise SegmentDownloaderException(
                    f"Can't navigate to the next page ({exc.msg})."
                ) from exc

    def __apply_filters(self, filters: Dict[str, str]) -> None:
        """Apply the filters to the leaderboard view."""
        if "age" in filters:
            self.__click_when_clickable(
                By.CSS_SELECTOR, ".list-unstyled:nth-child(5) .expand"
            )
            self.__click_filter(By.LINK_TEXT, filters["age"])
        if "weight" in filters:
            self.__click_when_clickable(
                By.CSS_SELECTOR, ".list-unstyled:nth-child(6) .expand"
            )
            self.__click_filter(By.LINK_TEXT, filters["weight"])
        if "sex" in filters:
            self.__click_when_clickable(
                By.CSS_SELECTOR, ".text-nowrap:nth-child(4) .btn"
            )
            self.__click_filter(By.LINK_TEXT, filters["sex"])

    def __scrape_current_leaderboard(
        self, filters: Dict[str, str], phase_counter: int
    ) -> None:
        """Scape the leaderboard and return the dictionary.

        :param filters: The filters to apply to the table
        :param phase_counter: The current phase
        :return: A list of dictionaries with the leaderboard data

        :exception SegmentDownloaderException: If the leaderboard can't be scraped"""
        if self.completed_phase < phase_counter:
            self.__go_to_segment_page()

            self.__read_full_tables(filters)

            self.completed_phase += 1
            self.completed_page = 0

    def scrape_leaderboard(self) -> None:
        """Scrape the leaderboard, add the categories and write the data to a CSV file.

        :exception SegmentDownloaderException: If the leaderboard can't be scraped or
        the data can't be written to a CSV file."""
        try:
            phase_counter: int = 1
            self.__scrape_current_leaderboard({}, phase_counter)
            phase_counter += 1

            for s in self.sex_filters:
                for a in self.age_filters:
                    self.__scrape_current_leaderboard(
                        {"sex": s, "age": a}, phase_counter
                    )
                    phase_counter += 1

            for s in self.sex_filters:
                for w in self.weight_filters:
                    self.__scrape_current_leaderboard(
                        {"sex": s, "weight": w}, phase_counter
                    )
                    phase_counter += 1

            self.__add_attributes()

            # TODO filter out attributes not matching the selected filters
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

            self.__write_to_csv()
        except WebDriverException as exc:
            raise SegmentDownloaderException(
                f"Can't scrape the leaderboard ({exc.msg})."
            ) from exc

    def __add_attributes(self) -> None:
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

    def __write_to_csv(self) -> None:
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
        """Save the current state of the SegmentDownloader object.

        :exception SegmentDownloaderException: If the state can't be saved."""
        try:
            with open(FILENAME_STATE, "wb") as file:
                pickle.dump(self, file)
        except (IOError, pickle.PickleError) as exc:
            raise SegmentDownloaderException(f"Can't save the state ({exc}).") from exc

    @staticmethod
    def load_state() -> "SegmentDownloader":
        """Load the state of the SegmentDownloader object.

        :return: The SegmentDownloader object

        :exception SegmentDownloaderException: If the state can't be loaded."""
        try:
            with open(FILENAME_STATE, "rb") as file:
                return pickle.load(file)
        except (IOError, pickle.PickleError) as exc:
            raise SegmentDownloaderException(f"Can't load the state ({exc}).") from exc
