"""Tests of the CSV and state files, the command-line options around them and the
handling of errors while reading and writing them."""

import csv
import json
import os
from pathlib import Path

import pytest
from selenium.common.exceptions import WebDriverException

from segment_downloader import cli, downloader
from segment_downloader.constants import (
    FILENAME_STATE_LEGACY,
    csv_path,
    state_path,
)
from segment_downloader.exceptions import SegmentDownloaderException

from .fake_driver import SEGMENT_ID, blocked_answer


def run_cli(*args, segment_id=SEGMENT_ID):
    try:
        cli.main([segment_id, *args])
    except SystemExit as exc:
        return exc.code
    return 0


def read_csv(path=None):
    with open(path or csv_path(SEGMENT_ID), newline="", encoding="utf-8") as file:
        return list(csv.DictReader(file))


def names(rows):
    return {row["Name"] for row in rows}


# --- CSV file --------------------------------------------------------------------


def test_default_output_file(fake_driver):
    assert run_cli() == 0
    assert csv_path(SEGMENT_ID) == Path(f"leaderboard_{SEGMENT_ID}.csv")
    assert len(read_csv()) == len(fake_driver.athletes)


def test_output_option(fake_driver, tmp_path):
    target = tmp_path / "out" / "result.csv"
    target.parent.mkdir()
    assert run_cli("--output", str(target)) == 0
    assert len(read_csv(target)) == len(fake_driver.athletes)
    assert not csv_path(SEGMENT_ID).exists()


def test_existing_output_stops_before_downloading(fake_driver, capsys):
    csv_path(SEGMENT_ID).write_text("my analysis", encoding="utf-8")
    assert run_cli() == cli.EXIT_ERROR
    assert "--force" in capsys.readouterr().err
    assert fake_driver.requests == []  # nothing downloaded
    assert csv_path(SEGMENT_ID).read_text(encoding="utf-8") == "my analysis"


def test_force_overwrites(fake_driver):
    csv_path(SEGMENT_ID).write_text("old", encoding="utf-8")
    assert run_cli("--force") == 0
    assert len(read_csv()) == len(fake_driver.athletes)


def test_resume_writes_to_the_output_given_at_the_start(fake_driver, tmp_path):
    target = tmp_path / "result.csv"
    fake_driver.interrupt_at = 3
    assert run_cli("-o", str(target)) == cli.EXIT_INTERRUPTED
    fake_driver.interrupt_at = None
    assert run_cli("--resume") == 0
    assert target.exists()
    assert not csv_path(SEGMENT_ID).exists()


def test_csv_can_not_be_written(fake_driver, capsys, tmp_path):
    target = tmp_path / "missing_directory" / "result.csv"
    assert run_cli("-o", str(target)) == cli.EXIT_ERROR
    assert "Can't write the leaderboard data" in capsys.readouterr().err
    # The download can be finished once the problem is fixed
    assert state_path(SEGMENT_ID).exists()


@pytest.mark.parametrize(
    "name",
    [
        "Müller, Jörg",
        'Anna "The Rocket" Huber',
        "Zoë Ångström-Øberg",
        "Line\nbreak",
        "李小龙",
    ],
)
def test_names_survive_the_csv_file(fake_driver, name):
    fake_driver.athletes[0]["name"] = name
    assert run_cli() == 0
    assert name in names(read_csv())


@pytest.mark.parametrize(
    ("name", "escaped"),
    [
        ('=HYPERLINK("http://evil")', '\'=HYPERLINK("http://evil")'),
        ("+43 Rider", "'+43 Rider"),
        ("-Rider-", "'-Rider-"),
        ("@rider", "'@rider"),
        ("Normal = Name", "Normal = Name"),
    ],
)
def test_formulas_are_escaped(fake_driver, name, escaped):
    fake_driver.athletes[0]["name"] = name
    assert run_cli() == 0
    rows = read_csv()
    assert escaped in names(rows)
    if escaped != name:
        assert name not in names(rows)


def test_formula_escaping_can_be_turned_off(fake_driver):
    fake_driver.athletes[0]["name"] = "=1+1"
    assert run_cli("--no-escape-formulas") == 0
    assert "=1+1" in names(read_csv())


def test_numbers_are_not_escaped():
    assert downloader.escape_formula(None) is None
    assert downloader.escape_formula("") == ""
    # Only the name column is escaped: negative VAM values stay numbers
    row = downloader.parse_effort({"displayName": "-x-", "vam": -120.4})
    assert row["VAM"] == "-120"


# --- State file ------------------------------------------------------------------


