"""The one error type the API returns, and the translation of LanceDB errors into it."""

import logging
import re

log = logging.getLogger(__name__)


# How LanceDB words a failure of S3: on a table, then when it connects.
S3_FAILURES = ("Generic S3 error", 'store: "S3"')


class AscalonError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def translate(exc: Exception) -> AscalonError:
    """Turn any exception into an error that is safe to show to a caller."""
    if isinstance(exc, AscalonError):
        return exc
    text = str(exc)
    # Lance also uses its IO error for local files, such as those of an index build.
    local = "(os error" in text
    if any(words in text for words in S3_FAILURES) or ("LanceError(IO)" in text and not local):
        log.warning("storage error: %s", text)
        return AscalonError(503, "storage_unavailable", "S3 storage did not answer correctly")
    # LanceDB reports bad filters and bad queries with these types.
    if isinstance(exc, ValueError) or type(exc).__name__ == "ColumnNotFoundError":
        return AscalonError(422, "invalid_request", text)
    log.error("unexpected error", exc_info=exc)
    return AscalonError(500, "internal", "Unexpected error, see the server logs")


def is_missing(exc: Exception) -> bool:
    """Whether S3 answered that a file of a table does not exist, rather than failed."""
    text = str(exc)
    return "not found" in text.lower() and "Generic S3 error" not in text


def refusal(exc: Exception) -> str | None:
    """Why S3 refused a request, None if it may accept the same one later."""
    text = str(exc)
    if "BadScheme" in text:
        return "the endpoint is not https: set ASCALON_S3_ALLOW_HTTP=true to accept it"
    if not re.search(r"status:? 4(?!08|29)\d\d", text):  # 408: too slow, 429: too many
        return None
    found = re.search(r"<Code>(.*?)</Code>.*?<Message>(.*?)</Message>", text, re.DOTALL)
    return f"{found[1]}: {found[2]}" if found else "the request was refused"


def translate_filter(exc: Exception) -> AscalonError:
    """Same, for a call that fails on bad input only because of the caller's filter."""
    error = translate(exc)
    if error.code == "invalid_request":
        return AscalonError(422, "invalid_filter", error.message)
    return error
