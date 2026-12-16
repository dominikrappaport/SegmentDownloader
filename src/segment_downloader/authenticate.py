"""Create login credentials for Strava.com and save them as cookies.

Written by Dominik Rappaport, dominik@rappaport.at, 2024
"""

import argparse
import getpass
import logging
import os
import sys
from pathlib import Path
from typing import NoReturn

from selenium.common.exceptions import (
    ElementClickInterceptedException,
    TimeoutException,
    WebDriverException,
)
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from .browser import create_firefox
from .constants import cookies_path
from .cookies import cookies_expiry, load_cookies, save_cookies
from .exceptions import (
    AuthenticationError,
    InteractionRequiredError,
    SegmentDownloaderException,
)
from .firefox_import import take_over_login

__all__ = [
    "AuthenticationError",
    "InteractionRequiredError",
    "authenticate",
    "main",
]

logger = logging.getLogger(__name__)

LOGIN_URL = "https://www.strava.com/login"
# Seconds a person has to log in by hand with --manual
MANUAL_LOGIN_TIMEOUT = 300
TIMEOUT = 20

# Strava's login page is a Next.js app that uses CSS modules. Their class names
# end in a build hash (e.g. "DesktopLayout_desktopPanel__OKWGk") that can change
# with any deployment, so we only match on the stable prefix or, preferably, on
# ids, data attributes and input types.
DESKTOP_PANEL = '[class*="DesktopLayout_desktopPanel"]'
EMAIL_INPUT = (By.ID, "desktop-email")
EMAIL_SUBMIT = (By.ID, "desktop-login-button")
USE_PASSWORD_BUTTON = (
    By.CSS_SELECTOR,
    f'{DESKTOP_PANEL} [data-testid="use-password-cta"] button',
)
PASSWORD_INPUT = (By.CSS_SELECTOR, f'{DESKTOP_PANEL} input[type="password"]')
PASSWORD_SUBMIT = (
    By.CSS_SELECTOR,
    f'{DESKTOP_PANEL} form:has(input[type="password"]) button[type="submit"]',
)
OTP_FORM_INPUTS = (
    By.CSS_SELECTOR,
    f"{DESKTOP_PANEL} form input:not([type=hidden]):not([type=checkbox])",
)
OTP_SUBMIT = (By.CSS_SELECTOR, f'{DESKTOP_PANEL} form button[type="submit"]')
ALERT = (
    By.CSS_SELECTOR,
    f'{DESKTOP_PANEL} :is([class^="Alert_alert__"], [class*=" Alert_alert__"])',
)
# Frames of a captcha a person has to solve. The login page always contains an
# invisible reCAPTCHA (an "anchor" frame with size=invisible) that scores the
# visitor in the background; when it suspects a bot, it opens a challenge in a
# "bframe" frame. The other selectors cover a visible reCAPTCHA checkbox and
# Cloudflare's and Arkose Labs' challenges, in case Strava switches services.
CAPTCHA_FRAME = (
    By.CSS_SELECTOR,
    'iframe[src*="recaptcha"][src*="bframe"], '
    'iframe[src*="recaptcha"][src*="anchor"]:not([src*="size=invisible"]), '
    'iframe[src*="challenges.cloudflare.com"], iframe[src*="arkoselabs"]',
)

# Strava's cookie consent banner (Cookiebot). In a fresh browser profile it covers
# the login form until it is answered. We decline all optional cookies; the login
# only needs the necessary ones.
COOKIE_DIALOG = (By.ID, "CybotCookiebotDialog")
COOKIE_DECLINE = (
    By.CSS_SELECTOR,
    "#CybotCookiebotDialogBodyButtonDecline, "
    "#CybotCookiebotDialogBodyLevelButtonLevelOptinDeclineAll",
)
COOKIE_BANNER_TIMEOUT = 5
# Fallback if the decline button isn't found: answer through Cookiebot's
# JavaScript API (only necessary cookies) and remove the banner from the page.
DISMISS_COOKIE_BANNER_SCRIPT = """
if (window.Cookiebot && typeof window.Cookiebot.submitCustomConsent === "function") {
    try {
        window.Cookiebot.submitCustomConsent(false, false, false);
    } catch (error) {}
}
for (const id of ["CybotCookiebotDialog", "CybotCookiebotDialogBodyUnderlay"]) {
    const element = document.getElementById(id);
    if (element) {
        element.remove();
    }
}
"""

# Seconds to wait for reCAPTCHA to finish loading before submitting a form
RECAPTCHA_TIMEOUT = 10
# JavaScript returning whether reCAPTCHA Enterprise has finished loading. Until
# then only the loader's stub exists, without an execute function, and the page
# can't get a reCAPTCHA token when the form is submitted.
RECAPTCHA_READY_SCRIPT = """
const enterprise = window.grecaptcha && window.grecaptcha.enterprise;
return Boolean(enterprise && typeof enterprise.execute === "function");
"""

