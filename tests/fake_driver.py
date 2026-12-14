"""A simulated WebDriver modelling Strava's segment page and leaderboard endpoint.

The segment page embeds the available filters (like Strava's __NEXT_DATA__), and
/frontend/segments/{id}/leaderboard returns pages of PER_PAGE entries filtered by
gender, age group or weight class, in the format Strava uses.
"""

import json
import math
from typing import Any
from urllib.parse import parse_qs, urlsplit

from segment_downloader import downloader
from segment_downloader.constants import (
    AGE_GROUP_FILTER_VALUES,
    CATEGORIES_AGE,
    CATEGORIES_SEX,
    CATEGORIES_WEIGHT,
    GENDER_FILTER_VALUES,
    WEIGHT_CLASS_FILTER_VALUES,
)

PER_PAGE = 25
STRAVA = "https://www.strava.com"


def blocked_answer(
    status: int,
    body: str = "Too Many Requests",
    content_type: str = "text/plain",
    retry_after: str | None = None,
    url: str | None = None,
) -> dict[str, Any]:
    """An answer of the leaderboard endpoint as FETCH_SCRIPT returns it."""
    answer = {
        "status": status,
        "body": body,
        "contentType": content_type,
        "retryAfter": retry_after,
    }
    if url is not None:
        answer["url"] = url
    return answer


SEGMENT_ID = "42"


