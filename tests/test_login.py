"""Tests of the login steps on Strava's login page, with a simulated page."""

import importlib
import json
import logging

import pytest
from selenium.common.exceptions import NoSuchElementException

from segment_downloader import browser
from segment_downloader.constants import cookies_path
from segment_downloader.exceptions import AuthenticationError, InteractionRequiredError

# The package exports the function authenticate under the module's name
authenticate = importlib.import_module("segment_downloader.authenticate")

DASHBOARD = "https://www.strava.com/dashboard"
COOKIES = [{"name": "session", "value": "logged-in"}]


class FakeElement:
    def __init__(self, page, name, on_click=None, text="", displayed=True):
        self.page = page
        self.name = name
        self.on_click = on_click
        self.text = text
        self.displayed = displayed

    def click(self):
        self.page.clicks.append(self.name)
        if self.on_click:
            self.on_click()

    def send_keys(self, keys):
        self.page.typed.append((self.name, keys))

    def is_displayed(self):
        return self.displayed

    def is_enabled(self):
        return True


class FakeLoginPage:
    """Strava's login page: email first, then password or one-time code.

    after_email: the screen after submitting the email address: "password",
        "use_password", "otp", "alert", "captcha" or "email" (no reaction)
    start: the first screen: "email", "captcha" or "empty"
    otp_fields: number of input fields for the one-time code
    otp_fields_visible: whether those fields are displayed
    password: the correct password
    """

    def __init__(self, after_email="password", start="email"):
        self.after_email = after_email
        self.screen = start
        self.otp_fields = 6
        self.otp_fields_visible = True
        self.password = "secret"
        self.current_url = "about:blank"
        self.clicks = []
        self.typed = []
        self.alert = ""
        self.quit_called = False
        self.scripts = []
        # reCAPTCHA reports being ready from this check on (None: never)
        self.recaptcha_ready_after = 0
        self.recaptcha_checks = 0
        # Whether reCAPTCHA was ready when each form was submitted
        self.submitted_with_recaptcha = []

    @property
    def recaptcha_ready(self):
        after = self.recaptcha_ready_after
        return after is not None and self.recaptcha_checks > after

    # --- WebDriver API used by authenticate ---

    def get(self, url):
        self.current_url = url

    def find_element(self, by, value):
        elements = self.find_elements(by, value)
        if not elements:
            raise NoSuchElementException(value)
        return elements[0]

    def find_elements(self, by, value):
        return self._elements().get((by, value), [])

    def execute_script(self, script, *args):
        self.scripts.append(script)
        if script == authenticate.RECAPTCHA_READY_SCRIPT:
            self.recaptcha_checks += 1
            return self.recaptcha_ready
        return json.dumps({"webdriver": True})

    def get_cookies(self):
        return COOKIES

    def quit(self):
        self.quit_called = True

    # --- Screens ---

    def _element(self, name, **kwargs):
        return [FakeElement(self, name, **kwargs)]

    def _elements(self):
        a = authenticate
        elements = {}
        if self.alert:
            elements[a.ALERT] = self._element("alert", text=self.alert)
        if self.screen == "email":
            elements[a.EMAIL_INPUT] = self._element("email")
            elements[a.EMAIL_SUBMIT] = self._element(
                "email-submit", on_click=self._submit_email
            )
        elif self.screen == "captcha":
            elements[a.CAPTCHA_FRAME] = self._element("captcha")
        elif self.screen == "use_password":
            elements[a.USE_PASSWORD_BUTTON] = self._element(
                "use-password", on_click=lambda: setattr(self, "screen", "password")
            )
        elif self.screen == "password":
            elements[a.PASSWORD_INPUT] = self._element("password")
            elements[a.PASSWORD_SUBMIT] = self._element(
                "password-submit", on_click=self._submit_password
            )
        elif self.screen == "otp":
            elements[a.OTP_FORM_INPUTS] = [
                FakeElement(self, f"otp{i}", displayed=self.otp_fields_visible)
                for i in range(self.otp_fields)
            ]
            elements[a.OTP_SUBMIT] = self._element(
                "otp-submit", on_click=lambda: setattr(self, "current_url", DASHBOARD)
            )
        return elements

    def _submit_email(self):
        self.submitted_with_recaptcha.append(self.recaptcha_ready)
        if self.after_email == "alert":
            self.alert = "Please enter a valid email address."
        else:
            self.screen = self.after_email

    def _submit_password(self):
        self.submitted_with_recaptcha.append(self.recaptcha_ready)
        typed = [keys for name, keys in self.typed if name == "password"]
        if typed and typed[-1] == self.password:
            self.current_url = DASHBOARD
        else:
            self.alert = "The password is incorrect."


