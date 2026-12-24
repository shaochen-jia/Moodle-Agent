"""Whole syncs, against a pretend Moodle, through a real browser.

    python tests/e2e.py                       # the source
    python tests/e2e.py --exe dist/App.exe    # the packaged app

`uat.py` checks the parts. This checks that they add up: a small web server
on this machine behaves like Moodle - course pages, redirects, folders,
fingerprints - and then misbehaves like it, by replacing files, dropping
connections, going down and ending the session half-way. No account and no
internet are involved, and as in `uat.py` nothing real is touched.

Needs a browser Playwright can drive: Edge, Chrome, or
`playwright install chromium`.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

# A Windows console may be unable to print an arrow; that is not a failure
sys.stdout.reconfigure(errors="replace")
TMP = Path(tempfile.mkdtemp(prefix="e2e_"))
os.environ["LOCALAPPDATA"] = str(TMP / "appdata")

PASS: list[str] = []
FAIL: list[str] = []


def check(name: str, cond: object, detail: object = "") -> None:
    (PASS if cond else FAIL).append(name)
    print(f"[{'PASS' if cond else 'FAIL'}] {name}"
          + (f"  - {detail}" if detail != "" else ""), flush=True)


# ------------------------------------------------------------ the pretend Moodle

class Moodle:
    """What the server holds, and how it is currently misbehaving."""

    def __init__(self):
        self.files: dict[str, bytes] = {}      # path under /pluginfile.php/
        self.resources: dict[int, str] = {}    # activity id -> file path
        self.embedded: set[int] = set()        # shown inside a page instead
        self.folder: list[str] = []
        self.brief = ""
        self.tracks: dict[int, str] = {}       # activity id -> subtitle path
        self.log: list[tuple[str, str]] = []
        self.fail: dict[str, list] = {}        # path fragment -> what to do
        self.head_allowed = True
        self.head_dropped = False
        self.down = False
        self.signed_out_after = -1             # requests until the session dies
        self.every_time_new: set[str] = set()  # files generated on demand

    def count(self, method: str, part: str) -> int:
        return sum(1 for m, p in self.log if m == method and part in p)


SITE = Moodle()
COOKIE = "the-students-sign-in"


def activity(mod: str, cmid: int, name: str) -> str:
    return (f'<li class="activity {mod} modtype_{mod}"><a href="{BASE}/mod/{mod}/'
            f'view.php?id={cmid}"><span class="instancename">{name}</span></a></li>')


def section(n: int, title: str, body: str) -> str:
    return (f'<li class="section" data-sectionnum="{n}"><h3 class="sectionname">'
            f'{title}</h3><ul>{body}</ul></li>')


def course_sections(course: int) -> dict[int, tuple[str, str]]:
    if course == 102:
        return {1: ("Week 1", activity("resource", 21, "Other unit slides"))}
    label = "".join(f'<li class="label"><a href="{BASE}/pluginfile.php/{p}">'
                    f'{p.rsplit("/", 1)[-1]}</a></li>'
                    for p in ("9/mod_label/intro/0/Formula sheet.pdf",
                              "9/mod_label/intro/0/Gone.pdf"))
    return {
        1: ("Week 1", activity("resource", 11, "Lecture 1 slides")
            + activity("resource", 12, "Lab sheet") + label),
        2: ("Week 2", activity("folder", 13, "Tutorials")
            + activity("resource", 14, "Lecture recording")
            + activity("resource", 15, "Attendance slip")),
        3: ("Assessments", activity("assign", 16, "Assignment 1")),
    }


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def reply(self, status: int, body: bytes = b"", kind="text/html; charset=utf-8",
              **headers) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Set-Cookie", f"MoodleSession={COOKIE}; Path=/")
        for k, v in headers.items():
            self.send_header(k.replace("_", "-"), v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def page(self, html: str) -> None:
        self.reply(200, f'<html><body>{html}</body></html>'.encode())

    def do_POST(self):
        self.rfile.read(int(self.headers.get("content-length", 0)))
        self.reply(200, b'[{"error": true}]', "application/json")

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        url = urlparse(self.path)
        path, q = unquote(url.path), parse_qs(url.query)
        SITE.log.append((self.command, path + "?" + url.query))
        if SITE.down:
            self.close_connection = True
            return
        if self.command == "HEAD" and SITE.head_dropped:
            self.close_connection = True
            return
        if self.command == "HEAD" and not SITE.head_allowed:
            return self.reply(405)
        if path.startswith("/login/"):
            return self.page('<form><input type="password"></form>')
        if SITE.signed_out_after == 0:
            return self.reply(303, Location=f"{BASE}/login/index.php")
        if SITE.signed_out_after > 0:
            SITE.signed_out_after -= 1
        for part, todo in SITE.fail.items():
            if part in path + "?" + url.query and todo \
                    and (self.command == "GET" or todo[0] == "always"):
                what = todo[0] if todo[0] == "always" else todo.pop(0)
                if what == "drop":
                    self.close_connection = True
                    return
                return self.reply(503 if what == "always" else what)
        cmid = int(q.get("id", ["0"])[0])
        if path == "/my/":
            return self.page('<script>{"sesskey":"abc"}</script>')
        if path == "/course/view.php":
            if cmid == 103:
                return self.reply(403, b"not enrolled")
            all_ = course_sections(cmid)
            if "section" in q:
                n = int(q["section"][0])
                if n not in all_:
                    return self.reply(404, b"no such section")
                return self.page(f"<ul>{section(n, *all_[n])}</ul>")
            links = "".join(f'<a href="{BASE}/course/view.php?id={cmid}&amp;'
                            f'section={n}">s</a>' for n in all_)
            return self.page(links + "<ul>" + "".join(
                section(n, t, "") for n, (t, _) in all_.items()) + "</ul>")
        if path == "/mod/folder/view.php":
            return self.page("".join(
                f'<a href="{BASE}/pluginfile.php/{quote(p)}?forcedownload=1">'
                f'{p.rsplit("/", 1)[-1]}</a>' for p in SITE.folder))
        if path == "/mod/assign/view.php":
            return self.page(
                f'<strong>Due:</strong> Friday, 5 March 2027, 11:55 PM'
                f'<a href="{BASE}/pluginfile.php/{quote(SITE.brief)}">brief</a>')
        if path == "/mod/resource/view.php":
            target = SITE.resources[cmid]
            link = f"{BASE}/pluginfile.php/{quote(target)}"
            if cmid in SITE.embedded:
                track = SITE.tracks.get(cmid)
                return self.page(
                    f'<a href="{link}">open</a>'
                    + (f'<video><track kind="captions" src="{BASE}/pluginfile.php/'
                       f'{quote(track)}"></video>' if track else ""))
            return self.reply(303, Location=link)
        if path.startswith("/pluginfile.php/"):
            name = path[len("/pluginfile.php/"):]
            # Like Moodle, ignore the revision number in the address
            want = [p for p in SITE.files if _norev(p) == _norev(name)]
            if not want:
                return self.reply(404, b"file not found")
            body = SITE.files[want[0]]
            if want[0] in SITE.every_time_new:
                body = f"generated {time.time_ns()}".encode()
            kind = "video/mp4" if name.endswith(".mp4") else "application/pdf"
            fname = want[0].rsplit("/", 1)[-1]
            return self.reply(200, body, kind,
                              ETag=f'"{hashlib.sha1(body).hexdigest()}"',
                              Content_Disposition=f'inline; filename="{fname}"')
        self.reply(404, b"nothing here")


def _norev(p: str) -> str:
    import re
    return re.sub(r"/content/\d+/", "/content/*/", p)


server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
server.daemon_threads = True
threading.Thread(target=server.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{server.server_port}"


def fill_site() -> None:
    SITE.files = {
        "1/mod_resource/content/1/Lecture 1.pdf": b"lecture one, as first published",
        "2/mod_resource/content/1/Lab.pdf": b"lab sheet",
        "3/mod_folder/content/1/Tute 1.pdf": b"tutorial one",
        "3/mod_folder/content/1/Tute 2.pdf": b"tutorial two",
        "4/mod_resource/content/1/Week 2 lecture.mp4": b"\0" * 200_000,
        "4/mod_resource/content/1/subs.vtt":
            b"WEBVTT\n\n00:00.000 --> 00:04.000\n"
            b"Today we look at trees and at how to balance them properly.\n",
        "5/mod_resource/content/1/Slip.pdf": b"slip",
        "9/mod_label/intro/0/Formula sheet.pdf": b"formulae",
        "6/mod_assign/introattachment/0/Brief.pdf": b"the brief, first version",
        "7/mod_resource/content/1/Other.pdf": b"other unit",
    }
    SITE.resources = {11: "1/mod_resource/content/1/Lecture 1.pdf",
                      12: "2/mod_resource/content/1/Lab.pdf",
                      14: "4/mod_resource/content/1/Week 2 lecture.mp4",
                      15: "5/mod_resource/content/1/Slip.pdf",
                      21: "7/mod_resource/content/1/Other.pdf"}
    SITE.embedded = {12, 14}
    SITE.tracks = {14: "4/mod_resource/content/1/subs.vtt"}
    SITE.folder = ["3/mod_folder/content/1/Tute 1.pdf",
                   "3/mod_folder/content/1/Tute 2.pdf"]
    SITE.brief = "6/mod_assign/introattachment/0/Brief.pdf"
    SITE.every_time_new = {"5/mod_resource/content/1/Slip.pdf"}


def write_config(root: Path, units=((101, "FIT1001"), (102, "FIT1002"))) -> Path:
    p = TMP / f"{root.name}.yaml"
    p.write_text(json.dumps({   # JSON is YAML
        "base_url": BASE, "root_dir": str(root),
        "units": [{"code": c, "course_id": i} for i, c in units]}),
        encoding="utf-8")
    return p


def last_run() -> dict:
    p = TMP / "appdata" / "moodle-downloader" / "history.json"
    return json.loads(p.read_text(encoding="utf-8"))[-1]


# ---------------------------------------------------------------- packaged app

def check_exe(exe: str) -> None:
    print(f"\n=== The packaged app: {exe} ===")
    root = TMP / "packaged"
    cfg = write_config(root)
    started = time.time()
    done = subprocess.run([exe, "-c", str(cfg), "sync"], timeout=300,
                          env=os.environ.copy())
    print(f"exit code {done.returncode} after {time.time() - started:.0f}s")
    lecture = root / "FIT1001" / "Week 01" / "Lecture 1.pdf"
    check("X1 it runs a whole sync", done.returncode == 0)
    check("X2 the files arrive", lecture.exists()
          and (root / "FIT1002" / "Week 01" / "Other.pdf").exists())
    words = list((root / "FIT1001" / "Week 02").rglob("*.docx"))
    check("X3 it can write Word files", len(words) >= 2, [w.name for w in words])
    check("X4 the run is on record as ok", last_run()["status"] == "ok", last_run())
    SITE.down = True
    done = subprocess.run([exe, "-c", str(cfg), "sync"], timeout=300,
                          env=os.environ.copy())
    SITE.down = False
    check("X5 with no connection it ends by itself, without a dialog",
          done.returncode == 1 and last_run()["status"] == "error", last_run())


# ------------------------------------------------------------------- the source

def check_source() -> None:
    from moodle_dl import history, session
    from moodle_dl.config import load_config
    from moodle_dl.main import sync
    from moodle_dl.problems import diagnose
    session.RETRY_WAITS_S = (0.05, 0.1)

    root = TMP / "files"
    cfg = load_config(write_config(root))
    record = root / ".manifest.json"
    one, two = root / "FIT1001" / "Week 01", root / "FIT1001" / "Week 02"
    brief = root / "FIT1001" / "Assignments" / "Assignment 1"

    def a_day_later() -> None:
        data = json.loads(record.read_text(encoding="utf-8"))
        for e in data.values():
            e["checked"] = 0
        record.write_text(json.dumps(data), encoding="utf-8")
        SITE.log.clear()

    def names(folder: Path) -> list[str]:
        return sorted(p.name for p in folder.glob("*") if p.is_file()
                      and "Summary" not in p.name)

    def run(c=cfg):
        try:
            return sync(c)
        except Exception as e:
            return e

    print("\n=== 1. A first sync ===")
    r = run()
    check("1a files land in their week",
          names(one) == ["Formula sheet.pdf", "Lab.pdf", "Lecture 1.pdf"]
          and names(two) == ["Slip.pdf", "Tute 1.pdf", "Tute 2.pdf"],
          (names(one), names(two)))
    check("1b the brief and the second unit arrive too",
          names(brief) == ["Brief.pdf"]
          and names(root / "FIT1002" / "Week 01") == ["Other.pdf"])
    check("1c a lecture video is never downloaded", SITE.count("GET", ".mp4") == 0
          and not list(root.rglob("*.mp4")))
    subs = list((two / "Transcripts").glob("*.txt"))
    check("1d but its subtitles become a transcript",
          len(subs) == 1 and "balance them" in subs[0].read_text(encoding="utf-8"),
          [p.name for p in subs])
    check("1e a dead link on the page is not a failed sync",
          last_run()["status"] == "ok" and not r.missed, last_run())
    check("1f nothing half-written is left", not list(root.rglob("*.part")))

    print("\n=== 2. Nothing changed ===")
    SITE.log.clear()
    r = run()
    files_asked = sum(1 for _, p in SITE.log if "pluginfile" in p and "Gone" not in p
                      and "mp4" not in p)
    check("2a nothing new, and it says so", r.new == 0 and r.missed == [])
    check("2b files already here are not even asked about", files_asked == 0,
          [x for x in SITE.log if "pluginfile" in x[1]])
    a_day_later()
    r = run()
    check("2c a day later they are asked about, not downloaded",
          r.new == 0 and SITE.count("HEAD", "Lecture 1.pdf") == 1
          and SITE.count("GET", "Lecture 1.pdf") == 0
          and SITE.count("GET", "Formula") == 0)
    check("2d and without opening the activity, which staff would see as a view",
          SITE.count("HEAD", "/mod/resource/view.php?id=11") == 0
          and SITE.count("GET", "/mod/resource/view.php?id=11") == 0)
    check("2e a file generated on demand does not pile up copies",
          names(two) == ["Slip.pdf", "Tute 1.pdf", "Tute 2.pdf"], names(two))

    print("\n=== 3. Staff replace files ===")
    today = time.strftime("%Y-%m-%d")
    (one / "Lecture 1.pdf").write_bytes(b"lecture one, with my highlights")
    SITE.files["1/mod_resource/content/2/Lecture 1.pdf"] = b"lecture one, corrected"
    del SITE.files["1/mod_resource/content/1/Lecture 1.pdf"]
    SITE.resources[11] = "1/mod_resource/content/2/Lecture 1.pdf"
    SITE.files["6/mod_assign/introattachment/0/Brief.pdf"] = b"the brief, new rubric"
    SITE.files["9/mod_label/intro/0/Formula sheet.pdf"] = b"formulae, fixed"
    # a folder: every address changes, one file really does
    for n, body in ((1, b"tutorial one"), (2, b"tutorial two, with solutions")):
        del SITE.files[f"3/mod_folder/content/1/Tute {n}.pdf"]
        SITE.files[f"3/mod_folder/content/2/Tute {n}.pdf"] = body
    SITE.folder = [p.replace("/content/1/", "/content/2/") for p in SITE.folder]
    # the lab sheet comes back under another name
    del SITE.files["2/mod_resource/content/1/Lab.pdf"]
    SITE.files["2/mod_resource/content/2/Lab v2.pdf"] = b"lab sheet, second go"
    SITE.resources[12] = "2/mod_resource/content/2/Lab v2.pdf"
    a_day_later()
    r = run()
    new_lecture = one / f"Lecture 1 (updated {today}).pdf"
    check("3a the new version arrives, dated", new_lecture.exists()
          and new_lecture.read_bytes() == b"lecture one, corrected", names(one))
    check("3b the student's annotated copy is untouched",
          (one / "Lecture 1.pdf").read_bytes() == b"lecture one, with my highlights")
    check("3c a changed assignment brief is noticed",
          (brief / f"Brief (updated {today}).pdf").exists(), names(brief))
    check("3d so is a file linked in the page text",
          (one / f"Formula sheet (updated {today}).pdf").exists())
    check("3e in a re-saved folder only the changed file is fetched",
          names(two) == ["Slip.pdf", "Tute 1.pdf",
                         f"Tute 2 (updated {today}).pdf", "Tute 2.pdf"]
          and SITE.count("GET", "Tute 1.pdf") == 0, names(two))
    check("3f a replacement under a new name keeps that name",
          (one / "Lab v2.pdf").exists() and (one / "Lab.pdf").exists(), names(one))
    check("3g five files, all counted", r.new == 5, r.new)
    before = sorted(p for p in root.rglob("*.pdf"))
    a_day_later()
    r = run()
    check("3h and the next day there is nothing more to do",
          r.new == 0 and sorted(root.rglob("*.pdf")) == before, r)

    print("\n=== 4. A record from an older version ===")
    old_root = TMP / "upgraded"
    old_cfg = load_config(write_config(old_root, ((101, "FIT1001"),)))
    run(old_cfg)
    rec = old_root / ".manifest.json"
    data = json.loads(rec.read_text(encoding="utf-8"))
    rec.write_text(json.dumps({k: {"path": e["path"], "size": e["size"]}
                               for k, e in data.items() if "path" in e}),
                   encoding="utf-8")
    SITE.files["9/mod_label/intro/0/Formula sheet.pdf"] = b"replaced before the upgrade"
    SITE.log.clear()
    r = run(old_cfg)
    check("4a upgrading downloads nothing again except what had changed",
          r.new == 1 and SITE.count("GET", "Lecture 1.pdf") == 0
          and SITE.count("GET", "Brief.pdf") == 0,
          (r.new, [x for x in SITE.log if x[0] == "GET" and "pluginfile" in x[1]]))
    check("4b a file replaced before the upgrade is caught",
          (old_root / "FIT1001" / "Week 01"
           / f"Formula sheet (updated {today}).pdf").exists())

    print("\n=== 5. Passing faults ===")
    def fresh(name: str, units=((101, "FIT1001"), (102, "FIT1002"))):
        SITE.log.clear()
        return load_config(write_config(TMP / name, units))

    SITE.fail = {"Tute 1.pdf": [503], "section=1": ["drop"]}
    c = fresh("blips")
    r = run(c)
    check("5a one busy answer and one dropped connection cost nothing",
          r.missed == [] and (c.root_dir / "FIT1001/Week 02/Tute 1.pdf").exists()
          and last_run()["status"] == "ok", r)
    SITE.fail = {"Tute 1.pdf": ["always"]}
    c = fresh("stuck")
    r = run(c)
    check("5b one file that will not come does not take the rest with it",
          (c.root_dir / "FIT1001/Week 02/Tute 2.pdf").exists()
          and (c.root_dir / "FIT1002/Week 01/Other.pdf").exists())
    check("5c and the sync does not claim to be complete",
          last_run()["status"] == "partial" and "Tute 1.pdf"
          in history.describe(last_run()), history.describe(last_run()))
    SITE.fail = {}
    r = run(c)
    check("5d the next sync fetches it", r.new == 1 and last_run()["status"] == "ok"
          and (c.root_dir / "FIT1001/Week 02/Tute 1.pdf").exists())
    SITE.fail = {"section=1": ["always"]}
    c = fresh("section")
    run(c)
    check("5e a week that would not load is reported, not skipped",
          last_run()["status"] == "partial" and "section 1"
          in history.describe(last_run()), history.describe(last_run()))
    SITE.fail = {}

    print("\n=== 6. Bigger faults ===")
    c = fresh("three", ((103, "FIT1003"), (101, "FIT1001")))
    run(c)
    check("6a a unit that will not open does not block the next one",
          (c.root_dir / "FIT1001/Week 01").exists()
          and names(c.root_dir / "FIT1001/Week 01") != [], last_run())
    c = fresh("only", ((103, "FIT1003"),))
    check("6b but if nothing opened at all, it is an error",
          isinstance(run(c), Exception) and last_run()["status"] == "error")
    SITE.signed_out_after = 9
    c = fresh("signedout")
    r = run(c)
    SITE.signed_out_after = -1
    check("6c a sign-in that ends half-way is recognised",
          isinstance(r, session.LoginRequired)
          and last_run()["status"] == "login-needed", (r, last_run()))

    c = fresh("offline")
    real = session.MoodleSession.refresh_saved_session
    from moodle_dl import main as main_mod
    crawl = main_mod.crawl_sections

    def crawl_then_die(*a, **kw):
        got = crawl(*a, **kw)
        SITE.down = True
        return got

    main_mod.crawl_sections = crawl_then_die
    began = time.time()
    r = run(c)
    main_mod.crawl_sections = crawl
    SITE.down = False
    check("6d when the connection goes, it stops and says so",
          isinstance(r, session.Unreachable) and last_run()["status"] == "error"
          and time.time() - began < 30, (r, f"{time.time() - began:.0f}s"))
    check("6e in words", "could not reach Moodle" in diagnose(r).title
          and "could not reach Moodle" in history.describe(last_run()),
          history.describe(last_run()))
    check("6f without quoting the sign-in cookie anywhere",
          COOKIE not in repr(r) and COOKIE not in diagnose(r).details
          and COOKIE not in json.dumps(history.load()))
    r = run(c)
    check("6g and the next sync picks everything up", getattr(r, "missed", 1) == []
          and names(c.root_dir / "FIT1001/Week 01") != [], r)
    assert real is session.MoodleSession.refresh_saved_session

    SITE.head_allowed = False
    c = fresh("nohead")
    r = run(c)
    check("6h a site that refuses HEAD requests still works",
          last_run()["status"] == "ok" and names(c.root_dir / "FIT1001/Week 01")
          == ["Formula sheet.pdf", "Lab v2.pdf", "Lecture 1.pdf"],
          (names(c.root_dir / "FIT1001/Week 01"), r))
    SITE.head_allowed = True

    SITE.head_dropped = True
    c = fresh("headless")
    run(c)
    first = names(c.root_dir / "FIT1001/Week 01")
    data = json.loads((c.root_dir / ".manifest.json").read_text(encoding="utf-8"))
    for e in data.values():
        e["checked"] = 0
    (c.root_dir / ".manifest.json").write_text(json.dumps(data), encoding="utf-8")
    SITE.log.clear()
    r = run(c)
    SITE.head_dropped = False
    check("6i nor is one whose firewall drops them mistaken for being offline",
          len(first) == 3 and getattr(r, "missed", 1) == []
          and last_run()["status"] == "ok" and SITE.count("HEAD", "") <= 5,
          (first, r, SITE.count("HEAD", "")))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--exe", help="check a packaged app instead of the source")
    args = ap.parse_args()
    fill_site()
    try:
        check_exe(args.exe) if args.exe else check_source()
    finally:
        server.shutdown()
        shutil.rmtree(TMP, ignore_errors=True)
    print(f"\n==== {len(PASS)} passed, {len(FAIL)} failed ====")
    if FAIL:
        print("FAILED:", *FAIL, sep="\n  - ")
    raise SystemExit(1 if FAIL else 0)
