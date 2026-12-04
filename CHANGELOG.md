# Changelog

All notable changes to the Muse–Telegram Bridge are recorded here.
The project follows a simple version scheme while it is young:
`0.x` betas until the install experience has been exercised by
more users.

## [Unreleased]

### Fixed (round-5 review)
- **A failed send's error body survives the re-raise.** The
  error body of a failed `sendMediaGroup` (and of
  `sendMessage`, `sendPhoto`, `sendDocument`, `sendVoice`
  and `editMessageText`) is a stream: reading it drained
  the original, so a caller that needed the body after the
  re-raise — the CLI's error printer — saw nothing. The
  body is now read only for 400s and the re-raise carries
  a rebuilt error whose body is still readable; non-400s
  are re-raised untouched. `http_retry_after` restores the
  429 body on the error as well.
- **A send threaded to a late album item honours the stop.**
  The item's key was never recorded (it arrived after the
  stop), so the entry check let it through. The check is
  now group-aware: the stop marker's `media_group_ids`
  suppress sends threaded to any item of the stopped group.
- **A /stop landing between the first attempt and the retry
  suppresses the retry.** The caption/dimensions retries in
  `send_album` and the caption retries in `send_photo`,
  `send_document` and `send_voice` now re-check the stop
  marker first; on a stopped turn the outbox file is kept,
  not deleted.
- **Multipart uploads stream from a scratch file.** The
  body still accumulated the whole group in RAM (up to the
  100 MB per-group cap) even though the file bytes were
  already read in 1 MiB chunks. Bodies now spool to a temp
  file (1 MiB in memory, larger ones on disk) with an
  explicit Content-Length, so an upload never holds more
  than one chunk in RAM.
- **The per-group cap comment says per-group.** The old cap
  comment (capital A) survived the case-sensitive wording
  check; it now reads "Per-group cap", and the wording test
  is case-insensitive.

### Fixed (round-4 review)
- **Album caption retries work again.** The error body of a
  failed `sendMediaGroup` is a stream: the dimensions check
  used to read it first, so the HTML-caption plain-text
  retry always saw an empty body and never fired. The body
  is now read once and both retry conditions test the cached
  text.
- **Several late album items are one update, not a second
  turn.** When two or more items of an album arrive in one
  scan after the primary was already woken, they no longer
  merge among themselves into a second album turn — they
  all attach to the pending primary and arrive in a single
  album-update wake.
- **No second stop notice for a late album sibling.** The
  stop-notice group claim now covers only keys the stop
  marker recorded, so a sibling that arrived after the stop
  cannot earn the helper a second notice for the same album.
- **Later album groups carry the reply, too.** A /stop
  landing between groups now suppresses the rest as well.
  Multipart uploads read files in 1 MiB chunks instead of
  holding a whole-file copy, the 100 MB limit is worded as
  a per-group cap everywhere, and test teardowns can no
  longer fail the suite on a flaky temp-dir cleanup.

### Fixed (round-3 review)
- **Files over 100 MB send again.** Album grouping is now
  by count AND total bytes (a group is 2-10 items and at
  most 100 MB — the single, per-send cap, which exists
  because the upload body is built in memory), and the
  default split part size is 32 MB so split parts always
  pack into valid groups. A `PHOTO_INVALID_DIMENSIONS`
  rejection now retries the group as documents instead of
  failing the album.
- **Late album items are no longer lost.** A redelivered
  primary keeps its recorded items when a sibling joins in
  the same scan, and a sibling arriving after the primary's
  wake is delivered to the worker as an album-update wake
  (`media_group_update`/`media_group_new_items`) instead of
  being silently attached and dropped. A sibling of a
  STOPPED album is never woken: the stop marker records
  media group ids and the scan skips the whole group.
- **Stop-notice claims are group-wide and never released
  by a non-owner.** Both sides claim a stopped album's
  whole group, so an album gets exactly one notice; a claim
  that itself failed is never "released" afterwards, and
  the placeholder delete in `edit_rich` is best-effort.
- **The sent-message registry is race-free.** Appends hold
  an flock and the trim rewrites atomically (temp file +
  rename); multipart upload bodies are no longer copied.

### Added
- **Albums (media groups) for multi-file answers.** New
  `send_album` helper command (Bot API `sendMediaGroup`, 2-10
  photo/document items, caption on the first item) and a
  `split_file` command that splits an over-cap file inside the
  bridge; the worker prompt now requires one album for the
  files of one answer and for split parts, with progress kept
  in a single editable status message. The scan also merges an
  inbound owner album into one wake entry
  (`media_group_items`/`media_group_keys`).
- **`delete_message` helper command**. The stuck watchdog
  calls the helper's `delete_message` function directly to
  delete its "still working" hint once the turn is handled
  instead of leaving it in the chat forever (best-effort: a
  failed delete is logged, and Telegram refuses deletes of
  messages older than 48 hours). The CLI form is confined to
  messages the bridge itself sent and recorded in
  `runtime/sent_messages.jsonl`, so it cannot delete the
  owner's own messages by id.

### Fixed
- **Mixed albums are no longer rejected by Telegram.** A
  media group must be homogeneous (documents only group with
  documents), so `send_album` now sends every item as a
  document whenever any item must travel as one; only an
  all-photo group goes as photos, and an image over the
  10 MB photo cap degrades to a document instead of failing
  the album.
- **The stop marker can no longer lose a stop.** stop.json
  has two writers (poller and helper); all of its
  read-modify-writes now run under an flock on
  `runtime/stop.lock`, and the one-stop-notice dedupe claims
  a key atomically under that lock before sending (releasing
  the claim when the send fails), closing the race that
  could un-cancel a turn or deliver two notices.
- **Inbound albums are one turn across scans too.** An album
  item arriving in a later scan attaches to the group's
  pending primary instead of waking alone; /stop on any one
  album item stops and handles the whole group; the poller
  spawns the typing keeper and stuck watchdog once per
  album, not once per item; and album siblings now leave
  pending when their primary is dropped (not only when it
  is handled).
- **Album and split hardening.** More than 10 files are
  sent as balanced album groups (6+5, never 10+1); a media
  group's total size is capped (100 MB) because the upload
  body is built in memory; captions over Telegram's 1024
  visible-character limit are refused before sending;
  `split_file` refuses part sizes under 1 MB, caps the part
  count, and removes stale parts before a re-split.
- **Exactly one stop notice per cancelled turn.** The poller
  and the delivery path used to each send "⏹ stopped" (1+N
  messages per stop); the stop marker now records which keys
  were already notified and both sides honour it. A stopped
  turn's placeholder is deleted when the notice already went
  out, instead of becoming a second copy.
- **Split plain-text answers are numbered.** When a plain
  send must be split, every chunk is prefixed "(i/n)" (the
  split reserves room for the prefix, so no chunk exceeds
  Telegram's limit).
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