def test_state_file_is_named_after_the_segment(fake_driver):
    fake_driver.interrupt_at = 3
    assert run_cli() == cli.EXIT_INTERRUPTED
    assert state_path(SEGMENT_ID) == Path(f"segment_downloader_{SEGMENT_ID}.state.json")
    assert state_path(SEGMENT_ID).exists()
    assert not Path(FILENAME_STATE_LEGACY).exists()
    assert not Path(f"{state_path(SEGMENT_ID)}.tmp").exists()


def test_foreign_state_json_is_left_alone(fake_driver):
    foreign = Path(FILENAME_STATE_LEGACY)
    foreign.write_text('{"my": "app"}', encoding="utf-8")
    assert run_cli() == 0
    assert foreign.read_text(encoding="utf-8") == '{"my": "app"}'


def test_state_of_older_version_is_taken_over(fake_driver):
    assert run_cli() == 0
    reference = read_csv()
    os.remove(csv_path(SEGMENT_ID))

    fake_driver.requests = []
    fake_driver.interrupt_at = 4
    assert run_cli() == cli.EXIT_INTERRUPTED
    # Simulate a download started with version 0.4.x
    os.replace(state_path(SEGMENT_ID), FILENAME_STATE_LEGACY)
    state = json.loads(Path(FILENAME_STATE_LEGACY).read_text(encoding="utf-8"))
    del state["output"]
    Path(FILENAME_STATE_LEGACY).write_text(json.dumps(state), encoding="utf-8")

    fake_driver.interrupt_at = None
    assert run_cli("--resume") == 0
    assert read_csv() == reference
    assert not Path(FILENAME_STATE_LEGACY).exists()


def test_state_of_older_version_for_another_segment_is_left_alone(fake_driver, capsys):
    fake_driver.interrupt_at = 4
    assert run_cli() == cli.EXIT_INTERRUPTED
    os.replace(state_path(SEGMENT_ID), FILENAME_STATE_LEGACY)
    assert run_cli("--resume", segment_id="43") == cli.EXIT_ERROR
    assert "no saved download of segment 43" in capsys.readouterr().err
    assert Path(FILENAME_STATE_LEGACY).exists()


def test_downloads_of_two_segments_in_one_directory(fake_driver):
    fake_driver.interrupt_at = 4
    assert run_cli() == cli.EXIT_INTERRUPTED
    state_42 = state_path(SEGMENT_ID).read_text(encoding="utf-8")
    other = downloader.SegmentDownloader.__new__(downloader.SegmentDownloader)
    other.state_file = state_path("43")
    other.remove_state()  # removing another segment's state doesn't touch 42's
    assert state_path(SEGMENT_ID).read_text(encoding="utf-8") == state_42


def test_state_can_not_be_saved(fake_driver, monkeypatch, capsys):
    real_replace = os.replace

    def fail(src, dst):
        if str(dst).endswith(".state.json"):
            raise OSError("disk full")
        return real_replace(src, dst)

    monkeypatch.setattr(downloader.os, "replace", fail)
    assert run_cli() == cli.EXIT_ERROR
    assert "Can't save the state (disk full)" in capsys.readouterr().err
    assert not Path(f"{state_path(SEGMENT_ID)}.tmp").exists()


def test_state_can_not_be_removed(fake_driver, monkeypatch, capsys):
    def fail(path):
        raise PermissionError("read-only")

    monkeypatch.setattr(downloader.os, "remove", fail)
    assert run_cli() == cli.EXIT_ERROR
    assert "Can't remove the state file" in capsys.readouterr().err


@pytest.mark.parametrize(
    "leaderboard_data",
    [
        "not a list",
        [{"sex": None}],
        [42],
    ],
    ids=["string", "missing-keys", "number"],
)
def test_resume_with_broken_entries(fake_driver, capsys, leaderboard_data):
    fake_driver.interrupt_at = 4
    assert run_cli() == cli.EXIT_INTERRUPTED
    state = json.loads(state_path(SEGMENT_ID).read_text(encoding="utf-8"))
    state["leaderboard_data"] = leaderboard_data
    state_path(SEGMENT_ID).write_text(json.dumps(state), encoding="utf-8")

    fake_driver.interrupt_at = None
    assert run_cli("--resume") == cli.EXIT_ERROR
    assert "Invalid state file" in capsys.readouterr().err


def test_resume_with_the_same_filters_in_another_order(fake_driver):
    fake_driver.interrupt_at = 4
    assert run_cli("--filter-age", "25 to 34,20 to 24") == cli.EXIT_INTERRUPTED
    fake_driver.interrupt_at = None
    assert run_cli("--resume", "--filter-age", "20 to 24,25 to 34") == 0


