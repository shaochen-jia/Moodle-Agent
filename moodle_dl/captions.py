"""Lecture transcripts.

Recordings themselves are huge and often not downloadable, but their
captions are just text - and text is what makes a lecture searchable,
skimmable, and summarisable later.

Panopto captions come from the university's own Panopto site (one extra
single sign-on, no password); YouTube captions come from the public
transcript endpoint.
"""
from __future__ import annotations

import re
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import documents
from .downloader import Manifest, _long, sanitize
from .session import MoodleSession

TRANSCRIPT_DIR = "Transcripts"

VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".avi", ".mkv", ".webm", ".wmv", ".flv",
              ".mp3", ".m4a", ".wav"}

# Why a recording produced no transcript. The distinction matters: "none"
# is final, "blocked" and "error" are worth trying again next sync.
NONE = "none"            # the recording genuinely has no captions
BLOCKED = "blocked"      # the platform is rate-limiting us
ERROR = "error"          # network or platform failure
SIGNIN = "needs-signin"  # the platform wants a human to authenticate
DEFERRED = "deferred"    # held back on purpose to avoid a burst of requests
# No captions, and nothing configured can watch the recording itself. Not
# retryable - a later sync changes nothing - but not the dead end "none"
# implies either: reading a video is a capability only some providers have,
# so this one is fixed in the settings rather than by waiting.
NO_READER = "no-video-reader"
TOO_BIG = "too-big"      # over max_transcribe_mb, so the AI was not asked

RETRYABLE = {BLOCKED, ERROR, SIGNIN, DEFERRED}

YOUTUBE_MIN_GAP_S = 4.0  # spacing between YouTube caption requests

_REASON_TEXT = {
    NONE: "no captions published",
    BLOCKED: "the platform is rate-limiting us - will retry",
    ERROR: "could not be reached - will retry",
    SIGNIN: "needs you to sign in to the video platform",
    DEFERRED: "queued for the next sync, to stay under YouTube's limits",
    NO_READER: "no captions, and only Gemini can watch a recording itself - "
               "switch the AI provider to Gemini to get this one",
    TOO_BIG: "no captions, and too large for the AI to read - raise "
             "max_transcribe_mb in config.yaml to allow it",
}


def reason_text(reason: str) -> str:
    return _REASON_TEXT.get(reason, reason)


def is_video_file(name_or_url: str) -> bool:
    lowered = name_or_url.split("?")[0].lower()
    return any(lowered.endswith(ext) for ext in VIDEO_EXTS)

_PANOPTO_HOST = re.compile(r"https://([\w.-]*panopto\.com)", re.I)
_YT_ID = re.compile(r"(?:v=|youtu\.be/|/embed/)([A-Za-z0-9_-]{11})")


def panopto_ids(url: str) -> tuple[str, str] | None:
    """(host, session guid) for a Panopto viewer link."""
    host = _PANOPTO_HOST.match(url)
    if not host:
        return None
    guid = parse_qs(urlparse(url).query).get("id", [None])[0]
    return (host.group(1), guid) if guid else None


def youtube_id(url: str) -> str | None:
    m = _YT_ID.search(url)
    return m.group(1) if m else None


def srt_to_text(srt: str) -> str:
    """Strip cue numbers and timestamps, leaving readable prose."""
    lines = []
    for raw in srt.splitlines():
        line = raw.strip()
        if not line or line.isdigit() or "-->" in line:
            continue
        lines.append(line)
    text = " ".join(lines)
    text = re.sub(r"\[Auto-generated transcript[^\]]*\]\s*", "", text)
    text = re.sub(r"\s{2,}", " ", text).strip()
    # Break into paragraphs so the file is readable rather than one blob
    sentences = re.split(r"(?<=[.!?])\s+", text)
    paras, buf = [], []
    for s in sentences:
        buf.append(s)
        if len(buf) >= 6:
            paras.append(" ".join(buf))
            buf = []
    if buf:
        paras.append(" ".join(buf))
    return "\n\n".join(paras)


