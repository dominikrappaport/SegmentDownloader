"""Tests for parsing leaderboard rows and assigning categories."""

import pytest

from segment_downloader import downloader as d
from segment_downloader.constants import (
    CATEGORIES_AGE,
    CATEGORIES_SEX,
    CATEGORIES_WEIGHT,
)


@pytest.mark.parametrize(
    "text, expected",
    [
        ("30.5 km/h", "30.5"),
        ("18.9 mi/h", "18.9"),
        ("150 bpm", "150"),
        ("1,050 W Power Meter", "1050"),
        ("1,234", "1234"),
        ("-", None),
        ("", None),
    ],
)
def test_parse_number(text, expected):
    assert d.parse_number(text) == expected


def test_parse_row_climb():
    cells = [
        "1",
        "Jane Doe",
        "Nov 1, 2026",
        "12.3 km/h",
        "171 bpm",
        "312 W Power Meter",
        "1,456",
        "12:34",
    ]
    assert d.parse_row(cells, is_climb=True) == {
        "Name": "Jane Doe",
        "Date": "Nov 1, 2026",
        "Speed": "12.3",
        "Heart rate": "171",
        "Power": "312",
        "VAM": "1456",
        "Time": "12:34",
    }


def test_parse_row_flat_without_heart_rate_and_estimated_power():
    cells = ["2", "John Doe", "Oct 3, 2026", "40.1 km/h", "-", "280 W", "3:21"]
    assert d.parse_row(cells, is_climb=False) == {
        "Name": "John Doe",
        "Date": "Oct 3, 2026",
        "Speed": "40.1",
        "Heart rate": None,
        "Power": None,
        "VAM": None,
        "Time": "3:21",
    }


def test_parse_row_too_few_cells():
    with pytest.raises(IndexError):
        d.parse_row(["1", "Jane Doe"], is_climb=False)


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
        "Name": f"A{i}",
        "Date": "d",
        "Speed": "1",
        "Heart rate": None,
        "Power": None,
        "VAM": None,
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