def make_athletes(count: int) -> list[dict[str, Any]]:
    """Create athletes; some have no age group or no weight group, one is hidden
    (no athlete ID) and two share a name."""
    athletes = []
    for i in range(count):
        athletes.append(
            {
                "id": None if i == 17 else 1000 + i,
                "activity": 19038022314 + i,
                "name": "Same Name" if i in (3, 4) else f"Athlete {i}",
                "sex": CATEGORIES_SEX[i % 2],
                "age": CATEGORIES_AGE[(i // 2) % len(CATEGORIES_AGE)]
                if i % 11
                else None,
                "weight": CATEGORIES_WEIGHT[(i // 3) % len(CATEGORIES_WEIGHT)]
                if i % 13
                else None,
                "elapsed": 800 + 7 * i,
                "hr": None if i % 4 == 0 else 140.4 + i,
                "watts": None if i % 5 == 0 else 200.6 + i,
                "power_meter": i % 3 != 0,
            }
        )
    return athletes


def effort_json(athlete: dict[str, Any], rank: int, snake_case: bool) -> dict:
    effort = {
        "rank": rank,
        "avatar": None,
        "badge": None,
        "displayName": athlete["name"],
        "athleteId": athlete["id"],
        "athleteIdStr": str(athlete["id"]) if athlete["id"] else None,
        "startDateLocal": "2026-06-23T16:58:02Z",
        "effortId": 3504544850095228000 + athlete["activity"],
        "activityId": athlete["activity"],
        "activityIdStr": str(athlete["activity"]),
        "isPrivateEffort": False,
        "avgSpeed": 5893.0 / athlete["elapsed"],
        "avgHr": athlete["hr"],
        "avgWatts": athlete["watts"],
        "showWattsIcon": athlete["power_meter"] and athlete["watts"] is not None,
        "vam": 259.0 / athlete["elapsed"] * 3600,
        "elapsedTime": athlete["elapsed"],
    }
    if snake_case:
        effort = {
            "".join("_" + c.lower() if c.isupper() else c for c in k): v
            for k, v in effort.items()
        }
    return effort


class FakeDriver:
    """Simulated Firefox driver.

    interrupt_at: raise KeyboardInterrupt at the n-th leaderboard request
    fail_requests: answer these leaderboard requests (numbers, starting at 1) with
        `failure` instead of data; fail_at is a shortcut for a single request
    failure: the answer to failing requests, as FETCH_SCRIPT returns it
    empty_requests: answer these requests with an empty page (silent block)
    repeat_requests: answer these requests with the first page again
    shift_before: before this request, a new athlete takes the lead (the
        leaderboard shifts by one entry)
    omit_total: leave out totalCount
    snake_case: answer with snake_case keys instead of camelCase
    available_age_groups: the age group filter values the segment page offers
    no_leaderboard: the segment page has no leaderboard (invalid segment ID)
    weight_class_unit: the unit of the weight classes ("kg" or "lb")
    """

    def __init__(self, athletes: list[dict[str, Any]]):
        self.athletes = athletes
        self.current_url = "about:blank"
        self.title = ""
        self.requests: list[str] = []
        self.interrupt_at: int | None = None
        self.fail_requests: set = set()
        self.empty_requests: set = set()
        self.repeat_requests: set = set()
        self.shift_before: int | None = None
        self.omit_total = False
        self.failure: dict[str, Any] = blocked_answer(429)
        self.snake_case = False
        self.available_age_groups = [v for v in AGE_GROUP_FILTER_VALUES.values()]
        self.no_leaderboard = False
        self.weight_class_unit = "kg"

    def get(self, url: str) -> None:
        assert url == downloader.SEGMENT_URL.format(segment_id=SEGMENT_ID), url
        self.current_url = url
        self.title = "Segment | Strava"

    def set_script_timeout(self, seconds: float) -> None:
        pass

    def leaderboard(self, query: dict[str, str]) -> list[dict[str, Any]]:
        gender = {v: k for k, v in GENDER_FILTER_VALUES.items()}.get(query["gender"])
        filter_type = query.get("filter_type", "all")
        value = query.get("filter_value")
        ages = {v: k for k, v in AGE_GROUP_FILTER_VALUES.items()}
        weights = {v: k for k, v in WEIGHT_CLASS_FILTER_VALUES.items()}
        return [
            a
            for a in sorted(self.athletes, key=lambda a: a["elapsed"])
            if (gender is None or a["sex"] == gender)
            and (filter_type != "age_group" or a["age"] == ages[value])
            and (filter_type != "weight_class" or a["weight"] == weights[value])
        ]

    def execute_async_script(self, script: str, url: str) -> dict[str, Any]:
        assert script == downloader.FETCH_SCRIPT
        self.requests.append(url)
        number = len(self.requests)
        if self.interrupt_at == number:
            raise KeyboardInterrupt
        if number in self.fail_requests:
            return {"url": STRAVA + url, **self.failure}
        if self.shift_before == number:
            self.athletes.append(
                {
                    **self.athletes[0],
                    "id": 999999,
                    "activity": 1,
                    "name": "New Leader",
                    "elapsed": 1,
                }
            )

        parts = urlsplit(url)
        assert parts.path == f"/frontend/segments/{SEGMENT_ID}/leaderboard", url
        query = {k: v[0] for k, v in parse_qs(parts.query).items()}
        athletes = self.leaderboard(query)
        page = int(query["page"])
        if number in self.repeat_requests:
            page = 1
        start = (page - 1) * PER_PAGE
        efforts = [
            effort_json(a, start + i + 1, self.snake_case)
            for i, a in enumerate(athletes[start : start + PER_PAGE])
        ]
        if number in self.empty_requests:
            efforts = []
        key = "total_count" if self.snake_case else "totalCount"
        body = {"leaderboard": efforts}
        if not self.omit_total:
            body[key] = len(athletes)
        return {
            "status": 200,
            "body": json.dumps(body),
            "url": STRAVA + url,
            "contentType": "application/json; charset=utf-8",
            "retryAfter": None,
        }

    @property
    def fail_at(self) -> int | None:
        return min(self.fail_requests) if self.fail_requests else None

    @fail_at.setter
    def fail_at(self, number: int | None) -> None:
        self.fail_requests = {number} if number is not None else set()

    def execute_script(self, script: str, *args):
        if script == downloader.PAGE_PROPS_SCRIPT:
            if self.no_leaderboard:
                return None
            return json.dumps(
                {
                    "leaderboardFilters": {
                        "ageGroups": self.available_age_groups,
                        "weightClasses": list(WEIGHT_CLASS_FILTER_VALUES.values()),
                        "weightClassUnit": self.weight_class_unit,
                    }
                }
            )
        if script == downloader.DEBUG_SUMMARY_SCRIPT:
            return f"URL: {self.current_url}\nTitle: {self.title}"
        if script == "return document.documentElement.outerHTML;":
            return "<html><body>fake page</body></html>"
        raise AssertionError(f"unexpected script {script[:80]}")

    def save_screenshot(self, path: str) -> bool:
        with open(path, "wb") as file:
            file.write(b"PNG")
        return True

    def quit(self) -> None:
        pass

    @property
    def leaderboard_request_count(self) -> int:
        return len(self.requests)

    def pages(self, count: int) -> int:
        return max(1, math.ceil(count / PER_PAGE))