class PanoptoClient:
    """Fetches captions from a Panopto site, signing in through the
    institution's identity provider on first use."""

    def __init__(self, sess: MoodleSession):
        self.sess = sess
        self.ready: set[str] = set()

    @staticmethod
    def _choose_institution(page) -> None:
        """Panopto's login page asks which identity provider to use."""
        try:
            options = page.evaluate(
                "() => { const s = document.querySelector('select');"
                " return s ? [...s.options].map(o => ({t:o.text, v:o.value})) : []; }")
            pick = next((o for o in options
                         if "okta" in o["t"].lower()
                         or "monash" in o["t"].lower()), None)
            if pick:
                page.select_option("select", pick["v"])
                page.wait_for_timeout(400)
            for sel in ("#loginButton", "input[type=submit]",
                        "button[type=submit]", "a:has-text('Sign in')"):
                el = page.query_selector(sel)
                if el:
                    el.click()
                    return
        except Exception:
            pass

    def _open(self, url: str, done: str, tries: int = 3) -> bool:
        """Open a Panopto page, completing sign-in as many times as it asks."""
        page = self.sess.ctx.new_page()
        try:
            page.goto(url, wait_until="domcontentloaded")
            page.wait_for_timeout(2500)
            for _ in range(tries):
                if "Login.aspx" not in page.url:
                    break
                self._choose_institution(page)
                for _ in range(20):
                    page.wait_for_timeout(1500)
                    if "Login.aspx" not in page.url:
                        break
            return done in page.url and "Login.aspx" not in page.url
        except Exception:
            return False
        finally:
            page.close()

    def _sign_in(self, host: str) -> bool:
        ok = self._open(f"https://{host}/Panopto/Pages/Sessions/List.aspx",
                        done="/Panopto/Pages/")
        if ok:
            self.ready.add(host)
        return ok

    def _authorise_video(self, host: str, guid: str) -> bool:
        """Panopto grants access per recording, not once per site.

        Reading a session's metadata without opening its viewer first returns
        an empty response - which looks exactly like "this video has no
        captions". Opening the viewer performs the per-video authorisation.
        """
        return self._open(
            f"https://{host}/Panopto/Pages/Viewer.aspx?id={guid}",
            done="Viewer.aspx")

    def _delivery(self, host: str, guid: str) -> dict:
        info = self.sess.ctx.request.post(
            f"https://{host}/Panopto/Pages/Viewer/DeliveryInfo.aspx",
            form={"deliveryId": guid, "responseType": "json"})
        if not info.ok:
            return {}
        try:
            return info.json().get("Delivery", {}) or {}
        except Exception:
            return {}

    def transcript(self, host: str,
                   guid: str) -> tuple[tuple[str, str] | None, str]:
        """Returns ((session title, transcript text), reason).

        The reason matters as much as the text. A sign-in that never
        completed looks identical to a recording that genuinely has no
        captions, and reporting the first as the second is exactly what hid
        this class of failure before: one is worth another run, the other is
        final.
        """
        if host not in self.ready and not self._sign_in(host):
            return None, SIGNIN
        base = f"https://{host}/Panopto"
        deliv = self._delivery(host, guid)
        if not deliv.get("SessionName"):
            # Empty means "not authorised for this recording yet", not
            # "no such recording" - open its viewer and ask again.
            if self._authorise_video(host, guid):
                deliv = self._delivery(host, guid)
        if not deliv:
            # Still nothing once its viewer has been opened: the session did
            # not carry, so this deserves another attempt rather than a
            # verdict of "no captions".
            return None, SIGNIN
        if not deliv.get("HasCaptions"):
            return None, NONE
        title = deliv.get("SessionName") or guid
        # The language code varies per site; take it from the session itself.
        langs = [c.get("Language") for c in deliv.get("AvailableCaptions", [])]
        for lang in langs or [0]:
            r = self.sess.ctx.request.get(
                f"{base}/Pages/Transcription/GenerateSRT.ashx"
                f"?id={guid}&language={lang}")
            if r.ok:
                srt = r.text()
                if len(srt) > 50:
                    return (title, srt_to_text(srt)), "ok"
        # It says it has captions but would not hand them over - a fault on
        # the way, not an absence.
        return None, ERROR


