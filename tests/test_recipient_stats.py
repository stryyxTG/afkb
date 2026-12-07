import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from datetime import datetime, timezone
from aiogram.types import CallbackQuery, Chat, Message, User

import test_workers
from tglol.db import (
    connect, get_account, get_worker, init_db, list_worker_deliveries,
    record_worker_request, record_worker_delivery, clear_worker_activity,
    revoke_worker_access, save_worker,
    set_account_stage,
)
from tglol.worker_admin import (
    recipients_listing, recipient_numbers_listing, stats_command, router,
)


class RecipientStatsTests(unittest.IsolatedAsyncioTestCase):
    setUp = test_workers.AccountClaimTests.setUp
    tearDown = test_workers.AccountClaimTests.tearDown
    add_account = test_workers.AccountClaimTests.add_account

    def deliver(self, uid=2, phone="12345678901", username="member"):
        request = record_worker_request(self.config, uid, 1, first_name="Name", username=username)
        account = get_account(self.config, self.add_account(phone))
        record_worker_delivery(self.config, request, account)
        set_account_stage(self.config, account.id, "issued")
        return request, account

    def test_nonworker_delivery_survives_restart_with_workers_disabled(self):
        self.config = replace(self.config, workers_enabled=False)
        self.deliver()
        init_db(self.config)
        self.assertIsNone(get_worker(self.config, 2))
        text, markup = recipients_listing(self.config)
        self.assertIn("@member", text)
        self.assertIn("<code>2</code>", text)
        self.assertIn("stats:phones:2:0:0", str(markup))
        text, _ = recipient_numbers_listing(self.config, 2)
        self.assertEqual(text.split("\n\n")[1], "12345678901")

    def test_retry_is_not_another_account_and_identity_can_lose_username(self):
        request, account = self.deliver()
        record_worker_delivery(self.config, request, account)
        request = record_worker_request(self.config, 2, 1, first_name="New <name>", username=None)
        record_worker_delivery(self.config, request, account)
        text, _ = recipients_listing(self.config)
        self.assertIn("Аккаунтов: 1", text)
        self.assertIn("New &lt;name&gt;", text)
        self.assertNotIn("@member", text)
        numbers, _ = recipient_numbers_listing(self.config, 2)
        self.assertEqual(numbers.count(account.phone), 1)

    def test_no_code_and_reset_do_not_create_phantom_deliveries(self):
        pending = record_worker_request(self.config, 2, 15, first_name="Name")
        text, _ = recipients_listing(self.config)
        self.assertIn("Получателей: 0", text)
        _, account = self.deliver(uid=3)
        clear_worker_activity(self.config)
        record_worker_delivery(self.config, pending, account)
        self.assertEqual(list_worker_deliveries(self.config), [])
        text, _ = recipient_numbers_listing(self.config, 3, 99)
        self.assertIn("Страница 1/1", text)

    def test_revoke_preserves_legacy_identity_and_deliveries(self):
        save_worker(self.config, user_id=2, first_name="Legacy", last_name=None,
                    username="legacy", remaining_limit=0, created_by=1)
        request = record_worker_request(self.config, 2, 1)
        record_worker_delivery(self.config, request, get_account(self.config, self.add_account("12345")))
        with connect(self.config) as connection:
            connection.execute("UPDATE accounts SET account_stage = 'issued'")
        revoke_worker_access(self.config, 2)
        self.assertIsNone(get_worker(self.config, 2))
        text, _ = recipients_listing(self.config)
        self.assertIn("@legacy", text)

    def test_phone_pages_fit_message_and_cover_each_phone_once(self):
        request = record_worker_request(self.config, 2, 400, first_name="Name")
        phones = [f"1234567{i:08d}" for i in range(400)]
        with connect(self.config) as connection:
            connection.executemany(
                "INSERT INTO accounts (id, session_path, json_source, source_type, account_stage, status, created_at, updated_at) "
                "VALUES (?, 'test.session', 'test', 'test', 'issued', 'active', '', '')",
                [(i,) for i in range(400)],
            )
            connection.executemany(
                "INSERT INTO worker_deliveries (activity_id, worker_id, account_id, phone) VALUES (?, 2, ?, ?)",
                [(request, i, phone) for i, phone in enumerate(phones)],
            )
        all_phones = []
        for page in range(3):
            text, markup = recipient_numbers_listing(self.config, 2, page, 3)
            self.assertLess(len(text.encode("utf-16-le")) // 2, 4096)
            all_phones.extend(text.split("\n\n")[1].splitlines())
            self.assertIn("workers:stats:3", str(markup))
        self.assertEqual(all_phones, phones)
        text, _ = recipient_numbers_listing(self.config, 2, 999)
        self.assertIn("Страница 3/3", text)

    def test_recipients_pagination(self):
        for uid in range(2, 9):
            self.deliver(uid, str(uid))
        first, markup = recipients_listing(self.config)
        second, _ = recipients_listing(self.config, 1)
        self.assertIn("Страница 1/2", first)
        self.assertIn("workers:stats:1", str(markup))
        self.assertIn("Страница 2/2", second)

    async def test_stats_command_sends_inline_summary(self):
        self.deliver()
        message = SimpleNamespace(answer=AsyncMock())
        await stats_command(message, SimpleNamespace(clear=AsyncMock()), self.config)
        self.assertIn("reply_markup", message.answer.await_args.kwargs)

    async def test_phone_callback_is_admin_only(self):
        self.deliver()
        message = Message(message_id=1, date=datetime.now(timezone.utc), chat=Chat(id=1, type="private"))
        event = CallbackQuery(id="test", chat_instance="test", message=message,
                              from_user=User(id=2, is_bot=False, first_name="Member"),
                              data="stats:phones:2:0:0")
        with patch.object(Message, "edit_text", new=AsyncMock()) as edit, patch.object(
            CallbackQuery, "answer", new=AsyncMock()
        ):
            await router.propagate_event("callback_query", event, config=self.config)
            edit.assert_not_awaited()
            admin = event.model_copy(update={"from_user": User(id=1, is_bot=False, first_name="Admin")})
            await router.propagate_event("callback_query", admin, config=self.config)
            edit.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
