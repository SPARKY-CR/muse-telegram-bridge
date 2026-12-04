#!/usr/bin/env python3
"""Shared helpers for the Muse-Telegram bridge.

Single source of truth for update classification, safe file paths,
token redaction, offset parsing, and atomic JSON writes. Used by
poller.py, scan_inbox.py, and telegram.py so every component agrees
on what a message is, who the owner is, and where files may go.

This module has no Telegram or Muse dependencies and no side
effects on import, so the test suite can import it directly.
"""

import hashlib
import json
import os
import re
import time
import unicodedata

# --- Limits -----------------------------------------------------------
MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024   # 50 MB per downloaded file
MAX_PHOTO_BYTES = 10 * 1024 * 1024      # 10 MB per sent photo
MAX_MESSAGE_CHARS = 4096                # Telegram sendMessage limit
MAX_INBOX_LINES = 2000                  # compact the inbox above this
MAX_HANDLED_LINES = 1000                # prune handled.txt to this
MAX_MESSAGES_PER_WAKE = 20              # cap on one wake payload
MAX_MESSAGE_AGE_SECS = 24 * 3600        # ignore older messages when
                                        # recovering from a lost seen marker
MAX_RETRY_ATTEMPTS = 4                  # re-wakes before a pending
                                        # message is dropped
PENDING_TTL_SECS = 24 * 3600            # drop pending older than this
ACK_TTL_SECS = 30 * 60                  # an agent ack postpones
                                        # redelivery for this long
MAX_RECENT_UPDATE_IDS = 2000            # recent ids kept in seen.json
                                        # for epoch-reset handling
OFFSET_SILENCE_DROP_SECS = 7 * 24 * 3600  # after this long with no
                                        # updates, drop a stale poll
                                        # offset once (defensive
                                        # epoch-reset mitigation)
LOCK_STALE_SECS = 24 * 3600             # remove orphaned lock files
                                        # older than this
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp"}
GROUP_CHAT_TYPES = {"group", "supergroup"}

# Magic bytes for the image formats send_photo accepts. The
# extension is only a first filter; the bytes decide, so a text
# file renamed to .png can never be uploaded as a photo.
IMAGE_MAGIC = (
    (b"\xff\xd8\xff", None),                 # JPEG
    (b"\x89PNG\r\n\x1a\n", None),            # PNG
    (b"GIF87a", None),                       # GIF87a
    (b"GIF89a", None),                       # GIF89a
    (b"RIFF", b"WEBP"),                      # WebP (WEBP at offset 8)
)

# Message kinds the bridge handles. Anything else a message carries
# (sticker, video, location, ...) is reported as "unsupported" so the
# agent can reply "can't handle that yet" instead of staying silent.
SUPPORTED_KINDS = ("message", "photo", "document", "voice", "callback")

# Keys that mark a message as an unsupported type, in the order they
# are reported. (text/photo/document/voice are handled above.)
UNSUPPORTED_KEYS = (
    "sticker", "video", "video_note", "audio", "animation",
    "location", "venue", "contact", "poll", "dice", "game",
    "invoice", "successful_payment", "passport_data",
)

# Deterministic command gate table (v9). The scan parses typed
# slash commands against this table plus settings, so unknown
# and locked-blocked commands never reach tool use.
READ_ONLY_COMMANDS = {
    "start", "menu", "help", "status", "health", "today",
    "schedule", "study", "goals", "goal", "chats", "chat",
    "search", "tasks", "reminders", "privacy", "approvals",
}
CONFIRM_COMMANDS = {
    "remind", "note", "progress", "done", "cancelreminder",
}
# The sensitive class of confirm commands (approvals design
# W3): closing a tracked item and cancelling a reminder are
# the destructive confirm commands — the action deletes or
# ends something rather than adding to it — so their
# confirmation is two-step: the first valid tap only arms a
# short-lived second entry, and execution needs a second tap
# on that entry. Additive writes (remind/note/progress) stay
# single-step.
SENSITIVE_COMMANDS = {"done", "cancelreminder"}


def normalize_command_name(command):
    """The canonical name of a command value, so every
    spelling of a command reaches the same name: NFKC
    (fullwidth "ＤＯＮＥ" is "done"), format characters are
    dropped ("do<zero-width>ne" is "done"), leading slashes
    and whitespace are stripped ("/ /done" is "done"), only
    the first whitespace-separated token counts ("done f-1"
    is "done", the rest is an argument), a "@botname"
    suffix is dropped ("/done@mybot" is "done"), trailing
    slashes and colons are dropped ("done:" is "done"), and
    separators fold away ("cancel-reminder" and
    "cancel_reminder" are "cancelreminder"). Returns None
    for non-strings and empty names. The helper normalizes
    defensively (B2-residual); the worker prompt still
    requires the canonical lowercase slash-less form, and
    ui_put refuses any name outside the confirm-command
    allow-list, so a spelling this matcher does not fold
    can never execute single-step by default."""
    if not isinstance(command, str):
        return None
    name = unicodedata.normalize("NFKC", command)
    name = "".join(
        ch for ch in name if unicodedata.category(ch) != "Cf")
    name = re.sub(r"^[/\s]+", "", name)
    parts = name.split(None, 1)
    if not parts:
        return None
    name = parts[0]
    name = name.split("@", 1)[0]
    name = name.rstrip("/:")
    name = re.sub(r"[-_\s]+", "", name.casefold())
    return name or None


def command_is_sensitive(command):
    """True when a confirm command belongs to the sensitive
    (two-step) class. The name is normalized first, so a
    spelling variant ("/done", "Done") is sensitive exactly
    like "done" — sensitivity must never depend on payload
    shape. Unknown and non-confirm commands are never
    sensitive."""
    name = normalize_command_name(command)
    return name is not None and name in SENSITIVE_COMMANDS
EPHEMERAL_COMMANDS = {"quiz"}
SETTINGS_COMMANDS = {"lock", "mode", "unlock"}
# Owner mechanical controls: /stop cancels the work currently
# in progress, /stopall cancels everything in progress and
# queued, /language shows or changes the bot's fixed-string
# language, /version reports the bridge version, and /fast
# shows or switches the Groq fast lane. They act mechanically
# at the poller/helper level (a stop marker the delivery path
# honours; a settings write; a fixed reply), so they are
# classified here and are never blocked by locked
# mode — pausing writes must never disable the owner's brake
# or their language switch.
CONTROL_COMMANDS = {"stop", "stopall", "language", "version", "fast"}
KNOWN_COMMANDS = (READ_ONLY_COMMANDS | CONFIRM_COMMANDS
                  | EPHEMERAL_COMMANDS | SETTINGS_COMMANDS
                  | CONTROL_COMMANDS)


def _gate_class(command):
    if command in READ_ONLY_COMMANDS:
        return "read_only"
    if command in CONFIRM_COMMANDS:
        return "confirm"
    if command in EPHEMERAL_COMMANDS:
        return "ephemeral"
    if command in SETTINGS_COMMANDS:
        return "settings"
    if command in CONTROL_COMMANDS:
        return "control"
    return "unknown"


def parse_typed_command(text, locked=False):
    """Parse a typed slash command against the gate table.

    Returns (parsed_command, args, command_class, gate_class).
    Only call this for typed_text payloads; captions, forwards,
    transcripts, and documents are data and never reach here.
    Locked mode is a write-pause: read-only commands and typed
    /unlock still run, writes/settings/quiz are blocked."""
    if not isinstance(text, str) or not text.startswith("/"):
        return None, "", "message", "message"
    parts = text[1:].split(None, 1)
    raw = parts[0] if parts else ""
    args = parts[1].strip() if len(parts) > 1 else ""
    command = raw.split("@", 1)[0].lower()
    if not command or not re.fullmatch(r"[a-z0-9_]+", command):
        return command, args, "command_unknown", "unknown"
    if command not in KNOWN_COMMANDS:
        return command, args, "command_unknown", "unknown"
    gate = _gate_class(command)
    if locked and gate not in ("read_only", "control") \
            and command != "unlock":
        return command, args, "command_blocked", "blocked"
    return command, args, "command", gate


def apply_command_gate(payload, locked=False):
    """Stamp parsed_command/args/command_class on a typed-text
    payload in place. Non-command payloads are left untouched."""
    if not isinstance(payload, dict):
        return payload
    if payload.get("origin") != "typed_text" \
            or payload.get("kind") != "message":
        return payload
    text = payload.get("text")
    if not isinstance(text, str) or not text.startswith("/"):
        payload["command_class"] = "message"
        return payload
    command, args, command_class, gate = parse_typed_command(
        text, locked=locked)
    payload["parsed_command"] = command
    payload["args"] = args
    payload["command_class"] = command_class
    payload["gate_class"] = gate
    return payload


