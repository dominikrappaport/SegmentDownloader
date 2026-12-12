"""Create login credentials for Strava.com and save them as cookies.

Written by Dominik Rappaport, dominik@rappaport.at, 2024
"""

import os
import pickle

from selenium import webdriver
from selenium.common.exceptions import TimeoutException
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from .constants import cookies_path

LOGIN_URL = "https://www.strava.com/login"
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


class AuthenticationError(Exception):
    """Raised when the login on Strava.com could not be completed."""


def _alert_text(driver) -> str:
    """Return the text of an error alert shown on the login page, if any."""
    texts = [a.text.strip() for a in driver.find_elements(*ALERT) if a.text.strip()]
    return " ".join(texts)


def _fail(driver, message: str):
    alert = _alert_text(driver)
    if alert:
        message = f"{message} Strava says: {alert}"
    raise AuthenticationError(message)


def _enter_email(driver, wait, email: str):
    email_input = wait.until(EC.element_to_be_clickable(EMAIL_INPUT))
    email_input.click()
    email_input.send_keys(email)
    # The button stays disabled until the page's JavaScript has loaded and the
    # email is valid. Clicking it earlier silently does nothing.
    wait.until(EC.element_to_be_clickable(EMAIL_SUBMIT)).click()


def _wait_for_next_step(driver, wait) -> str:
    """Wait for the screen after the email step and return which one it is."""

    def detect(drv):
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
    password_input.click()
    password_input.send_keys(password)
    wait.until(EC.element_to_be_clickable(PASSWORD_SUBMIT)).click()


def _enter_otp(driver, wait):
    """Ask the user for the one-time code Strava emailed and submit it."""
    code = input(
        "Strava sent a one-time code to your email address. Please enter it: "
    ).strip()
    inputs = [i for i in driver.find_elements(*OTP_FORM_INPUTS) if i.is_displayed()]
    if len(inputs) == len(code):
        # One input field per digit
        for field, digit in zip(inputs, code, strict=True):
            field.send_keys(digit)
    else:
        inputs[0].click()
        inputs[0].send_keys(code)
    wait.until(EC.element_to_be_clickable(OTP_SUBMIT)).click()


def _wait_until_logged_in(driver, wait):
    try:
        wait.until(lambda drv: not drv.current_url.startswith(LOGIN_URL))
    except TimeoutException:
        _fail(
            driver,
            "Login did not complete (wrong credentials, or Strava's bot "
            "protection rejected the login).",
        )


def authenticate():
    """Login to Strava and save the authentication cookies to a file, so we can reuse it later."""
    strava_username = os.getenv("STRAVA_USERNAME")
    strava_password = os.getenv("STRAVA_PASSWORD")

    if not strava_username or not strava_password:
        raise ValueError(
            "STRAVA_USERNAME and STRAVA_PASSWORD environment variables must be set"
        )

    # Initialize Firefox browser with Selenium
    driver = webdriver.Firefox()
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
            wait.until(EC.element_to_be_clickable(USE_PASSWORD_BUTTON)).click()
            step = "password"

        # --- Step 3: enter password or one-time code ---
        if step == "password":
            _enter_password(driver, wait, strava_password)
        elif step == "otp":
            _enter_otp(driver, wait)
        else:
            _fail(driver, "Strava rejected the email address.")

        _wait_until_logged_in(driver, wait)

        # --- Step 4: Save Cookies ---
        path = cookies_path()
        # Only the user may read the cookies: they log in to the Strava account
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as file:
            pickle.dump(driver.get_cookies(), file)
        path.chmod(0o600)  # also if the file existed before
    finally:
        driver.quit()


def main():
    """Main function for CLI entry point."""
    try:
        authenticate()
        print(f"Authentication successful! Cookies saved to {cookies_path()}")
    except ValueError as exc:
        print(f"Error: {exc}")
        exit(1)
    except Exception as exc:
        print(f"Authentication failed: {exc}")
        exit(1)


if __name__ == "__main__":
    main()