# --- Command line ----------------------------------------------------------------


@pytest.mark.parametrize("value", ["nan", "inf", "-inf", "-1", "abc", ""])
@pytest.mark.parametrize("option", ["--wait", "--delay"])
def test_invalid_numbers(option, value, capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main([SEGMENT_ID, f"{option}={value}"])
    assert exc.value.code == 2
    assert "must be a number >= 0" in capsys.readouterr().err


@pytest.mark.parametrize("value", ["²", "٤٢", "4 2", "-42", "42.0", ""])
def test_segment_id_must_be_ascii_digits(value, capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main([value])
    assert exc.value.code == 2
    assert "invalid segment ID" in capsys.readouterr().err


def test_interrupt_before_the_first_page(fake_driver, monkeypatch, capsys):
    def interrupt(self):
        raise KeyboardInterrupt

    monkeypatch.setattr(downloader.SegmentDownloader, "save_state", interrupt)
    assert run_cli() == cli.EXIT_INTERRUPTED
    assert "before the first page was saved" in capsys.readouterr().err


def test_filters_are_logged_not_printed(fake_driver, capsys, caplog):
    with caplog.at_level("INFO"):
        assert run_cli("--filter-sex", "Women") == 0
    assert "Applying filters - Sex: Women" in caplog.text
    assert "Applying filters" not in capsys.readouterr().out


def test_quiet_hides_filters(fake_driver, capsys):
    assert run_cli("--quiet", "--filter-sex", "Women") == 0
    captured = capsys.readouterr()
    assert "Applying filters" not in captured.out + captured.err


# --- Other errors ----------------------------------------------------------------


def test_weight_classes_in_pounds(fake_driver, caplog):
    fake_driver.weight_class_unit = "lb"
    with caplog.at_level("WARNING"):
        assert run_cli() == 0
    assert "uses lb for weight classes" in caplog.text


def test_unexpected_json_answer(fake_driver, capsys):
    fake_driver.fail_at = 1
    fake_driver.failure = blocked_answer(200, '{"entries": []}', "application/json")
    assert run_cli() == cli.EXIT_ERROR
    assert "no leaderboard in the response" in capsys.readouterr().err


def test_unexpected_text_answer(fake_driver, capsys):
    fake_driver.fail_at = 1
    fake_driver.failure = blocked_answer(200, "maintenance", "text/plain")
    assert run_cli() == cli.EXIT_ERROR
    assert "Unexpected answer" in capsys.readouterr().err


def test_browser_error_while_fetching(fake_driver, monkeypatch, capsys):
    def fail(script, url):
        raise WebDriverException("browser crashed")

    monkeypatch.setattr(fake_driver, "execute_async_script", fail)
    assert run_cli() == cli.EXIT_ERROR
    assert "Can't fetch the leaderboard (browser crashed)" in capsys.readouterr().err


def test_browser_error_while_opening_the_segment(fake_driver, monkeypatch, capsys):
    def fail(url):
        raise WebDriverException("connection refused")

    monkeypatch.setattr(fake_driver, "get", fail)
    assert run_cli() == cli.EXIT_ERROR
    assert "Can't open the page of segment" in capsys.readouterr().err


def test_error_while_closing_the_browser_is_only_logged(
    fake_driver, monkeypatch, caplog
):
    def fail():
        raise WebDriverException("already gone")

    monkeypatch.setattr(fake_driver, "quit", fail)
    with caplog.at_level("WARNING"):
        assert run_cli() == 0
    assert "Can't close the browser (already gone)" in caplog.text


def test_closed_browser(fake_driver):
    leaderboard = downloader.SegmentDownloader(SEGMENT_ID)
    leaderboard.close()
    leaderboard.close()  # twice is fine
    with pytest.raises(SegmentDownloaderException, match="already been closed"):
        leaderboard.scrape_leaderboard()
    assert leaderboard.save_debug_info() == []


def test_debug_info_saves_what_it_can(fake_driver, monkeypatch, capsys, caplog):
    def fail(path):
        return False

    monkeypatch.setattr(fake_driver, "save_screenshot", fail)
    fake_driver.fail_at = 1
    fake_driver.failure = blocked_answer(404, "Not Found")
    assert run_cli("--debug") == cli.EXIT_ERROR
    assert "screenshot failed" in caplog.text
    assert os.path.exists(os.path.join("debug", "page.html"))
    assert not os.path.exists(os.path.join("debug", "screenshot.png"))
