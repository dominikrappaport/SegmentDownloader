"""Constants for the segment downloader library.

Written by Dominik Rappaport, dominik@rappaport.at, 2024
"""

from pathlib import Path
from typing import Dict, List, Optional

FILENAME_STATE = "state.json"
# State file written by versions up to 0.1.3, which can't be resumed any more
FILENAME_STATE_LEGACY = "state.pkl"
# Cookie file, hidden in the user's home directory so the tools work from any directory
FILENAME_COOKIES = ".segment_downloader_cookies.pkl"
# Cookie file written by versions up to 0.3.0 to the current directory
FILENAME_COOKIES_LEGACY = "cookies.pkl"


def cookies_path() -> Path:
    """Return the path the authentication cookies are saved to."""
    return Path.home() / FILENAME_COOKIES


def find_cookies_file() -> Optional[Path]:
    """Return the cookie file to load: the one in the home directory, otherwise
    the one in the current directory written by older versions, or None."""
    for path in (cookies_path(), Path(FILENAME_COOKIES_LEGACY)):
        if path.is_file():
            return path
    return None


CATEGORIES_SEX: List[str] = ["Men", "Women"]
CATEGORIES_AGE: List[str] = [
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
CATEGORIES_WEIGHT: List[str] = [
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
GENDER_FILTER_VALUES: Dict[str, str] = {"Men": "male", "Women": "female"}

# Values of the "filter_value" parameter of Strava's leaderboard endpoint for
# filter_type=age_group (Strava labels the oldest group "75 and over")
AGE_GROUP_FILTER_VALUES: Dict[str, str] = {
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
WEIGHT_CLASS_FILTER_VALUES: Dict[str, str] = {
    "54 kg and under": "0_54",
    "55 to 64 kg": "55_64",
    "65 to 74 kg": "65_74",
    "75 to 84 kg": "75_84",
    "85 to 94 kg": "85_94",
    "95 kg to 104 kg": "95_104",
    "105 kg to 114 kg": "105_114",
    "115 kg and over": "115_plus",
}