def youtube_title(video_id: str) -> str | None:
    """The video's real title, so several videos in one week do not all end
    up sharing a filename."""
    import json
    import urllib.request
    url = ("https://www.youtube.com/oembed?format=json&url="
           f"https://www.youtube.com/watch%3Fv%3D{video_id}")
    try:
        with urllib.request.urlopen(url, timeout=20) as r:
            return json.loads(r.read().decode("utf-8")).get("title")
    except Exception:
        return None


_last_youtube_call = 0.0


def youtube_transcript(video_id: str) -> tuple[str | None, str]:
    """(text, reason). Requests are spaced out: fetching many transcripts
    back to back is what gets an IP rate-limited in the first place."""
    global _last_youtube_call
    try:
        from youtube_transcript_api import YouTubeTranscriptApi
    except ImportError:
        return None, ERROR

    wait = YOUTUBE_MIN_GAP_S - (time.monotonic() - _last_youtube_call)
    if wait > 0:
        time.sleep(wait)
    _last_youtube_call = time.monotonic()

    try:
        fetched = YouTubeTranscriptApi().fetch(video_id)
        text = " ".join(snippet.text for snippet in fetched)
        return (srt_to_text(text), "ok") if text.strip() else (None, NONE)
    except Exception as e:
        name = type(e).__name__
        if "IpBlocked" in name or "TooManyRequests" in name or "429" in str(e):
            return None, BLOCKED
        if "Disabled" in name or "NoTranscript" in name or "NotFound" in name:
            return None, NONE
        return None, ERROR


def caption_track_urls(html: str, base_url: str) -> list[str]:
    """Subtitle files a Moodle player advertises next to a video."""
    from urllib.parse import urljoin

    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "html.parser")
    out = []
    for track in soup.select("track[src]"):
        kind = (track.get("kind") or "").lower()
        if kind in ("", "captions", "subtitles"):
            out.append(urljoin(base_url, track["src"]))
    for a in soup.select('a[href$=".vtt"], a[href$=".srt"]'):
        out.append(urljoin(base_url, a["href"]))
    return out


def vtt_to_text(vtt: str) -> str:
    """WebVTT shares SRT's shape once the header and cue ids are gone."""
    body = re.sub(r"^WEBVTT.*?\n\n", "", vtt, flags=re.S)
    body = re.sub(r"^\s*\d+\s*$", "", body, flags=re.M)
    return srt_to_text(body)


SUMMARY_HEADING = "## Summary"


def transcripts_without_summary(week_folder: Path) -> list[Path]:
    """Transcripts still waiting for a summary.

    The readable copy is what we inspect, because the Word version cannot be
    read back as text - and a summary that failed on one run has to be
    retried on the next.
    """
    folder = week_folder / TRANSCRIPT_DIR
    if not folder.exists():
        return []
    out = []
    for ext in (".txt", ".md"):
        for p in sorted(folder.glob(f"*{ext}")):
            if p.with_suffix(".txt") in out or p.with_suffix(".md") in out:
                continue
            try:
                body = p.read_text(encoding="utf-8")
            except OSError:
                continue
            head = "\n".join(body.splitlines()[:40])
            if "Summary" not in head:
                out.append(p)
    return out


