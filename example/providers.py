"""Shared ESI client."""

# Standard Library
import logging
import random
import sys
from contextlib import contextmanager
from http import HTTPStatus
from pathlib import Path

# Third Party
from aiopenapi3 import RequestError
from celery import Task

# Django
from django.conf import settings
from django.utils import timezone

# Alliance Auth
from allianceauth.services.hooks import get_extension_logger
from esi.exceptions import (
    ESIBucketLimitException,
    ESIErrorLimitException,
    HTTPServerError,
)
from esi.openapi_clients import ESIClientProvider

# AA Example
from example import (
    __app_name_useragent__,
    __esi_compatibility_date__,
    __github_url__,
    __operations__,
    __title__,
    __version__,
)
from example.errors import DownTimeError

spec_file = Path(__file__).parent / f"openapi_{__esi_compatibility_date__}.json"
esi = ESIClientProvider(
    compatibility_date=__esi_compatibility_date__,
    ua_appname=__app_name_useragent__,
    ua_version=__version__,
    ua_url=__github_url__,
    operations=__operations__,
    spec_file=spec_file,
)

DOWNTIME_TIMER = 60 * 10  # 10 minutes

# HTTP status codes of ESI server errors that are worth a retry
ESI_RETRY_STATUS_CODES = (
    HTTPStatus.BAD_GATEWAY,
    HTTPStatus.SERVICE_UNAVAILABLE,
    HTTPStatus.GATEWAY_TIMEOUT,
)


class AppLogger(logging.LoggerAdapter):
    """
    Custom logger adapter that adds a prefix to log messages.

    Taken from the `allianceauth-app-utils` package.
    Credits to: Erik Kalkoken
    """

    def __init__(self, my_logger, prefix):
        """
        Initializes the AppLogger with a logger and a prefix.

        :param my_logger: Logger instance
        :type my_logger: logging.Logger
        :param prefix: Prefix string to add to log messages
        :type prefix: str
        """

        super().__init__(my_logger, {})

        self.prefix = prefix

    def process(self, msg, kwargs):
        """
        Prepares the log message by adding the prefix.

        :param msg: Original log message
        :type msg: str
        :param kwargs: Additional keyword arguments for logging
        :type kwargs: dict
        :return: Tuple of modified message and kwargs
        :rtype: tuple
        """
        return f"[{self.prefix}] {msg}", kwargs

    def log(self, level, msg, *args, **kwargs):
        """
        Logs the message under the name of the module that made the call.

        All modules share this one adapter, so without this every entry would
        carry the name of the adapter's logger. A module of the app gets a child
        logger, e.g. `extensions.example.tasks` shown as `example.tasks`, which
        inherits its level from the app logger and propagates to it.

        :param level: Log level
        :type level: int
        :param msg: Original log message
        :type msg: str
        """
        if not self.isEnabledFor(level):
            return
        target = self.logger
        frame = sys._getframe(1)
        # Skip the frames of `LoggerAdapter.info()`, `.debug()` and so on.
        while frame is not None and frame.f_code.co_filename == logging.__file__:
            frame = frame.f_back
        module = frame.f_globals.get("__name__", "") if frame is not None else ""
        if module.startswith(f"{self.logger.name}."):
            target = logging.getLogger(f"extensions.{module}")
            target.name = module
        msg, kwargs = self.process(msg, kwargs)
        # Point file and line number at the caller instead of this method.
        kwargs["stacklevel"] = kwargs.get("stacklevel", 1) + 1
        target.log(level, msg, *args, **kwargs)


logger = AppLogger(
    my_logger=get_extension_logger(__name__.split(".", maxsplit=1)[0]),
    prefix=__title__,
)


def is_retryable_esi_error(exc: Exception) -> bool:
    """Check if `retry_task_on_esi_error` retries the task on this exception."""
    if isinstance(exc, HTTPServerError):
        return exc.status_code in ESI_RETRY_STATUS_CODES
    return isinstance(
        exc,
        (ESIErrorLimitException, ESIBucketLimitException, RequestError, DownTimeError),
    )


@contextmanager
def retry_task_on_esi_error(task: Task):
    """Retry Task when a ESI error occurs.

    Taken from the `allianceauth-app-utils` package.
    Credits to: Erik Kalkoken

    Retries on:
    - Error limits reached (ESIErrorLimitException)
    - Rate limit errors (ESIBucketLimitException)
    - HTTPError with status codes 502, 503, 504 (server errors)
    - RequestError (network issues, timeouts, etc.)
    - DownTimeError (ESI's daily downtime from 11:00 to 11:15 UTC)

    :param task: Celery Task instance
    :return: Context manager that retries the task on ESI errors.

    """

    def retry(exc: Exception, retry_after: float, issue: str):
        backoff_jitter = int(random.uniform(2, 5) ** task.request.retries)
        countdown = retry_after + backoff_jitter
        if not isinstance(exc, DownTimeError):
            logger.warning(
                "ESI Error encountered: %s. Retrying after %.2f seconds. Issue: %s",
                str(exc),
                countdown,
                issue,
            )
        raise task.retry(countdown=countdown, exc=exc)

    def daily_downtime():
        """Checks if the current time is within ESI's daily downtime window (11:00 - 11:15 UTC)."""
        if getattr(settings, "DISABLE_DAILY_DOWNTIME_CHECK", False):
            return False

        is_downtime = (
            timezone.now().time() >= timezone.datetime.strptime("11:00", "%H:%M").time()
            and timezone.now().time()
            <= timezone.datetime.strptime("11:15", "%H:%M").time()
        )
        if not is_downtime:
            return False
        return True

    try:
        if daily_downtime():
            raise DownTimeError("ESI is in daily downtime")
        yield
    except ESIErrorLimitException as exc:
        retry(exc, exc.reset, "ESI Error Limit Reached")
    except ESIBucketLimitException as exc:
        retry(exc, exc.reset, f"ESI Bucket Limit Reached for {exc.bucket}")
    except HTTPServerError as exc:
        if exc.status_code in ESI_RETRY_STATUS_CODES:
            retry(exc, DOWNTIME_TIMER, f"ESI seems to be down (HTTP {exc.status_code})")
        raise exc
    except RequestError as exc:
        retry(exc, DOWNTIME_TIMER, "Request Error")
    except DownTimeError as exc:
        retry(exc, DOWNTIME_TIMER, "Downtime Error")
