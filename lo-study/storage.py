import json
import re
import secrets
import sqlite3
from pathlib import Path

from content import INDIVIDUAL_PROJECTS, SERVICES


STATUS = {
    "new": "Ожидает исполнителя",
    "active": "В работе",
    "review": "Ожидает подтверждения",
    "done": "Выполнен",
    "canceled": "Отменён",
}


def parse_hundredths(text, maximum):
    cleaned = text.strip().replace(",", ".")
    if not re.fullmatch(r"[0-9]{1,9}(\.[0-9]{1,2})?", cleaned):
        raise ValueError("Введите число с точностью до двух знаков после запятой.")
    whole, _, fraction = cleaned.partition(".")
    value = int(whole) * 100 + int(fraction.ljust(2, "0"))
    if value > maximum:
        raise ValueError("Число превышает допустимое значение.")
    return value


def number(value):
    whole, fraction = divmod(value, 100)
    return f"{whole:,}".replace(",", " ") + f",{fraction:02}"


def money(value):
    return f"{number(value)} ₽"


def percent(value):
    return number(value).rstrip("0").rstrip(",") + "%"


class Store:
    def __init__(self, path, owner):
        self.owner = owner
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode = WAL")
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS referrals (
                id INTEGER PRIMARY KEY,
                code TEXT NOT NULL UNIQUE,
                name TEXT NOT NULL,
                rate INTEGER NOT NULL CHECK(rate BETWEEN 0 AND 10000),
                enabled INTEGER NOT NULL DEFAULT 1
            );
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                username TEXT,
                role TEXT NOT NULL DEFAULT 'customer',
                ref_id INTEGER REFERENCES referrals(id),
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                state TEXT
            );
            CREATE TABLE IF NOT EXISTS services (
                id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, description TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS examples (
                id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, media TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                customer INTEGER NOT NULL REFERENCES users(id),
                manager INTEGER REFERENCES users(id),
                kind TEXT NOT NULL,
                topic TEXT NOT NULL,
                deadline TEXT NOT NULL,
                files TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'new' CHECK(status IN ('new','active','review','done','canceled')),
                ref_id INTEGER REFERENCES referrals(id),
                rate INTEGER NOT NULL DEFAULT 0,
                amount INTEGER,
                commission INTEGER,
                review_key TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                closed_at TEXT
            );
            CREATE INDEX IF NOT EXISTS order_status ON orders(status, id);
            CREATE INDEX IF NOT EXISTS customer_orders ON orders(customer, id);
            CREATE INDEX IF NOT EXISTS manager_orders ON orders(manager, id);
            CREATE INDEX IF NOT EXISTS referral_orders ON orders(ref_id, status);
            CREATE TABLE IF NOT EXISTS order_declines (
                order_id INTEGER NOT NULL REFERENCES orders(id),
                manager INTEGER NOT NULL REFERENCES users(id),
                PRIMARY KEY(order_id, manager)
            );
            CREATE TABLE IF NOT EXISTS notices (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat INTEGER NOT NULL,
                text TEXT NOT NULL,
                buttons TEXT,
                attempts INTEGER NOT NULL DEFAULT 0,
                next_at INTEGER NOT NULL DEFAULT 0
            );
        """)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            version = self.one("PRAGMA user_version")[0]
            if version == 0:
                self.db.executemany("INSERT INTO services(title, description) VALUES (?,?)", SERVICES)
            if version < 2:
                self.db.execute("ALTER TABLE services ADD COLUMN priority INTEGER NOT NULL DEFAULT 0")
                title, description = INDIVIDUAL_PROJECTS
                existing = self.one("SELECT id FROM services WHERE title=? ORDER BY id LIMIT 1", title)
                if existing:
                    self.db.execute("UPDATE services SET priority=1 WHERE id=?", (existing["id"],))
                else:
                    self.db.execute("INSERT INTO services(title, description, priority) VALUES (?,?,1)",
                                    (title, description))
                self.db.execute("PRAGMA user_version = 2")
            if version < 3:
                self.db.execute("ALTER TABLE users ADD COLUMN panel_id INTEGER")
                self.db.execute("ALTER TABLE users ADD COLUMN preview_ids TEXT")
                self.db.execute("PRAGMA user_version = 3")

    def one(self, sql, *args):
        return self.db.execute(sql, args).fetchone()

    def all(self, sql, *args):
        return self.db.execute(sql, args).fetchall()

    def write(self, sql, *args):
        with self.db:
            return self.db.execute(sql, args)

    def visit(self, user_id, name, username, code=""):
        with self.db:
            self.db.execute("""
                INSERT INTO users(id,name,username,ref_id)
                VALUES(?,?,?,(SELECT id FROM referrals WHERE code=? AND enabled=1))
                ON CONFLICT(id) DO UPDATE SET name=excluded.name, username=excluded.username
            """, (user_id, name, username, code))

    def role(self, user_id):
        if user_id == self.owner:
            return "owner"
        user = self.one("SELECT role FROM users WHERE id=?", user_id)
        return user["role"] if user else "customer"

    def state(self, user_id):
        return json.loads(self.one("SELECT state FROM users WHERE id=?", user_id)["state"] or "{}")

    def set_state(self, user_id, mode=None, **data):
        self.write("UPDATE users SET state=? WHERE id=?", json.dumps({"mode": mode, **data}) if mode else None, user_id)

    def active_order(self, manager):
        state = self.state(manager)
        return self.one("""
            SELECT * FROM orders WHERE manager=? AND status IN ('active','review')
            ORDER BY (id=?) DESC,id LIMIT 1
        """, manager, state.get("order"))

    def declined(self, order_id, manager):
        return self.one("SELECT 1 FROM order_declines WHERE order_id=? AND manager=?", order_id, manager)

    def available_orders(self, manager, limit, offset):
        return self.all("""
            SELECT id,kind FROM orders WHERE status='new' AND customer<>?
            AND NOT EXISTS(SELECT 1 FROM order_declines WHERE order_id=orders.id AND manager=?)
            ORDER BY id LIMIT ? OFFSET ?
        """, manager, manager, limit, offset)

    def notice(self, user_id, text, buttons=None):
        self.db.execute("INSERT INTO notices(chat,text,buttons) VALUES(?,?,?)",
                        (user_id, text, json.dumps(buttons) if buttons else None))

    def queue_order(self, order_id, kind, customer, returned=False):
        staff = self.all("""
            SELECT id FROM users WHERE (id=? OR role='manager') AND id<>?
            AND NOT EXISTS(SELECT 1 FROM order_declines WHERE order_id=? AND manager=users.id)
            AND NOT EXISTS(SELECT 1 FROM orders WHERE manager=users.id AND status IN ('active','review'))
        """, self.owner, customer, order_id)
        label = "Заявка снова в очереди" if returned else "Новая заявка"
        for row in staff:
            self.notice(row["id"], f"{label} · №{order_id} · {kind}", [[("Открыть", f"view:{order_id}")]])

    def create_order(self, user_id, draft):
        with self.db:
            cursor = self.db.execute("""
                INSERT INTO orders(customer,kind,topic,deadline,files,ref_id,rate)
                SELECT u.id,?,?,?,?,r.id,COALESCE(r.rate,0)
                FROM users u LEFT JOIN referrals r ON r.id=u.ref_id WHERE u.id=?
            """, (draft["kind"], draft["topic"], draft["deadline"], json.dumps(draft["files"]), user_id))
            order_id = cursor.lastrowid
            self.db.execute("UPDATE users SET state=NULL WHERE id=?", (user_id,))
            self.queue_order(order_id, draft["kind"], user_id)
            return order_id

    def order(self, order_id):
        return self.one("SELECT * FROM orders WHERE id=?", order_id)

    def take(self, order_id, user_id):
        with self.db:
            cursor = self.db.execute("""
                UPDATE orders SET manager=?,status='active'
                WHERE id=? AND status='new' AND customer<>?
                AND (?=? OR EXISTS(SELECT 1 FROM users WHERE id=? AND role='manager'))
                AND NOT EXISTS(SELECT 1 FROM orders WHERE manager=? AND status IN ('active','review'))
                AND NOT EXISTS(SELECT 1 FROM order_declines WHERE order_id=? AND manager=?)
            """, (user_id, order_id, user_id, user_id, self.owner, user_id, user_id, order_id, user_id))
            if cursor.rowcount == 0:
                return False
            order = self.order(order_id)
            self.notice(order["customer"], f"Исполнитель взял заказ №{order_id}. Откройте чат, чтобы согласовать условия и оплату.",
                        [[("Открыть чат", f"chat:{order_id}")]])
            return True

    def requeue(self, order, remember_decline):
        order_id, manager, customer = order["id"], order["manager"], order["customer"]
        cursor = self.db.execute("""
            UPDATE orders SET manager=NULL,status='new',amount=NULL,review_key=NULL
            WHERE id=? AND manager=? AND status IN ('active','review')
        """, (order_id, manager))
        if cursor.rowcount == 0:
            return False
        if remember_decline:
            self.db.execute("INSERT OR IGNORE INTO order_declines(order_id,manager) VALUES (?,?)", (order_id, manager))
        for user_id in (manager, customer):
            if self.state(user_id).get("order") == order_id:
                self.db.execute("UPDATE users SET state=NULL WHERE id=?", (user_id,))
        self.notice(customer, f"Заказ №{order_id} вернулся в очередь. Сообщим, когда его возьмёт другой исполнитель.")
        self.queue_order(order_id, order["kind"], customer, returned=True)
        return True

    def decline(self, order_id, manager):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            order = self.order(order_id)
            return bool(order and order["manager"] == manager and self.requeue(order, remember_decline=True))

    def submit(self, order_id, manager, amount):
        key = secrets.token_hex(5)
        with self.db:
            cursor = self.db.execute("""
                UPDATE orders SET status='review',amount=?,review_key=?
                WHERE id=? AND manager=? AND status='active'
            """, (amount, key, order_id, manager))
            if cursor.rowcount == 0:
                return False
            order = self.order(order_id)
            self.db.execute("UPDATE users SET state=NULL WHERE id=?", (manager,))
            self.notice(order["customer"], f"Работа по заказу №{order_id} передана. Сумма сделки — {money(amount)}. "
                        "Подтвердите выполнение после проверки материалов и расчёта с исполнителем.",
                        [[("Подтвердить выполнение", f"confirm:{order_id}:{key}")],
                         [("Запросить правки", f"revise:{order_id}:{key}"), ("Открыть чат", f"chat:{order_id}")]])
            return True

    def review(self, order_id, customer, key, confirm):
        with self.db:
            if confirm:
                cursor = self.db.execute("""
                    UPDATE orders SET status='done', review_key=NULL, closed_at=CURRENT_TIMESTAMP,
                        commission=(amount*rate+5000)/10000
                    WHERE id=? AND customer=? AND status='review' AND review_key=?
                """, (order_id, customer, key))
            else:
                cursor = self.db.execute("""
                    UPDATE orders SET status='active', review_key=NULL, amount=NULL
                    WHERE id=? AND customer=? AND status='review' AND review_key=?
                """, (order_id, customer, key))
            if cursor.rowcount == 0:
                return False
            order = self.order(order_id)
            if confirm:
                if self.state(order["manager"]).get("order") == order_id:
                    self.db.execute("UPDATE users SET state=NULL WHERE id=?", (order["manager"],))
                self.notice(order["manager"], f"Заказ №{order_id} завершён.",
                            [[("В очередь", "queue")]])
                if order["ref_id"] is not None:
                    ref = self.one("SELECT * FROM referrals WHERE id=?", order["ref_id"])
                    self.notice(self.owner, f"Подтверждён реферальный заказ №{order_id}\n"
                                f"Партнёр: {ref['name']} · ссылка №{ref['id']}\n"
                                f"Сумма: {money(order['amount'])}\n"
                                f"Ставка: {percent(order['rate'])}\n"
                                f"Начислено партнёру: {money(order['commission'])}")
            else:
                self.notice(order["manager"], f"Клиент запросил правки по заказу №{order_id}.",
                            [[("Открыть чат", f"chat:{order_id}")]])
            return True

    def change_role(self, user_id, add):
        if user_id == self.owner:
            return False
        old, new = ("customer", "manager") if add else ("manager", "customer")
        with self.db:
            cursor = self.db.execute("UPDATE users SET role=?,state=NULL WHERE id=? AND role=?",
                                     (new, user_id, old))
            if cursor.rowcount == 0:
                return False
            if add:
                self.notice(user_id, "Вам выдан доступ менеджера Lo Study. Откройте /admin.")
            else:
                orders = self.all("SELECT * FROM orders WHERE manager=? AND status IN ('active','review')", user_id)
                for order in orders:
                    self.requeue(order, remember_decline=False)
                self.notice(user_id, "Доступ менеджера Lo Study отозван.")
            return True

    def statistics(self):
        visitors = self.one("""
            SELECT COUNT(*) AS all_time,
                   COUNT(CASE WHEN created_at >= datetime('now','-24 hours') THEN 1 END) AS today
            FROM users WHERE id<>?
        """, self.owner)
        orders = self.one("""
            SELECT COUNT(*) AS total,
                   COUNT(CASE WHEN status='new' THEN 1 END) AS waiting,
                   COUNT(CASE WHEN status='active' THEN 1 END) AS active,
                   COUNT(CASE WHEN status='review' THEN 1 END) AS review,
                   COUNT(CASE WHEN status='done' THEN 1 END) AS done,
                   COUNT(CASE WHEN status='canceled' THEN 1 END) AS canceled,
                   COUNT(DISTINCT CASE WHEN status='done' AND customer<>? THEN customer END) AS buyers,
                   COALESCE(SUM(CASE WHEN status='done' THEN amount END),0) AS revenue,
                   COALESCE(SUM(commission),0) AS commissions
            FROM orders
        """, self.owner)
        return visitors, orders

    def referral_stats(self, ref_id):
        users = self.one("SELECT COUNT(*) FROM users WHERE ref_id=?", ref_id)[0]
        orders = self.one("""
            SELECT COUNT(*) AS total, COUNT(CASE WHEN status='done' THEN 1 END) AS done,
                   COALESCE(SUM(CASE WHEN status='done' THEN amount END),0) AS revenue,
                   COALESCE(SUM(commission),0) AS commission
            FROM orders WHERE ref_id=?
        """, ref_id)
        return users, orders
