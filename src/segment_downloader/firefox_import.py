"""Take over the Strava login from the user's own Firefox.

Strava may reject logins in a browser controlled by Selenium ("An unexpected error
occurred"). Logging in in the normal Firefox and copying its Strava cookies avoids
that: Firefox keeps them in the SQLite database cookies.sqlite of its profile.

Written by Dominik Rappaport, dominik@rappaport.at, 2024
"""

import configparser
import os
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from selenium.common.exceptions import WebDriverException

from .browser import create_firefox
from .cookies import Cookie
from .exceptions import AuthenticationError

STRAVA_DOMAIN = "strava.com"
# Cookies of these hosts can be set on www.strava.com, the pages the downloader
# opens. Cookies of other subdomains aren't needed for the login.
USABLE_HOSTS = {"strava.com", ".strava.com", "www.strava.com", ".www.strava.com"}
# Logged-out users are redirected from this page to the login page.
LOGIN_CHECK_URL = "https://www.strava.com/dashboard"
# Firefox stored the expiry in seconds and newer versions in milliseconds. Values
# above this are taken as milliseconds (it is the year 5138 in seconds).
EXPIRY_MILLISECONDS_THRESHOLD = 10**11


def firefox_directories() -> list[Path]:
    """Return the directories in which Firefox may keep its profiles."""
    home = Path.home()
    if sys.platform == "darwin":
        return [home / "Library" / "Application Support" / "Firefox"]
    if sys.platform == "win32":
        appdata = os.getenv("APPDATA")
        return [Path(appdata) / "Mozilla" / "Firefox"] if appdata else []
    return [
        home / ".mozilla" / "firefox",
        home / "snap" / "firefox" / "common" / ".mozilla" / "firefox",
        home / ".var" / "app" / "org.mozilla.firefox" / ".mozilla" / "firefox",
    ]


def find_profiles(directories: list[Path] | None = None) -> list[Path]:
    """Return the Firefox profiles that have a cookie database.

    The profiles listed in profiles.ini come first, the default profile before the
    others."""
    profiles: list[Path] = []
    for directory in firefox_directories() if directories is None else directories:
        listed: list[tuple[bool, Path]] = []
        ini = directory / "profiles.ini"
        if ini.is_file():
            parser = configparser.ConfigParser(interpolation=None)
            try:
                parser.read(ini, encoding="utf-8")
            except configparser.Error:
                parser = configparser.ConfigParser(interpolation=None)
            defaults = {
                parser.get(section, "Default", fallback="")
                for section in parser.sections()
                if section.startswith("Install")
            }
            for section in parser.sections():
                path = parser.get(section, "Path", fallback=None)
                if not section.startswith("Profile") or not path:
                    continue
                relative = parser.get(section, "IsRelative", fallback="1") == "1"
                profile = directory / path if relative else Path(path)
                is_default = (
                    path in defaults
                    or parser.get(section, "Default", fallback="") == "1"
                )
                listed.append((not is_default, profile))
        candidates = [profile for _, profile in sorted(listed, key=lambda p: p[0])]
        # Profiles not listed in profiles.ini (e.g. macOS keeps them in Profiles/)
        for pattern in ("*", "Profiles/*"):
            candidates += sorted(p for p in directory.glob(pattern) if p.is_dir())
        for profile in candidates:
            if (profile / "cookies.sqlite").is_file() and profile not in profiles:
                profiles.append(profile)
    return profiles


def _read_database(database: Path) -> list[tuple]:
    """Read the Strava cookies from a copy of cookies.sqlite.

    Firefox locks the database while it runs, so it is copied first, together
    with its write-ahead log, which holds the latest changes."""
    with tempfile.TemporaryDirectory() as directory:
        copy = Path(directory) / "cookies.sqlite"
        shutil.copyfile(database, copy)
        for suffix in ("-wal", "-shm"):
            extra = database.with_name(database.name + suffix)
            if extra.is_file():
                shutil.copyfile(extra, copy.with_name(copy.name + suffix))
        connection = sqlite3.connect(copy)
        try:
            return connection.execute(
                "SELECT name, value, host, path, expiry, isSecure, isHttpOnly "
                "FROM moz_cookies WHERE host = ? OR host LIKE ?",
                (STRAVA_DOMAIN, f"%.{STRAVA_DOMAIN}"),
            ).fetchall()
        finally:
            connection.close()


def read_strava_cookies(profile: Path) -> list[Cookie]:
    """Return the Strava cookies of a Firefox profile in Selenium's format.

    :exception AuthenticationError: If the cookie database can't be read"""
    try:
        rows = _read_database(profile / "cookies.sqlite")
    except (OSError, sqlite3.Error) as exc:
        raise AuthenticationError(
            f"Can't read the cookies of the Firefox profile {profile} ({exc})."
        ) from exc
    cookies: list[Cookie] = []
    for name, value, host, path, expiry, secure, http_only in rows:
        if host not in USABLE_HOSTS:
            continue
        cookie: Cookie = {
            "name": name,
            "value": value,
            "domain": host,
            "path": path or "/",
            "secure": bool(secure),
            "httpOnly": bool(http_only),
        }
        if isinstance(expiry, int) and expiry > 0:
            if expiry > EXPIRY_MILLISECONDS_THRESHOLD:
                expiry //= 1000
            cookie["expiry"] = expiry
        cookies.append(cookie)
    return cookies


def import_from_firefox(profile: Path | None = None) -> tuple[list[Cookie], Path]:
    """Return the Strava cookies of the given or the first Firefox profile that
    has any, and that profile.

    :exception AuthenticationError: If no profile with Strava cookies is found"""
    if profile is not None:
        if not (profile / "cookies.sqlite").is_file():
            raise AuthenticationError(
                f"{profile} is no Firefox profile (it has no cookies.sqlite)."
            )
        profiles = [profile]
    else:
        profiles = find_profiles()
        if not profiles:
            raise AuthenticationError(
                "No Firefox profile found. Give the profile directory, see "
                "about:profiles in Firefox."
            )
    for candidate in profiles:
        cookies = read_strava_cookies(candidate)
        if cookies:
            return cookies, candidate
    raise AuthenticationError(
        "Found no Strava cookies in "
        + ", ".join(map(str, profiles))
        + ". Log in to strava.com in a normal Firefox window (not a private one) "
        "and try again."
    )


def cookies_log_in(cookies: list[Cookie]) -> bool:
    """Check in a headless Firefox whether the cookies log in to Strava.

    :exception WebDriverException: If Firefox can't be started or used"""
    driver = create_firefox(headless=True)
    try:
        driver.get("https://www.strava.com")
        for cookie in cookies:
            driver.add_cookie({**cookie, "secure": True})
        driver.get(LOGIN_CHECK_URL)
        return not urlsplit(driver.current_url).path.startswith(("/login", "/session"))
    finally:
        driver.quit()


def take_over_login(profile: Path | None = None) -> tuple[list[Cookie], Path]:
    """Return the Strava cookies of the user's Firefox after checking that they
    log in, and the profile they come from.

    :exception AuthenticationError: If no Strava cookies are found or they don't
    log in to Strava"""
    cookies, found_in = import_from_firefox(profile)
    try:
        logged_in = cookies_log_in(cookies)
    except WebDriverException as exc:
        raise AuthenticationError(
            f"Can't check the cookies in Firefox ({exc.msg})."
        ) from exc
    if not logged_in:
        raise AuthenticationError(
            f"The Strava cookies of the Firefox profile {found_in} don't log in "
            "(any more). Log in to strava.com in a normal Firefox window (not a "
            "private one) and try again."
        )
    return cookies, found_in