@pytest.fixture
def page(monkeypatch):
    """The simulated login page, with short timeouts and credentials set."""
    page = FakeLoginPage()
    monkeypatch.setattr(browser.webdriver, "Firefox", lambda options=None: page)
    monkeypatch.setattr(authenticate, "TIMEOUT", 0.3)
    monkeypatch.setenv("STRAVA_USERNAME", "me@example.com")
    monkeypatch.setenv("STRAVA_PASSWORD", "secret")
    return page


def saved_cookies():
    return json.loads(cookies_path().read_text(encoding="utf-8"))


def test_login_with_password(page):
    authenticate.authenticate()
    assert ("email", "me@example.com") in page.typed
    assert ("password", "secret") in page.typed
    assert saved_cookies() == COOKIES
    assert page.quit_called


def test_login_waits_for_recaptcha_before_submitting(page):
    page.recaptcha_ready_after = 3
    authenticate.authenticate()
    assert page.submitted_with_recaptcha == [True, True]
    assert saved_cookies() == COOKIES


def test_login_goes_on_if_recaptcha_never_loads(page, monkeypatch, caplog):
    monkeypatch.setattr(authenticate, "RECAPTCHA_TIMEOUT", 0.3)
    page.recaptcha_ready_after = None
    with caplog.at_level("DEBUG", logger="segment_downloader"):
        authenticate.authenticate()
    assert page.submitted_with_recaptcha == [False, False]
    assert "reCAPTCHA did not load" in caplog.text
    assert saved_cookies() == COOKIES


def test_login_switching_to_password(page):
    page.after_email = "use_password"
    authenticate.authenticate()
    assert "use-password" in page.clicks
    assert saved_cookies() == COOKIES


def test_wrong_password(page, monkeypatch):
    monkeypatch.setenv("STRAVA_PASSWORD", "wrong")
    with pytest.raises(AuthenticationError, match="Strava says: The password is"):
        authenticate.authenticate()
    assert not cookies_path().exists()
    assert page.quit_called


def test_email_rejected(page):
    page.after_email = "alert"
    with pytest.raises(AuthenticationError) as exc:
        authenticate.authenticate()
    assert "rejected the email address" in str(exc.value)
    assert "Please enter a valid email address." in str(exc.value)
    assert not isinstance(exc.value, InteractionRequiredError)


def test_no_reaction_after_email(page):
    page.after_email = "email"
    with pytest.raises(AuthenticationError, match="did not continue"):
        authenticate.authenticate()


def test_no_email_field(page):
    page.screen = "empty"
    with pytest.raises(AuthenticationError, match="shows no email field") as exc:
        authenticate.authenticate()
    assert not isinstance(exc.value, InteractionRequiredError)


def test_captcha_instead_of_login_form(page):
    page.screen = "captcha"
    with pytest.raises(InteractionRequiredError, match="instead of the login form"):
        authenticate.authenticate()


def test_captcha_after_email(page):
    page.after_email = "captcha"
    with pytest.raises(InteractionRequiredError, match="after entering the email"):
        authenticate.authenticate()
    assert not cookies_path().exists()


def test_one_time_code_one_field_per_digit(page, monkeypatch):
    page.after_email = "otp"
    monkeypatch.setattr("builtins.input", lambda prompt: " 123456 ")
    authenticate.authenticate()
    assert [keys for name, keys in page.typed if name.startswith("otp")] == list(
        "123456"
    )
    assert saved_cookies() == COOKIES


