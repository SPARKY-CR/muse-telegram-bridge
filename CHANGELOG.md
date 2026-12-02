# Changelog

All notable changes to the Muse–Telegram Bridge are recorded here.
The project follows a simple version scheme while it is young:
`0.x` betas until the install experience has been exercised by
more users.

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
