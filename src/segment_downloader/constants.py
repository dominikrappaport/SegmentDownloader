"""Constants for the segment downloader library.

Written by Dominik Rappaport, dominik@rappaport.at, 2024
"""

from pathlib import Path

# State file of a download, in the current directory. The name contains the
# segment ID, so downloads of different segments don't get in each other's way.
FILENAME_STATE_TEMPLATE = "segment_downloader_{segment_id}.state.json"
# State file written by versions up to 0.4.x; resumed and renamed if it belongs
# to the segment
FILENAME_STATE_LEGACY = "state.json"
# State file written by versions up to 0.1.3, which can't be resumed any more
FILENAME_STATE_PICKLE = "state.pkl"
# Cookie file, hidden in the user's home directory so the tools work from any directory
FILENAME_COOKIES = ".segment_downloader_cookies.json"
# Cookie files written by older versions with pickle. They aren't read any more:
# unpickling a file can run arbitrary code.
FILENAME_COOKIES_PICKLE = ".segment_downloader_cookies.pkl"  # 0.3.1 to 0.4.x
FILENAME_COOKIES_PICKLE_CWD = "cookies.pkl"  # up to 0.3.0, current directory
# Name of the CSV file written by default
FILENAME_CSV_TEMPLATE = "leaderboard_{segment_id}.csv"


def cookies_path() -> Path:
    """Return the path the authentication cookies are saved to."""
    return Path.home() / FILENAME_COOKIES


def legacy_cookie_files() -> list[Path]:
    """Return the cookie files of older versions that exist."""
    candidates = (
        Path.home() / FILENAME_COOKIES_PICKLE,
        Path(FILENAME_COOKIES_PICKLE_CWD),
    )
    return [path for path in candidates if path.is_file()]


def state_path(segment_id: str) -> Path:
    """Return the path of the state file of a segment's download."""
    return Path(FILENAME_STATE_TEMPLATE.format(segment_id=segment_id))


def csv_path(segment_id: str) -> Path:
    """Return the default path of the CSV file of a segment."""
    return Path(FILENAME_CSV_TEMPLATE.format(segment_id=segment_id))


CATEGORIES_SEX: list[str] = ["Men", "Women"]
CATEGORIES_AGE: list[str] = [
    "19 and under",
    "20 to 24",
    "25 to 34",
    "35 to 44",
    "45 to 54",
    "55 to 64",
    "65 to 69",
    "70 to 74",
    "75+",
]
CATEGORIES_WEIGHT: list[str] = [
    "54 kg and under",
    "55 to 64 kg",
    "65 to 74 kg",
    "75 to 84 kg",
    "85 to 94 kg",
    "95 kg to 104 kg",
    "105 kg to 114 kg",
    "115 kg and over",
]

# Values of the "gender" parameter of Strava's leaderboard endpoint
GENDER_FILTER_VALUES: dict[str, str] = {"Men": "male", "Women": "female"}

# Values of the "filter_value" parameter of Strava's leaderboard endpoint for
# filter_type=age_group (Strava labels the oldest group "75 and over")
AGE_GROUP_FILTER_VALUES: dict[str, str] = {
    "19 and under": "0_19",
    "20 to 24": "20_24",
    "25 to 34": "25_34",
    "35 to 44": "35_44",
    "45 to 54": "45_54",
    "55 to 64": "55_64",
    "65 to 69": "65_69",
    "70 to 74": "70_74",
    "75+": "75_plus",
}

# Values of the "filter_value" parameter for filter_type=weight_class (kg classes)
WEIGHT_CLASS_FILTER_VALUES: dict[str, str] = {
    "54 kg and under": "0_54",
    "55 to 64 kg": "55_64",
    "65 to 74 kg": "65_74",
    "75 to 84 kg": "75_84",
    "85 to 94 kg": "85_94",
    "95 kg to 104 kg": "95_104",
    "105 kg to 114 kg": "105_114",
    "115 kg and over": "115_plus",
}