# --- Stop marker ------------------------------------------------------
# The poller writes stop.json when the owner sends /stop or
# /stopall; the delivery path (bin/telegram.py) reads it before
# sending a turn's answer and suppresses answers for stopped
# keys. Keys accumulate across stops (bounded): a later stop
# must never un-cancel an earlier one just because its worker
# was slow to reach the delivery path.
STOP_MARKER_FILE = "stop.json"
STOP_LOCK_FILE = "stop.lock"
MAX_STOPPED_KEYS = 200


def stop_marker_path(runtime_dir):
    return os.path.join(runtime_dir, STOP_MARKER_FILE)


class _StopMarkerLock:
    """Exclusive flock on runtime/stop.lock, held across one
    read-modify-write of stop.json.

    stop.json has TWO writers — the poller (stop commands) and
    the helper, bin/telegram.py (stop-notice dedupe) — and a
    plain load-merge-write from both sides loses updates: a
    stop key recorded by one writer can be overwritten by the
    other's stale snapshot, un-cancelling a turn whose answer
    then goes out (round-2 review B2). Every read-modify-write
    of the marker therefore runs under this lock, with the load
    happening INSIDE it. Reads alone need no lock: writes are
    atomic renames, so a reader always sees a whole marker."""

    def __init__(self, runtime_dir, lock_file=STOP_LOCK_FILE):
        self._runtime_dir = runtime_dir
        self._lock_file = lock_file
        self._file = None

    def __enter__(self):
        if self._runtime_dir:
            import fcntl
            os.makedirs(self._runtime_dir, exist_ok=True)
            self._file = open(
                os.path.join(self._runtime_dir, self._lock_file),
                "a", encoding="utf-8")
            fcntl.flock(self._file, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        if self._file is not None:
            try:
                import fcntl
                fcntl.flock(self._file, fcntl.LOCK_UN)
            finally:
                self._file.close()
                self._file = None
        return False


def stop_marker_lock(runtime_dir):
    return _StopMarkerLock(runtime_dir)


def write_stop_marker(runtime_dir, scope, chat_id, stop_message_id,
                      stopped_keys, now=None, media_group_ids=None):
    """Record a stop in runtime/stop.json, merging with any
    previous marker's keys. Returns the marker dict written.
    The merge runs under the stop lock (see _StopMarkerLock):
    a concurrent notice-dedupe write from the helper must not
    be able to drop the keys recorded here.

    media_group_ids (round-3 review, item 1): the media groups
    the stopped keys belong to are recorded too, merged the
    same way. An album item that only ARRIVES after the stop
    has a key nobody could have recorded — but its group id
    is known, so the scan can skip it by group instead of
    waking a piece of an album the owner already cancelled."""
    with stop_marker_lock(runtime_dir):
        existing = load_stop_marker(runtime_dir) or {}
        merged = list(existing.get("stopped_keys") or [])
        for key in stopped_keys:
            if key not in merged:
                merged.append(key)
        merged = merged[-MAX_STOPPED_KEYS:]
        merged_groups = list(existing.get("media_group_ids") or [])
        for gid in media_group_ids or []:
            gid = str(gid)
            if gid not in merged_groups:
                merged_groups.append(gid)
        merged_groups = merged_groups[-MAX_STOPPED_KEYS:]
        # Notice dedupe state survives a later stop write, but only
        # for keys that are still stopped.
        notice_keys = [k for k in (existing.get("notice_keys") or [])
                       if k in merged]
        marker = {
            "scope": scope,
            "chat_id": chat_id,
            "stop_message_id": stop_message_id,
            "stopped_keys": merged,
            "notice_keys": notice_keys,
            "media_group_ids": merged_groups,
            "ts": time.time() if now is None else float(now),
        }
        atomic_write_json(stop_marker_path(runtime_dir), marker)
        return marker


def load_stop_marker(runtime_dir):
    """Load stop.json, or None when absent/corrupt. A corrupt
    marker means "no stop recorded" (fail open for delivery,
    never crash a send on a bad file)."""
    if not runtime_dir:
        return None
    data = load_json_file(stop_marker_path(runtime_dir))
    if not isinstance(data, dict):
        return None
    keys = data.get("stopped_keys")
    if not isinstance(keys, list):
        return None
    return data


def stopped_key_set(marker):
    """The stopped handled-keys of a marker dict as a set of
    strings (empty for a missing/malformed marker)."""
    if not isinstance(marker, dict):
        return set()
    keys = marker.get("stopped_keys")
    if not isinstance(keys, list):
        return set()
    return {k for k in keys if isinstance(k, str)}


def is_key_stopped(runtime_dir, key):
    """True when `key` (a handled key like '123:456') was
    cancelled by a /stop or /stopall recorded in runtime_dir."""
    return str(key) in stopped_key_set(load_stop_marker(runtime_dir))


def stopped_media_group_ids(marker):
    """The media_group_ids of a stop marker dict as a set of
    strings (empty for a missing/malformed marker): every
    album that had an item cancelled by a stop, so a late
    sibling can be recognised by group even though its own
    key was never recorded (round-3 review, item 1)."""
    if not isinstance(marker, dict):
        return set()
    groups = marker.get("media_group_ids")
    if not isinstance(groups, list):
        return set()
    return {g for g in groups if isinstance(g, str) and g}


def stop_notice_keys(marker):
    """Handled keys a stop notice was already delivered for,
    as a set of strings (empty for a missing/malformed marker).

    The owner gets exactly ONE stop notice per cancelled turn:
    the poller sends it when the stop command lands and marks
    the keys here; the delivery path in bin/telegram.py checks
    here before sending its own, so a suppressed answer never
    produces a second notice (multi-message audit item 5)."""
    if not isinstance(marker, dict):
        return set()
    keys = marker.get("notice_keys")
    if not isinstance(keys, list):
        return set()
    return {k for k in keys if isinstance(k, str)}


def stop_notice_sent(runtime_dir, key):
    """True when a stop notice for `key` was already delivered
    (by whichever component got there first)."""
    return str(key) in stop_notice_keys(load_stop_marker(runtime_dir))


def mark_stop_notice_sent(runtime_dir, keys):
    """Record that the stop notice for `keys` has been
    delivered. Returns the keys that were newly marked (an
    empty list when every key was already marked, or when no
    marker exists). The marker's other fields are preserved.
    Runs under the stop lock, like every marker write."""
    with stop_marker_lock(runtime_dir):
        marker = load_stop_marker(runtime_dir)
        if marker is None:
            return []
        already = stop_notice_keys(marker)
        newly = []
        notice = list(marker.get("notice_keys") or [])
        for key in keys or []:
            key = str(key)
            if key not in already and key not in notice:
                notice.append(key)
                newly.append(key)
        if newly:
            marker["notice_keys"] = notice[-MAX_STOPPED_KEYS:]
            atomic_write_json(stop_marker_path(runtime_dir), marker)
        return newly


def claim_stop_notice(runtime_dir, keys):
    """Atomically claim the right to send the stop notice for
    `keys`: returns the subset not already recorded in the
    marker's notice_keys, and records exactly that subset —
    all under the stop lock, so two concurrent senders (the
    poller and the delivery path) can never both claim the
    same key and deliver two notices (round-2 review B2: the
    old check-then-send dedupe raced). The caller sends ONE
    notice covering the claimed keys; if that send fails it
    must release the claim with release_stop_notice so the
    other sender can still deliver the notice."""
    with stop_marker_lock(runtime_dir):
        marker = load_stop_marker(runtime_dir)
        if marker is None:
            return []
        already = stop_notice_keys(marker)
        notice = list(marker.get("notice_keys") or [])
        claimed = []
        for key in keys or []:
            key = str(key)
            if key not in already and key not in notice:
                notice.append(key)
                claimed.append(key)
        if claimed:
            marker["notice_keys"] = notice[-MAX_STOPPED_KEYS:]
            atomic_write_json(stop_marker_path(runtime_dir), marker)
        return claimed


def release_stop_notice(runtime_dir, keys):
    """Undo a claim_stop_notice for `keys` whose notice send
    failed, so the notice is not lost: the keys leave
    notice_keys (under the stop lock) and the next sender to
    reach the turn can claim and deliver the notice instead.
    Returns the keys that were actually released."""
    with stop_marker_lock(runtime_dir):
        marker = load_stop_marker(runtime_dir)
        if marker is None:
            return []
        notice = list(marker.get("notice_keys") or [])
        released = []
        for key in keys or []:
            key = str(key)
            if key in notice:
                notice.remove(key)
                released.append(key)
        if released:
            marker["notice_keys"] = notice
            atomic_write_json(stop_marker_path(runtime_dir), marker)
        return released


# --- Approvals mirror ---------------------------------------------------
# The approvals mirror is a NOTIFICATION-ONLY reflection of the
# Muse permission requests waiting on the owner (approvals
# design, section 1): one Telegram message per pending approval,
# edited in place when the approval resolves. It never carries
# a decision and never executes anything — Sentinel approvals
# are decided in the Muse app / phone notification / official
# WhatsApp only; this state exists so the worker flow can send
# each approval exactly once and later find the message to edit.
#
# The mapping lives in runtime/approvals-mirror.json and maps
# approval_id -> {chat_id, message_id, kind, target,
# requested_at, status, first_seen, last_checked, resolved_at}.
# Only minimal display fields are stored (action kind, target at
# domain/name level, times) — never credentials, codes, message
# bodies, or payment details. Every read-modify-write runs under
# the mirror flock (the stop-marker pattern): two overlapping
# watcher cycles must never both decide an approval is new.
APPROVALS_MIRROR_FILE = "approvals-mirror.json"
APPROVALS_MIRROR_LOCK_FILE = "approvals-mirror.lock"
MIRROR_STATUSES = ("pending", "allowed", "denied", "expired",
                   "unknown")
MIRROR_RESOLVED_RETENTION_SECS = 7 * 24 * 3600  # resolved items
# are pruned a week after resolution; the full history lives in
# Muse's own Approvals History, this file is only a send/edit
# map and must not grow without bound.
MIRROR_ORPHAN_MAX_AGE_SECS = 300  # N2: a claim-first record
# older than this with no message id never completed its send;
# the sweep drops it so a later cycle can retry the approval
# instead of answering already_mirrored forever.
MIRROR_SWEEP_MIN_AGE_SECS = 60  # A sweep must never drop a
# claim younger than this: a notification send takes at most
# the 30-second HTTP timeout, so a claim under a minute old
# may still be in flight — an accidental --max-age-secs 0
# cannot sweep fresh claims.
MIRROR_FIELD_LIMITS = {"kind": 40, "target": 120, "time": 20}
MIRROR_MAX_EDIT_FAILURES = 3  # N4: a mirror message whose
# edit fails on every cycle is resolved without an edit
# after this many attempts, so a deleted or uneditable
# message never keeps its item pending forever.
MIRROR_MIN_EDIT_FAILURE_WINDOW_SECS = 3600  # N4: the three
# failures must also span at least this long since the
# first one — three rapid failures are a short Telegram
# outage, not a dead message, and must not resolve the
# item with a stale "pending" message left behind.


def sanitize_mirror_field(value, max_len):
    """Collapse a free-form mirror field to one safe line
    (N3): control and format characters are dropped — a
    bidi override (U+202E) or zero-width character left in
    place could visually forge the target in the owner's
    notification — any run of whitespace (including
    newlines) becomes a single space, and the result is
    capped at max_len characters. Format characters are
    dropped BEFORE whitespace is collapsed, and control
    characters AFTER: dropping Cf first keeps
    "a\\n\\u200b\\nb" from leaving a double space, while
    a newline is itself Cc, so dropping Cc first would eat
    the newline before it can become the space separating
    the words it joined. A newline in kind/target/time
    used to forge a fake line such as "Status: ..." inside
    the notification, and a 5000-character value pushed the
    fixed notice out of the message. Returns None for
    None; other values are stringified."""
    if value is None:
        return None
    # Format characters first, so a newline that only
    # survives because a zero-width character sat on it
    # does not leave a double space behind.
    text = "".join(
        ch for ch in str(value)
        if unicodedata.category(ch) != "Cf")
    # Then collapse: a newline becomes the single space
    # separating the words it joined, instead of vanishing
    # and gluing them together.
    text = " ".join(text.split())
    # Control characters last: a newline is Cc, so this
    # pass must not run before the collapse above.
    text = "".join(
        ch for ch in text
        if unicodedata.category(ch) != "Cc")
    return text[:max_len]


def approvals_mirror_path(runtime_dir):
    return os.path.join(runtime_dir, APPROVALS_MIRROR_FILE)


def approvals_mirror_lock(runtime_dir):
    return _StopMarkerLock(runtime_dir, APPROVALS_MIRROR_LOCK_FILE)


def load_approvals_mirror(runtime_dir):
    """The mirror mapping as {"items": {...}}. A missing or
    corrupt file reads as an empty mapping (fail open: the next
    cycle simply re-mirrors what is still pending). Malformed
    items are dropped rather than crashing a cycle."""
    if not runtime_dir:
        return {"items": {}}
    data = load_json_file(approvals_mirror_path(runtime_dir))
    if not isinstance(data, dict):
        return {"items": {}}
    raw = data.get("items")
    if not isinstance(raw, dict):
        return {"items": {}}
    items = {}
    for approval_id, item in raw.items():
        if isinstance(approval_id, str) and approval_id \
                and isinstance(item, dict):
            items[approval_id] = item
    return {"items": items}


def _mirror_prune(items, now):
    """Drop resolved items whose resolution is older than the
    retention window. Pending items are never pruned. Returns
    the number removed. Runs inside the mirror lock."""
    removed = 0
    for approval_id in list(items):
        item = items[approval_id]
        if item.get("status") == "pending":
            continue
        resolved_at = parse_timestamp(item.get("resolved_at"))
        if resolved_at is None:
            resolved_at = parse_timestamp(item.get("last_checked"))
        if resolved_at is not None \
                and now - resolved_at > MIRROR_RESOLVED_RETENTION_SECS:
            del items[approval_id]
            removed += 1
    return removed


def mirror_record_pending(runtime_dir, approval_id, chat_id,
                          message_id, kind, target, requested_at,
                          now=None):
    """Record one pending approval in the mirror, idempotently.

    Returns (item, created): when the approval_id is already
    mapped, the existing item comes back with created=False and
    nothing is written — a second watcher cycle (or an overlap
    of two) can never produce a second message for the same
    approval. message_id may be None for the claim-first flow
    (record, then send, then mirror_set_message_id); an item
    whose send never completed is discarded by the caller with
    mirror_discard."""
    if not isinstance(approval_id, str) or not approval_id:
        raise ValueError("mirror record refused: bad approval_id")
    current = time.time() if now is None else float(now)
    with approvals_mirror_lock(runtime_dir):
        data = load_approvals_mirror(runtime_dir)
        items = data["items"]
        existing = items.get(approval_id)
        if existing is not None:
            return dict(existing), False
        item = {
            "chat_id": chat_id,
            "message_id": message_id,
            "kind": sanitize_mirror_field(
                kind, MIRROR_FIELD_LIMITS["kind"]),
            "target": sanitize_mirror_field(
                target, MIRROR_FIELD_LIMITS["target"]),
            "requested_at": requested_at,
            "status": "pending",
            "first_seen": current,
            "last_checked": current,
            "resolved_at": None,
        }
        items[approval_id] = item
        _mirror_prune(items, current)
        atomic_write_json(approvals_mirror_path(runtime_dir),
                          {"items": items})
        return dict(item), True


def mirror_get(runtime_dir, approval_id):
    """One mirror item by approval_id (a copy), or None."""
    item = load_approvals_mirror(runtime_dir)["items"].get(
        approval_id)
    return dict(item) if isinstance(item, dict) else None


def mirror_pending_items(runtime_dir):
    """All mirror items still marked pending, as a list of
    dicts each carrying its approval_id. These are the items a
    watcher cycle must reconcile against permissions.history."""
    result = []
    for approval_id, item in load_approvals_mirror(
            runtime_dir)["items"].items():
        if item.get("status") == "pending":
            entry = dict(item)
            entry["approval_id"] = approval_id
            result.append(entry)
    return result


def mirror_set_message_id(runtime_dir, approval_id, message_id,
                          now=None):
    """Fill in the message id of a claim-first mirror record
    once its notification send returns. Returns the updated
    item, or None when the record is gone (discarded meanwhile)
    or already carries a different message id — the mapping is
    written once and never silently re-pointed."""
    current = time.time() if now is None else float(now)
    with approvals_mirror_lock(runtime_dir):
        data = load_approvals_mirror(runtime_dir)
        items = data["items"]
        item = items.get(approval_id)
        if not isinstance(item, dict):
            return None
        if item.get("message_id") is not None:
            return dict(item) if item.get("message_id") == message_id \
                else None
        item = dict(item)
        item["message_id"] = message_id
        item["last_checked"] = current
        items[approval_id] = item
        atomic_write_json(approvals_mirror_path(runtime_dir),
                          {"items": items})
        return dict(item)


def mirror_discard(runtime_dir, approval_id):
    """Remove a claim-first record whose notification send
    failed before any message existed, so a later cycle can
    retry the approval from scratch. Only a pending record
    with no message id can be discarded; returns True when a
    record was removed."""
    with approvals_mirror_lock(runtime_dir):
        data = load_approvals_mirror(runtime_dir)
        items = data["items"]
        item = items.get(approval_id)
        if not isinstance(item, dict) \
                or item.get("status") != "pending" \
                or item.get("message_id") is not None:
            return False
        del items[approval_id]
        atomic_write_json(approvals_mirror_path(runtime_dir),
                          {"items": items})
        return True


def mirror_note_checked(runtime_dir, approval_id, now=None):
    """Stamp last_checked on a still-pending item (the watcher
    verified it is still waiting). Returns the item, or None
    when it is gone or no longer pending."""
    current = time.time() if now is None else float(now)
    with approvals_mirror_lock(runtime_dir):
        data = load_approvals_mirror(runtime_dir)
        items = data["items"]
        item = items.get(approval_id)
        if not isinstance(item, dict) \
                or item.get("status") != "pending":
            return None
        item = dict(item)
        item["last_checked"] = current
        items[approval_id] = item
        atomic_write_json(approvals_mirror_path(runtime_dir),
                          {"items": items})
        return dict(item)


def mirror_note_edit_failed(runtime_dir, approval_id, now=None):
    """Record one failed edit attempt for a still-pending
    mirror item (N4): the message may be deleted or
    uneditable, and an edit that fails on every cycle must
    not keep the item pending forever. Returns the new
    consecutive failure count, or None when the item is
    gone or no longer pending. The first failure's time is
    recorded too (edit_first_failed_at): resolving without
    an edit also requires the failures to span
    MIRROR_MIN_EDIT_FAILURE_WINDOW_SECS, so a short outage
    cannot resolve an item on three rapid failures. An item
    that somehow already has failures but no first-failure
    time (pre-fix state) starts its window at this
    failure."""
    current = time.time() if now is None else float(now)
    with approvals_mirror_lock(runtime_dir):
        data = load_approvals_mirror(runtime_dir)
        items = data["items"]
        item = items.get(approval_id)
        if not isinstance(item, dict) \
                or item.get("status") != "pending":
            return None
        item = dict(item)
        failures = item.get("edit_failures")
        failures = failures + 1 \
            if isinstance(failures, int) \
            and not isinstance(failures, bool) else 1
        item["edit_failures"] = failures
        first_failed = item.get("edit_first_failed_at")
        if not isinstance(first_failed, (int, float)) \
                or isinstance(first_failed, bool):
            item["edit_first_failed_at"] = current
        item["last_checked"] = current
        items[approval_id] = item
        atomic_write_json(approvals_mirror_path(runtime_dir),
                          {"items": items})
        return failures


def mirror_mark_needs_reconcile(runtime_dir, approval_id,
                                now=None):
    """Flag a resolved mirror item whose message does not
    show its stored outcome: the loser's re-edit to the
    winning status failed, so the message still shows the
    loser's text (or the stale pending text). A later cycle
    retries the edit through mirror_resolve. Returns the
    updated item, or None when the item is unknown or
    still pending — only resolved items can need a
    reconcile."""
    current = time.time() if now is None else float(now)
    with approvals_mirror_lock(runtime_dir):
        data = load_approvals_mirror(runtime_dir)
        items = data["items"]
        item = items.get(approval_id)
        if not isinstance(item, dict) \
                or item.get("status") == "pending":
            return None
        item = dict(item)
        item["needs_reconcile"] = True
        item["last_checked"] = current
        items[approval_id] = item
        atomic_write_json(approvals_mirror_path(runtime_dir),
                          {"items": items})
        return dict(item)


def mirror_clear_needs_reconcile(runtime_dir, approval_id,
                                 now=None):
    """Clear the reconcile flag after the message was
    re-edited to the stored outcome. Returns the updated
    item, or None when the item is unknown or the flag was
    not set."""
    current = time.time() if now is None else float(now)
    with approvals_mirror_lock(runtime_dir):
        data = load_approvals_mirror(runtime_dir)
        items = data["items"]
        item = items.get(approval_id)
        if not isinstance(item, dict) \
                or not item.get("needs_reconcile"):
            return None
        item = dict(item)
        del item["needs_reconcile"]
        item["last_checked"] = current
        items[approval_id] = item
        atomic_write_json(approvals_mirror_path(runtime_dir),
                          {"items": items})
        return dict(item)


def mirror_mark_resolved(runtime_dir, approval_id, status,
                         time_text=None, now=None):
    """Transition one pending mirror item to its final status
    (allowed/denied/expired/unknown). Returns the updated item,
    or None when the item is unknown or already resolved — a
    resolution is recorded exactly once, and an outcome is
    never guessed into a second transition. The decision time
    text is stored on the item (N1): a concurrent resolve
    that loses the race re-edits the message to the winning
    status, and it needs the winner's time to reproduce the
    winner's text exactly."""
    if status not in MIRROR_STATUSES or status == "pending":
        raise ValueError(
            "mirror resolve refused: bad status %r" % (status,))
    current = time.time() if now is None else float(now)
    with approvals_mirror_lock(runtime_dir):
        data = load_approvals_mirror(runtime_dir)
        items = data["items"]
        item = items.get(approval_id)
        if not isinstance(item, dict) \
                or item.get("status") != "pending":
            return None
        item = dict(item)
        item["status"] = status
        item["decision_time_text"] = time_text
        item["resolved_at"] = current
        item["last_checked"] = current
        items[approval_id] = item
        _mirror_prune(items, current)
        atomic_write_json(approvals_mirror_path(runtime_dir),
                          {"items": items})
        return dict(item)


def prune_approvals_mirror(runtime_dir, now=None):
    """Prune resolved items past the retention window.
    Returns the number removed."""
    current = time.time() if now is None else float(now)
    with approvals_mirror_lock(runtime_dir):
        data = load_approvals_mirror(runtime_dir)
        items = data["items"]
        removed = _mirror_prune(items, current)
        if removed:
            atomic_write_json(approvals_mirror_path(runtime_dir),
                              {"items": items})
        return removed


def mirror_sweep_orphans(runtime_dir, max_age_secs=None,
                         now=None):
    """Drop claim-first records that never got a message id
    and are older than max_age_secs (default
    MIRROR_ORPHAN_MAX_AGE_SECS): their notification send
    never completed, so no message exists to edit — without
    the sweep, mirror_notify would answer already_mirrored
    for them forever and mirror_resolve would report
    updated: True after zero edits. Returns the swept
    approval ids (oldest first). Only pending records with
    no message id are swept; messaged and resolved items
    are never touched."""
    max_age = MIRROR_ORPHAN_MAX_AGE_SECS \
        if max_age_secs is None else float(max_age_secs)
    # A floor, not just a default: an accidental 0 (or any
    # value under a minute) must not sweep claims that may
    # still be in flight. A plain max() cannot express this:
    # max(float("nan"), 60) is nan, so a NaN age would sweep
    # fresh claims — the comparison form floors NaN (and
    # negatives) too, while infinity still sweeps nothing.
    if not (max_age >= MIRROR_SWEEP_MIN_AGE_SECS):
        max_age = MIRROR_SWEEP_MIN_AGE_SECS
    current = time.time() if now is None else float(now)
    swept = []
    with approvals_mirror_lock(runtime_dir):
        data = load_approvals_mirror(runtime_dir)
        items = data["items"]
        for approval_id in sorted(items):
            item = items[approval_id]
            if not isinstance(item, dict) \
                    or item.get("status") != "pending" \
                    or item.get("message_id") is not None:
                continue
            first_seen = parse_timestamp(item.get("first_seen"))
            if first_seen is None \
                    or current - first_seen <= max_age:
                continue
            del items[approval_id]
            swept.append(approval_id)
        if swept:
            atomic_write_json(approvals_mirror_path(runtime_dir),
                              {"items": items})
        return swept


# --- Version ------------------------------------------------------------
def bridge_version():
    """The bridge version, read from the VERSION file at the
    repo root (the single source of truth update.sh reports).
    Falls back to "unknown" — a missing file must never crash
    a component that only wants to display the version."""
    path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "VERSION")
    try:
        with open(path, encoding="utf-8") as f:
            version = f.read().strip()
    except OSError:
        return "unknown"
    return version or "unknown"