# JavaScript describing the state of the login page for debugging a failed login,
# without personal data: whether reCAPTCHA and the consent banner loaded, what
# was consented to and whether the browser reports being automated.
LOGIN_DIAGNOSTICS_SCRIPT = """
const cookiebot = window.Cookiebot;
const recaptcha = window.grecaptcha;
return JSON.stringify({
    url: location.origin + location.pathname,
    title: document.title,
    webdriver: navigator.webdriver,
    recaptchaLoaded: Boolean(recaptcha),
    recaptchaEnterprise: Boolean(recaptcha && recaptcha.enterprise),
    recaptchaFrames: document.querySelectorAll('iframe[src*="recaptcha"]').length,
    cookiebotLoaded: Boolean(cookiebot),
    cookiebotConsent: cookiebot && cookiebot.consent ? {
        necessary: cookiebot.consent.necessary,
        preferences: cookiebot.consent.preferences,
        statistics: cookiebot.consent.statistics,
        marketing: cookiebot.consent.marketing,
    } : null,
    cookieDialogShown: Boolean(document.getElementById("CybotCookiebotDialog")),
});
"""


def _captcha_shown(driver) -> bool:
    """Return whether the page shows a captcha."""
    return any(frame.is_displayed() for frame in driver.find_elements(*CAPTCHA_FRAME))


def _dismiss_cookie_banner(driver) -> None:
    """Decline the optional cookies, so the banner no longer covers the page."""
    buttons = [b for b in driver.find_elements(*COOKIE_DECLINE) if b.is_displayed()]
    if buttons:
        try:
            buttons[0].click()
            WebDriverWait(driver, COOKIE_BANNER_TIMEOUT).until(
                EC.invisibility_of_element_located(COOKIE_DIALOG)
            )
            logger.debug("Declined the optional cookies in the cookie banner.")
            return
        except (WebDriverException, TimeoutException):
            pass
    logger.debug("No usable decline button: removing the cookie banner.")
    driver.execute_script(DISMISS_COOKIE_BANNER_SCRIPT)


def _click(driver, element) -> None:
    """Click an element. If the cookie banner (or anything else) covers it,
    dismiss the banner and try once more."""
    try:
        element.click()
    except ElementClickInterceptedException:
        _dismiss_cookie_banner(driver)
        element.click()


def _wait_for_recaptcha(driver) -> None:
    """Wait until reCAPTCHA has loaded, so submitting a form doesn't happen
    before the page can get a reCAPTCHA token. Go on anyway after
    RECAPTCHA_TIMEOUT seconds (e.g. if Strava no longer uses reCAPTCHA)."""
    try:
        WebDriverWait(driver, RECAPTCHA_TIMEOUT).until(
            lambda drv: drv.execute_script(RECAPTCHA_READY_SCRIPT) is True
        )
        logger.debug("reCAPTCHA has loaded.")
    except TimeoutException:
        logger.debug(
            "reCAPTCHA did not load within %d seconds; going on.", RECAPTCHA_TIMEOUT
        )


def _alert_text(driver) -> str:
    """Return the text of an error alert shown on the login page, if any."""
    texts = [a.text.strip() for a in driver.find_elements(*ALERT) if a.text.strip()]
    return " ".join(texts)


def _log_diagnostics(driver) -> None:
    """Log the state of the login page (debug level) to find out why it failed."""
    if not logger.isEnabledFor(logging.DEBUG):
        return
    try:
        logger.debug(
            "Login page state: %s", driver.execute_script(LOGIN_DIAGNOSTICS_SCRIPT)
        )
    except WebDriverException as exc:
        logger.debug("Can't read the login page state (%s).", exc.msg)


def _fail(driver, message: str) -> NoReturn:
    _log_diagnostics(driver)
    alert = _alert_text(driver)
    if alert:
        message = f"{message} Strava says: {alert}"
    raise AuthenticationError(message)


def _enter_email(driver, wait, email: str):
    try:
        email_input = wait.until(EC.element_to_be_clickable(EMAIL_INPUT))
    except TimeoutException:
        if _captcha_shown(driver):
            raise InteractionRequiredError(
                "Strava shows a captcha instead of the login form (bot "
                "protection). It can't be solved in an automated run."
            ) from None
        _fail(driver, f"The login page {LOGIN_URL} shows no email field.")
    _click(driver, email_input)
    email_input.send_keys(email)
    # The button stays disabled until the page's JavaScript has loaded and the
    # email is valid. Clicking it earlier silently does nothing.
    submit = wait.until(EC.element_to_be_clickable(EMAIL_SUBMIT))
    _wait_for_recaptcha(driver)
    _click(driver, submit)


