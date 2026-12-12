"""Command-line interface for the segment downloader.

Written by Dominik Rappaport, dominik@rappaport.at, 2024
"""

import argparse
import logging
import math
import sys
from collections.abc import Callable
from pathlib import Path

from .constants import (
    CATEGORIES_AGE,
    CATEGORIES_SEX,
    CATEGORIES_WEIGHT,
    csv_path,
    state_path,
)
from .downloader import SegmentDownloader
from .exceptions import AccessBlockedException, SegmentDownloaderException

logger = logging.getLogger(__name__)

# Exit code for errors
EXIT_ERROR = 1
# Exit code when Strava blocks access. The progress is saved; scripts can wait and
# call the program again with --resume.
EXIT_BLOCKED = 3
# Exit code after Ctrl+C (128 + SIGINT, as shells report it)
EXIT_INTERRUPTED = 130


def segment_id_type(value: str) -> str:
    """argparse type for a segment ID: a positive number, kept as a string."""
    if not (value.isascii() and value.isdecimal()):
        raise argparse.ArgumentTypeError(
            f"invalid segment ID: {value!r} (must be a number)"
        )
    return value


def category_list_type(valid_categories: list[str]) -> Callable[[str], list[str]]:
    """Return an argparse type for a comma-separated list of categories.

    :param valid_categories: The allowed values
    :return: A function converting the argument into a list of valid categories"""

    def parse(value: str) -> list[str]:
        values = [v.strip() for v in value.split(",") if v.strip()]
        invalid_values = [v for v in values if v not in valid_categories]
        if invalid_values:
            raise argparse.ArgumentTypeError(
                f"invalid value(s): {', '.join(invalid_values)}. "
                f"Valid values are: {', '.join(valid_categories)}"
            )
        return values

    return parse


def non_negative_float(value: str) -> float:
    """argparse type for a finite number >= 0."""
    try:
        number = float(value)
    except ValueError:
        number = -1
    if not math.isfinite(number) or number < 0:
        raise argparse.ArgumentTypeError(
            f"invalid value: {value!r} (must be a number >= 0)"
        )
    return number


def build_parser() -> argparse.ArgumentParser:
    """Create the parser for the command-line arguments."""
    parser = argparse.ArgumentParser(description="Process a Strava segment.")
    parser.add_argument(
        "segment_id", type=segment_id_type, help="The segment ID (numerical value)"
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Resume from the last saved state if available.",
    )
    parser.add_argument(
        "--filter-sex",
        type=category_list_type(CATEGORIES_SEX),
        default=[],
        help=f"Filter by sex. Comma-separated values from: {', '.join(CATEGORIES_SEX)}",
    )
    parser.add_argument(
        "--filter-age",
        type=category_list_type(CATEGORIES_AGE),
        default=[],
        help=f"Filter by age group. Comma-separated values from: {', '.join(CATEGORIES_AGE)}",
    )
    parser.add_argument(
        "--filter-weight",
        type=category_list_type(CATEGORIES_WEIGHT),
        default=[],
        help=f"Filter by weight group. Comma-separated values from: {', '.join(CATEGORIES_WEIGHT)}",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=None,
        metavar="FILE",
        help="The CSV file to write (default: leaderboard_<segment ID>.csv). With "
        "--resume, the file given when the download was started.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite the CSV file if it exists. Without it, the program stops "
        "before downloading anything.",
    )
    parser.add_argument(
        "--no-escape-formulas",
        dest="escape_formulas",
        action="store_false",
        help="Write athlete names exactly as on Strava. By default, a name starting "
        "with =, +, - or @ gets a leading apostrophe, so spreadsheet programs "
        "don't run it as a formula.",
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help="Run Firefox without a visible window.",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Only print warnings and errors, no progress.",
    )
    parser.add_argument(
        "--wait",
        type=non_negative_float,
        default=0,
        metavar="HOURS",
        help="If Strava blocks access (rate limit, bot protection), wait up to "
        "HOURS in total and retry automatically instead of stopping. Without it, "
        f"the program saves the progress and exits with code {EXIT_BLOCKED}.",
    )
    parser.add_argument(
        "--delay",
        type=non_negative_float,
        default=None,
        metavar="SECONDS",
        help="Pause between two requests to Strava (default: 1). Longer pauses "
        "make blocks less likely.",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Print debug messages and, if the download fails, save the page "
        "(HTML, screenshot and a structure summary) to the directory 'debug'.",
    )
    return parser