# --- Locales --------------------------------------------------------------
# Every fixed string the bot itself sends (thinking status lines,
# the stop notice, command-menu descriptions, menu button labels,
# the /language and /version replies) lives in locales/<code>.json
# at the repo root — never hard-coded in a component. The active
# language is chosen at install time (setup.sh writes "language"
# into runtime/config.json) and can be changed at any moment with
# /language, which stores it in runtime/settings.json (settings
# win over config). Components read it dynamically on each use,
# so a change takes effect without a restart. A missing key in
# the active language falls back to English, then to Persian
# (the project's first language), then to the key itself.
DEFAULT_LANGUAGE = "fa"
FALLBACK_LANGUAGES = ("en", "fa")
_LANGUAGE_RE = re.compile(r"[a-z]{2,3}(?:-[a-z0-9]{2,8})?")
_locale_cache = {}


def locales_dir():
    """The locales directory: BRIDGE_LOCALES_DIR when set (the
    test suite points it at fixture locales), else the repo's
    locales/ next to poller/ and bin/."""
    override = os.environ.get("BRIDGE_LOCALES_DIR")
    if override:
        return override
    return os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "locales")


def normalize_language(code):
    """Normalize a language code ('EN', 'en_US', ' fa ') to its
    canonical lowercase-hyphen form, or None when the value is
    not a plausible code. Only ever used to build a file name
    inside the locales dir, and the strict shape keeps a crafted
    code ('../x') from escaping it."""
    if not isinstance(code, str):
        return None
    cleaned = code.strip().lower().replace("_", "-")
    if _LANGUAGE_RE.fullmatch(cleaned):
        return cleaned
    return None