def _split_transcript(text: str) -> tuple[str, str, str]:
    """(title, source line, transcript body) from a saved transcript."""
    lines = text.splitlines()
    title = ""
    source = ""
    for line in lines[:8]:
        clean = line.lstrip("# ").strip()
        if clean and not title and not set(clean) <= set("-="):
            title = clean
        elif clean.lower().startswith("transcript from"):
            source = clean
    marker = "Full transcript"
    if marker in text:
        body = text.split(marker, 1)[1]
    else:
        # No summary yet: everything after the source line is the transcript.
        body = text.split(source, 1)[-1] if source else text
    return title, source, body.lstrip("\n-\n").lstrip()


def add_summary(path: Path, summary: str,
                formats=documents.DEFAULT_FORMATS) -> None:
    """Rebuild a transcript with its summary, in every chosen format."""
    title, source, body = _split_transcript(
        path.read_text(encoding="utf-8"))
    md = (f"# {title}\n\n*{source}*\n\n---\n\n"
          f"{SUMMARY_HEADING}\n\n{summary}\n\n---\n\n"
          f"## Full transcript\n\n{body}\n")
    documents.write(path.with_suffix(""), md, formats)


def _head_of(stem: Path) -> str | None:
    """The opening lines of a saved transcript, which name the recording it
    came from. "" if it exists but cannot be read, None if there is none."""
    exists = False
    for fmt in ("txt", "md", "docx"):
        p = _long(documents.with_format(stem, fmt))
        if not p.exists():
            continue
        exists = True
        try:
            if fmt == "docx":
                from docx import Document
                return "\n".join(x.text for x in Document(str(p)).paragraphs[:12])
            with open(p, encoding="utf-8") as f:
                return f.read(4000)
        except Exception:
            continue
    return "" if exists else None


def _names(head: str, url: str) -> bool:
    """Whether a transcript's opening lines refer to this recording."""
    ids = panopto_ids(url)
    mark = ids[1] if ids else youtube_id(url) or url.split("?")[0]
    return mark in head


def _free_stem(folder: Path, name: str, url: str) -> Path:
    """Where to save this recording's transcript without losing another's.

    Staff title recordings "Lecture" and "Seminar recording", several to a
    week. The second used to be written straight over the first - and because
    both were then on record as done, the first never came back.
    """
    stem, n = folder / name, 2
    while (head := _head_of(stem)) is not None and not _names(head, url):
        stem = folder / f"{name} ({n})"
        n += 1
    return stem


def forget_overwritten(manifest: Manifest) -> int:
    """Undo that for transcripts lost before 0.7.0.

    Two recordings on record with one file between them means one was
    overwritten. The file says whose it is; the others are dropped from the
    record, so this sync fetches them again under a name of their own.
    """
    by_path: dict[str, list[str]] = {}
    for key, entry in manifest.data.items():
        if key.startswith("transcript:") and isinstance(entry, dict) \
                and isinstance(entry.get("path"), str):
            by_path.setdefault(entry["path"], []).append(key)
    lost = 0
    for path, keys in by_path.items():
        if len(keys) < 2:
            continue
        p = Path(path)
        head = _head_of(p.with_name(p.stem))
        if not head:
            continue  # gone or unreadable: no telling whose it was
        for key in keys:
            mark = key.removeprefix("transcript:").removeprefix("moodle:")
            if mark not in head:
                manifest.forget(key)
                lost += 1
    if lost:
        manifest.save()
    return lost


def save_transcript(dest: Path, title: str, source: str, url: str,
                    text: str, summary: str = "",
                    formats=documents.DEFAULT_FORMATS) -> Path:
    folder = dest / TRANSCRIPT_DIR
    folder.mkdir(parents=True, exist_ok=True)
    stem = _free_stem(folder, sanitize(title), url)
    header = (f"# {title}\n\n"
              f"*Transcript from {source} — [original recording]({url})*\n\n"
              f"---\n\n")
    if summary:
        header += (f"## Summary\n\n{summary}\n\n---\n\n"
                   f"## Full transcript\n\n")
    written = documents.write(stem, header + text + "\n", formats)
    return written[0] if written else documents.with_format(stem, "txt")
