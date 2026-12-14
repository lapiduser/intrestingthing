import json
import re
import secrets
from contextlib import suppress

from telegram import ReplyKeyboardRemove
from telegram.error import BadRequest, TelegramError

from admin import Admin
from content import INFO
from storage import STATUS, money, parse_hundredths
from transport import NO_PREVIEW, markup, pack, send_payload


CATALOG = "📚 Что делаем"
EXAMPLES = "🖼 Примеры работ"
NEW_ORDER = "✅ Оставить заявку"
CONTACT = "💬 Написать менеджеру"
MY_ORDERS = "📦 Мои заказы"
PANEL = "⚙️ Админка"
BACK = "🏠 Меню"
APPLY = [[(NEW_ORDER, "apply")]]
PAGE_SIZE = 8
MATERIALS = {"document", "photo", "video", "audio", "voice", "animation"}
INFO_ACTIONS = dict(zip(("prices", "how", "faq"), INFO))
LEGACY_BUTTONS = {CATALOG, EXAMPLES, NEW_ORDER, CONTACT, MY_ORDERS, PANEL, BACK, *INFO}
WORK_ACTIONS = {"view", "chat", "attach", "finish", "priced", "decline", "decline_yes"}


def order_summary(order):
    return f"{order['kind']}\nПредмет и тема: {order['topic']}\nСрок: {order['deadline']}"


def page_buttons(action, page, size):
    buttons = []
    if page:
        buttons.append(("‹ Назад", f"{action}:{page-1}"))
    if size > PAGE_SIZE:
        buttons.append(("Дальше ›", f"{action}:{page+1}"))
    return [buttons] if buttons else []


class Session:
    def __init__(self, store, user_id, bot):
        self.store = store
        self.id = user_id
        self.bot = bot
        self.role = store.role(self.id)
        self.state = store.state(self.id)
        self.work = store.active_order(self.id) if self.role != "customer" else None
        self.relocate = False

    def mode(self, mode=None, **data):
        self.store.set_state(self.id, mode, **data)
        self.state = {"mode": mode, **data}

    async def say(self, text, buttons=None, navigation=True, preview=None):
        rows = list(buttons or [])
        if navigation and not self.work:
            label, action = ("‹ Очередь", "queue") if self.role == "manager" else ("‹ Меню", "home")
            if all(callback != action for row in rows for _, callback in row):
                rows.append([(label, action)])
        screen = self.store.one("SELECT panel_id,preview_ids FROM users WHERE id=?", self.id)
        for message_id in json.loads(screen["preview_ids"] or "[]"):
            await self.discard_message(message_id)
        if screen["preview_ids"]:
            self.store.write("UPDATE users SET preview_ids=NULL WHERE id=?", self.id)

        message_id = screen["panel_id"]
        if message_id and self.relocate:
            await self.discard_message(message_id, has_buttons=True)
            message_id = None
        self.relocate = False
        options = {"reply_markup": markup(rows), "link_preview_options": NO_PREVIEW}
        if message_id:
            try:
                await self.bot.edit_message_text(text, chat_id=self.id, message_id=message_id, **options)
            except BadRequest as error:
                reason = str(error).lower()
                if "message is not modified" in reason:
                    pass
                elif any(value in reason for value in ("message to edit not found", "message can't be edited",
                                                       "there is no text in the message to edit")):
                    await self.discard_message(message_id, has_buttons=True)
                    message_id = None
                else:
                    raise
        if not message_id:
            if not screen["panel_id"]:
                legacy = await self.bot.send_message(self.id, "Lo Study", reply_markup=ReplyKeyboardRemove())
                await self.discard_message(legacy.message_id)
            panel = await self.bot.send_message(self.id, text, **options)
            self.store.write("UPDATE users SET panel_id=? WHERE id=?", panel.message_id, self.id)
        if preview:
            item, heading = preview
            ids = await send_payload(self.bot, self.id, item, heading)
            self.store.write("UPDATE users SET preview_ids=? WHERE id=?", json.dumps(ids), self.id)

    async def discard_message(self, message_id, has_buttons=False):
        try:
            await self.bot.delete_message(self.id, message_id)
        except BadRequest:
            if has_buttons:
                with suppress(BadRequest):
                    await self.bot.edit_message_reply_markup(chat_id=self.id, message_id=message_id)

    async def payload(self, item, heading=""):
        await send_payload(self.bot, self.id, item, heading)