def _locale_candidates(code):
    """File codes to try for a normalized code: the full code,
    then its primary subtag ('pt-br' -> 'pt')."""
    yield code
    primary = code.split("-", 1)[0]
    if primary != code:
        yield primary


def available_languages(directory=None):
    """Sorted language codes that have a locale file."""
    directory = directory or locales_dir()
    try:
        names = os.listdir(directory)
    except OSError:
        return []
    codes = []
    for name in names:
        if name.endswith(".json"):
            code = normalize_language(name[:-len(".json")])
            if code and os.path.isfile(os.path.join(directory, name)):
                codes.append(code)
    return sorted(set(codes))


def _load_locale_file(code, directory):
    """One locale file as a dict ({} when missing/corrupt),
    cached by (path, mtime, size) so a long-lived process picks
    up an edited or newly added locale without a restart."""
    path = os.path.join(directory, code + ".json")
    try:
        st = os.stat(path)
        stamp = (st.st_mtime_ns, st.st_size)
    except OSError:
        return {}
    cached = _locale_cache.get(path)
    if cached and cached[0] == stamp:
        return cached[1]
    data = load_json_file(path) or {}
    _locale_cache[path] = (stamp, data)
    return data


def load_locale(code, directory=None):
    """The merged string table for a language: Persian base,
    English over it, the requested language on top — so any key
    a partial locale omits still resolves. Unknown codes simply
    resolve to the fallback table."""
    directory = directory or locales_dir()
    merged = {}
    # Apply order is the reverse of preference: least-preferred
    # fallback first, the requested language last (on top) —
    # even when the requested language is itself a fallback
    # (asking for 'fa' must not let 'en' paint over it).
    requested = []
    normalized = normalize_language(code)
    if normalized:
        requested = list(_locale_candidates(normalized))
    chain = [item for item in reversed(FALLBACK_LANGUAGES)
             if item not in requested] + requested
    for item in chain:
        merged.update(_load_locale_file(item, directory))
    return merged