def _wait_for_next_step(driver, wait) -> str:
    """Wait for the screen after the email step and return which one it is."""

    def detect(drv):
        if _captcha_shown(drv):
            return "captcha"
        if drv.find_elements(*PASSWORD_INPUT):
            return "password"
        if drv.find_elements(*USE_PASSWORD_BUTTON):
            return "use_password"
        if drv.find_elements(*OTP_FORM_INPUTS) and not drv.find_elements(*EMAIL_INPUT):
            return "otp"
        if _alert_text(drv):
            return "error"
        return False

    try:
        return wait.until(detect)
    except TimeoutException:
        _fail(driver, "Strava did not continue after entering the email address.")


def _enter_password(driver, wait, password: str):
    password_input = wait.until(EC.element_to_be_clickable(PASSWORD_INPUT))
    _click(driver, password_input)
    password_input.send_keys(password)
    _wait_for_recaptcha(driver)
    _click(driver, wait.until(EC.element_to_be_clickable(PASSWORD_SUBMIT)))


def _enter_otp(driver, wait):
    """Ask the user for the one-time code Strava emailed and submit it."""
    code = input(
        "Strava sent a one-time code to your email address. Please enter it: "
    ).strip()
    inputs = [i for i in driver.find_elements(*OTP_FORM_INPUTS) if i.is_displayed()]
    if not inputs:
        _fail(driver, "Strava shows no field for the one-time code.")
    if len(inputs) == len(code):
        # One input field per digit
        for field, digit in zip(inputs, code, strict=True):
            field.send_keys(digit)
    else:
        _click(driver, inputs[0])
        inputs[0].send_keys(code)
    _click(driver, wait.until(EC.element_to_be_clickable(OTP_SUBMIT)))


def _wait_until_logged_in(driver, wait):
    try:
        wait.until(lambda drv: not drv.current_url.startswith(LOGIN_URL))
    except TimeoutException:
        if _captcha_shown(driver):
            raise InteractionRequiredError(
                "Strava shows a captcha after entering the password (bot "
                "protection). It can't be solved in an automated run."
            ) from None
        _fail(
            driver,
            "Login did not complete (wrong credentials, or Strava's bot "
            "protection rejected the login).",
        )


def _wait_for_manual_login(driver) -> None:
    """Wait until the person has logged in by hand in the browser window."""
    print(
        "Please log in to Strava in the Firefox window (accept or decline the "
        "cookies, enter your email address and password). Waiting up to "
        f"{MANUAL_LOGIN_TIMEOUT // 60} minutes; don't close the window.",
        flush=True,
    )
    try:
        WebDriverWait(driver, MANUAL_LOGIN_TIMEOUT, poll_frequency=1).until(
            lambda drv: (
                drv.current_url.startswith("https://www.strava.com/")
                and not drv.current_url.startswith(LOGIN_URL)
            )
        )
    except TimeoutException:
        _fail(
            driver,
            f"The login wasn't completed within {MANUAL_LOGIN_TIMEOUT // 60} minutes.",
        )


def _can_prompt() -> bool:
    """Return whether the user can be asked on the console."""
    return sys.stdin is not None and sys.stdin.isatty()


def _credentials(interactive: bool) -> tuple[str, str]:
    """Return the email address and the password.

    They come from the environment variables STRAVA_USERNAME and STRAVA_PASSWORD.
    In interactive mode, the user is asked for missing ones (the password without
    echo), so it doesn't have to end up in the shell history.

    :exception ValueError: If a value is missing and can't be asked for"""
    username = os.getenv("STRAVA_USERNAME")
    password = os.getenv("STRAVA_PASSWORD")
    if interactive and _can_prompt():
        if not username:
            username = input("Strava email address: ").strip()
        if not password:
            password = getpass.getpass("Strava password: ")
    if not username or not password:
        raise ValueError(
            "STRAVA_USERNAME and STRAVA_PASSWORD environment variables must be set"
        )
    return username, password


