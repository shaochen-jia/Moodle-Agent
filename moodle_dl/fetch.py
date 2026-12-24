"""Getting one file, and noticing when staff replace it.

A file used to be fetched once and never looked at again. Staff do replace
them - corrected slides, an assignment brief with a new rubric - and the
address on the course page stays the same, so the app went on reporting
"no new files" while the student revised from the wrong version.

Finding out must not mean downloading everything again. A HEAD request
returns a file's fingerprint without the file, so each one is asked about at
most once a day and fetched only when the fingerprint moved.

Two rules about what happens next:

- The student's copy is never overwritten. It may carry their annotations.
  The new version is saved beside it, with the date in its name.
- "The fingerprint moved" is only a reason to look. Whether the file changed
  is decided by its contents, because re-saving an activity in Moodle moves
  dates without changing a byte.
"""
from __future__ import annotations

import dataclasses
import hashlib
import re
from email.utils import parsedate_to_datetime
from pathlib import Path

from .captions import VIDEO_EXTS, is_video_file
from .config import Config
from .downloader import (Manifest, _long, filename_from_response,
                         save_response)
from .report import HttpError
from .scraper import extract_pluginfile_links


@dataclasses.dataclass
class Result:
    path: Path | None = None        # a file that was saved
    updated: bool = False           # it is a newer version of one we had
    # A recording, which is wanted as text: (its address, the page it is
    # embedded in - where a subtitle track would be - or "")
    video: tuple[str, str] | None = None


@dataclasses.dataclass
class _Look:
    """What a HEAD request found behind a Moodle link."""
    state: str                      # "file" | "nothing" | "unknown" | "offline"
    url: str = ""
    head: object = None
    page: str = ""


def signature(headers: dict) -> dict:
    """A file's fingerprint, from whatever the server offers."""
    out: dict = {}
    etag = headers.get("etag", "").strip()
    etag = re.sub(r"^W/", "", etag).strip('"')
    etag = re.sub(r"-(gzip|br|zstd)$", "", etag)   # added by the web server
    if etag:
        out["etag"] = etag
    length = headers.get("content-length", "")
    # A compressed length describes the transfer, not the file.
    if length.isdigit() and int(length) and not headers.get("content-encoding"):
        out["length"] = int(length)
    modified = headers.get("last-modified", "")
    if modified and not _is_now(modified, headers.get("date", "")):
        out["modified"] = modified
    return out


def _is_now(modified: str, date: str) -> bool:
    """Some pages claim to have been modified at the moment you ask."""
    try:
        gap = parsedate_to_datetime(date) - parsedate_to_datetime(modified)
        return abs(gap.total_seconds()) < 5
    except (TypeError, ValueError):
        return False


def _same(known: dict, now: dict, size: int) -> bool:
    """Whether a fingerprint gives no reason to fetch the file again."""
    seen = known.get("seen") or {}
    if "etag" in seen and "etag" in now:
        return seen["etag"] == now["etag"]
    shared = [k for k in ("length", "modified") if k in seen and k in now]
    if shared:
        return all(seen[k] == now[k] for k in shared)
    # Saved by a version that kept no fingerprint. Its size is all there is,
    # and it is enough to catch most files replaced before the upgrade.
    if size and "length" in now:
        return now["length"] == size
    return True


def _is_html(resp) -> bool:
    return "text/html" in resp.headers.get("content-type", "")


def _is_recording(cfg: Config, url: str, head=None) -> bool:
    if cfg.download_videos:
        return False
    if is_video_file(url):
        return True
    if head is None:
        return False
    kind = head.headers.get("content-type", "")
    return kind.startswith(("video/", "audio/")) or Path(
        filename_from_response(head, url)).suffix.lower() in VIDEO_EXTS


def _is_unwanted(cfg: Config, url: str, head) -> bool:
    return bool(cfg.skip_extensions) and Path(
        filename_from_response(head, url)).suffix.lower() in cfg.skip_extensions


def _lasting(cfg: Config, url: str) -> str:
    """The address if it will still work tomorrow. Some sites hand files over
    from separate storage, through a link that expires within minutes."""
    return url if url.startswith(cfg.base_url) and "pluginfile.php" in url else ""


def _look(sess, cfg: Config, url: str) -> _Look:
    """Follow a Moodle link to the file behind it, without fetching the file."""
    head = sess.head(url)
    if head is None:
        return _Look("offline")
    if not head.ok:
        return _Look("unknown")
    if not _is_html(head):
        return _Look("file", _lasting(cfg, head.url) or url, head)
    # A resource shown inside a Moodle page: the real link is in there.
    links = extract_pluginfile_links(sess.get_html(url), cfg.base_url)
    if not links:
        return _Look("nothing")
    file_url = links[0][1]
    head = sess.head(file_url)
    if head is None or not head.ok:
        head = None
    elif _is_html(head):
        return _Look("nothing")
    return _Look("file", file_url, head, page=url)


