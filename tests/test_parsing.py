"""Tests for converting Strava's leaderboard entries and assigning categories."""

import pytest

from segment_downloader import downloader as d
from segment_downloader.constants import (
    CATEGORIES_AGE,
    CATEGORIES_SEX,
    CATEGORIES_WEIGHT,
)

# An entry as Strava's page embeds it (taken from a real segment page)
EFFORT = {
    "rank": 1,
    "avatar": "https://example.invalid/large.jpg",
    "badge": "premium",
    "displayName": "C. Braque",
    "athleteId": 9551825,
    "athleteIdStr": "9551825",
    "startDateLocal": "2023-09-03T15:57:38Z",
    "effortId": 3133461710158502400,
    "activityId": 9776992309,
    "activityIdStr": "9776992309",
    "isPrivateEffort": False,
    "avgSpeed": 7.246248462484624,
    "avgHr": None,
    "avgWatts": 313.7770080566406,
    "showWattsIcon": True,
    "vam": 1096.3837638376385,
    "elapsedTime": 813,
}


def test_parse_effort_matches_strava_page():
    # Strava shows: 26.1 km/h, no HR, 314 W (power meter), VAM 1,096, 13:33
    assert d.parse_effort(EFFORT) == {
        "Rank": "1",
        "Name": "C. Braque",
        "Date": "2023-09-03",
        "Speed": "26.1",
        "Heart rate": None,
        "Power": "314",
        "VAM": "1096",
        "Time": "13:33",
        "Athlete ID": "9551825",
        "Activity ID": "9776992309",
    }


def test_parse_effort_estimated_power_and_missing_values():
    effort = {
        **EFFORT,
        "avgHr": 152.68699645996094,
        "showWattsIcon": False,
        "vam": None,
        "elapsedTime": 3725,
    }
    row = d.parse_effort(effort)
    assert (row["Heart rate"], row["Power"], row["VAM"], row["Time"]) == (
        "153",
        None,
        None,
        "1:02:05",
    )


def test_parse_effort_snake_case():
    snake = {
        "display_name": "X",
        "athlete_id": 5,
        "avg_speed": 10.0,
        "elapsed_time": 59,
        "show_watts_icon": True,
        "avg_watts": 100.4,
    }
    row = d.parse_effort(d.camelize(snake))
    assert row["Name"] == "X"
    assert row["Athlete ID"] == "5"
    assert (row["Speed"], row["Time"], row["Power"]) == ("36.0", "0:59", "100")


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [(0, "0:00"), (59, "0:59"), (813, "13:33"), (3600, "1:00:00")],
)
def test_format_duration(seconds, expected):
    assert d.format_duration(seconds) == expected


def test_phase_query():
    assert d.Phase().query == {"gender": "overall", "filter_type": "all"}
    assert d.Phase(sex="Women", age="75+").query == {
        "gender": "female",
        "filter_type": "age_group",
        "filter_value": "75_plus",
    }
    assert d.Phase(sex="Men", weight="54 kg and under").query == {
        "gender": "male",
        "filter_type": "weight_class",
        "filter_value": "0_54",
    }


def test_build_phases():
    phases = d.build_phases(["Men"], ["20 to 24", "25 to 34"], ["55 to 64 kg"])
    assert [p.label for p in phases] == [
        "overall",
        "Men, 20 to 24",
        "Men, 25 to 34",
        "Men, 55 to 64 kg",
    ]
    assert phases[1].key == ("Men", "20 to 24", None)


def make_entry(i):
    return {
        "Name": "Same Name" if i < 2 else f"A{i}",
        "Athlete ID": None if i == 7 else str(i),
        "Activity ID": str(10_000 + i),
        "Time": str(i),
    }


def test_add_attributes():
    obj = object.__new__(d.SegmentDownloader)
    obj.leaderboard_data = {(None, None, None): []}
    for s in CATEGORIES_SEX:
        for a in CATEGORIES_AGE:
            obj.leaderboard_data[(s, a, None)] = []
        for w in CATEGORIES_WEIGHT:
            obj.leaderboard_data[(s, None, w)] = []

    expected = []
    for i in range(500):
        sex = CATEGORIES_SEX[i % 2]
        age = CATEGORIES_AGE[i % 9] if i % 7 else None
        weight = CATEGORIES_WEIGHT[i % 8] if i % 5 else None
        obj.leaderboard_data[(None, None, None)].append(make_entry(i))
        if age:
            obj.leaderboard_data[(sex, age, None)].append(make_entry(i))
        if weight:
            obj.leaderboard_data[(sex, None, weight)].append(make_entry(i))
        expected.append((sex if age or weight else None, age, weight, str(i + 1)))

    obj._add_attributes()

    actual = [
        (e["Sex"], e["Age group"], e["Weight group"], e["Position"])
        for e in obj.leaderboard_data[(None, None, None)]
    ]
    assert actual == expected
