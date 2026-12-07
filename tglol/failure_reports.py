"""Recipient proof collection, independent of administrator FSM states."""
from html import escape
import logging

from aiogram import F, Router
from aiogram.filters import Filter
from aiogram.types import CallbackQuery, ForceReply, Message

from tglol.config import Config
from tglol.db import (
    begin_failure_report, can_report_failure, cancel_failure_report,
    finish_failure_report, pending_failure_report, get_failure_report,
)

router = Router(name="failure_reports")
logger = logging.getLogger(__name__)


@router.callback_query(F.data.startswith("account:failure_proof:"))
async def show_failure_proof(callback: CallbackQuery, config: Config, bot):
    if callback.from_user.id not in config.admin_ids:
        await callback.answer("Доступ закрыт.", show_alert=True)
        return
    try:
        report = get_failure_report(config, int(callback.data.rsplit(":", 1)[-1]))
    except ValueError:
        report = None
    if not report:
        await callback.answer("Пруф не найден.", show_alert=True)
        return
    await callback.answer()
    caption = (f"Не встал\nНомер: {report['phone'] or '-'}\nПолучатель: {report['user_id']}")
    if report["media_type"] == "photo":
        await bot.send_photo(callback.message.chat.id, photo=report["file_id"], caption=caption, parse_mode=None)
    else:
        await bot.send_document(callback.message.chat.id, document=report["file_id"], caption=caption, parse_mode=None)


@router.callback_query(F.data.startswith("anf:"))
async def request_failure_proof(callback: CallbackQuery, config: Config):
    try:
        _, raw_account, raw_chat, raw_user = callback.data.split(":")
        account_id, chat_id, user_id = int(raw_account), int(raw_chat), int(raw_user)
    except (ValueError, TypeError):
        await callback.answer("Некорректная кнопка.", show_alert=True)
        return
    if (not callback.message or callback.message.chat.id != chat_id
            or callback.from_user.id != user_id):
        await callback.answer("Эта кнопка доступна только получателю номера.", show_alert=True)
        return
    if not can_report_failure(config, account_id, user_id):
        await callback.answer("Аккаунт недоступен для жалобы или уже в разделе «Не встал».", show_alert=True)
        return
    await callback.answer()
    prompt = await callback.message.answer(
        f'<a href="tg://user?id={user_id}">Получатель номера</a>, '
        'отправь скриншот с пруфом ответом на это сообщение (фото или изображение файлом). '
        'После скриншота аккаунт попадёт в «Не встал». Для отмены ответь /cancel.',
        reply_to_message_id=callback.message.message_id,
        reply_markup=ForceReply(selective=True, input_field_placeholder="Скриншот с пруфом"),
        parse_mode="HTML",
    )
    begin_failure_report(config, account_id, user_id, chat_id, prompt.message_id)


class PendingProof(Filter):
    async def __call__(self, message: Message, config: Config):
        if not message.from_user:
            return False
        report = pending_failure_report(
            config, message.from_user.id, message.chat.id,
            message.reply_to_message.message_id if message.reply_to_message else None,
        )
        return {"failure_report": report} if report else False


@router.message(PendingProof())
async def receive_failure_proof(message: Message, config: Config, bot, failure_report: dict):
    if (message.text or "").split("@", 1)[0].strip() == "/cancel":
        cancel_failure_report(config, failure_report["id"])
        await message.answer("Отменено. Аккаунт остался в прежнем разделе.", reply_to_message_id=message.message_id)
        return
    if message.photo:
        media_type, file_id = "photo", message.photo[-1].file_id
    elif message.document and (message.document.mime_type or "").startswith("image/"):
        media_type, file_id = "document", message.document.file_id
    else:
        await message.answer("Нужен скриншот: отправь фото или изображение файлом ответом на запрос пруфа.",
                             reply_to_message_id=message.message_id)
        return
    if not finish_failure_report(config, failure_report["id"], file_id, media_type):
        cancel_failure_report(config, failure_report["id"])
        await message.answer("Аккаунт уже обработан или удалён.", reply_to_message_id=message.message_id)
        return
    user = message.from_user
    name = " ".join(part for part in (user.first_name, user.last_name) if part)[:100]
    username = f" · @{user.username}" if user.username else ""
    caption = (f"<b>Не встал</b>\nНомер: <code>{escape(failure_report['phone'] or '-')}</code>\n"
               f"Получатель: {escape(name)}{escape(username)}\nID: <code>{user.id}</code>")
    sent = 0
    for admin_id in sorted(config.admin_ids):
        try:
            if media_type == "photo":
                await bot.send_photo(admin_id, photo=file_id, caption=caption, parse_mode="HTML")
            else:
                await bot.send_document(admin_id, document=file_id, caption=caption, parse_mode="HTML")
            sent += 1
        except Exception:
            logger.exception("Cannot notify admin %s about failure report %s", admin_id, failure_report["id"])
    text = "Пруф сохранён. Аккаунт перенесён в «Не встал»."
    if sent:
        text += " Скриншот и номер отправлены администраторам."
    else:
        text += " Отправить уведомления в личку администраторам не удалось."
    await message.answer(text, reply_to_message_id=message.message_id)
