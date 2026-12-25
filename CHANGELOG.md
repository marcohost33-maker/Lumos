# Changelog

All notable changes to Lumos are documented here.
Format: [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).
Versioning: [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Python package 0.3.0

All programs that write to the database must be 0.3.0 or later: 0.2.0 does not know the writer lock.

Fixed:
- Restoring a backup whose change log was edited replaced the good database. Such a backup is now rejected
  before anything is replaced.
- A safety copy could read a different or empty file when the database path was relative and the working
  directory changed, or when the file had been moved. The path is now fixed when the database is opened, and
  the copy fails if it no longer names the same file.
- Another Lumos process could write between the safety copy and the restore, and that change was lost. A
  `.writer-lock` file next to the database now keeps writers out during a restore.
- Confirming an old notification could hide a newer reminder. A confirmation now counts only for the reminder
  and time that were shown, and it is recorded in the change log.
- The calendar export moved a whole series by an hour when its first date fell into the spring clock change.
- A repeating reminder for 02:30 that was created, moved or given a new rhythm on the day of the spring clock
  change stayed at 03:30 for good. Only that day is moved now. Series created before keep the later time; set
  their date again to correct them.
- `18:30 Uhr 45` was accepted although it gives the minutes twice.
- Of two times only the last one counted: `tomorrow 9:00 18:00` became 18:00. Two times are now rejected, and
  so are two dates (`tomorrow 2026-06-01`) and a weekday that does not match the date.
- With an SQLite version whose WAL mode is unsafe, Lumos kept using WAL while another connection was open. It
  now stops with an error.

### Python package 0.2.0

The database moves to schema 3 on first use. The previous state is kept under
`~/.lumos/backups/`.

Fixed:
- Dates on the other side of a daylight-saving change were one hour off (entering
  `2026-06-01 09:00` in winter gave 10:00), and repeating reminders moved by an hour at each
  change. Both now keep local time.
- Monthly reminders on day 29-31 stayed on the 28th after February. They now return to their day.
- `2026-06-01` without a time took the current time of day instead of 09:00, and `9am` kept the
  current minutes. `01.06.2026` was read as 6 January; it is 1 June.
- Snoozing a repeating reminder shifted all later ones. It now moves only the current one.
- Restoring an unusable file destroyed the local database, and any other SQLite file was accepted
  as an empty backup. Backups are now checked first, and the previous data is kept as a copy.
- Restoring had no effect while another process used the database, and a backup could miss the
  newest changes. Both now use SQLite's online backup.
- Numbers without a clear meaning were guessed: `friday 10.30` was the 10th, `24 Dec 18` a day in
  2018. They are now rejected, and `tomorrow at 9` is 09:00. An unknown time zone (`09:00 EST`)
  was ignored and `UTC+2` read as `UTC-2`. A date in the past gives a note.
- SQLite up to 3.51.2 can lose data in WAL mode when two processes write at the same moment.
  Lumos now uses WAL only with a fixed SQLite (3.51.3, 3.50.7, 3.44.6 or later) and a rollback
  journal otherwise.
- Redirected output no longer fails on Windows when it contains `✓` or other scripts.
- `backup --keep` could delete files in the backup folder that merely had `lumos-` in their name.
- `drive auth --headless` always failed, because the Google library dropped the console flow.
- Impossible durations (`in 99999999999 days`, a negative snooze) are rejected, and a damaged,
  locked or newer database gives a message instead of a traceback.

Added:
- `lumos notify`: desktop notifications for due reminders on Windows, macOS and Linux, each due
  date once. See "Notifications" in the README for the scheduler setup.
- Dates in German (`morgen um 9 Uhr`, `in 2 Tagen`, `am Freitag`), and `in an hour`.
- Tasks by project (`lumos task`), `lumos agenda` and `lumos recover PROJECT`.
- `lumos export` as JSON, Markdown or iCalendar.
- `lumos log`: a hash-chained record of changes that holds no reminder or task text.
- `lumos backup --file` and `lumos restore --file` for local backups.

Changed:
- `Lumos.restore_from_drive()` returns the path of the copy of the previous data, no longer the
  database path.
- New data directories and databases are readable by their owner only, and backups no longer
  contain remains of deleted reminders.

### CI
- The tests also run on Windows, macOS and Python 3.14, against the built package.
- Dependabot rejected its configuration (two groups without a match rule) and never ran. Fixed,
  and the npm part is gone: there is no `package.json` to update.

### Fixed
- Dependabot configuration was invalid: the groups `npm-security` and `actions-security` had only
  `applies-to` and no match rule, which GitHub rejects ("did not match one or more of the
  required schemas", shown by the `.github/dependabot.yml` check once the file changed). Both
  now match `"*"`. Likely why no Dependabot PRs appeared, e.g. for the Node 20 actions.
- Tests are timezone-independent on every OS. The `_set_tz` fixture relied on
  `TZ` + `time.tzset()`, which does not exist on Windows, so five reminder tests failed on
  any non-UTC Windows machine (measured: Europe/Zurich, 2 h offset). `lumos.reminders`
  now resolves the local zone through `LOCAL_TZ` / `_as_local()`; `None` (the default)
  is exactly the previous `astimezone()` behaviour, and the fixture pins it to UTC.

### Security
- Web companion: the API key lives in `sessionStorage` only (ends with the tab). A key left in
  `localStorage` by an earlier version is moved into the session once and removed, and removed
  on every later load too, even when the session already holds a key. Measured in Chromium under
  `file://`: another local HTML file in a new tab no longer reads the key (before: it did).
  `tests/test_web_key_storage.py` guards both JSX sources and the bundle (any `setItem` of the key
  must go to `sessionStorage`, no index write); CSP hash re-pinned.
- Web companion: a storage error no longer loses the key. If the session refuses the copied
  legacy key (quota, `SecurityError`), the key still serves the page from memory; if reading
  `localStorage` throws, a valid session key is kept (before: both returned an empty key); an
  empty session value takes the legacy key. `tests/test_web_key_storage_dynamic.py` executes
  the storage functions of both JSX sources and the minified bundle in Node against fake
  storages (ten paths; five of them fail on the previous code). The source is renamed to
  `lumos_v1.7.1_2026-10-22.jsx` (dated-filename convention).
- Web companion: browser gate for the key storage. `tests/test_web_key_storage_browser.py` loads
  the shipped bundle in Chromium under `file://` (network blocked) and watches the key three ways:
  a spy on `Storage.prototype`, a second tab that receives every `localStorage` `storage` event
  (index writes included, with a sentinel barrier), and a scan of the final contents. Full Chromium
  in the new headless mode; waits are web-first assertions, no fixed sleeps. Twelve cases
  (legacy/session/both/empty seeds, one storage denied, key entered in the settings dialog, empty
  save, new tab and `noopener` popup, residual risks, and the real "block site data" profile
  setting, under which both storages throw and a legacy key waits on disk until storage is allowed
  again). Measured with Chromium 141: 12/12 on this bundle (5 runs), 11/12 fail on the bundle from
  before the session-only change; four write mutants (computed name, computed alias,
  `Storage.prototype.setItem.call`, index write) all fail it, while the static guard catches only
  the index write. New CI job `web-browser` (Playwright 1.64.0 hash-pinned in
  `requirements-web-browser.txt`, browser SHA-256 logged as provenance, `LUMOS_REQUIRE_BROWSER=1`
  so it cannot skip, 15-minute timeout); the four required pytest jobs skip the test. Dependabot
  now watches pip (7-day cooldown) so the pin does not go stale.
- Web companion: hash-based Content-Security-Policy in `Lumos-v1.7.1-standalone.html`
  (`default-src 'none'`, script by SHA-256, `connect-src https://api.anthropic.com` only).
  Measured in Chrome: renders with no violation; foreign `fetch`, image beacon and injected
  inline script are blocked. `tests/test_web_csp.py` guards hash and directives.
- Web companion README documents the residual risks, including a measured one: Chrome shares
  `localStorage` across all `file://` pages, so a stored key is readable by any other local
  HTML file.

## [1.7.2] - 2026-05-28

CI/Security hardening pass — no user-facing change.

### Security
- `zizmor` workflow security audit added (SHA-pinned `zizmorcore/zizmor-action@v0.5.6`).
- Dependabot config with 7-day cooldown against supply-chain attacks (Shai-Hulud counter, May 2026).
- All GitHub Actions SHA-pinned (actions/checkout @11bd7190... v4.2.2).
- `codeql-action` upgraded from v3.35.5 to v4.36.0.
- UTF-8 encoding guard workflow added.
- `.gitattributes` with `eol=lf` normalization.

### Tier-2.5 Branch Protection (repo-level)
- `enforce_admins=true`, `required_conversation_resolution=true`, `dismiss_stale_reviews=true` (solo-dev pattern, `required_approving_review_count=0`).
- `delete_branch_on_merge=true`.

## [1.7.1] - earlier baseline

Previous: Streaming + Prompt-Editor + Retry-Backoff + Token-Usage tracking.
See git history for full detail; this file starts tracking at v1.7.2.