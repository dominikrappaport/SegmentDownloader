"""Custom exceptions for the segment downloader library.

Written by Dominik Rappaport, dominik@rappaport.at, 2024
"""


class SegmentDownloaderException(Exception):
    """Custom exception for the SegmentDownloader programme."""


class AccessBlockedException(SegmentDownloaderException):
    """Strava temporarily refuses access (rate limit, bot protection, outage).

    The download can be resumed once Strava allows access again."""

    def __init__(self, reason: str, retry_after: float | None = None):
        """
        :param reason: What Strava answered, e.g. "HTTP status 429"
        :param retry_after: Seconds Strava asked to wait (Retry-After header), if any
        """
        super().__init__(f"Strava is blocking access ({reason}).")
        self.reason = reason
        self.retry_after = retry_after


class SessionExpiredException(SegmentDownloaderException):
    """Strava no longer accepts the login (e.g. the session was logged out)."""


class AuthenticationError(SegmentDownloaderException):
    """Raised when the login on Strava.com could not be completed."""


class InteractionRequiredError(AuthenticationError):
    """Raised in non-interactive mode when Strava wants something only a person
    can provide: a one-time code sent by email or solving a captcha."""