def current_language(runtime_dir=None):
    """The active bot language: runtime/settings.json wins
    (that is where /language writes), then runtime/config.json
    (the install-time choice), then the Persian default. Read
    fresh on every call, so a /language change is live at once.
    An invalid stored value falls through to the next source."""
    for name in ("settings.json", "config.json"):
        if not runtime_dir:
            break
        data = load_json_file(os.path.join(runtime_dir, name)) or {}
        code = normalize_language(data.get("language"))
        if code:
            return code
    return DEFAULT_LANGUAGE


def get_string(key, language=None, runtime_dir=None, directory=None,
               **fmt):
    """One fixed bot string in the active (or given) language,
    with {placeholders} filled from fmt. A missing key resolves
    through the fallback chain and finally to the key itself —
    a locale gap must never crash a send."""
    if language is None:
        language = current_language(runtime_dir)
    value = load_locale(language, directory).get(key)
    if not isinstance(value, str):
        value = key
    if fmt:
        try:
            return value.format(**fmt)
        except (KeyError, IndexError, ValueError):
            return value
    return value


def locale_thinking_lines(language=None, runtime_dir=None,
                          directory=None):
    """The locale's thinking status lines as a tuple of
    (after_seconds, text) pairs sorted by time, or None when
    the locale carries no valid lines (the caller then keeps
    its built-in defaults)."""
    if language is None:
        language = current_language(runtime_dir)
    raw = load_locale(language, directory).get("thinking_lines")
    if not raw:
        return None
    lines = []
    try:
        for after, text in raw:
            lines.append((float(after), str(text)))
    except (TypeError, ValueError):
        return None
    if not lines or any(not text for _, text in lines):
        return None
    lines.sort(key=lambda pair: pair[0])
    return tuple(lines)


def locale_is_rtl(language=None, runtime_dir=None, directory=None):
    """True when the active language renders right-to-left
    (the locale's "rtl" flag; Persian by default)."""
    if language is None:
        language = current_language(runtime_dir)
    value = load_locale(language, directory).get("rtl")
    return value if isinstance(value, bool) else language == "fa"


def _dict(value):
    """Return value when it is a dict, else an empty dict. Every
    nested Telegram object goes through this, so a valid-JSON
    update with the wrong shape (a list where an object belongs)
    classifies as not-owner/unsupported instead of crashing the
    scan or the poller."""
    return value if isinstance(value, dict) else {}


def _chat_target(chat, owner_id, allow_groups, missing_ok=False):
    """Validate a chat object for the owner. Returns
    (chat_id, chat_type), or (None, None) when the chat is not
    allowed. Private chats must be the owner's own chat (when an
    id is present); group/supergroup chats are allowed only with
    allow_groups and only ever for the owner sender (checked by
    the caller). Channel chats are never bridge chats."""
    chat = _dict(chat)
    chat_type = chat.get("type")
    raw_id = chat.get("id")
    chat_id = raw_id if isinstance(raw_id, int) \
        and not isinstance(raw_id, bool) else None
    if chat_type == "private":
        if chat_id is not None and chat_id != owner_id:
            return None, None
        return owner_id, "private"
    if chat_type in GROUP_CHAT_TYPES:
        if not allow_groups or chat_id is None:
            return None, None
        return chat_id, chat_type
    if chat_type is None and missing_ok:
        # Inline callbacks can carry no message/chat at all; the
        # sender check has already passed, so treat them as the
        # owner's private chat (the pre-v5 behaviour).
        if chat_id is None or chat_id == owner_id:
            return owner_id, "private"
    return None, None


