# Changelog

All notable changes to the Muse–Telegram Bridge are recorded here.
The project follows a simple version scheme while it is young:
`0.x` betas until the install experience has been exercised by
more users.

## [Unreleased]

### Fixed
- **update.sh rolls back on a failed test suite.** Parts of
  the bridge execute straight from the checkout (the scan on
  every hook tick, keeper/watchdog per turn, the helper per
  call), so the old "tests failed → poller not restarted → old
  version keeps running" behaviour was wrong: the new code was
  live either way. A failed suite now triggers an automatic
  `git reset --hard` to the pre-update commit.
- **update.sh restart is verified, never assumed.** The pid
  from `poller-state.json` is killed only after
  `/proc/<pid>/cmdline` proves it really runs `poller.py` (a
  stale pid can belong to an unrelated process); a poller that
  ignores SIGTERM fails the update loudly; and success is
  printed only after the poller heartbeat advances.
- **/stop could cancel nothing and still say "stopped".** The
  thinking placeholder is created asynchronously; /stop now
  falls back to the newest unhandled inbox turn when no
  placeholder exists yet, and sends a distinct
  nothing-to-stop notice when there is genuinely nothing to
  cancel.
- **The stop guard now covers every delivery path.**
  `send_text` (with `reply_to`), `send_photo`,
  `send_document`, `send_voice` and `voice_reply` all honour
  the stop marker, not just `reply`/`send_rich`/drafts.
- **The scan skips control commands itself.** A hook-driven
  scan can no longer wake /stop, /language or /version as a
  worker turn in the window before the poller marks them
  handled; stale control entries in pending are dropped.

## [0.2.0] — 2026-12-03 (beta)

### Added
- **Bot language system.** Every fixed string the bot sends
  (thinking status lines, the stop notice, command-menu
  descriptions, menu button labels, the stuck hint, and the
  `/language` / `/version` replies) now lives in locale files
  under `locales/`; Persian (`fa`) and English (`en`) ship
  complete. `setup.sh` asks for the language at install time
  and writes it to `runtime/config.json`; `/language [code]`
  shows or switches it at any moment (stored in
  `runtime/settings.json`, effective immediately, never
  blocked by locked mode). Missing keys fall back en → fa, and
  adding a language is just adding a locale file — Muse can
  generate one from `en.json` during install.
- **Owner stop controls:** `/stop` cancels the work in
  progress, `/stopall` cancels everything in progress and
  queued (poller stop marker, delivery suppression in the
  helper, scan guard; only the localized stop notice is
  delivered).
- **`/version`** reports the running bridge version (from the
  new `VERSION` file; also in `bridge_status`).
- **`update.sh`**: one-command updates — runtime backup to
  `backups/update-<timestamp>/`, `git pull --ff-only` (refuses
  loudly on a dirty tree or diverged history), the test suite
  as a gate, poller restart, and an old → new version report.

### Fixed
- The `/start` entry in the registered bot command menu now
  matches the plain-welcome behaviour.

### Tests
- 381 tests, all passing offline
  (`python3 tests/run_tests.py`), including the mutation
  harness (67 mutations).

## [0.1.0] — 2026-12-03 (beta)

First public beta. The bridge is feature-complete for a single
owner on Meta Muse (Linux) and has been running live against the
real Telegram API.

### Added
- Rich Messages flow (Bot API 10.1): the poller opens a live
  thinking draft with rotating status lines the moment a message
  is claimed; the worker streams the answer into the same draft
  and finalizes it as one rich message (headings, real tables,
  spoilers, math). A transport-level activity log coordinates the
  draft animator's keepalive, so long tasks never lose the
  preview.
- Fast lane for plain chat turns: scan-decided eligibility,
  `turn_begin` / `reply` helper calls, mandatory escalation to
  the full path for anything that needs tools or writes.
- Preview/confirm writes with single-use UI-state confirmations
  (`/remind`, `/note`, `/progress`, `/done`, `/cancelreminder`),
  locked mode (`/lock`, `/unlock`) and reply modes (`/mode`).
- Configurable thinking status lines via the `thinking_lines`
  key in `config.json` (Persian defaults; the project is
  Persian-first).
- Docs: threat-model section, prerequisites and "Requires Meta
  Muse" notes in both READMEs, `docs/connector-setup.md`,
  `SECURITY.md`, this changelog, and a demo image.

### Fixed
- Draft coordination races found in review: finalization is now
  scoped to the exact draft (`--draft-id`), a shared lock
  serializes rich sends against animator frames, the wake scan
  stamps `thinking_draft_id` by construction, and the activity
  log no longer stores message text (metadata only).
- Fast-lane edge cases: no fast lane when a fallback placeholder
  exists or in group chats, and the `fast_lane` stamp can no
  longer persist into `pending.json` or survive a redelivery.
- The poller pins `BRIDGE_DIR` to its resolved runtime dir, so
  the activity log and draft lock can never split across
  directories after a manual restart.
- `reply` reports `ok: false` (and exits non-zero) when nothing
  was delivered, instead of claiming success.

### Tests
- 339 tests, all passing offline (`python3 tests/run_tests.py`),
  including a mutation harness. The suite now runs with
  `BRIDGE_DIR` pointed at a temp directory, so test runs never
  touch a real bridge runtime.