def test_one_time_code_single_field(page, monkeypatch):
    page.after_email = "otp"
    page.otp_fields = 1
    monkeypatch.setattr("builtins.input", lambda prompt: "123456")
    authenticate.authenticate()
    assert ("otp0", "123456") in page.typed
    assert saved_cookies() == COOKIES


def test_one_time_code_without_visible_field(page, monkeypatch):
    page.after_email = "otp"
    page.otp_fields_visible = False
    monkeypatch.setattr("builtins.input", lambda prompt: "123456")
    with pytest.raises(AuthenticationError, match="no field for the one-time code"):
        authenticate.authenticate()


def test_failed_login_logs_page_state_in_debug_mode(page, monkeypatch, caplog):
    monkeypatch.setenv("STRAVA_PASSWORD", "wrong")
    with (
        caplog.at_level("DEBUG", logger="segment_downloader"),
        pytest.raises(AuthenticationError),
    ):
        authenticate.authenticate()
    assert 'Login page state: {"webdriver": true}' in caplog.text


def test_page_state_not_read_without_debug(page, monkeypatch, caplog):
    monkeypatch.setenv("STRAVA_PASSWORD", "wrong")
    with (
        caplog.at_level("INFO", logger="segment_downloader"),
        pytest.raises(AuthenticationError),
    ):
        authenticate.authenticate()
    assert authenticate.LOGIN_DIAGNOSTICS_SCRIPT not in page.scripts


# --- Manual login (--manual) ---


class ManualLoginPage(FakeLoginPage):
    """The person logs in by hand: after a few polls the dashboard is shown."""

    def __init__(self, polls_until_login=2):
        super().__init__()
        self.polls = 0
        self.polls_until_login = polls_until_login

    @property
    def current_url(self):
        self.polls += 1
        if self.polls_until_login is not None and self.polls > self.polls_until_login:
            return DASHBOARD
        return authenticate.LOGIN_URL

    @current_url.setter
    def current_url(self, value):
        pass


@pytest.fixture
def manual_page(monkeypatch):
    page = ManualLoginPage()
    monkeypatch.setattr(browser.webdriver, "Firefox", lambda options=None: page)
    monkeypatch.delenv("STRAVA_USERNAME", raising=False)
    monkeypatch.delenv("STRAVA_PASSWORD", raising=False)
    monkeypatch.setattr(
        authenticate,
        "WebDriverWait",
        lambda driver, timeout, poll_frequency=0.5: RealWait(driver, 1, 0.01),
    )
    return page


RealWait = authenticate.WebDriverWait


def test_manual_login_saves_cookies_without_credentials(manual_page, capsys):
    authenticate.authenticate(manual=True)
    assert saved_cookies() == COOKIES
    assert manual_page.typed == []
    assert manual_page.clicks == []
    assert manual_page.quit_called
    assert "log in to Strava in the Firefox window" in capsys.readouterr().out


def test_manual_login_timeout(manual_page):
    manual_page.polls_until_login = None
    with pytest.raises(AuthenticationError, match="wasn't completed"):
        authenticate.authenticate(manual=True)
    assert manual_page.quit_called
    assert not cookies_path().exists()


def test_manual_login_needs_visible_browser():
    with pytest.raises(ValueError, match="visible"):
        authenticate.authenticate(manual=True, headless=True)


def test_main_manual(manual_page, capsys):
    authenticate.main(["--manual"])
    assert saved_cookies() == COOKIES
    assert "Authentication successful" in capsys.readouterr().out


def test_main_rejects_manual_with_headless(capsys):
    with pytest.raises(SystemExit) as exc:
        authenticate.main(["--manual", "--headless"])
    assert exc.value.code == 2


def test_main_suggests_firefox_after_failure(page, capsys):
    page.password = "other"
    with pytest.raises(SystemExit) as exc:
        authenticate.main([])
    assert exc.value.code == 1
    assert "--from-firefox" in capsys.readouterr().err


def test_main_debug_logs_page_state(page, caplog):
    page.password = "other"
    package_logger = logging.getLogger("segment_downloader")
    level = package_logger.level
    try:
        with pytest.raises(SystemExit):
            authenticate.main(["--debug"])
    finally:
        package_logger.setLevel(level)
    assert "Login page state" in caplog.text