class LoStudy:
    def __init__(self, store):
        self.store = store
        self.admin = Admin(store)

    async def message(self, update, context):
        msg = update.effective_message
        user = update.effective_user
        if not user or user.is_bot or msg is None:
            return
        text = msg.text or ""
        command = text.split(maxsplit=1)[0].split("@")[0].lower() if text.startswith("/") else ""
        if self.store.owner == 0:
            await context.bot.send_message(user.id, f"Ваш Telegram ID: {user.id}" if command == "/id"
                                           else "Lo Study настраивается. Узнать свой Telegram ID можно через /id.")
            return
        ref_code = text.split(maxsplit=1)[1].strip() if command == "/start" and len(text.split(maxsplit=1)) == 2 else ""
        self.store.visit(user.id, user.full_name, user.username, ref_code)
        session = Session(self.store, user.id, context.bot)
        session.relocate = command in {"/start", "/admin"}
        if session.work:
            order = session.work
            self.focus(session, order)
            if command or text in LEGACY_BUTTONS:
                await self.workspace(session, order)
            else:
                await self.order_input(session, text, pack(msg))
            return
        if command == "/id":
            await session.say(f"Ваш Telegram ID: {session.id}")
        elif command in {"/start", "/menu", "/cancel"} or text == BACK:
            await self.home(session)
        elif command == "/order" or text == NEW_ORDER:
            await self.start_draft(session)
        elif command == "/manager" or text == CONTACT:
            await self.contact(session)
        elif command == "/orders" or text == MY_ORDERS:
            session.mode()
            await self.order_list(session, "mine", 0)
        elif command == "/admin" or text == PANEL:
            await self.panel(session)
        elif text == CATALOG:
            session.mode()
            await self.catalog(session, 0)
        elif text == EXAMPLES:
            session.mode()
            await self.examples(session, 0)
        elif text in INFO:
            session.mode()
            await session.say(INFO[text], APPLY)
        elif command:
            await session.say("Доступные команды есть в меню. Для выхода из текущего режима используйте /cancel.")
        elif (session.state.get("mode") or "").startswith("admin_"):
            if session.role == "owner":
                await self.admin.input(session, text, pack(msg))
            else:
                session.mode()
        else:
            await self.input(session, text, pack(msg))

    async def callback(self, update, context):
        query = update.callback_query
        if not update.effective_chat or update.effective_chat.type != "private":
            await query.answer()
            return
        if not isinstance(query.data, str):
            await query.answer()
            return
        if self.store.owner == 0:
            await query.answer("Lo Study настраивается.")
            return
        parsed = re.fullmatch(r"([a-z_]+)(?::([0-9]{1,14}))?(?::([a-f0-9]{10}))?", query.data)
        if not parsed:
            await query.answer("Эта кнопка устарела.")
            return
        action, raw_id, key = parsed.groups()
        item = int(raw_id or 0)
        user = query.from_user
        self.store.visit(user.id, user.full_name, user.username)
        session = Session(self.store, user.id, context.bot)
        if session.work:
            if action not in WORK_ACTIONS or item != session.work["id"]:
                await query.answer("Сначала завершите текущий заказ или верните его в очередь.")
                await self.workspace(session, session.work)
                return
            self.focus(session, session.work)
        await query.answer()
        if action == "home":
            await self.home(session)
        elif action in INFO_ACTIONS:
            session.mode()
            await session.say(INFO[INFO_ACTIONS[action]], APPLY)
        elif action.startswith("a_"):
            if session.role != "owner":
                await session.say("Этот раздел доступен владельцу.")
                return
            await self.admin.action(session, action, item)
        elif action == "panel":
            await self.panel(session)
        elif action == "contact":
            await self.contact(session)
        elif action == "cat":
            session.mode()
            await self.catalog(session, item)
        elif action == "service":
            await self.service(session, item)
        elif action == "example_list":
            session.mode()
            await self.examples(session, item)
        elif action == "example":
            await self.example(session, item)
        elif action == "apply":
            service = self.store.one("SELECT title FROM services WHERE id=?", item) if item else None
            if item and not service:
                await session.say("Этой услуги больше нет. Выберите другую.", [[(CATALOG, "cat")]])
                return
            await self.start_draft(session, service["title"] if service else None)
        elif action in {"files", "send", "reset", "discard"}:
            await self.draft_action(session, action, key)
        elif action in {"mine", "queue", "assigned"}:
            session.mode()
            await self.order_list(session, action, item)
        elif action in WORK_ACTIONS | {"take", "confirm", "revise", "withdraw", "withdraw_yes"}:
            await self.order_action(session, action, item, key)
        else:
            await session.say("Эта кнопка устарела. Откройте /start.")

    async def home(self, session, notice=""):
        session.mode()
        if session.role == "manager":
            await self.order_list(session, "queue", 0, notice)
            return
        rows = [
            [("Каталог", "cat"), ("Примеры", "example_list")],
            [("Оставить заявку", "apply"), ("Мои заказы", "mine")],
            [("Цены и сроки", "prices"), ("Как заказать", "how")],
            [("Вопросы", "faq"), ("Написать менеджеру", "contact")],
        ]
        if session.role == "owner":
            rows.append([("Админка", "panel")])
        await session.say(notice or "Lo Study · помощь с учёбой", rows, navigation=False)

    async def panel(self, session):
        if session.role == "customer":
            await session.say("Этот раздел доступен сотрудникам Lo Study.")
            return
        session.mode()
        if session.role == "manager":
            await self.order_list(session, "queue", 0)
            return
        await session.say("Админка Lo Study", [
            [("Очередь", "queue"), ("История", "assigned")],
            [("Статистика", "a_stats"), ("Менеджеры", "a_staff")],
            [("Реферальные ссылки", "a_refs")],
            [("Примеры", "a_examples"), ("Каталог", "a_services")],
        ])

    async def catalog(self, session, page):
        services = self.store.all("SELECT id,title FROM services ORDER BY priority DESC,id LIMIT ? OFFSET ?",
                                  PAGE_SIZE + 1, page * PAGE_SIZE)
        rows = [[(row["title"], f"service:{row['id']}")] for row in services[:PAGE_SIZE]]
        await session.say("Выберите услугу, чтобы посмотреть описание." if services else "На этой странице пока нет услуг.",
                          rows + page_buttons("cat", page, len(services)) + APPLY)

    async def service(self, session, service_id):
        session.mode()
        service = self.store.one("SELECT * FROM services WHERE id=?", service_id)
        if not service:
            await self.catalog(session, 0)
            return
        await session.say(f"{service['title']}\n\n{service['description']}",
                          [[(NEW_ORDER, f"apply:{service_id}")], [("‹ Все услуги", "cat")]])

    async def examples(self, session, page):
        items = self.store.all("SELECT id,title FROM examples ORDER BY id DESC LIMIT ? OFFSET ?",
                               PAGE_SIZE + 1, page * PAGE_SIZE)
        rows = [[(row["title"], f"example:{row['id']}")] for row in items[:PAGE_SIZE]]
        await session.say("Выберите пример работы." if items else "На этой странице пока нет примеров.",
                          rows + page_buttons("example_list", page, len(items)) + APPLY)

    async def example(self, session, item):
        session.mode()
        row = self.store.one("SELECT * FROM examples WHERE id=?", item)
        if row:
            await session.say(row["title"], [[("‹ Все примеры", "example_list")]] + APPLY,
                              preview=(json.loads(row["media"]), ""))
        else:
            await self.examples(session, 0)

    async def start_draft(self, session, kind=None):
        token = secrets.token_hex(5)
        if kind:
            session.mode("draft_topic", kind=kind, files=[], token=token)
            await session.say(f"{kind}\nУкажите предмет и тему задания. Если темы ещё нет, напишите предмет.")
        else:
            session.mode("draft_kind", files=[], token=token)
            await session.say("Какая работа нужна? Напишите название или выберите услугу в каталоге.",
                              [[(CATALOG, "cat")]])

    async def contact(self, session):
        session.mode("contact")
        await session.say("Напишите вопрос для менеджера. После принятия заявки вы сможете продолжить общение в чате заказа.")

    async def draft_action(self, session, action, key):
        state = session.state
        mode = state.get("mode")
        if not key or key != state.get("token") or mode not in {"draft_files", "draft_review"}:
            await session.say("Эта кнопка относится к предыдущей заявке.")
            return
        if action == "discard":
            await self.home(session, "Черновик заявки удалён.")
        elif action == "reset":
            await self.start_draft(session)
        elif action == "files" and mode == "draft_files":
            self.store.set_state(session.id, "draft_review", **{k: v for k, v in state.items() if k != "mode"})
            await session.say(f"Проверьте заявку\n\n{order_summary(state)}\nВложений: {len(state['files'])}",
                              [[("✅ Отправить", f"send:0:{key}")],
                               [("Заполнить заново", f"reset:0:{key}"), ("Отменить", f"discard:0:{key}")]])
        elif action == "send" and mode == "draft_review":
            order_id = self.store.create_order(session.id, state)
            await session.say(f"Заявка №{order_id} отправлена. Вы получите сообщение, когда исполнитель возьмёт заказ.",
                              [[("Открыть заявку", f"view:{order_id}")]])
        else:
            await session.say("Для продолжения используйте кнопки под текущей заявкой.")

    async def order_list(self, session, action, page, notice=""):
        limit = PAGE_SIZE + 1
        offset = page * PAGE_SIZE
        if action == "mine":
            orders = self.store.all("SELECT * FROM orders WHERE customer=? ORDER BY id DESC LIMIT ? OFFSET ?",
                                    session.id, limit, offset)
            title = "Ваши заявки"
        elif session.role == "customer":
            await session.say("Этот раздел доступен сотрудникам.")
            return
        elif action == "queue":
            orders = self.store.available_orders(session.id, limit, offset)
            title = "Очередь заявок"
        else:
            orders = self.store.all("SELECT * FROM orders WHERE manager=? ORDER BY id DESC LIMIT ? OFFSET ?",
                                    session.id, limit, offset)
            title = "История заказов"
        rows = []
        for row in orders[:PAGE_SIZE]:
            label = f"№{row['id']} · {row['kind'][:30]}"
            if action != "queue":
                label += f" · {STATUS[row['status']]}"
            rows.append([(label, f"view:{row['id']}")])
        rows += page_buttons(action, page, len(orders))
        if action == "queue":
            rows.append([("Обновить", "queue"), ("История", "assigned")])
            if session.role == "owner":
                rows.append([("‹ Админка", "panel")])
        heading = title if orders else f"{title}\nПока пусто."
        await session.say(f"{notice}\n\n{heading}" if notice else heading, rows, navigation=action != "queue")

    async def order_action(self, session, action, item, key):
        order = self.store.order(item)
        if not order:
            await session.say("Заявка не найдена.")
            return
        customer = order["customer"] == session.id
        manager = order["manager"] == session.id and session.role != "customer"
        active = order["status"] in {"active", "review"}
        staff_queue = (session.role != "customer" and order["status"] == "new"
                       and not self.store.declined(item, session.id))
        if not (customer or manager or staff_queue or session.role == "owner"):
            await session.say("У вас нет доступа к этому заказу.")
            return
        if action == "view" and session.work:
            await self.workspace(session, order)
        elif action == "view":
            session.mode()
            await self.view_order(session, order, customer, manager, staff_queue)
        elif action == "take":
            if session.role == "customer" or not self.store.take(item, session.id):
                if session.role == "customer":
                    await self.home(session, "Эта кнопка доступна сотрудникам.")
                else:
                    await self.order_list(session, "queue", 0, "Заявка уже недоступна.")
                return
            session.work = self.store.order(item)
            session.mode("chat", order=item)
            await self.workspace(session, session.work)
        elif action == "chat" and active and manager:
            session.mode("chat", order=item, sent=session.state.get("sent", 0))
            await self.workspace(session, order)
        elif action == "chat" and active and customer:
            await self.open_chat(session, item)
        elif action == "attach" and (customer or manager or session.role == "owner"):
            files = json.loads(order["files"])
            for file in files:
                await session.payload(file, f"Заявка №{item} · вложение")
            if not files:
                await session.say("В заявке нет вложений.")
        elif action == "finish" and manager and order["status"] == "active":
            session.mode("result", order=item, sent=session.state.get("sent", 0))
            await self.workspace(session, order)
        elif action == "priced" and manager and order["status"] == "active":
            if session.state.get("mode") != "result" or session.state.get("order") != item or not session.state["sent"]:
                await self.workspace(session, order, "Сначала отправьте готовые материалы.")
                return
            session.mode("price", order=item, sent=session.state["sent"])
            await self.workspace(session, order)
        elif action == "decline" and active and manager:
            await session.say(f"Вернуть заказ №{item} в очередь? Другой сотрудник сможет его взять.",
                              [[("Вернуть в очередь", f"decline_yes:{item}")], [("‹ К заказу", f"view:{item}")]],
                              navigation=False)
        elif action == "decline_yes" and active and manager:
            buyer_was_chatting = self.store.state(order["customer"]).get("order") == item
            if self.store.decline(item, session.id):
                await self.after_work(session, f"Заказ №{item} возвращён в очередь.")
                if buyer_was_chatting:
                    buyer = Session(self.store, order["customer"], session.bot)
                    with suppress(TelegramError):
                        if not buyer.work:
                            await self.view_order(buyer, self.store.order(item), True, False, False)
            else:
                await self.workspace(session, order, "Заказ уже недоступен.")
        elif action in {"confirm", "revise"} and customer and key:
            if self.store.review(item, session.id, key, action == "confirm"):
                if action == "confirm":
                    if session.state.get("order") == item:
                        session.mode()
                    await session.say(f"Выполнение заказа №{item} подтверждено. Спасибо!")
                    worker = Session(self.store, order["manager"], session.bot)
                    with suppress(TelegramError):
                        await self.after_work(worker, f"Заказ №{item} завершён.")
                else:
                    await self.open_chat(session, item, "Опишите, какие правки нужны.")
                    worker = Session(self.store, order["manager"], session.bot)
                    with suppress(TelegramError):
                        if worker.work and worker.work["id"] == item:
                            await self.workspace(worker, worker.work, "Клиент запросил правки.")
            else:
                await session.say("Кнопка больше не действует. Проверьте текущий статус заказа.",
                                  [[("Открыть заказ", f"view:{item}")]])
        elif action == "withdraw" and customer and order["status"] == "new":
            await session.say(f"Отменить заявку №{item}?", [[("Да, отменить заявку", f"withdraw_yes:{item}")]])
        elif action == "withdraw_yes" and customer:
            changed = self.store.write("UPDATE orders SET status='canceled',closed_at=CURRENT_TIMESTAMP "
                                       "WHERE id=? AND customer=? AND status='new'", item, session.id)
            await session.say("Заявка отменена." if changed.rowcount else "Заявка уже недоступна для отмены.")
        else:
            await session.say("Это действие сейчас недоступно.", [[("Открыть заказ", f"view:{item}")]])

    async def view_order(self, session, order, customer, manager, staff_queue):
        item = order["id"]
        rows = []
        if staff_queue and not customer:
            rows.append([("Взять заказ", f"take:{item}")])
        if customer and order["status"] == "new":
            rows.append([("Отменить заявку", f"withdraw:{item}")])
        if customer and order["status"] in {"active", "review"}:
            rows.append([("Открыть чат", f"chat:{item}")])
        if customer and order["status"] == "review":
            key = order["review_key"]
            rows.append([("Подтвердить выполнение", f"confirm:{item}:{key}"),
                         ("Запросить правки", f"revise:{item}:{key}")])
        if order["files"] != "[]" and (customer or manager or session.role == "owner"):
            rows.append([("Скачать вложения заявки", f"attach:{item}")])
        amount = f"\nСумма сделки: {money(order['amount'])}" if order["amount"] is not None else ""
        await session.say(f"Заказ №{item} · {STATUS[order['status']]}\n\n{order_summary(order)}{amount}", rows)

    def focus(self, session, order):
        state = session.state
        if state.get("order") != order["id"] or state.get("mode") not in {"chat", "result", "price"}:
            session.mode("chat", order=order["id"])
        elif order["status"] == "review" and state.get("mode") != "chat":
            session.mode("chat", order=order["id"])

    async def workspace(self, session, order, notice=""):
        self.focus(session, order)
        item = order["id"]
        client = self.store.one("SELECT username FROM users WHERE id=?", order["customer"])
        username = f"@{client['username']}" if client["username"] else "без @username"
        card = f"Заказ №{item} · {STATUS[order['status']]}\nКлиент: {username} · ID {order['customer']}"
        mode = session.state["mode"]
        if mode == "result":
            count = session.state["sent"]
            status = f"Отправлено материалов: {count}. Пришлите ещё или укажите сумму." if count else "Пришлите готовые материалы."
            rows = [[("Указать сумму", f"priced:{item}")]] if count else []
            rows.append([("‹ К переписке", f"chat:{item}"), ("Отказаться", f"decline:{item}")])
        elif mode == "price":
            status = "Введите сумму сделки в рублях, например 2500 или 2500,50."
            rows = [[("‹ К материалам", f"finish:{item}"), ("Отказаться", f"decline:{item}")]]
        else:
            card += f"\n\n{order_summary(order)}"
            if order["status"] == "review":
                status = f"{money(order['amount'])} · ждём подтверждения клиента. Чат открыт."
                rows = [[("Отказаться", f"decline:{item}")]]
            else:
                status = "Пишите здесь, чтобы ответить клиенту."
                rows = [[("Завершить", f"finish:{item}"), ("Отказаться", f"decline:{item}")]]
            if order["files"] != "[]":
                rows.append([("Вложения заявки", f"attach:{item}")])
        await session.say(f"{card}\n\n{notice or status}", rows, navigation=False)

    async def after_work(self, session, notice):
        session.work = self.store.active_order(session.id)
        if session.work:
            await self.workspace(session, session.work, notice)
        else:
            session.mode()
            await self.order_list(session, "queue", 0, notice)

    async def open_chat(self, session, item, extra="Сообщения и файлы будут передаваться собеседнику."):
        session.mode("chat", order=item)
        await session.say(f"Открыт чат заказа №{item}. {extra}\nДля выхода из чата используйте /cancel.",
                          [[("Карточка заказа", f"view:{item}")]])

    async def input(self, session, text, payload):
        state = session.state
        mode = state.get("mode")
        if mode in {"chat", "result", "price"}:
            await self.order_input(session, text, payload)
        elif mode == "contact":
            if not 1 <= len(text.strip()) <= 1000:
                await session.say("Напишите вопрос текстом, до 1000 символов.")
                return
            order = {"kind": "Вопрос менеджеру", "topic": text.strip(), "deadline": "Уточнить в чате", "files": []}
            item = self.store.create_order(session.id, order)
            await session.say(f"Вопрос отправлен как заявка №{item}. Бот сообщит, когда менеджер её возьмёт.")
        elif mode and mode.startswith("draft_"):
            await self.draft_input(session, text, payload)
        else:
            await self.home(session)

    async def draft_input(self, session, text, payload):
        state = session.state
        mode = state["mode"]
        draft = {k: v for k, v in state.items() if k != "mode"}
        text = text.strip()
        key = state["token"]
        buttons = [[("Продолжить", f"files:0:{key}"), ("Отменить", f"discard:0:{key}")]]
        if mode == "draft_kind":
            if not 1 <= len(text) <= 90:
                await session.say("Укажите вид работы текстом, до 90 символов.")
                return
            session.mode("draft_topic", **(draft | {"kind": text}))
            await session.say("Укажите предмет и тему. Если темы ещё нет, напишите предмет.")
        elif mode == "draft_topic":
            if not 1 <= len(text) <= 1000:
                await session.say("Укажите предмет и тему текстом, до 1000 символов.")
                return
            session.mode("draft_deadline", **(draft | {"topic": text}))
            await session.say("К какому сроку нужна работа? Например, «до пятницы, 18:00».")
        elif mode == "draft_deadline":
            if not 1 <= len(text) <= 160:
                await session.say("Укажите срок текстом, до 160 символов.")
                return
            session.mode("draft_files", **(draft | {"deadline": text}))
            await session.say("Пришлите до 10 вложений. Если файлов нет, нажмите «Продолжить».", buttons)
        elif mode == "draft_files":
            if not payload or payload["kind"] not in MATERIALS:
                await session.say("Пришлите фото, документ, видео или аудио.", buttons)
            elif len(draft["files"]) == 10:
                await session.say("Добавлено 10 вложений. Нажмите «Продолжить».", buttons)
            else:
                draft["files"].append(payload)
                session.mode(mode, **draft)
                await session.say(f"Вложений: {len(draft['files'])}/10.", buttons)
        else:
            await session.say("Проверьте заявку и нажмите «Отправить» или «Отменить».")

    async def order_input(self, session, text, payload):
        state = session.state
        item, mode = state["order"], state["mode"]
        order = self.store.order(item)
        manager = order and order["manager"] == session.id and session.role != "customer"
        customer = order and order["customer"] == session.id
        if (not order or order["status"] not in {"active", "review"} or not (manager or customer)
                or (mode != "chat" and (not manager or order["status"] != "active"))):
            session.mode()
            await session.say("Этот чат или режим больше недоступен.", [[("Открыть заказ", f"view:{item}")]])
            return
        if mode == "price":
            try:
                amount = parse_hundredths(text, 99_999_999_999)
                if amount <= 0:
                    raise ValueError("Введите сумму больше нуля.")
            except ValueError as error:
                await self.workspace(session, order, str(error))
                return
            if self.store.submit(item, session.id, amount):
                session.mode("chat", order=item)
                await self.workspace(session, self.store.order(item))
            return
        if not payload:
            error = "Пришлите текст, фото, файл, видео, аудио или стикер."
            if manager:
                await self.workspace(session, order, error)
            else:
                await self.open_chat(session, item, error)
            return
        to = order["customer"] if manager else order["manager"]
        label = "Готовый материал" if mode == "result" else ("Исполнитель" if manager else "Заказчик")
        try:
            await send_payload(session.bot, to, payload, f"Заказ №{item} · {label}")
        except TelegramError:
            error = "Сообщение не доставлено. Попробуйте ещё раз."
            if manager:
                await self.workspace(session, order, error)
            else:
                await self.open_chat(session, item, error)
            return
        if mode == "result":
            session.mode("result", order=item, sent=state["sent"] + 1)
            await self.workspace(session, order)