def authenticate(
    headless: bool = False, interactive: bool = True, manual: bool = False
) -> None:
    """Login to Strava and save the authentication cookies to a file, so we can reuse it later.

    :param headless: Run Firefox without a visible window
    :param interactive: Ask on the console for missing credentials and for a
    one-time code if Strava sends one. If False (e.g. in automated tests), raise
    ValueError or InteractionRequiredError instead, as for a captcha.
    :param manual: Only open the login page and let the person log in by hand
    in the browser window; no credentials needed. Can't be combined with
    headless.

    :exception ValueError: If the credentials are missing
    :exception InteractionRequiredError: If Strava asks for a one-time code
    (non-interactive mode) or shows a captcha
    :exception AuthenticationError: If the login fails for another reason"""
    if manual:
        if headless:
            raise ValueError("A manual login needs a visible browser window")
        driver = create_firefox(headless=False)
        try:
            driver.get(LOGIN_URL)
            _wait_for_manual_login(driver)
            save_cookies(driver.get_cookies())
        finally:
            driver.quit()
        return

    strava_username, strava_password = _credentials(interactive)

    driver = create_firefox(headless)
    wait = WebDriverWait(driver, TIMEOUT)

    try:
        driver.get(LOGIN_URL)

        # --- Step 1: enter email ---
        _enter_email(driver, wait, strava_username)

        # --- Step 2: Strava either asks for the password directly, offers to
        # switch to one-time codes ("Use password instead"), or has already
        # emailed a one-time code ---
        step = _wait_for_next_step(driver, wait)
        if step == "use_password":
            _click(driver, wait.until(EC.element_to_be_clickable(USE_PASSWORD_BUTTON)))
            step = "password"

        # --- Step 3: enter password or one-time code ---
        if step == "captcha":
            raise InteractionRequiredError(
                "Strava shows a captcha after entering the email address (bot "
                "protection). It can't be solved in an automated run."
            )
        if step == "password":
            _enter_password(driver, wait, strava_password)
        elif step == "otp":
            if not interactive:
                raise InteractionRequiredError(
                    "Strava sent a one-time code by email instead of asking for "
                    "the password (e.g. because the login comes from an unknown "
                    "location). It can't be entered in an automated run."
                )
            _enter_otp(driver, wait)
        else:
            _fail(driver, "Strava rejected the email address.")

        _wait_until_logged_in(driver, wait)

        # --- Step 4: Save Cookies ---
        save_cookies(driver.get_cookies())
    finally:
        driver.quit()


def main(argv=None):
    """Main function for CLI entry point."""
    parser = argparse.ArgumentParser(
        description="Login to Strava and save the session cookies for "
        "segment_downloader. Reads the credentials from the environment variables "
        "STRAVA_USERNAME and STRAVA_PASSWORD, or asks for them."
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help="Run Firefox without a visible window.",
    )
    parser.add_argument(
        "--manual",
        action="store_true",
        help="Only open Strava's login page and let you log in by hand in the "
        "Firefox window; the cookies are saved once you are logged in. Use it "
        "if the automatic login fails.",
    )
    parser.add_argument(
        "--from-firefox",
        nargs="?",
        const="",
        metavar="PROFILE",
        help="Don't log in, but take over the login of your normal Firefox: log "
        "in to strava.com there (not in a private window), then run this. "
        "Optionally give the profile directory (see about:profiles in Firefox); "
        "by default the profiles are searched for Strava cookies. Use it if "
        "Strava rejects the login with 'An unexpected error occurred'.",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Print debug messages, e.g. the state of the login page if the "
        "login fails.",
    )
    args = parser.parse_args(argv)
    if args.manual and args.headless:
        parser.error("--manual can't be combined with --headless")
    if args.from_firefox is not None and (args.manual or args.headless):
        parser.error("--from-firefox can't be combined with --manual or --headless")
    if args.debug:
        logging.basicConfig(format="%(message)s", stream=sys.stderr)
        logging.getLogger("segment_downloader").setLevel(logging.DEBUG)
    try:
        if args.from_firefox is not None:
            profile = (
                Path(args.from_firefox).expanduser() if args.from_firefox else None
            )
            cookies, found_in = take_over_login(profile)
            save_cookies(cookies)
            print(f"Took over the Strava login of the Firefox profile {found_in}.")
        else:
            authenticate(headless=args.headless, manual=args.manual)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
    except AuthenticationError as exc:
        print(f"Authentication failed: {exc}", file=sys.stderr)
        if args.from_firefox is None:
            print(
                "If the automatic login keeps failing, log in to strava.com in "
                "your normal Firefox and take over that login with "
                "segment_downloader_authenticate --from-firefox",
                file=sys.stderr,
            )
        sys.exit(1)
    except (SegmentDownloaderException, WebDriverException, OSError) as exc:
        print(f"Authentication failed: {exc}", file=sys.stderr)
        sys.exit(1)

    print(f"Authentication successful! Cookies saved to {cookies_path()}")
    try:
        expiry = cookies_expiry(load_cookies())
    except SegmentDownloaderException:
        expiry = None
    if expiry is not None:
        print(f"Strava's login cookie expires on {expiry:%Y-%m-%d}.")


if __name__ == "__main__":
    main()
