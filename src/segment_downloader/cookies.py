"""Save and load the Strava session cookies.

The cookies are stored as JSON, readable only by the user. Older versions
pickled them; those files aren't read any more, because unpickling a file can
run arbitrary code.

Written by Dominik Rappaport, dominik@rappaport.at, 2024
"""

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .constants import cookies_path, legacy_cookie_files
from .exceptions import SegmentDownloaderException

Cookie = dict[str, Any]

AUTHENTICATE_HINT = "Please run segment_downloader_authenticate (again)."


def save_cookies(cookies: list[Cookie], path: Path | None = None) -> Path:
    """Save cookies as returned by Selenium's get_cookies().

    Only the user may read the file: the cookies log in to the Strava account.

    :param cookies: The cookies
    :param path: The file to write (default: cookies_path())
    :return: The path of the file written"""
    path = path or cookies_path()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as file:
        json.dump(cookies, file, indent=2)
    path.chmod(0o600)  # also if the file existed before
    return path


def is_valid_cookie_list(value: Any) -> bool:
    """Check that a value looks like a list of Selenium cookies."""
    return (
        isinstance(value, list)
        and bool(value)
        and all(
            isinstance(cookie, dict)
            and isinstance(cookie.get("name"), str)
            and isinstance(cookie.get("value"), str)
            for cookie in value
        )
    )


def load_cookies(path: Path | None = None) -> list[Cookie]:
    """Load the cookies saved by save_cookies().

    :param path: The file to read (default: cookies_path())
    :return: The cookies

    :exception SegmentDownloaderException: If the file is missing or invalid"""
    path = path or cookies_path()
    if not path.is_file():
        message = f"Can't load the cookies: no cookie file at {path}."
        legacy = legacy_cookie_files()
        if legacy and path == cookies_path():
            message += (
                f" Found {', '.join(map(str, legacy))} of an older version, which "
                "is no longer read for security reasons; you can delete it."
            )
        raise SegmentDownloaderException(f"{message} {AUTHENTICATE_HINT}")

    try:
        cookies = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SegmentDownloaderException(
            f"Can't load the cookies from {path} ({exc}). {AUTHENTICATE_HINT}"
        ) from exc
    if not is_valid_cookie_list(cookies):
        raise SegmentDownloaderException(
            f"Can't load the cookies from {path} (not a list of cookies). "
            f"{AUTHENTICATE_HINT}"
        )
    return cookies


def cookies_expiry(cookies: list[Cookie]) -> datetime | None:
    """Return when the longest-lived cookie expires, or None if no cookie has an
    expiry date (session cookies only).

    Strava keeps a login with a long-lived cookie, so this tells roughly until when
    the saved login can be used."""
    expiries = [
        cookie["expiry"]
        for cookie in cookies
        if isinstance(cookie.get("expiry"), (int, float))
        and not isinstance(cookie.get("expiry"), bool)
    ]
    if not expiries:
        return None
    return datetime.fromtimestamp(max(expiries), timezone.utc)
