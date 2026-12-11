import asyncio
import contextlib
import logging
import os
from pathlib import Path

from telegram import BotCommand, Update
from telegram.error import TelegramError
from telegram.ext import Application, CallbackQueryHandler, MessageHandler, filters

from bot import LoStudy
from storage import Store
from transport import deliver_notices


def main():
    token = os.environ.get("BOT_TOKEN", "").strip()
    owner = os.environ.get("OWNER_ID", "").strip()
    if not token or not owner.isascii() or not owner.isdecimal() or len(owner) > 16:
        raise SystemExit("Укажите BOT_TOKEN от BotFather и числовой Telegram ID в OWNER_ID.")
    default_dir = Path("/app/data") if Path("/app/data").is_dir() else Path(__file__).parent / "data"
    database = Path(os.environ.get("DB_PATH") or default_dir / "lo-study.sqlite3")
    store = Store(database, int(owner))
    bot = LoStudy(store)

    async def startup(app):
        await app.bot.delete_webhook(drop_pending_updates=False)
        await app.bot.set_my_name("Lo Study")
        await app.bot.set_my_description("Учебные консультации и помощь с оформлением. Выберите услугу, "
                                         "оставьте заявку и обсудите условия с исполнителем прямо в боте.")
        await app.bot.set_my_commands([
            BotCommand("start", "Главное меню"),
            BotCommand("order", "Оставить заявку"),
            BotCommand("orders", "Мои заказы"),
            BotCommand("manager", "Написать менеджеру"),
            BotCommand("cancel", "Закрыть текущий режим"),
            BotCommand("id", "Мой Telegram ID"),
        ])
        app.bot_data["notifier"] = asyncio.create_task(deliver_notices(app.bot, store))
        logging.info("Lo Study запущен, БД: %s", database)

    async def stop(app):
        notifier = app.bot_data.get("notifier")
        if notifier:
            notifier.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await notifier

    async def on_error(update, context):
        logging.error("Ошибка обработки Telegram: %s", type(context.error).__name__)
        if isinstance(update, Update) and update.effective_chat:
            with contextlib.suppress(TelegramError):
                await context.bot.send_message(update.effective_chat.id, "Возникла ошибка. Попробуйте ещё раз или откройте /start.")

    app = (Application.builder().token(token).concurrent_updates(False).post_init(startup)
           .post_stop(stop).build())
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE & ~filters.StatusUpdate.ALL, bot.message))
    app.add_handler(CallbackQueryHandler(bot.callback))
    app.add_error_handler(on_error)
    try:
        app.run_polling(allowed_updates=["message", "callback_query"])
    finally:
        store.db.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    main()
