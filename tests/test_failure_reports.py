from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
from pathlib import Path
import unittest

import test_workers
from tglol.db import (
    begin_failure_report, can_report_failure, finish_failure_report, get_account,
    get_failure_report, init_db, pending_failure_report, record_worker_delivery,
    record_worker_request, set_account_stage, claim_accounts_for_worker,
    count_accounts_by_stage, list_worker_deliveries,
    record_failure_recipient, clear_worker_activity,
    delete_account_row,
)
from tglol.failure_reports import PendingProof, request_failure_proof, receive_failure_proof, show_failure_proof
from tglol.handlers import _clean_issueable_accounts, _origin_stage
from tglol.keyboards import common_storage_sections_menu, accounts_page_keyboard
from tglol.worker_admin import recipients_listing, recipient_numbers_listing, delivery_report_text


class FailureReportTests(unittest.IsolatedAsyncioTestCase):
    setUp = test_workers.AccountClaimTests.setUp
    tearDown = test_workers.AccountClaimTests.tearDown
    add_account = test_workers.AccountClaimTests.add_account

    def delivered(self, phone="12345678901"):
        account_id = self.add_account(phone)
        account = get_account(self.config, account_id)
        Path(account.session_path).write_bytes(b"session")
        request = record_worker_request(self.config, 2, 1, first_name="Member", username="member")
        record_worker_delivery(self.config, request, account)
        set_account_stage(self.config, account_id, "issued")
        return account_id

    def message(self, user_id=2, reply_id=50, photo=True):
        return SimpleNamespace(
            from_user=SimpleNamespace(id=user_id, first_name="Member", last_name=None, username="member"),
            chat=SimpleNamespace(id=-100123), message_id=60, text=None,
            photo=[SimpleNamespace(file_id="small"), SimpleNamespace(file_id="proof")] if photo else None,
            document=None, answer=AsyncMock(),
            reply_to_message=SimpleNamespace(message_id=reply_id) if reply_id else None,
        )

    def bot(self):
        return SimpleNamespace(send_photo=AsyncMock(), send_document=AsyncMock())

    async def test_button_requests_proof_and_does_not_move_account_yet(self):
        account_id = self.delivered()
        message = self.message()
        message.answer.return_value = SimpleNamespace(message_id=50)
        callback = SimpleNamespace(data=f"anf:{account_id}:-100123:2", from_user=message.from_user,
                                   message=message, answer=AsyncMock())
        await request_failure_proof(callback, self.config)
        self.assertIsNotNone(pending_failure_report(self.config, 2, -100123, 50))
        self.assertEqual(get_account(self.config, account_id).account_stage, "issued")
        self.assertTrue(message.answer.await_args.kwargs["reply_markup"].force_reply)

    async def test_other_user_cannot_report_from_button(self):
        account_id = self.delivered()
        message = self.message(user_id=3)
        callback = SimpleNamespace(data=f"anf:{account_id}:-100123:2", from_user=message.from_user,
                                   message=message, answer=AsyncMock())
        await request_failure_proof(callback, self.config)
        message.answer.assert_not_awaited()
        self.assertFalse(can_report_failure(self.config, account_id, 3))

    async def test_proof_moves_session_and_notifies_every_admin(self):
        self.config = replace(self.config, admin_ids=frozenset({1, 4}), workers_enabled=False)
        account_id = self.delivered()
        begin_failure_report(self.config, account_id, 2, -100123, 50)
        init_db(self.config)
        message, bot = self.message(), self.bot()
        report = pending_failure_report(self.config, 2, -100123, 50)
        await receive_failure_proof(message, self.config, bot, report)
        self.assertEqual(get_account(self.config, account_id).account_stage, "failed")
        self.assertEqual(bot.send_photo.await_count, 2)
        self.assertEqual({call.args[0] for call in bot.send_photo.await_args_list}, {1, 4})
        caption = bot.send_photo.await_args.kwargs["caption"]
        self.assertIn("12345678901", caption)
        self.assertIn("@member", caption)
        self.assertEqual(bot.send_photo.await_args.kwargs["photo"], "proof")
        self.assertTrue(Path(get_account(self.config, account_id).session_path).exists())
        self.assertEqual(get_failure_report(self.config, account_id)["file_id"], "proof")
        self.assertIsNone(pending_failure_report(self.config, 2, -100123, 50))
        self.assertEqual(len(list_worker_deliveries(self.config)), 1)
        init_db(self.config)
        self.assertEqual(get_account(self.config, account_id).account_stage, "failed")

    async def test_pending_proof_is_bound_to_user_chat_and_prompt(self):
        account_id = self.delivered()
        begin_failure_report(self.config, account_id, 2, -100123, 50)
        self.assertFalse(await PendingProof()(self.message(user_id=3), self.config))
        self.assertFalse(await PendingProof()(self.message(reply_id=51), self.config))
        second = self.delivered("12345678902")
        begin_failure_report(self.config, second, 2, -100123, 51)
        self.assertFalse(await PendingProof()(self.message(reply_id=None), self.config))
        report = await PendingProof()(self.message(reply_id=51), self.config)
        self.assertEqual(report["failure_report"]["account_id"], second)

    async def test_non_image_does_not_move_account(self):
        account_id = self.delivered()
        begin_failure_report(self.config, account_id, 2, -100123, 50)
        message, bot = self.message(photo=False), self.bot()
        await receive_failure_proof(message, self.config, bot, pending_failure_report(self.config, 2, -100123))
        self.assertEqual(get_account(self.config, account_id).account_stage, "issued")
        bot.send_photo.assert_not_awaited()

    async def test_cancel_preserves_account(self):
        account_id = self.delivered()
        begin_failure_report(self.config, account_id, 2, -100123, 50)
        message = self.message(photo=False)
        message.text = "/cancel"
        await receive_failure_proof(message, self.config, self.bot(), pending_failure_report(self.config, 2, -100123))
        self.assertIsNone(pending_failure_report(self.config, 2, -100123))
        self.assertEqual(get_account(self.config, account_id).account_stage, "issued")

    async def test_image_document_is_sent_as_document(self):
        account_id = self.delivered()
        begin_failure_report(self.config, account_id, 2, -100123, 50)
        message, bot = self.message(photo=False), self.bot()
        message.document = SimpleNamespace(mime_type="image/png", file_id="image-doc")
        await receive_failure_proof(message, self.config, bot, pending_failure_report(self.config, 2, -100123))
        bot.send_document.assert_awaited_once()
        self.assertEqual(bot.send_document.await_args.kwargs["document"], "image-doc")

    async def test_blocked_admin_does_not_lose_saved_proof(self):
        account_id = self.delivered()
        begin_failure_report(self.config, account_id, 2, -100123, 50)
        bot = self.bot()
        bot.send_photo.side_effect = RuntimeError("blocked")
        report = pending_failure_report(self.config, 2, -100123)
        await receive_failure_proof(self.message(), self.config, bot, report)
        self.assertIsNotNone(get_failure_report(self.config, account_id))
        self.assertFalse(finish_failure_report(self.config, report["id"], "duplicate", "photo"))
        bot = self.bot()
        callback = SimpleNamespace(from_user=SimpleNamespace(id=1), message=self.message(),
                                   data=f"account:failure_proof:{account_id}", answer=AsyncMock())
        await show_failure_proof(callback, self.config, bot)
        bot.send_photo.assert_awaited_once()

    def test_failed_storage_is_separate_and_cannot_be_reserved_again(self):
        account_id = self.delivered()
        begin_failure_report(self.config, account_id, 2, -100123, 50)
        report = pending_failure_report(self.config, 2, -100123)
        self.assertTrue(finish_failure_report(self.config, report["id"], "proof", "photo"))
        self.assertEqual(_clean_issueable_accounts(self.config), [])
        self.assertEqual(claim_accounts_for_worker(self.config, [account_id], worker_id=None), [])
        duplicate = self.add_account("12345678901")
        self.assertEqual(claim_accounts_for_worker(self.config, [duplicate], worker_id=None), [])
        self.assertEqual(count_accounts_by_stage(self.config, "failed"), 1)
        self.assertEqual(_origin_stage("common_failed"), "failed")
        sections = common_storage_sections_menu(clean_count=0, failed_count=1)
        self.assertIn("Не встал · 1", str(sections))
        page = accounts_page_keyboard([get_account(self.config, account_id)], total=1, page=0,
                                      origin="common_failed", ref_id=0)
        self.assertIn("accounts:zip_common:failed:all", str(page))

    def test_stats_reset_does_not_revoke_right_to_report(self):
        account_id = self.delivered()
        record_failure_recipient(self.config, account_id, 2)
        clear_worker_activity(self.config)
        self.assertTrue(can_report_failure(self.config, account_id, 2))
        self.assertFalse(can_report_failure(self.config, account_id, 3))

    def test_failed_account_disappears_from_all_success_reports_but_keeps_audit(self):
        account_id = self.delivered()
        self.assertIn("12345678901", delivery_report_text(self.config))
        begin_failure_report(self.config, account_id, 2, -100123, 50)
        report = pending_failure_report(self.config, 2, -100123)
        finish_failure_report(self.config, report["id"], "proof", "photo")
        self.assertEqual(delivery_report_text(self.config), "")
        self.assertEqual(delivery_report_text(self.config, 2), "")
        self.assertIn("Аккаунтов: 0", recipients_listing(self.config)[0])
        self.assertNotIn("12345678901", recipient_numbers_listing(self.config, 2)[0])
        self.assertEqual(len(list_worker_deliveries(self.config)), 1)
        delete_account_row(self.config, account_id)
        self.assertEqual(delivery_report_text(self.config), "")

    def test_return_to_clean_excludes_old_delivery_from_every_report(self):
        account_id = self.delivered()
        set_account_stage(self.config, account_id, "nereg")
        self.assertEqual(delivery_report_text(self.config), "")
        self.assertIn("Аккаунтов: 0", recipients_listing(self.config)[0])
        self.assertNotIn("12345678901", recipient_numbers_listing(self.config, 2)[0])
        delete_account_row(self.config, account_id)
        self.assertEqual(delivery_report_text(self.config), "")

    def test_success_reports_keep_only_issued_accounts_and_deduplicate_txt(self):
        account_id = self.delivered()
        failed_id = self.delivered("12345678902")
        clean_id = self.delivered("12345678903")
        set_account_stage(self.config, failed_id, "failed")
        set_account_stage(self.config, clean_id, "nereg")
        request = record_worker_request(self.config, 2, 1)
        record_worker_delivery(self.config, request, get_account(self.config, account_id))
        report = delivery_report_text(self.config)
        self.assertEqual(report.count("12345678901"), 1)
        self.assertNotIn("12345678902", report)
        self.assertNotIn("12345678903", report)
        self.assertIn("Аккаунтов: 1", recipients_listing(self.config)[0])


if __name__ == "__main__":
    unittest.main()