def classify(update, owner_id, allow_groups=False):
    """Classify one Telegram update for the owner.

    Returns (kind, payload) where kind is one of "message", "photo",
    "document", "voice", "callback", or "unsupported". Returns
    (None, None) when the update is not from the owner (strangers,
    other chats, and — unless allow_groups is set — group chats).

    The owner check uses the SENDER (from.id), not chat.id, so a
    group member cannot pass by sharing the bot's chat. Private
    chats are always allowed; group/supergroup chats only with
    allow_groups, and callbacks check their chat type too. The
    payload carries chat_id/chat_type (the reply target), so
    group replies, handled keys, and the typing keeper all aim
    at the chat the message actually came from.
    """
    if not isinstance(update, dict):
        return None, None
    uid = update.get("update_id")
    if not isinstance(uid, int) or isinstance(uid, bool):
        return None, None

    cb = update.get("callback_query")
    if isinstance(cb, dict):
        sender = _dict(cb.get("from"))
        if sender.get("id") != owner_id:
            return None, None
        data = cb.get("data")
        if not isinstance(data, str) or not data:
            return None, None
        cb_msg = _dict(cb.get("message"))
        chat_id, chat_type = _chat_target(
            cb_msg.get("chat"), owner_id, allow_groups,
            missing_ok="chat" not in cb_msg)
        if chat_id is None:
            return None, None
        cb_id = cb.get("id", "")
        return "callback", {
            "kind": "callback", "update_id": uid,
            "callback_query_id": cb_id if isinstance(cb_id, str) else "",
            "data": data,
            "message_id": cb_msg.get("message_id", 0),
            "date": cb_msg.get("date", 0),
            "chat_id": chat_id, "chat_type": chat_type,
            "origin": "callback", "command_class": "callback",
            "turn_class": "callback",
        }

    msg = update.get("message")
    if not isinstance(msg, dict):
        return None, None
    sender = _dict(msg.get("from"))
    if sender.get("id") != owner_id:
        return None, None
    chat_id, chat_type = _chat_target(
        msg.get("chat"), owner_id, allow_groups)
    if chat_id is None:
        return None, None

    message_id = msg.get("message_id", 0)
    date = msg.get("date", 0)
    base = {"update_id": uid, "message_id": message_id, "date": date,
            "chat_id": chat_id, "chat_type": chat_type}
    # An album the owner sends arrives as several messages that
    # share one media_group_id. Carry it so the scan can merge
    # the items into ONE wake entry (one answer for the whole
    # album) instead of waking once per item.
    media_group_id = msg.get("media_group_id")
    if isinstance(media_group_id, str) and media_group_id:
        base["media_group_id"] = media_group_id
    # A reply to an earlier message: carry the target id so
    # consumers can tell a reply from a fresh standalone
    # message (the Groq fast lane, for one, must never treat
    # a reply as a fresh simple message — its meaning lives
    # in the message it answers).
    reply_to = msg.get("reply_to_message")
    if isinstance(reply_to, dict):
        reply_to_id = reply_to.get("message_id")
        if isinstance(reply_to_id, int) \
                and not isinstance(reply_to_id, bool) \
                and reply_to_id:
            base["reply_to_message_id"] = reply_to_id
    forwarded = any(key in msg for key in (
        "forward_origin", "forward_from", "forward_from_chat",
        "forward_sender_name", "forward_date", "forward_signature"))

    text = msg.get("text")
    if isinstance(text, str) and text:
        if forwarded:
            return "message", dict(
                base, kind="message", text=text, origin="forwarded",
                command_class="data", turn_class="data_readonly")
        payload = dict(base, kind="message", text=text,
                       origin="typed_text", command_class="message",
                       turn_class="typed")
        # The poller stamps origin at claim time; the scan
        # re-applies the gate with live settings (locked mode).
        return "message", apply_command_gate(payload)
    photo = msg.get("photo")
    if isinstance(photo, list) and photo:
        sizes = [p for p in photo if isinstance(p, dict)]
        if sizes:
            largest = sizes[-1]
            caption = msg.get("caption", "")
            caption = caption if isinstance(caption, str) else ""
            return "photo", dict(
                base, kind="photo",
                file_id=largest.get("file_id", ""),
                caption=caption,
                origin="caption" if caption else "document_content",
                command_class="data", turn_class="media_readonly")
    document = _dict(msg.get("document"))
    if document:
        caption = msg.get("caption", "")
        caption = caption if isinstance(caption, str) else ""
        return "document", dict(
            base, kind="document",
            file_id=document.get("file_id", ""),
            file_name=document.get("file_name", ""),
            mime_type=document.get("mime_type", ""),
            file_size=document.get("file_size", 0),
            caption=caption,
            origin="caption" if caption else "document_content",
            command_class="data", turn_class="media_readonly")
    voice = _dict(msg.get("voice"))
    if voice:
        return "voice", dict(
            base, kind="voice",
            file_id=voice.get("file_id", ""),
            duration=voice.get("duration", 0),
            origin="voice", command_class="data",
            turn_class="media_readonly")
    for key in UNSUPPORTED_KEYS:
        if key in msg:
            return "unsupported", dict(
                base, kind="unsupported", unsupported_type=key,
                origin="document_content", command_class="data",
                turn_class="media_readonly")
    return "unsupported", dict(
        base, kind="unsupported", unsupported_type="unknown",
        origin="document_content", command_class="data",
        turn_class="media_readonly")


def parse_offset(value):
    """Parse an offset value strictly. Returns an int or None.

    Accepts ints and digit strings. Rejects None, bools, floats,
    and non-numeric strings instead of raising, so a corrupt state
    file can never crash the poller or reset the offset to 0.

    Note: str.isdigit() alone is not enough — "²".isdigit() is
    True but int("²") raises, and very long digit strings hit
    Python's int-conversion limit. Both are guarded here.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str) and value.isascii() and value.isdigit():
        try:
            return int(value)
        except ValueError:
            return None
    return None


def parse_chat_id(value):
    """Parse an owner chat id strictly. Returns a positive int or
    None. Accepts ints and digit strings (a config file may hold
    "12345" as a string), and rejects 0, negatives, bools, and
    anything else. This is the ONE shared validation used by the
    poller, the hook, and setup.sh, so the three can never
    disagree about whether an id is valid."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str):
        value = value.strip()
        if value.isascii() and value.isdigit():
            try:
                parsed = int(value)
            except ValueError:
                return None
            return parsed if parsed > 0 else None
    return None


