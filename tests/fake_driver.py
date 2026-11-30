"""A simulated WebDriver modelling Strava's segment leaderboard.

The leaderboard is shown in pages of PER_PAGE entries and can be filtered by sex,
age group and weight group. Changing the page or a filter replaces the table, so
references to old table rows become stale, as in the browser.
"""

from typing import Dict, List, Optional
from urllib.parse import parse_qs, urlsplit

from selenium.common.exceptions import (
    NoSuchElementException,
    StaleElementReferenceException,
)
from selenium.webdriver.common.by import By

from segment_downloader import downloader
from segment_downloader.constants import (
    CATEGORIES_AGE,
    CATEGORIES_SEX,
    CATEGORIES_WEIGHT,
)

PER_PAGE = 25
ROWS_XPATH = '//*[@id="results"]/table/tbody/tr'
SEGMENT_ID = "42"


def make_athletes(count: int) -> List[Dict[str, Optional[str]]]:
    """Create athletes; some have no age group or no weight group."""
    return [
        {
            "name": f"Athlete {i}",
            "sex": CATEGORIES_SEX[i % 2],
            "age": CATEGORIES_AGE[(i // 2) % len(CATEGORIES_AGE)] if i % 11 else None,
            "weight": CATEGORIES_WEIGHT[(i // 3) % len(CATEGORIES_WEIGHT)]
            if i % 13
            else None,
        }
        for i in range(count)
    ]


class FakeElement:
    def __init__(self, driver: "FakeDriver", kind: str, text: str = ""):
        self.driver = driver
        self.kind = kind
        self.text = text
        self.generation = driver.generation

    def is_enabled(self) -> bool:
        if self.kind == "row" and self.generation != self.driver.generation:
            raise StaleElementReferenceException("stale element")
        return True

    def is_displayed(self) -> bool:
        return self.is_enabled()

    def get_attribute(self, name: str) -> str:
        assert name == "href"
        return self.driver.next_href

    def click(self) -> None:
        self.driver.click(self)


class FakeDriver:
    """Simulated Firefox driver. Set interrupt_at to raise KeyboardInterrupt at the
    n-th table read, menus_missing to make the filter drop-down menus unfindable and
    missing_options to make filter options unavailable."""

    def __init__(self, athletes: List[Dict[str, Optional[str]]]):
        self.athletes = athletes
        self.generation = 0
        self.state: Dict[str, object] = {}
        self.next_href_override: Optional[str] = None
        self.table_reads = 0
        self.interrupt_at: Optional[int] = None
        self.menus_missing = False
        self.missing_options: List[str] = []
        self.javascript_clicks: List[str] = []
        self.no_table = False
        self.current_url = "about:blank"
        self.title = ""

    # --- navigation ---------------------------------------------------------

    def get(self, url: str) -> None:
        assert url == downloader.SEGMENT_URL.format(segment_id=SEGMENT_ID), url
        self.state = {"sex": None, "age": None, "weight": None, "page": 1}
        self.current_url = url
        self.title = "Segment | Strava"
        self.reload()

    def reload(self, **change) -> None:
        self.state.update(change)
        self.next_href_override = None
        self.generation += 1

    def click(self, element: FakeElement) -> None:
        if element.kind == "next":
            page = int(parse_qs(urlsplit(self.next_href).query)["page"][0])
            self.reload(page=page)
        elif element.kind == "filter":
            for field, values in (
                ("sex", CATEGORIES_SEX),
                ("age", CATEGORIES_AGE),
                ("weight", CATEGORIES_WEIGHT),
            ):
                if element.text in values:
                    self.reload(**{field: element.text}, page=1)

    # --- leaderboard --------------------------------------------------------

    def visible_athletes(self) -> List[Dict[str, Optional[str]]]:
        return [
            a
            for a in self.athletes
            if all(
                self.state[k] is None or a[k] == self.state[k]
                for k in ("sex", "age", "weight")
            )
        ]

    def page_count(self) -> int:
        return max(1, -(-len(self.visible_athletes()) // PER_PAGE))

    @property
    def next_href(self) -> str:
        # "page" is deliberately the last parameter
        return (
            self.next_href_override
            or f"https://www.strava.com/segments/{SEGMENT_ID}/leaderboard"
            f"?filter=overall&page={self.state['page'] + 1}"
        )

    # --- element lookup -----------------------------------------------------

    def find_element(self, by: str, value: str) -> FakeElement:
        elements = self.find_elements(by, value)
        if not elements:
            raise NoSuchElementException(f"{by}={value}")
        return elements[0]

    def find_elements(self, by: str, value: str) -> List[FakeElement]:
        if by == By.XPATH and value == ROWS_XPATH:
            return [] if self.no_table else [FakeElement(self, "row")]
        if by == By.LINK_TEXT and value == "→":
            if self.state["page"] < self.page_count():
                return [FakeElement(self, "next")]
            return []
        if by == By.CSS_SELECTOR:
            return [] if self.menus_missing else [FakeElement(self, "menu")]
        if by == By.LINK_TEXT:
            if self.menus_missing or value in self.missing_options:
                return []
            return [FakeElement(self, "filter", value)]
        if by == By.XPATH and value.startswith("//a[normalize-space(.)="):
            option = value.split('="', 1)[1].rsplit('"', 1)[0]
            if option in self.missing_options:
                return []
            return [FakeElement(self, "filter", option)]
        raise AssertionError(f"unexpected lookup {by}={value}")

    # --- scripts ------------------------------------------------------------

    def execute_script(self, script: str, *args):
        if script == downloader.READ_TABLE_SCRIPT and self.no_table:
            return None
        if script == downloader.DEBUG_SUMMARY_SCRIPT:
            return f"URL: {self.current_url}\nTitle: {self.title}"
        if script == "return document.documentElement.outerHTML;":
            return "<html><body>fake page</body></html>"
        if script == downloader.READ_TABLE_SCRIPT:
            self.table_reads += 1
            if self.interrupt_at == self.table_reads:
                raise KeyboardInterrupt
            page = int(self.state["page"])
            athletes = self.visible_athletes()[(page - 1) * PER_PAGE : page * PER_PAGE]
            rows = [
                [
                    str(rank),
                    a["name"],
                    "Nov 1, 2026",
                    "30.5 km/h",
                    "150 bpm",
                    "1,050 W Power Meter",
                    "5:00",
                ]
                for rank, a in enumerate(athletes, start=1)
            ] or [["No results found"]]
            head = ["Rank", "Name", "Date", "Speed", "HR", "Power", "Time"]
            return {"head": head, "rows": rows}
        if "setAttribute('href'" in script:
            self.next_href_override = script.split("setAttribute('href', '")[1][:-2]
            return None
        if script == "arguments[0].click();":
            self.javascript_clicks.append(args[0].text)
            self.click(args[0])
            return None
        raise AssertionError(f"unexpected script {script}")

    def save_screenshot(self, path: str) -> bool:
        with open(path, "wb") as file:
            file.write(b"PNG")
        return True

    def quit(self) -> None:
        pass
