# Maintainer notes

Things that were learned the hard way. Most of them are not guessable from
the code, and several took a full debugging session to find.

## Monash specifics

**The mobile web service is disabled.** `admin/tool/mobile/launch.php`
answers *"Web service is not available"*, so the approach every other Moodle
downloader takes (get a token, call the official API) does not work here.

**The web UI's own AJAX endpoint does work**, using nothing but the browser
session:

```
POST /lib/ajax/service.php?sesskey=...&info=core_courseformat_get_state
```

It returns every section and activity with ids, plugin names, parent links
and `uservisible`. `core_course_get_contents` is *not* callable this way.
See `structure.py`. It is used to catch activities the rendered page hides -
an activity with a release date in the future is drawn as plain text with no
link, so parsing the markup cannot see it exists.

**Section titles from the API do not contain "Week N".** The custom course
format renders that separately, so week matching still comes from the HTML.
The two sources are joined on section number.

**Weeks are nested.** `Week N` is a subsection of a `Learning` section, and
each week holds `Own-time` / `Real-time` / `Wrap-up` subsections that hold
the actual material. Section numbers are not sequential: week 1 is section 7,
week 2 is section 11. Children inherit their parent's week.

## Recordings

**Staff publish them four different ways** and all four are in use: a link, a
bare URL typed into the page text, an `<iframe>` embed, and a `page` or `url`
activity that wraps one of the above. Wrapper activities are opened and
followed two levels deep.

**Panopto authorises each recording separately.** Signing in to the Panopto
site is not enough: `DeliveryInfo.aspx` returns an empty object for a
recording whose viewer has not been opened, which looks exactly like "this
video has no captions". Opening `Viewer.aspx?id=<guid>` performs the
per-recording authorisation - and that page may itself ask for the
institution login again. This is why videos titled "(with subtitles)" were
reported as having none.

**The caption language code is per-session.** Take it from
`AvailableCaptions`; requesting language 0 returns an empty file on recordings
that use 15.

**YouTube blocks by IP, not by tool.** `youtube-transcript-api` and `yt-dlp`
both return 429 from a blocked address - swapping libraries does not help.
What helps: fetching each video once (the manifest), spacing requests, a cap
per sync, and asking Gemini to read the video from Google's side when we are
blocked.

**That cap has to span the whole run.** It was counted inside the per-unit
transcript pass, so it reset on every unit - four units at eight each is the
thirty-two request burst the cap exists to prevent, which is precisely how an
address gets blocked. It is a `YouTubeBudget` handed to each unit now, so the
limit means what its name says.

**Zoom cloud recordings cannot be transcribed.** They are a share link plus a
passcode with no caption endpoint. Staff sometimes paste the passcode into
the link itself, which produces a broken address - it is split back out.

**Two recordings can share a title.** "Lecture", twice in a week. The second
transcript was written over the first and both were recorded as done, so the
first never came back. `_free_stem` reads the opening lines of whatever is
already there - they name the recording - and numbers the file if it belongs to
another one. `forget_overwritten` undoes the old damage at the start of a sync:
two recordings on record with one file between them means one was lost.

**A title is not a file name.** `Path.with_suffix` takes everything after the
last dot for an extension, so "Week 3.1 Trees" and "Week 3.2 Graphs" were both
`Week 3.docx`. Use `documents.with_format`.

## AI

**Verbatim transcription trips the recitation filter.** Gemini refuses with
`finishReason: RECITATION`. Asking for the same content "in your own words"
gets it through, so that is the automatic second attempt.

**Free tiers rate-limit by the minute and by the day.** A transient 403 means
throttling, not a bad key - do not accuse the key. Once a quota error is
final, stop asking for the rest of the run: without that circuit breaker a
large first sync spends an hour in backoff. Anything left is picked up on a
later sync, because a transcript missing its summary is retried.

**Pinned Gemini model names 404 or 429 on a free key.** The `-latest` aliases
are the ones the free tier serves.

## Noticing that a file was replaced

The address on the course page does not change when staff replace a file, so
"have I seen this address" is not enough. `fetch.py` asks about each file once
a day with a `HEAD` request and compares the fingerprint. What took working
out:

- **Ask the file, not the activity.** `mod/resource/view.php` counts as the
  student viewing it and shows in the unit's statistics. The `pluginfile.php`
  address behind it does not. It is stored as `file` for that reason. Moodle
  ignores the revision number in it, so an old address returns the current
  file; a 404 means the file was renamed, and only then is the activity opened.
- **A folder has a revision in every address.** Saving it changes all of them,
  whether or not the files changed. `Manifest.find` matches on the address
  without the revision, so the files that did not change are not fetched.
- **A moved fingerprint is a reason to look, not a verdict.** Re-saving an
  activity moves dates and not bytes. The contents decide, compared with what
  was *downloaded* (`sha1`), not with what is on disk: a PDF the student has
  highlighted is not an old version.
- **Some files are generated per request** and differ every time. Two answers a
  moment apart that disagree mark it `volatile`, and it is left alone.
- **Never overwrite.** The new version gets the date in its name.

`HEAD` also says what a link leads to before it is fetched. A lecture video
behind an ordinary-looking link used to be downloaded whole at every sync and
then discarded, because its name was only known once it had arrived.

## A sync has three outcomes, not two

It used to be "ok" or an exception. Everything that failed in between was
printed and forgotten, so a sync that fetched nothing because the wifi was down
was recorded as "no new files". `Report` collects those failures, and a run with
any of them is "partial": amber, counted, retried in half an hour.