def fetch_file(sess, cfg: Config, manifest: Manifest, url: str,
               dest: Path) -> Result:
    """Bring one file up to date in `dest`. Raises if it could not be had."""
    known = manifest.find(url)
    if known is None:
        return _fetch_new(sess, cfg, manifest, url, dest)
    if manifest.has(url) and not manifest.due(url):
        return Result()
    return _refresh(sess, cfg, manifest, url, known)


def _fetch_new(sess, cfg: Config, manifest: Manifest, url: str,
               dest: Path) -> Result:
    if _is_recording(cfg, url):
        return Result(video=(url, ""))
    # Look before fetching. A lecture video behind an ordinary-looking link
    # used to be downloaded in full on every sync, only to be thrown away once
    # its name was known.
    look = _look(sess, cfg, url)
    if look.state == "nothing":
        return Result()
    file_url = look.url or url
    if look.state == "file":
        if _is_recording(cfg, file_url, look.head):
            return Result(video=(file_url, look.page))
        if look.head is not None and _is_unwanted(cfg, file_url, look.head):
            return Result()
        if file_url != url:
            twin = manifest.find(file_url)
            if twin is not None:            # the same file, linked twice
                manifest.link(url, twin, file=_lasting(cfg, file_url))
                return Result()

    resp = sess.get_raw(file_url, patient=look.state != "offline")
    if not resp.ok:
        raise HttpError(file_url, resp.status)
    if _is_html(resp):
        # Only reached when the site would not answer a HEAD request.
        links = extract_pluginfile_links(resp.text(), cfg.base_url)
        if not links:
            return Result()
        file_url = links[0][1]
        if _is_recording(cfg, file_url):
            return Result(video=(file_url, url))
        twin = manifest.find(file_url)
        if twin is not None:
            manifest.link(url, twin, file=_lasting(cfg, file_url))
            return Result()
        resp = sess.get_raw(file_url)
        if not resp.ok:
            raise HttpError(file_url, resp.status)
        if _is_html(resp):
            return Result()

    path = save_response(resp, dest, cfg, manifest, file_url)
    entry = manifest.entry(file_url)
    if entry is None:
        return Result()                      # a type the user asked to skip
    manifest.link(file_url, entry, seen=signature(resp.headers),
                  file=_lasting(cfg, file_url))
    if url != file_url:
        manifest.link(url, manifest.entry(file_url))
    manifest.save()
    return Result(path=path)


def _refresh(sess, cfg: Config, manifest: Manifest, url: str,
             known: dict) -> Result:
    """Ask whether a file we have was replaced, and fetch it if so."""
    look = None
    if known.get("file") and manifest.key(url) in manifest.data:
        # Straight to the file: opening its activity page every day would show
        # up in the unit's statistics as the student viewing it.
        head = sess.head(known["file"])
        if head is None:
            return Result()                  # offline: ask again next time
        if head.ok and not _is_html(head):
            look = _Look("file", known["file"], head)
    if look is None:                         # never recorded, or renamed since
        look = _look(sess, cfg, url)
    if look.state == "offline":
        return Result()
    if look.state != "file" or look.head is None:
        manifest.link(url, known)            # nothing to go on; leave it be
        return Result()

    now = signature(look.head.headers)
    lasting = _lasting(cfg, look.url)
    if _is_recording(cfg, look.url, look.head) \
            or _same(known, now, manifest.size_of(known)):
        manifest.link(url, known, seen=now, file=lasting)
        return Result()

    resp = sess.get_raw(look.url)
    if not resp.ok:
        raise HttpError(look.url, resp.status)
    body = resp.body()
    if _is_html(resp):
        manifest.link(url, known)
        return Result()
    got = signature(resp.headers)
    if any(now[k] != got[k] for k in now.keys() & got.keys()):
        # Two requests a moment apart and two different fingerprints: this one
        # is generated on demand, and would look "replaced" every single day.
        manifest.link(url, known, volatile=True)
        return Result()
    if _unchanged(known, body, manifest.size_of(known)):
        manifest.link(url, known, seen=got, file=lasting)
        return Result()

    path = save_response(resp, Path(known["path"]).parent, cfg, manifest,
                         look.url, replaces=True, body=body)
    entry = manifest.entry(look.url)
    if entry is None:
        return Result()
    manifest.link(look.url, entry, seen=got, file=lasting)
    manifest.link(url, manifest.entry(look.url))
    manifest.save()
    return Result(path=path, updated=path is not None)


def _unchanged(known: dict, body: bytes, size: int) -> bool:
    """Compare against what was downloaded, not what is on disk now: a PDF
    the student has highlighted differs from Moodle's copy, and is not old."""
    if known.get("sha1"):
        return known["sha1"] == hashlib.sha1(body).hexdigest()
    if size:
        return size == len(body)
    try:
        return _long(Path(known["path"])).read_bytes() == body
    except OSError:
        return False