def parse_timestamp(value):
    """Parse an epoch timestamp (int/float, not bool). Returns a
    float or None. Used for received_at/ack times, where a
    wrong-shaped value must mean "unknown", never a crash."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        ts = float(value)
        return ts if ts >= 0 else None
    return None


def load_json_file(path):
    """Load a JSON file that must hold an object. Returns the dict
    or None on any error (missing, unreadable, invalid JSON, a
    JSON value that is not an object, or a deeply nested document
    that exhausts the parser's recursion). Never raises."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def atomic_write_json(path, data, mode=0o600):
    """Write JSON atomically: temp file in the same directory,
    fsync, os.replace, restrictive permissions. Raises OSError
    on failure; never leaves a truncated file behind. The temp
    file is created with the restrictive mode from the start
    (os.open), never chmodded after the fact, so no other user
    can read it in between."""
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    tmp_path = os.path.join(
        directory, ".%s.tmp.%d.%d" % (os.path.basename(path), os.getpid(),
                                      time.time_ns()))
    fd = None
    try:
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            fd = None
            json.dump(data, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def read_inbox_lines(path):
    """Read inbox.jsonl as raw byte lines (without trailing
    newlines). Returns a list of bytes; a missing or unreadable
    file reads as empty. Never raises.

    Binary on purpose: a truncated UTF-8 byte at the end of the
    file (a write cut mid-character by SIGKILL or a power cut)
    must never make the whole inbox unreadable. Callers decode
    each line separately with decode_inbox_line()."""
    try:
        with open(path, "rb") as f:
            return [line.rstrip(b"\n") for line in f]
    except OSError:
        return []


def decode_inbox_line(raw):
    """Decode one inbox line, tolerating bad bytes: undecodable
    bytes become U+FFFD, so one corrupt line can never break a
    whole scan — it is skipped by the JSON parse instead."""
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    return raw


def redact(text, secrets):
    """Replace every non-empty secret in text with ***. Used so a
    bot token (or its surrogate) can never leak into a log line
    through an exception message that embeds the request URL."""
    if not isinstance(text, str):
        text = str(text)
    for secret in secrets:
        if secret:
            text = text.replace(secret, "***")
    return text


def sanitize_filename(name, default="file"):
    """Turn an untrusted file name into a safe bare file name:
    strip directories, replace unsafe characters, drop leading
    dots, cap the length. Never returns an empty string or a
    name that can escape its directory."""
    base = os.path.basename(str(name or "")).strip()
    base = re.sub(r"[^A-Za-z0-9._-]+", "_", base)
    base = base.strip(".")
    if not base or base in (".", ".."):
        return default
    if len(base) > 100:
        stem, dot, ext = base.rpartition(".")
        if dot and len(ext) <= 10:
            base = stem[: 100 - len(ext) - 1] + "." + ext
        else:
            base = base[:100]
    return base


def safe_download_path(base_dir, message_id, file_unique_id, original_name):
    """Build a validated download destination under base_dir.

    The file name is generated, never taken from the sender:
    <message_id>_<file_unique_id>_<sanitized original name>.
    The resolved real path must stay under base_dir (symlink and
    traversal safe). Raises ValueError otherwise. Returns the
    absolute destination path.
    """
    base_real = os.path.realpath(base_dir)
    safe_name = sanitize_filename(original_name, default="download")
    parts = [str(message_id)]
    if file_unique_id:
        parts.append(re.sub(r"[^A-Za-z0-9_-]+", "_", str(file_unique_id)))
    parts.append(safe_name)
    filename = "_".join(parts)
    dest = os.path.join(base_real, filename)
    dest_real = os.path.realpath(dest)
    if os.path.commonpath([dest_real, base_real]) != base_real:
        raise ValueError("download destination escapes the download dir")
    return dest_real


def validate_inside(base_dir, path):
    """Resolve path and require it to stay under base_dir.
    Returns the real path. Raises ValueError otherwise. The base
    directory itself counts as inside (with or without a trailing
    slash on either side): realpath normalizes both, and the
    equality case is handled before commonpath so a trailing
    slash can never turn the base into an "escape"."""
    base_real = os.path.realpath(base_dir)
    real = os.path.realpath(path)
    if real == base_real:
        return real
    try:
        common = os.path.commonpath([real, base_real])
    except ValueError:
        raise ValueError(
            "path %r is outside %r" % (path, base_dir)) from None
    if common != base_real:
        raise ValueError("path %r is outside %r" % (path, base_dir))
    return real


def is_image_file(path):
    """True when path is really an image: the extension must be
    an image extension AND the first bytes must match a known
    image signature. Checking the extension alone lets a text
    file renamed to .png through; the magic bytes are the real
    boundary. Returns False for missing or unreadable files."""
    if os.path.splitext(str(path))[1].lower() not in IMAGE_EXTENSIONS:
        return False
    try:
        with open(path, "rb") as f:
            head = f.read(12)
    except OSError:
        return False
    for magic, magic_at_8 in IMAGE_MAGIC:
        if head.startswith(magic):
            if magic_at_8 is None:
                return True
            return head[8:8 + len(magic_at_8)] == magic_at_8
    return False


def escape_multipart_filename(name):
    """Strip CR, LF, quotes, and backslashes from a file name
    before it goes into a multipart Content-Disposition header,
    so a crafted name cannot inject extra headers or parts."""
    clean = re.sub(r'["\r\n\\]', "", str(name))
    clean = clean.strip()
    return clean or "file"


def split_text(text, limit=MAX_MESSAGE_CHARS):
    """Split text into chunks of at most `limit` characters,
    preferring breaks at newlines, then spaces. Returns a list
    of non-empty chunks (a single chunk when the text fits).

    Only the single separator character at the cut is dropped;
    the rest of the leading whitespace is preserved, so a code
    block split across chunks keeps its indentation."""
    if len(text) <= limit:
        return [text] if text else [""]
    chunks = []
    rest = text
    while len(rest) > limit:
        window = rest[:limit]
        cut_nl = window.rfind("\n")
        cut_sp = window.rfind(" ")
        if cut_nl > 0:
            cut = cut_nl
            drop = 1  # the newline itself
        elif cut_sp > 0:
            cut = cut_sp
            drop = 1  # the space itself
        else:
            cut = limit
            drop = 0  # mid-word: drop nothing
        chunks.append(rest[:cut])
        rest = rest[cut + drop:]
        if not rest:
            break
    if rest:
        chunks.append(rest)
    return chunks


MIN_PART_BYTES = 1024 * 1024  # 1 MB: smaller parts are never useful
MAX_SPLIT_PARTS = 200         # and would litter the outbox


def balanced_chunks(items, max_size):
    """Split a sequence into the fewest possible groups of at
    most max_size, with group sizes differing by at most one
    (round-2 review N1): 11 items in groups of at most 10 come
    out as [6, 5], never [10, 1] — a media group needs at
    least 2 items, so a lone remainder must borrow from its
    neighbour instead of standing alone. Returns a list of
    lists; an empty input returns []."""
    items = list(items)
    if not items:
        return []
    if not isinstance(max_size, int) or isinstance(max_size, bool) \
            or max_size < 2:
        raise ValueError("balanced_chunks refused: max_size must "
                         "be an int >= 2")
    count = -(-len(items) // max_size)  # number of groups
    base, extra = divmod(len(items), count)
    groups = []
    index = 0
    for group_index in range(count):
        size = base + (1 if group_index < extra else 0)
        groups.append(items[index:index + size])
        index += size
    return groups


def _balanced_index_groups(count, group_count):
    """Indices 0..count-1 split sequentially into group_count
    groups whose sizes differ by at most one."""
    base, extra = divmod(count, group_count)
    groups = []
    index = 0
    for group_index in range(group_count):
        size = base + (1 if group_index < extra else 0)
        groups.append(list(range(index, index + size)))
        index += size
    return groups


def album_group_plan(sizes, max_items, max_bytes):
    """Plan media groups for items of the given byte sizes:
    a list of index lists, every group holding 2..max_items
    items AND at most max_bytes in total (round-3 review
    BL-1 — grouping by count alone let a group of ten 50 MB
    parts sail past the per-group cap, and grouping by bytes
    alone could strand a singleton, which Telegram refuses).

    Strategy: the fewest groups the item cap allows, grown
    one group at a time (balanced sequential distribution)
    until every group also fits the byte cap; for skewed
    sizes a greedy byte packing with singleton repair is the
    fallback. Raises ValueError when no valid grouping
    exists (one item over the byte cap, or sizes that cannot
    be packed without a singleton, e.g. three 50 MB files
    under a 100 MB cap) — the caller must split the largest
    files smaller; nothing is sent on a guess."""
    sizes = [int(s) for s in sizes]
    if not isinstance(max_items, int) or max_items < 2:
        raise ValueError("album_group_plan refused: max_items "
                         "must be an int >= 2")
    if not isinstance(max_bytes, int) or max_bytes <= 0:
        raise ValueError("album_group_plan refused: max_bytes "
                         "must be a positive int")
    for size in sizes:
        if size > max_bytes:
            raise ValueError(
                "album_group_plan refused: one item of %d bytes "
                "exceeds the %d byte group cap; split it first"
                % (size, max_bytes))
    count = len(sizes)
    if count == 0:
        return []
    if count == 1:
        raise ValueError(
            "album_group_plan refused: a media group needs at "
            "least 2 items, got 1")

    def _fits(groups):
        return all(
            sum(sizes[i] for i in group) <= max_bytes
            for group in groups)

    min_groups = -(-count // max_items)
    max_groups = count // 2
    for group_count in range(min_groups, max_groups + 1):
        groups = _balanced_index_groups(count, group_count)
        if _fits(groups):
            return groups
    # Greedy byte packing for skewed sizes, then repair any
    # singleton group (merge into a neighbour, or borrow a
    # neighbour's edge item) — a lone item is not a group.
    groups = []
    current = []
    current_bytes = 0
    for index, size in enumerate(sizes):
        if current and (len(current) >= max_items
                        or current_bytes + size > max_bytes):
            groups.append(current)
            current = []
            current_bytes = 0
        current.append(index)
        current_bytes += size
    if current:
        groups.append(current)

    def _bytes(group):
        return sum(sizes[i] for i in group)

    changed = True
    while changed:
        changed = False
        for pos, group in enumerate(groups):
            if len(group) != 1 or len(groups) == 1:
                continue
            lone = group[0]
            lone_size = sizes[lone]
            merged = False
            for neighbour in (pos - 1, pos + 1):
                if not 0 <= neighbour < len(groups):
                    continue
                other = groups[neighbour]
                if len(other) < max_items \
                        and _bytes(other) + lone_size <= max_bytes:
                    if neighbour < pos:
                        other.append(lone)
                    else:
                        other.insert(0, lone)
                    del groups[pos]
                    merged = True
                    break
            if merged:
                changed = True
                break
            for neighbour in (pos - 1, pos + 1):
                if not 0 <= neighbour < len(groups):
                    continue
                other = groups[neighbour]
                if len(other) < 3:
                    continue
                moved = other[-1] if neighbour < pos else other[0]
                if sizes[moved] + lone_size > max_bytes:
                    continue
                if neighbour < pos:
                    other.pop()
                    group.insert(0, moved)
                else:
                    other.pop(0)
                    group.append(moved)
                changed = True
                break
    if any(len(group) < 2 for group in groups) \
            or not _fits(groups):
        raise ValueError(
            "album_group_plan refused: these %d files cannot be "
            "packed into media groups of 2-%d items and at "
            "most %d bytes each; split the largest files "
            "smaller" % (count, max_items, max_bytes))
    return groups


def split_file_parts(path, part_bytes, out_dir=None):
    """Split a file into numbered part files and return their
    paths, in order. Parts are named '<name>.part1', '<name>.part2',
    ... next to the source (or in out_dir). Joining the parts in
    order reproduces the source byte for byte. This is the
    bridge-side split for files over Telegram's per-document
    cap: the worker sends the parts as ONE album (send_album)
    instead of one message per part (multi-message audit
    item 1).

    Sanity guards (round-2 review N4): the part size has a
    floor (MIN_PART_BYTES) — a tiny part size would litter the
    outbox with thousands of files; the part count is capped
    (MAX_SPLIT_PARTS); and any part files left over from an
    earlier split of the same source are removed BEFORE the
    new split, so a re-split with fewer parts never leaves
    stale higher-numbered parts behind to be sent by mistake.
    Raises ValueError for a bad part size, an over-cap part
    count, or a missing/non-regular source."""
    if not isinstance(part_bytes, int) or isinstance(part_bytes, bool) \
            or part_bytes <= 0:
        raise ValueError("split_file_parts refused: part size must "
                         "be a positive int")
    if part_bytes < MIN_PART_BYTES:
        raise ValueError(
            "split_file_parts refused: part size %d is below the "
            "%d byte minimum (a smaller size would create an "
            "absurd number of part files)"
            % (part_bytes, MIN_PART_BYTES))
    if not os.path.isfile(path):
        raise ValueError(
            "split_file_parts refused: %r is not a regular file" % path)
    size = os.path.getsize(path)
    part_count = max(1, -(-size // part_bytes))
    if part_count > MAX_SPLIT_PARTS:
        raise ValueError(
            "split_file_parts refused: %d bytes at %d bytes per "
            "part would make %d parts, over the %d part cap; "
            "use a larger part size"
            % (size, part_bytes, part_count, MAX_SPLIT_PARTS))
    out_dir = out_dir or os.path.dirname(os.path.abspath(path))
    os.makedirs(out_dir, exist_ok=True)
    base = os.path.basename(path)
    # Remove stale parts from an earlier split of this source
    # (any '<base>.part<N>' file) before writing the new set.
    prefix = base + ".part"
    for name in os.listdir(out_dir):
        suffix = name[len(prefix):] if name.startswith(prefix) else ""
        if suffix.isdigit():
            try:
                os.unlink(os.path.join(out_dir, name))
            except OSError:
                pass
    parts = []
    index = 0
    with open(path, "rb") as src:
        while True:
            chunk = src.read(part_bytes)
            if not chunk:
                break
            index += 1
            part_path = os.path.join(out_dir, "%s.part%d" % (base, index))
            with open(part_path, "wb") as out:
                out.write(chunk)
            parts.append(part_path)
    if not parts:
        # An empty source still yields one (empty) part, so the
        # caller always has something concrete to send/report.
        part_path = os.path.join(out_dir, "%s.part1" % base)
        open(part_path, "wb").close()
        parts.append(part_path)
    return parts


def parse_retry_after_body(body):
    """Extract Telegram's retry_after seconds from a 429 error
    body (JSON with parameters.retry_after). Returns an int or
    None when the body does not carry one."""
    try:
        data = json.loads(body)
    except (ValueError, TypeError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    params = data.get("parameters") or {}
    value = params.get("retry_after")
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def lock_name(key):
    """Derive a safe lock-file stem from an arbitrary key (a
    hash, so unsanitized input can never shape a path)."""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


class HandledSet:
    """Cached view of handled.txt: the file is re-read only when
    its identity changes, so a keeper polling twice a second
    does not re-read a growing file on every check.

    The cache key is (mtime_ns, size, ino), not mtime alone: on
    filesystems with coarse timestamps two writes can share one
    mtime, and a same-mtime append would otherwise stay
    invisible forever."""

    def __init__(self, path):
        self.path = path
        self._stat = None
        self._keys = set()

    def _current_stat(self):
        try:
            st = os.stat(self.path)
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size, st.st_ino)

    def contains(self, key):
        stat = self._current_stat()
        if stat is None:
            return False
        if stat != self._stat:
            try:
                with open(self.path, encoding="utf-8",
                          errors="replace") as f:
                    self._keys = {line.strip() for line in f if line.strip()}
            except OSError:
                self._keys = set()
            self._stat = stat
        return key in self._keys


def acquire_singleton(lock_dir, key):
    """Hold a non-blocking flock on a lock file under lock_dir,
    named by a hash of key. Returns the open file object holding
    the lock, or None when another instance already holds it.
    The caller must keep the returned object alive for as long
    as the singleton must be held. No /tmp pidfiles: the lock
    lives under the runtime dir and cannot be symlinked away."""
    import fcntl

    os.makedirs(lock_dir, exist_ok=True)
    path = os.path.join(lock_dir, "lock-" + lock_name(key))
    f = open(path, "a", encoding="utf-8")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        f.close()
        return None
    f.write(str(os.getpid()))
    f.flush()
    return f


def cleanup_stale_locks(lock_dir, max_age_secs=LOCK_STALE_SECS):
    """Remove orphaned lock files: a lock file is stale when it
    is older than max_age_secs AND no process holds its flock
    (verified by taking the lock ourselves first, so a live
    keeper's lock is never removed). Returns the number of files
    removed. Best-effort: any error is ignored."""
    import fcntl

    removed = 0
    try:
        names = os.listdir(lock_dir)
    except OSError:
        return 0
    now = time.time()
    for name in names:
        if not name.startswith("lock-"):
            continue
        path = os.path.join(lock_dir, name)
        try:
            if now - os.path.getmtime(path) < max_age_secs:
                continue
        except OSError:
            continue
        try:
            with open(path, "a", encoding="utf-8") as f:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                # We hold the lock: nobody else is using it.
        except (BlockingIOError, OSError):
            continue
        try:
            os.unlink(path)
            removed += 1
        except OSError:
            pass
    return removed


def append_handled(handled_path, key):
    """Append one handled key to handled.txt under an exclusive
    flock, skipping duplicates. Every writer of handled.txt —
    the agent (via `telegram.py mark_handled`) and the poller's
    prune — must go through this lock, or a prune's os.replace
    can lose a concurrent append. Returns True when the key was
    newly added, False when it was already present."""
    import fcntl

    key = str(key).strip()
    if not key or "\n" in key:
        raise ValueError("invalid handled key")
    directory = os.path.dirname(os.path.abspath(handled_path))
    os.makedirs(directory, exist_ok=True)
    lock_path = handled_path + ".lock"
    lock_file = open(lock_path, "a", encoding="utf-8")
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        try:
            with open(handled_path, encoding="utf-8",
                      errors="replace") as f:
                existing = {line.strip() for line in f if line.strip()}
        except OSError:
            existing = set()
        if key in existing:
            return False
        with open(handled_path, "a", encoding="utf-8") as f:
            f.write(key + "\n")
            f.flush()
            os.fsync(f.fileno())
        return True
    finally:
        lock_file.close()


def load_acks(ack_path):
    """Read the ack file into {key: latest_epoch}. Lines are
    '<key> <epoch>'; malformed lines are ignored and bad bytes
    are replaced, so a corrupt ack file can only lose acks (the
    message is then redelivered), never crash the scan."""
    acks = {}
    try:
        with open(ack_path, encoding="utf-8", errors="replace") as f:
            for line in f:
                parts = line.split()
                if len(parts) != 2:
                    continue
                key, raw_ts = parts
                try:
                    ts = float(raw_ts)
                except ValueError:
                    continue
                if ts >= 0 and ts > acks.get(key, -1):
                    acks[key] = ts
    except OSError:
        return {}
    return acks


def append_ack(ack_path, key, now=None):
    """Record an in-progress ack for one handled key. The agent
    acks a message when it STARTS work; while the ack is fresh
    (ACK_TTL_SECS) the scan postpones redelivery, so a long task
    is not duplicated by the 10-minute retry. The file keeps the
    latest ack per key (bounded), rewritten atomically under the
    same flock discipline as handled.txt. Returns True."""
    import fcntl

    key = str(key).strip()
    if not key or any(ch.isspace() for ch in key):
        raise ValueError("invalid ack key")
    ts = time.time() if now is None else float(now)
    directory = os.path.dirname(os.path.abspath(ack_path))
    os.makedirs(directory, exist_ok=True)
    lock_file = open(ack_path + ".lock", "a", encoding="utf-8")
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        acks = load_acks(ack_path)
        acks[key] = ts
        # Bound the file: keep the 1000 most recent acks.
        items = sorted(acks.items(), key=lambda kv: kv[1])[-1000:]
        tmp_path = ack_path + ".tmp.%d" % os.getpid()
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                for k, v in items:
                    f.write("%s %.3f\n" % (k, v))
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, ack_path)
        except BaseException:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
        return True
    finally:
        lock_file.close()