- **A 404 on one file is not a failure.** Dead links are common and permanent;
  counting them would leave every sync amber for the rest of the semester.
- **A sign-in page is a perfectly good 200.** A session that ran out half-way
  read as a course with nothing in it. `_signed_out` looks at where a request
  ended up.
- **Broad `except` blocks must let `SyncAborted` through.** Signed out,
  unreachable and cancelled end the run; everything else belongs to one item.
- **Playwright allows a request thirty seconds in all**, transfer included, so a
  large file on slow wifi failed for ever. Files get ten minutes.

## Tests

```
python tests/uat.py
python tests/e2e.py
```

`e2e.py` runs whole syncs through a real browser against a small server that
behaves like Moodle, and then misbehaves like it: replaced files, dropped
connections, a session that ends half-way. Version 0.6.1 fails half of it. With
`--exe` it does a sync with the packaged app instead, which is how a release is
checked before it is published.

`uat.py` is a hundred and twenty checks, no network, and it touches nothing real - `LOCALAPPDATA` is
redirected to a temp folder at import time, so the lock file, settings and sync
history all land there rather than in the copy you actually use. Exits non-zero
on failure, so a hook or CI step can gate on it.

**Run it after any change to downloads, notes, captions or AI.** It has caught
several regressions a type checker could not: the YouTube cap that reset per
unit, the double-encoded em dash, and the `needs-signin` state that nothing
emitted. Each check names the failure it stands guard over - that commentary is
the valuable part, so keep it when editing.

Section `L` covers filenames that arrive mis-decoded. Moodle sends the name in a Content-Disposition header, and HTTP header values are Latin-1 by specification, so a UTF-8 en dash came back as three characters - two of them C1 controls, invisible in Explorer and rejected outright by OneDrive. `repair_names()` runs before every sync and renames the files already on disk, moving the manifest entry with them; without that the manifest points at a path that no longer exists and the file is downloaded again under the same broken name, which is why renaming by hand never worked.

Two of the sections read the source as bytes or text rather than calling it,
because the bug they pin is invisible to an import: `J` scans for
double-encoded punctuation, and `K` checks the unpack sweep is still wired into
`cli()`.

## Failures

`problems.py` maps an exception to a title, a list of steps and the raw text.
It is deliberately outside the GUI: the mapping is the part worth testing, and
section N tests it without opening a window.

The report that caused this module is worth keeping in mind. The setup screen
showed a grey line reading "Something went wrong - see the log below". There
is no log box on that screen, so `_append_log` returned without doing
anything and **the message was discarded entirely** - the app's own author
could not tell what had failed. The Load button also sat reading "Loading..."
for ever, because only the disabled state was reset, not the label.

**The raw text is made to be posted in public, so it has to be clean.** When a
request fails, Playwright's error quotes all of it, including the `cookie`
header - and whoever holds the Moodle cookie is signed in as that student.
`redact` runs on anything shown, saved or copied, and `MoodleSession._request`
raises its own error in place of Playwright's.

Three rules came out of it:

- A failure gets a surface, not a status line. `problem_card` renders where
  the missing content should have been, so it is where the user is looking.
- The raw text is always kept and always copyable. It is the only thing that
  makes a report actionable, and it was the thing being thrown away.
- Every title is in the user's words. Section N fails on "log", "traceback",
  "exception", "stderr" or "null" appearing in one.

The underlying cause of that particular failure was two processes and one
Chromium profile: a background auto-sync had it, so the setup screen's fetch
died with a hundred lines of launch flags. `MoodleSession` now claims a
`browser` lock for the life of the session, which turns that into a sentence.
`__enter__` releases it by hand when it raises, because `__exit__` does not
run in that case - N13 pins exactly that.

## The dashboard has to be true

Two things on it were quietly wrong, and both were the same mistake in
different clothes: a failure handled by substituting a plausible-looking
value instead of saying so.

`count_files` globbed the unit folder inside one `try`, so the first
unreadable path abandoned the count and returned `0`. A student's own project
sat in one unit folder, complete with a `.venv/lib64` symlink Windows will not
follow - and the unit with the most work in it read `0 files`. It now walks,
counts per directory, keeps what it got, and skips `.git`, `.venv` and
`node_modules`, which are the student's work rather than the unit's.

The last-sync line read `failed: <the exception>`, which put
`It looks like you are using Playwright Sync API` on the main screen. It goes
through `problems.diagnose` now, like every other failure the user sees.

## Choosing courses

`preselect` decides which courses a setup screen offers as chosen, and lives
in `courses.py` rather than the GUI so section O can test it. The saved
configuration wins whenever there is one; Moodle's stars are only a first-run
guess. Deciding from stars every time meant reopening the screen re-proposed
every starred course - including ones deliberately removed - and pressing
Finish wrote them back. A unit from an earlier semester reappeared on the
dashboard for weeks because of it.

The other half of that bug was a stale `config.yaml` sitting next to the exe
from when settings lived there. `default_config_path` migrates it only when
the real settings file is missing, so it does nothing day to day - but it held
`course_selection: starred` and the old unit list, waiting.

## Design decisions worth keeping

- Word first, plain text second, Markdown off. Most readers have never opened
  a `.md` file, and chatbots accept `.docx` and `.txt`.
- Video files are not downloaded. The text is the point.
- The download record is a convenience, not a source of truth: an identical
  file already on disk is adopted, so a lost manifest costs one fetch rather
  than filling folders with numbered duplicates.
- Failures say whether they are final or will be retried. Silent skipping is
  what made several of the bugs above invisible for so long.
