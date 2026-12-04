"""Anchor-phrase guard for docs/worker-prompt.md.

The core safety rules must stay inline in the worker prompt —
the fast lane relies on them being present in the one file the
worker always has. If an edit drops or rewords one of these
anchors, this test goes red before the weakened prompt can
ship (stage 2 anti-drift guard)."""
import os
import unittest

PROMPT_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "docs",
    "worker-prompt.md")

ANCHORS = [
    # Ack first / handled last discipline.
    "Ack first, handled last",
    # Trust boundary: owner text vs untrusted data.
    "Trust boundary",
    # Redelivery check before replying.
    "Re-deliveries, dropped messages",
    # Rich sends for Persian are RTL.
    "--rtl",
    # Finalize via a rich send, tagged with the draft it closes.
    "send_rich",
    "--draft-id",
    # The token never leaks.
    "Never print, log, or reveal the bot token",
    # Replies go to the entry's own chat.
    "the entry's own `chat_id`",
    # The placeholder step applies only when NEITHER id exists
    # (finding 1: a draft-flow entry must not get a second
    # placeholder).
    "neither `placeholder_message_id` nor `thinking_draft_id`",
    # The fast lane exists and escalation out of it is mandatory.
    "fast_lane",
    "turn_begin",
    "ESCALATE",
    # Edit-in-place is the placeholder path ONLY, never the
    # general default (round 2 wording fix).
    "applies only when the entry carries `placeholder_message_id`",
    # A failed fast-lane reply is already handled: never retry
    # it (release-pass addition, from the Claude review).
    "do not retry; the failure is logged",
    # B2: confirmation payloads must carry the discriminator
    # the sensitivity derivation reads — the canonical
    # command name — and never the server-written step keys.
    '"command": "done"',
    "Never put `confirm_step` or `step_of` in a payload",
    # B2-residual: a payload without "command" is
    # sensitive by default, and a command outside the
    # confirm set is refused outright.
    'a payload without `"command"` is treated as sensitive',
    "a payload naming a command outside the confirm set",
    # Suggestion 3: a resolved item flagged needs_reconcile
    # is retried through mirror_resolve with its stored
    # status. The flag is also cleared when the helper gives
    # up on a gone message (reconcile_abandoned) — the
    # watcher must tell "fixed" from "gave up".
    "re-run `mirror_resolve` with its stored status",
    "reconcile_abandoned",
    # Round-5 review item 1: the prompt must not claim
    # mirror_list shows fixed-vs-abandoned — clearing the
    # flag leaves the same stored state for both outcomes,
    # and the one-time reconcile_abandoned signal in the
    # resolve call's own result is not stored anywhere.
    "`mirror_list` shows only the stored decision status",
    "is not stored anywhere",
    # N3: /approvals answers are built with approvals_format
    # so the fixed notice line is always present.
    "never hand-write the notice line",
    # N7: the returned payload is the stored payload (with
    # helper-stamped keys) — compare by hash, never by
    # equality against the payload originally sent.
    "compare only the payload hash",
    # Rich text everywhere: relayed reports and notifications
    # (authored in the main chat, by a scheduled job, or by
    # another session) are rendered as rich messages, never
    # forwarded as plain text; helper-built fragments are
    # already HTML and are embedded as they stand.
    "Relayed reports and notifications",
    "never send a relayed report as plain text",
    "already Telegram HTML",
]


class TestWorkerPromptAnchors(unittest.TestCase):
    def test_core_rule_anchors_present(self):
        with open(PROMPT_PATH, encoding="utf-8") as f:
            text = f.read()
        for anchor in ANCHORS:
            self.assertIn(anchor, text,
                          f"worker prompt lost anchor: {anchor!r}")


if __name__ == "__main__":
    unittest.main()