def check_resume_arguments(
    segment_id: str,
    sex_filters: list[str],
    age_filters: list[str],
    weight_filters: list[str],
) -> None:
    """Make sure the arguments given with --resume match the saved download.

    :exception SegmentDownloaderException: If there is no saved download of the
    segment or the filters differ from the saved state"""
    state = SegmentDownloader.read_state(segment_id)

    for name, given, saved in (
        ("sex", sex_filters, state["sex_filters"]),
        ("age", age_filters, state["age_filters"]),
        ("weight", weight_filters, state["weight_filters"]),
    ):
        if given and sorted(given) != sorted(saved):
            raise SegmentDownloaderException(
                f"The {name} filter can't be changed when resuming "
                f"(saved: {', '.join(saved)})."
            )


def save_debug_info(leaderboard: SegmentDownloader) -> None:
    """Save the current page for debugging and tell the user what was saved."""
    files = leaderboard.save_debug_info()
    if files:
        print(
            "Saved debug information: " + ", ".join(files) + "\n"
            "summary.txt contains the page structure without athlete names. "
            "page.html and screenshot.png also contain athlete names and your "
            "account details; review them before sharing.",
            file=sys.stderr,
        )


def output_file(args: argparse.Namespace) -> Path:
    """Return the CSV file the download will write.

    :exception SegmentDownloaderException: If it exists and --force wasn't given"""
    output = args.output
    if output is None and args.resume:
        saved = SegmentDownloader.read_state(args.segment_id).get("output")
        output = Path(saved) if saved else None
    output = output or csv_path(args.segment_id)
    if output.exists() and not args.force:
        raise SegmentDownloaderException(
            f"{output} already exists. Use --force to overwrite it or --output to "
            "choose another file."
        )
    return output


def main(argv: list[str] | None = None) -> None:
    """Main function to download the leaderboard data."""
    args = build_parser().parse_args(argv)

    logging.basicConfig(
        level=logging.WARNING if args.quiet else logging.INFO,
        format="%(message)s",
        stream=sys.stderr,
    )
    if args.debug:
        # Only this package: Selenium's debug output would drown everything else
        logging.getLogger("segment_downloader").setLevel(logging.DEBUG)

    try:
        if args.resume:
            check_resume_arguments(
                args.segment_id, args.filter_sex, args.filter_age, args.filter_weight
            )
        output = output_file(args)
        options = {
            "headless": args.headless,
            "request_delay": args.delay,
            "max_wait": args.wait * 3600,
            "output": output,
            "escape_formulas": args.escape_formulas,
        }
        if args.resume:
            leaderboard = SegmentDownloader.load_state(args.segment_id, **options)
        else:
            leaderboard = SegmentDownloader(
                args.segment_id,
                sex_filters=args.filter_sex or None,
                age_filters=args.filter_age or None,
                weight_filters=args.filter_weight or None,
                **options,
            )

        with leaderboard:
            if (
                leaderboard.sex_filters != CATEGORIES_SEX
                or leaderboard.age_filters != CATEGORIES_AGE
                or leaderboard.weight_filters != CATEGORIES_WEIGHT
            ):
                logger.info(
                    "Applying filters - Sex: %s, Age: %s, Weight: %s",
                    ", ".join(leaderboard.sex_filters),
                    ", ".join(leaderboard.age_filters),
                    ", ".join(leaderboard.weight_filters),
                )

            try:
                leaderboard.scrape_leaderboard()
            except AccessBlockedException as exc:
                if args.debug:
                    save_debug_info(leaderboard)
                print(
                    f"{exc}\n"
                    f"The progress is saved ({leaderboard.progress_description()}). "
                    "Continue once Strava allows access again, e.g. in an hour:\n"
                    f"  segment_downloader {leaderboard.segment_id} --resume\n"
                    "or let the program wait and retry with --wait HOURS.",
                    file=sys.stderr,
                )
                sys.exit(EXIT_BLOCKED)
            except SegmentDownloaderException:
                if args.debug:
                    save_debug_info(leaderboard)
                raise
    except KeyboardInterrupt:
        # The state is saved after every page, so there is nothing to save here.
        if state_path(args.segment_id).exists():
            print(
                "\nInterrupted. Continue the download with --resume.", file=sys.stderr
            )
        else:
            print("\nInterrupted before the first page was saved.", file=sys.stderr)
        sys.exit(EXIT_INTERRUPTED)
    except SegmentDownloaderException as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(EXIT_ERROR)


if __name__ == "__main__":
    main()
