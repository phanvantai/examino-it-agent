#!/usr/bin/env python3
"""Unit tests for the verification gate (Tai, 2026-12-26).

An API success response is not proof: invite ops re-read the member
list and check email delivery before the group is told anything.
Run: python3 brain/test_verify.py
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import actions  # noqa: E402
import classify  # noqa: E402
import messaging  # noqa: E402


class FakeClient(actions.ExaminoClient):
    def __init__(self, members, settings=None):
        self._members = members
        self._settings = settings or {}

    def list_members(self):
        return self._members

    def _call(self, method, path, payload=None, form=None):
        if path == "/api/notifications/channels/email/settings":
            return 200, self._settings
        raise AssertionError(f"unexpected call {method} {path}")


MEMBER = {
    "id": "m1", "name": "Bùi Quyết Thắng",
    "email": "thang@example.com", "accountType": "STAFF",
    "status": "INVITED", "assignedStaffRoles": ["MANAGER"],
}


class VerifyInviteTest(unittest.TestCase):
    def test_member_present_with_roles(self):
        client = FakeClient([MEMBER])
        found, checks = client.verify_invite(
            "m1", "thang@example.com", "STAFF", roles=["MANAGER"])
        self.assertIsNotNone(found)
        self.assertTrue(all(checks.values()))

    def test_member_missing(self):
        client = FakeClient([])
        found, checks = client.verify_invite(
            "m1", "thang@example.com", "STAFF", roles=["MANAGER"])
        self.assertIsNone(found)
        self.assertFalse(checks["member"])

    def test_wrong_roles_detected(self):
        client = FakeClient([MEMBER])
        _, checks = client.verify_invite(
            "m1", "thang@example.com", "STAFF", roles=["TEACHER"])
        self.assertFalse(checks["roles"])

    def test_email_mismatch_detected(self):
        client = FakeClient([MEMBER])
        _, checks = client.verify_invite(
            "m1", "other@example.com", "STAFF", roles=["MANAGER"])
        self.assertFalse(checks["email"])


class EmailConfiguredTest(unittest.TestCase):
    def test_configured(self):
        client = FakeClient([], {
            "enabled": True, "host": "smtp.example.com",
            "fromEmail": "noreply@example.com",
            "passwordConfigured": True,
        })
        self.assertTrue(client.email_configured()["configured"])

    def test_disabled_is_not_configured(self):
        client = FakeClient([], {
            "enabled": False, "host": "smtp.example.com",
            "fromEmail": "noreply@example.com",
            "passwordConfigured": True,
        })
        self.assertFalse(client.email_configured()["configured"])


class ResultMessageTest(unittest.TestCase):
    PENDING = {"op": "invite_staff",
               "params": {"name": "Bùi Quyết Thắng",
                          "email": "thang@example.com"}}

    def test_delivered_claims_email_sent(self):
        msg = classify.action_result_message(
            self.PENDING, {"ok": True, "delivery": "sent"})
        self.assertIn("đã gửi email kích hoạt", msg)

    def test_undelivered_never_claims_sent(self):
        for delivery in ("skipped", "failed", None):
            msg = classify.action_result_message(
                self.PENDING, {"ok": True, "delivery": delivery})
            self.assertIn("chưa gửi đi được", msg)
            self.assertNotIn("đã gửi email kích hoạt", msg)

    def test_email_not_configured_failure(self):
        msg = classify.action_result_message(
            {"op": "reset_password", "params": {"name": "X"}},
            {"ok": False, "emailConfigured": False})
        self.assertIn("chưa được cấu hình", msg)

    def test_shared_mailbox_heuristic(self):
        self.assertTrue(classify.looks_like_shared_email(
            "ngoaingubluesky@gmail.com", "Bùi Quyết Thắng",
            "BlueSky Language Centre"))
        self.assertFalse(classify.looks_like_shared_email(
            "thang.bui@gmail.com", "Bùi Quyết Thắng",
            "BlueSky Language Centre"))


class SplitMessageTest(unittest.TestCase):
    def test_three_paragraphs_become_three_messages(self):
        text = "Đoạn một ngắn.\n\nĐoạn hai cũng ngắn.\n\nĐoạn ba."
        self.assertEqual(len(messaging.split_message(text)), 3)

    def test_short_message_stays_one(self):
        self.assertEqual(
            messaging.split_message("Dạ em đã nhận được thông tin ạ."),
            ["Dạ em đã nhận được thông tin ạ."])

    def test_long_paragraph_splits_under_limit(self):
        text = " ".join(["Câu này khá dài để kiểm tra việc tách tin."] * 20)
        chunks = messaging.split_message(text)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(
            len(c) <= messaging.MAX_MESSAGE_CHARS for c in chunks))

    def test_quote_only_on_first_entry(self):
        entries = messaging.outbox_entries(
            "g1", "Một.\n\nHai.", {"cliMsgId": "1"})
        self.assertEqual(len(entries), 2)
        self.assertIn("quoteData", entries[0])
        self.assertNotIn("quoteData", entries[1])


class PendingCancelTest(unittest.TestCase):
    def _pending(self):
        return [{
            "id": "1798264673768", "groupId": "g1", "center": "bluesky",
            "senderId": "s1", "senderName": "Quyết Thắng",
            "op": "invite_staff",
            "params": {"name": "Quyết Thắng",
                       "email": "thang1987bluesky@gmail.com"},
        }]

    def test_natural_decline_cancels_pending(self):
        message = {
            "content": "anh cảm ơn. tạm thời anh dùng mail trung tâm nhé. "
                       "anh đã có mk rồi nhé",
            "groupId": "g1", "senderId": "s1",
            "rawData": {"cliMsgId": "1798264986953", "msgId": "8641"},
        }
        remaining, outbox, logs, events, pending = \
            classify.process_confirmations(None, [message], self._pending())
        self.assertEqual(pending, [])
        # Heart reaction queued instead of silence or a text reply.
        self.assertEqual(len(outbox), 1)
        self.assertEqual(outbox[0]["action"], "react")
        self.assertEqual(outbox[0]["icon"], "/-heart")
        self.assertEqual(logs[0]["status"], "cancelled_decline")

    def test_decline_from_other_sender_keeps_pending(self):
        message = {
            "content": "không cần nữa đâu em",
            "groupId": "g1", "senderId": "someone-else",
            "rawData": {"cliMsgId": "1"},
        }
        _, _, _, _, pending = classify.process_confirmations(
            None, [message], self._pending())
        self.assertEqual(len(pending), 1)

    def test_flash_cancel_pending_flag(self):
        target = {"groupId": "g1", "senderId": "s1",
                  "rawData": {"cliMsgId": "9"}}
        decision = {"cliMsgId": "9", "type": "other", "action": "silent",
                    "cancelPending": True, "summary": "đổi ý"}
        *_, pending, cancel_logs = classify.apply_decisions(
            [decision], [target], set(), {}, self._pending())
        self.assertEqual(pending, [])
        self.assertEqual(cancel_logs[0]["status"], "cancelled_decline")

    def test_expired_pending_swept(self):
        import time as _time
        old = self._pending()
        kept, rows = classify.sweep_expired_pending(
            old, now=_time.time() + 48 * 3600)
        self.assertEqual(kept, [])
        self.assertEqual(rows[0]["status"], "expired")
        kept, rows = classify.sweep_expired_pending(
            self._pending(), now=1798264673 + 3600)
        self.assertEqual(len(kept), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
