"""Tests for clicking through Strava's cookie consent banner during the login."""

import importlib

import pytest
from selenium.common.exceptions import (
    ElementClickInterceptedException,
    NoSuchElementException,
)

# The package exports the function authenticate under the module's name
authenticate = importlib.import_module("segment_downloader.authenticate")


class FakeElement:
    """An element whose first clicks are intercepted while the banner is shown."""

    def __init__(self, page, covered=True):
        self.page = page
        self.covered = covered
        self.clicks = 0

    def click(self):
        if self.covered and self.page.banner_shown:
            raise ElementClickInterceptedException("covered by CybotCookiebotDialog")
        self.clicks += 1

    def is_displayed(self):
        return self.page.banner_shown


class FakePage:
    """A login page with a cookie banner, optionally without a decline button."""

    def __init__(self, decline_button=True):
        self.banner_shown = True
        self.decline_button = decline_button
        self.scripts = []

    def find_element(self, by, value):
        elements = self.find_elements(by, value)
        if not elements:
            raise NoSuchElementException(value)
        return elements[0]

    def find_elements(self, by, value):
        if (by, value) == authenticate.COOKIE_DECLINE and self.decline_button:
            return [DeclineButton(self)]
        if (by, value) == authenticate.COOKIE_DIALOG and self.banner_shown:
            return [FakeElement(self, covered=False)]
        return []

    def execute_script(self, script, *args):
        self.scripts.append(script)
        self.banner_shown = False


class DeclineButton(FakeElement):
    def __init__(self, page):
        super().__init__(page, covered=False)

    def click(self):
        super().click()
        self.page.banner_shown = False


def test_click_without_banner():
    page = FakePage()
    page.banner_shown = False
    element = FakeElement(page)
    authenticate._click(page, element)
    assert element.clicks == 1
    assert page.scripts == []


def test_click_declines_cookies_and_retries():
    page = FakePage()
    element = FakeElement(page)
    authenticate._click(page, element)
    assert element.clicks == 1
    assert not page.banner_shown
    assert page.scripts == []  # the decline button was enough


def test_click_removes_banner_without_decline_button():
    page = FakePage(decline_button=False)
    element = FakeElement(page)
    authenticate._click(page, element)
    assert element.clicks == 1
    assert page.scripts == [authenticate.DISMISS_COOKIE_BANNER_SCRIPT]


def test_click_still_covered_raises():
    page = FakePage(decline_button=False)
    element = FakeElement(page)
    # Something other than the banner keeps covering the element
    page.execute_script = lambda *args: None
    with pytest.raises(ElementClickInterceptedException):
        authenticate._click(page, element)
