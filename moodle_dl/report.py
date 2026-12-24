"""What a sync could not do.

A sync used to have two outcomes: it worked, or it raised. Anything that
failed on the way - a section that would not load, a file that timed out -
was printed and forgotten, and the run was still recorded as "ok, no new
files". From the dashboard, a sync that fetched nothing because there was
nothing new looked exactly like one that fetched nothing because the wifi
was down.

So failures are collected here as they happen, and the run is only "ok" when
there are none.
"""
from __future__ import annotations

import dataclasses
import re


class SyncAborted(RuntimeError):
    """Something that ends the whole run, not just the item at hand.

    Most errors belong to one file and must not stop the others, so there are
    a lot of broad `except Exception` blocks. These have to get past every one
    of them: carrying on after a sign-out only records a hundred files as
    broken.
    """


_SECRETS = (
    (re.compile(r"(?im)^(\s*-?\s*(?:set-)?(?:cookie|authorization)\s*:).*$"),
     r"\1 (removed)"),
    (re.compile(r"(?i)(sesskey=)[^&\s\"']+"), r"\1(removed)"),
)


def redact(text: str) -> str:
    """Take the user's sign-in out of an error message.

    When a request fails, Playwright's error quotes the whole of it, cookies
    included - and whoever holds the Moodle cookie is signed in as that
    student. The failure panel has a Copy button and asks for the text to be
    pasted into a public issue.
    """
    for pattern, stand_in in _SECRETS:
        text = pattern.sub(stand_in, text)
    return text


def brief(e: BaseException | str) -> str:
    """An error in one line: what happened, without the request log."""
    lines = redact(str(e)).strip().splitlines()
    return lines[0].strip()[:200] if lines else type(e).__name__


class RequestFailed(RuntimeError):
    """No answer at all: the connection dropped, or time ran out."""


class HttpError(RuntimeError):
    """Moodle answered, but not with the thing we asked for."""

    # The server is busy or restarting: the same request may work in a moment.
    BUSY = {429, 502, 503, 504}

    def __init__(self, url: str, status: int):
        super().__init__(f"GET {url} -> HTTP {status}")
        self.status = status

    @property
    def temporary(self) -> bool:
        # 4xx is an answer about the item: hidden, removed, not for students.
        # Asking again tomorrow gets the same one.
        return self.status in self.BUSY or self.status >= 500


@dataclasses.dataclass
class Report:
    new: int = 0
    missed: list[tuple[str, str]] = dataclasses.field(default_factory=list)

    def miss(self, what: str, why: BaseException | str) -> None:
        """Note an item that is still missing and will be tried again."""
        self.missed.append((what, brief(why)))


def is_final(e: BaseException) -> bool:
    """An answer that trying again will not change."""
    return isinstance(e, HttpError) and not e.temporary
