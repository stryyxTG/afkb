import asyncio
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from telethon.errors import SessionPasswordNeededError
from tglol import telegram_service as service


class LoginConnectionTests(unittest.IsolatedAsyncioTestCase):
    def client(self, authorized=False):
        return SimpleNamespace(
            connect=AsyncMock(), disconnect=AsyncMock(),
            is_user_authorized=AsyncMock(return_value=authorized),
            sign_in=AsyncMock(), get_me=AsyncMock(return_value=object()),
            send_code_request=AsyncMock(return_value=SimpleNamespace(
                phone_code_hash="hash", type=object(), next_type=None, timeout=60,
            )),
        )

    async def test_failed_proxy_connect_still_disconnects(self):
        client = self.client()
        client.connect.side_effect = OSError("proxy disconnected")
        with patch.object(service, "client_for", return_value=client) as factory:
            with self.assertRaises(OSError):
                await service.send_code(Path("login.session"), "+123456789", 1, "api", {})
        client.disconnect.assert_awaited_once()
        factory.assert_called_once_with(Path("login.session"), 1, "api", {}, auto_reconnect=True)
        client.send_code_request.assert_not_awaited()

    async def test_retry_after_success_does_not_reuse_code(self):
        client = self.client(authorized=True)
        with patch.object(service, "client_for", return_value=client):
            user = await service.sign_in_code(Path("login.session"), "+123456789", "12345", "hash", 1, "api", {})
        self.assertIs(user, client.get_me.return_value)
        client.sign_in.assert_not_awaited()
        client.disconnect.assert_awaited_once()

    async def test_twofa_still_reaches_caller_and_closes_session(self):
        client = self.client()
        client.sign_in.side_effect = SessionPasswordNeededError(request=None)
        with patch.object(service, "client_for", return_value=client):
            with self.assertRaises(SessionPasswordNeededError):
                await service.sign_in_code(Path("login.session"), "+123456789", "12345", "hash", 1, "api", {})
        client.disconnect.assert_awaited_once()

    async def test_password_login(self):
        client = self.client()
        with patch.object(service, "client_for", return_value=client):
            await service.sign_in_password(Path("login.session"), "password", 1, "api", {})
        client.sign_in.assert_awaited_once_with(password="password")
        client.disconnect.assert_awaited_once()

    async def test_timeout_has_actionable_error(self):
        async def timeout(awaitable, timeout):
            awaitable.close()
            raise asyncio.TimeoutError()

        client = self.client()
        with patch.object(service.asyncio, "wait_for", side_effect=timeout):
            with self.assertRaisesRegex(ConnectionError, "прокси"):
                await service._login_rpc(client.connect())


if __name__ == "__main__":
    unittest.main()
