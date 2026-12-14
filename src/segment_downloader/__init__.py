"""Segment Downloader library.

Download the full leaderboard for a given Strava segment including the categorical
information and write the results in a CSV file.

Written by Dominik Rappaport, dominik@rappaport.at, 2024
"""

from importlib.metadata import PackageNotFoundError, metadata

from .authenticate import authenticate
from .constants import (
    CATEGORIES_AGE,
    CATEGORIES_SEX,
    CATEGORIES_WEIGHT,
    FILENAME_COOKIES,
    cookies_path,
    csv_path,
    state_path,
)
from .cookies import cookies_expiry, load_cookies, save_cookies
from .downloader import SegmentDownloader
from .exceptions import (
    AccessBlockedException,
    AuthenticationError,
    InteractionRequiredError,
    SegmentDownloaderException,
    SessionExpiredException,
)

__all__ = [
    "authenticate",
    "SegmentDownloader",
    "SegmentDownloaderException",
    "AccessBlockedException",
    "SessionExpiredException",
    "AuthenticationError",
    "InteractionRequiredError",
    "FILENAME_COOKIES",
    "cookies_path",
    "state_path",
    "csv_path",
    "save_cookies",
    "load_cookies",
    "cookies_expiry",
    "CATEGORIES_SEX",
    "CATEGORIES_AGE",
    "CATEGORIES_WEIGHT",
]

__package_name__ = "segment_downloader"
__author__ = "Dominik Rappaport"
__email__ = "dominik@rappaport.at"
__url__ = "https://github.com/dominikrappaport/SegmentDownloader"

# The rest comes from the package metadata (pyproject.toml), so it can't drift
try:
    _metadata = metadata(__package_name__)
    __version__ = _metadata["Version"]
    __description__ = _metadata["Summary"]
    __license__ = (_metadata.get_all("License-Expression") or ["MIT"])[0]
    __keywords__ = (_metadata.get_all("Keywords") or [""])[0].replace(",", " ")
except PackageNotFoundError:  # running from a source tree without installation
    __version__ = "unknown"
    __description__ = ""
    __license__ = "MIT"
    __keywords__ = ""
