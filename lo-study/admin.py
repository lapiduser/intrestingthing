import json
import re
import secrets

from storage import money, parse_hundredths, percent


PAGE_SIZE = 8
EXAMPLE_TYPES = {"photo", "document", "video", "audio", "animation", "text"}


class Admin:
    def __init__(self, store):
        self.store = store

    async def action(self, session, action, item):
        session.mode()
        if action == "a_stats":
            await self.stats(session)
        elif action == "a_staff":
            await self.staff(session, item)
        elif action in {"a_hire", "a_fire"}:
            session.mode("admin_staff", add=action == "a_hire")
            await session.say("Пришлите числовой Telegram ID сотрудника. Он может узнать его через /id в этом боте.",
                              [[("‹ Менеджеры", "a_staff")]])
        elif action in {"a_refs", "a_examples", "a_services"}:
            await self.list_items(session, action, item)
        elif action in {"a_ref", "a_ref_rate", "a_ref_toggle", "a_ref_new"}:
            await self.referral(session, action, item)
        elif action in {"a_example", "a_ex_new", "a_ex_title", "a_ex_media", "a_ex_delete", "a_ex_yes"}:
            await self.example(session, action, item)
        elif action in {"a_service", "a_sv_new", "a_sv_title", "a_sv_desc", "a_sv_delete", "a_sv_yes"}:
            await self.service(session, action, item)
        else:
            await session.say("Откройте актуальный раздел.", [[("‹ Админка", "panel")]])

    async def stats(self, session):
        users, orders = self.store.statistics()
        rate = f"{100 * orders['buyers'] / users['all_time']:.1f}".replace(".", ",") if users["all_time"] else "0"
        await session.say(
            "Статистика Lo Study\n\n"
            f"Уникальные посетители: {users['all_time']}\n"
            f"Новые за 24 часа: {users['today']}\n"
            f"Клиенты с подтверждённым заказом: {orders['buyers']} ({rate}%)\n\n"
            f"Всего заявок: {orders['total']}\n"
            f"В очереди: {orders['waiting']}\n"
            f"В работе: {orders['active']}\n"
            f"На подтверждении: {orders['review']}\n"
            f"Подтверждено: {orders['done']}\n"
            f"Отменено: {orders['canceled']}\n\n"
            f"Сумма подтверждённых сделок: {money(orders['revenue'])}\n"
            f"Начислено партнёрам: {money(orders['commissions'])}",
            [[("Обновить", "a_stats"), ("‹ Админка", "panel")]])

    async def staff(self, session, page):
        users = self.store.all("SELECT * FROM users WHERE role='manager' ORDER BY id LIMIT ? OFFSET ?",
                               PAGE_SIZE + 1, page * PAGE_SIZE)
        people = "\n".join(f"{row['name']} {('@' + row['username']) if row['username'] else ''} · {row['id']}"
                           for row in users[:PAGE_SIZE])
        rows = [[("Выдать доступ", "a_hire"), ("Отозвать доступ", "a_fire")]]
        await session.say(f"Менеджеры\n\n{people or 'На этой странице пока нет менеджеров.'}",
                          rows + self.pagination("a_staff", page, len(users)) + [[("‹ Админка", "panel")]])

    @staticmethod
    def pagination(action, page, count):
        row = []
        if page:
            row.append(("‹ Назад", f"{action}:{page-1}"))
        if count > PAGE_SIZE:
            row.append(("Дальше ›", f"{action}:{page+1}"))
        return [row] if row else []

    async def list_items(self, session, action, page):
        sql, heading, button, detail = {
            "a_refs": ("SELECT id,name AS title FROM referrals ORDER BY id DESC", "Реферальные ссылки",
                       ("Создать ссылку", "a_ref_new"), "a_ref"),
            "a_examples": ("SELECT id,title FROM examples ORDER BY id DESC", "Примеры работ",
                           ("Добавить пример", "a_ex_new"), "a_example"),
            "a_services": ("SELECT id,title FROM services ORDER BY priority DESC,id", "Каталог услуг",
                           ("Добавить услугу", "a_sv_new"), "a_service"),
        }[action]
        items = self.store.all(sql + " LIMIT ? OFFSET ?", PAGE_SIZE + 1, page * PAGE_SIZE)
        rows = [[button]]
        rows.extend(
            [(f"№{item['id']} · {item['title'][:45]}", f"{detail}:{item['id']}")] for item in items[:PAGE_SIZE]
        )
        await session.say(heading, rows + self.pagination(action, page, len(items)) + [[("‹ Админка", "panel")]])

    async def referral(self, session, action, item):
        if action == "a_ref_new":
            session.mode("admin_ref_name")
            await session.say("Укажите имя партнёра или название источника трафика.", [[("‹ Ссылки", "a_refs")]])
            return
        ref = self.store.one("SELECT * FROM referrals WHERE id=?", item)
        if not ref:
            await session.say("Ссылка не найдена.", [[("‹ Ссылки", "a_refs")]])
            return
        if action == "a_ref_rate":
            session.mode("admin_ref_rate", item=item)
            await session.say("Введите новый процент от 0 до 100. Например, 12,5.",
                              [[("‹ Ссылка", f"a_ref:{item}")]])
            return
        if action == "a_ref_toggle":
            self.store.write("UPDATE referrals SET enabled=? WHERE id=?", int(not ref["enabled"]), item)
        await self.ref_card(session, item)

    async def ref_card(self, session, item):
        ref = self.store.one("SELECT * FROM referrals WHERE id=?", item)
        users, orders = self.store.referral_stats(item)
        url = f"https://t.me/{session.bot.username}?start={ref['code']}"
        enabled = "Активна" if ref["enabled"] else "Отключена"
        await session.say(
            f"Ссылка №{item} · {ref['name']}\n{url}\n\n"
            f"{enabled} · Ставка {percent(ref['rate'])}\n"
            f"Посетителей: {users}\nЗаявок: {orders['total']}\n"
            f"Подтверждённых заказов: {orders['done']}\n"
            f"Сумма сделок: {money(orders['revenue'])}\nНачислено: {money(orders['commission'])}",
            [[("Изменить процент", f"a_ref_rate:{item}"),
              ("Отключить" if ref["enabled"] else "Включить", f"a_ref_toggle:{item}")],
             [("‹ Ссылки", "a_refs")]])

    async def example(self, session, action, item):
        back = [[("‹ Примеры", "a_examples")]]
        if action == "a_ex_new":
            session.mode("admin_example_name")
            await session.say("Введите название примера работы.", back)
            return
        example = self.store.one("SELECT * FROM examples WHERE id=?", item)
        if not example:
            await session.say("Пример не найден.", back)
        elif action in {"a_ex_title", "a_ex_media"}:
            if action == "a_ex_title":
                session.mode("admin_example_name", item=item)
                await session.say("Введите новое название примера.", back)
            else:
                session.mode("admin_example_media", item=item, name=example["title"])
                await session.say("Пришлите новый файл, фото, видео, аудио или текст примера.", back)
        elif action == "a_ex_delete":
            await session.say(f"Удалить пример «{example['title']}»?", [[("Удалить", f"a_ex_yes:{item}")]] + back)
        elif action == "a_ex_yes":
            self.store.write("DELETE FROM examples WHERE id=?", item)
            await self.list_items(session, "a_examples", 0)
        else:
            await session.payload(json.loads(example["media"]), example["title"])
            await session.say("Редактирование примера",
                              [[("Переименовать", f"a_ex_title:{item}"), ("Заменить вложение", f"a_ex_media:{item}")],
                               [("Удалить", f"a_ex_delete:{item}")]] + back)

    async def service(self, session, action, item):
        back = [[("‹ Каталог", "a_services")]]
        if action == "a_sv_new":
            session.mode("admin_service_title")
            await session.say("Введите название услуги.", back)
            return
        service = self.store.one("SELECT * FROM services WHERE id=?", item)
        if not service:
            await session.say("Услуга не найдена.", back)
        elif action == "a_sv_title":
            session.mode("admin_service_title", item=item)
            await session.say("Введите новое название услуги.", back)
        elif action == "a_sv_desc":
            session.mode("admin_service_desc", item=item)
            await session.say("Введите новое описание услуги.", back)
        elif action == "a_sv_delete":
            await session.say(f"Удалить услугу «{service['title']}»?", [[("Удалить", f"a_sv_yes:{item}")]] + back)
        elif action == "a_sv_yes":
            self.store.write("DELETE FROM services WHERE id=?", item)
            await self.list_items(session, "a_services", 0)
        else:
            await session.say(f"{service['title']}\n\n{service['description']}",
                              [[("Переименовать", f"a_sv_title:{item}"), ("Изменить описание", f"a_sv_desc:{item}")],
                               [("Удалить", f"a_sv_delete:{item}")]] + back)

    async def input(self, session, text, payload):
        state = session.state
        mode = state["mode"]
        item = state.get("item")
        text = text.strip()
        if mode == "admin_staff":
            if not re.fullmatch(r"[1-9][0-9]{0,15}", text):
                await session.say("Введите числовой Telegram ID.")
                return
            if self.store.change_role(int(text), state["add"]):
                session.mode()
                await session.say("Доступ выдан." if state["add"] else "Доступ отозван.", [[("‹ Менеджеры", "a_staff")]])
            else:
                await session.say("Доступ изменить не удалось. Проверьте ID и текущую роль. "
                                  "Сотрудник должен сначала открыть этого бота.")
        elif mode == "admin_ref_name":
            if await self.valid_text(session, text, 80):
                session.mode("admin_ref_rate", name=text)
                await session.say("Введите процент партнёра от 0 до 100. Например, 12,5.")
        elif mode == "admin_ref_rate":
            try:
                rate = parse_hundredths(text, 10000)
            except ValueError:
                await session.say("Введите число от 0 до 100 с точностью до двух знаков после запятой.")
                return
            if item:
                self.store.write("UPDATE referrals SET rate=? WHERE id=?", rate, item)
            else:
                code = "r_" + secrets.token_urlsafe(12)
                item = self.store.write("INSERT INTO referrals(code,name,rate) VALUES (?,?,?)",
                                        code, state["name"], rate).lastrowid
            session.mode()
            await self.ref_card(session, item)
        elif mode == "admin_example_name":
            if not await self.valid_text(session, text, 80):
                return
            if item:
                self.store.write("UPDATE examples SET title=? WHERE id=?", text, item)
                session.mode()
                await self.example(session, "a_example", item)
            else:
                session.mode("admin_example_media", name=text)
                await session.say("Пришлите фото, документ, видео, аудио или текст примера.")
        elif mode == "admin_example_media":
            if not payload or payload["kind"] not in EXAMPLE_TYPES:
                await session.say("Пришлите фото, документ, видео, аудио или текст примера.")
                return
            media = json.dumps(payload)
            if item:
                self.store.write("UPDATE examples SET media=? WHERE id=?", media, item)
            else:
                item = self.store.write("INSERT INTO examples(title,media) VALUES (?,?)", state["name"], media).lastrowid
            session.mode()
            await self.example(session, "a_example", item)
        elif mode == "admin_service_title":
            if not await self.valid_text(session, text, 65):
                return
            if item:
                self.store.write("UPDATE services SET title=? WHERE id=?", text, item)
                session.mode()
                await self.service(session, "a_service", item)
            else:
                session.mode("admin_service_desc", title=text)
                await session.say("Введите описание услуги.")
        elif mode == "admin_service_desc":
            if not await self.valid_text(session, text, 2000):
                return
            if item:
                self.store.write("UPDATE services SET description=? WHERE id=?", text, item)
            else:
                item = self.store.write("INSERT INTO services(title,description) VALUES (?,?)",
                                        state["title"], text).lastrowid
            session.mode()
            await self.service(session, "a_service", item)

    @staticmethod
    async def valid_text(session, text, limit):
        if 1 <= len(text) <= limit:
            return True
        await session.say(f"Введите текст длиной от 1 до {limit} символов.")
        return False
