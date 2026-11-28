# bot.py — кнопочная версия: бюджет учитывает долги и сроки
import asyncio
import re
import sqlite3
from datetime import datetime, timedelta
from functools import wraps

from aiogram import Bot, Dispatcher, F
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (CallbackQuery, InlineKeyboardButton,
                           InlineKeyboardMarkup, KeyboardButton, Message,
                           ReplyKeyboardMarkup)

from config import ALLOWED_USERS, BOT_TOKEN, JAR_NAMES, WHO_NAMES

try:
    from config import JAR_GOAL
except ImportError:
    JAR_GOAL = 100000

MONTHS = ["Январь", "Февраль", "Март", "Апрель", "Май", "Июнь",
          "Июль", "Август", "Сентябрь", "Октябрь", "Ноябрь", "Декабрь"]
INIT_CATEGORIES = ["Продукты", "Кафе", "Транспорт", "Жильё и коммуналка",
                   "Здоровье", "Развлечения", "Подарки", "Прочее"]

db = sqlite3.connect("budget.db")
cur = db.cursor()
bot = Bot(BOT_TOKEN)
dp = Dispatcher(storage=MemoryStorage())

PENDING = {}      # запись ждёт категорию
CAT_ONLY = {}     # пользователь вводит название новой категории
DELETE_MODE = {}  # пользователь выбирает категорию для удаления


class St(StatesGroup):
    exp_amount = State()
    inc_amount = State()
    jar_op = State()
    jar_goal = State()
    debt_who = State()
    debt_amount = State()
    debt_due = State()
    new_contact = State()
    edit_amount = State()
    edit_desc = State()


MAIN_KB = ReplyKeyboardMarkup(
    keyboard=[
        [KeyboardButton(text="💸 Расход"), KeyboardButton(text="💰 Доход")],
        [KeyboardButton(text="💵 Бюджет"), KeyboardButton(text="🐷 Копилки")],
        [KeyboardButton(text="🤝 Долги"), KeyboardButton(text="📊 Отчёт")],
        [KeyboardButton(text="📂 Категории"),
         KeyboardButton(text="📋 Последние")],
        [KeyboardButton(text="🗑 Сброс")],
    ],
    resize_keyboard=True,
    input_field_placeholder="Нажми кнопку меню 👇",
)

BACK_BTN = InlineKeyboardButton(text="⬅️ В меню", callback_data="menu")


def private(fn):
    @wraps(fn)
    async def wrapper(event, *args, **kwargs):
        if event.from_user.id not in ALLOWED_USERS:
            if isinstance(event, Message):
                await event.answer("🔒 Это закрытый бот.")
            else:
                try:
                    await event.answer("🔒 Нет доступа")
                except Exception:
                    pass
            return
        return await fn(event, *args, **kwargs)
    return wrapper


# ---------------- база ----------------

def init_db():
    cur.executescript("""
        CREATE TABLE IF NOT EXISTS entries(
            id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, user_id INTEGER,
            user TEXT, kind TEXT, amount REAL, cat_id INTEGER,
            description TEXT DEFAULT '');
        CREATE TABLE IF NOT EXISTS categories(
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE);
        CREATE TABLE IF NOT EXISTS contacts(
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE);
        CREATE TABLE IF NOT EXISTS debts(
            id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, user_id INTEGER,
            contact_id INTEGER, direction TEXT, amount REAL,
            note TEXT DEFAULT '');
        CREATE TABLE IF NOT EXISTS jars(
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE,
            goal REAL);
        CREATE TABLE IF NOT EXISTS jar_ops(
            id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, user_id INTEGER,
            jar_id INTEGER, amount REAL, note TEXT DEFAULT '');
    """)

    dcols = [r[1] for r in cur.execute("PRAGMA table_info(debts)")]
    if dcols:
        if "who" not in dcols:
            cur.execute("ALTER TABLE debts ADD COLUMN who TEXT DEFAULT ''")
        if "due_date" not in dcols:
            cur.execute(
                "ALTER TABLE debts ADD COLUMN due_date TEXT DEFAULT ''")
        if "reminded" not in dcols:
            cur.execute(
                "ALTER TABLE debts ADD COLUMN reminded TEXT DEFAULT ''")
    jcols = [r[1] for r in cur.execute("PRAGMA table_info(jars)")]
    if jcols and "goal" not in jcols:
        cur.execute("ALTER TABLE jars ADD COLUMN goal REAL")
    cur.execute("UPDATE jars SET goal=? WHERE goal IS NULL", (JAR_GOAL,))
    for n in JAR_NAMES:
        cur.execute("INSERT OR IGNORE INTO jars(name, goal) VALUES(?,?)",
                    (n, JAR_GOAL))
    for n in INIT_CATEGORIES:
        cur.execute("INSERT OR IGNORE INTO categories(name) VALUES(?)", (n,))
    db.commit()


def reset_all():
    cur.execute("DELETE FROM entries")
    cur.execute("DELETE FROM jar_ops")
    cur.execute("DELETE FROM debts")
    cur.execute("DELETE FROM contacts")
    cur.execute("DELETE FROM categories")
    for n in INIT_CATEGORIES:
        cur.execute("INSERT OR IGNORE INTO categories(name) VALUES(?)", (n,))
    cur.execute("UPDATE jars SET goal=?", (JAR_GOAL,))
    db.commit()


def reset_month():
    start, end = month_bounds(0)
    cur.execute("DELETE FROM entries WHERE ts>=? AND ts<?", (start, end))
    cur.execute("DELETE FROM jar_ops WHERE ts>=? AND ts<?", (start, end))
    cur.execute("DELETE FROM debts WHERE ts>=? AND ts<?", (start, end))
    db.commit()


def money(x):
    s = f"{x:,.2f}".replace(",", " ")
    return s.rstrip("0").rstrip(".").replace(".", ",") + " ₽"


def bar(bal, goal):
    if not goal or goal <= 0:
        return money(bal)
    filled = max(0, min(10, round(bal / goal * 10)))
    return "▓" * filled + "░" * (10 - filled) + \
        f" {money(bal)} из {money(goal)}"


def save_entry(uid, uname, kind, amount, cat_id, desc):
    cur.execute(
        "INSERT INTO entries(ts, user_id, user, kind, amount, cat_id, "
        "description) VALUES(?,?,?,?,?,?,?)",
        (datetime.now().strftime("%Y-%m-%d %H:%M"), uid, uname, kind,
         amount, cat_id, desc))
    db.commit()
    return cur.lastrowid


def cat_name(cid):
    row = cur.execute("SELECT name FROM categories WHERE id=?",
                      (cid,)).fetchone()
    return row[0] if row else None


async def notify(sender_uid, sender_name, text):
    for u in ALLOWED_USERS:
        if u != sender_uid:
            try:
                await bot.send_message(u, f"🔔 {sender_name}: {text}")
            except Exception:
                pass


def parse_amount(s):
    s = s.replace(" ", "").replace(",", ".")
    try:
        v = float(s)
        return v if v > 0 else None
    except ValueError:
        return None


def parse_amount_desc(text):
    m = re.match(r"\s*([\d\s.,]+)\s+(.+)", text, re.S)
    if not m:
        return None, None
    return parse_amount(m.group(1)), m.group(2).strip()


def parse_date_input(s):
    s = (s or "").strip()
    for fmt in ("%d.%m.%Y", "%d.%m"):
        try:
            d = datetime.strptime(s, fmt)
        except ValueError:
            continue
        if d.year == 1900:
            d = d.replace(year=datetime.now().year)
        if d.date() < datetime.now().date():
            d = d.replace(year=datetime.now().year + 1)
        return d.strftime("%Y-%m-%d")
    return None


def fmt_date(s):
    if not s:
        return ""
    return f"{s[8:10]}.{s[5:7]}.{s[:4]}"


def month_bounds(offset=0):
    now = datetime.now()
    y, m = now.year, now.month - offset
    while m <= 0:
        m += 12
        y -= 1
    start = datetime(y, m, 1).strftime("%Y-%m-%d %H:%M")
    ny, nm = (y + 1, 1) if m == 12 else (y, m + 1)
    end = datetime(ny, nm, 1).strftime("%Y-%m-%d %H:%M")
    return start, end


def saved_kb(eid):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="❌ Отменить запись",
                              callback_data=f"cancel:{eid}")],
        [BACK_BTN]])


# ---------------- бюджет с долгами ----------------

def debt_totals():
    rows = cur.execute(
        "SELECT direction, SUM(amount) FROM debts GROUP BY direction"
    ).fetchall()
    owe_us = sum(s for d, s in rows if d == "owe_us")   # нам должны
    we_owe = sum(s for d, s in rows if d == "we_owe")   # мы должны
    return owe_us, we_owe


def debts_due_lines():
    """Активные долги с суммой и сроком — построчно."""
    rows = cur.execute(
        "SELECT c.name, d.direction, SUM(d.amount), "
        "MIN(CASE WHEN d.due_date != '' THEN d.due_date END) "
        "FROM debts d JOIN contacts c ON c.id=d.contact_id "
        "GROUP BY c.name, d.direction "
        "HAVING SUM(d.amount) > 0.005 ORDER BY 4, 1"
    ).fetchall()
    lines = []
    today = datetime.now().date()
    for name, d, s, due in rows:
        if d == "owe_us":
            line = f"  • {name} должен нам {money(s)}"
        else:
            line = f"  • мы должны {name} {money(s)}"
        if due:
            dd = datetime.strptime(due, "%Y-%m-%d").date()
            days = (dd - today).days
            if days < 0:
                mark = f"просрочено на {-days} дн.!"
            elif days == 0:
                mark = "срок СЕГОДНЯ"
            else:
                mark = f"до {fmt_date(due)}"
            line += f" — {mark}"
        lines.append(line)
    return lines


def budget_text():
    inc = cur.execute("SELECT COALESCE(SUM(amount),0) FROM entries "
                      "WHERE kind='income'").fetchone()[0]
    exp = cur.execute("SELECT COALESCE(SUM(amount),0) FROM entries "
                      "WHERE kind='expense'").fetchone()[0]
    start, end = month_bounds(0)
    args = (start, end)
    minc = cur.execute("SELECT COALESCE(SUM(amount),0) FROM entries "
                       "WHERE kind='income' AND ts>=? AND ts<?",
                       args).fetchone()[0]
    mexp = cur.execute("SELECT COALESCE(SUM(amount),0) FROM entries "
                       "WHERE kind='expense' AND ts>=? AND ts<?",
                       args).fetchone()[0]
    owe_us, we_owe = debt_totals()
    balance = inc - exp
    real = balance - we_owe + owe_us

    out = f"💵 Всего доходов: {money(inc)}\n"
    out += f"💸 Всего расходов: {money(exp)}\n"
    out += f"💰 Баланс (доходы − расходы): {money(balance)}\n\n"

    if owe_us > 0.005 or we_owe > 0.005:
        out += f"🤝 Нам должны: {money(owe_us)}\n"
        out += f"🤝 Мы должны: {money(we_owe)}\n"
        out += f"📌 Реально у вас с учётом долгов: {money(real)}\n"
    else:
        out += "🤝 Долгов нет — всё в бюджете ваше.\n"

    out += "\n"

    if minc >= mexp:
        out += (f"📊 Этот месяц: осталось {money(minc - mexp)} "
                f"(доходы {money(minc)}, расходы {money(mexp)})")
    else:
        out += (f"📊 Этот месяц: перерасход {money(mexp - minc)} "
                f"(доходы {money(minc)}, расходы {money(mexp)})")

    lines = debts_due_lines()
    if lines:
        out += "\n\n🗓 Долги и сроки:\n" + "\n".join(lines)
    return out


# ---------------- копилки ----------------

def jars_rows():
    return cur.execute(
        "SELECT j.id, j.name, j.goal, COALESCE(SUM(o.amount),0) "
        "FROM jars j LEFT JOIN jar_ops o ON o.jar_id=j.id "
        "GROUP BY j.id ORDER BY j.id").fetchall()


def jars_text():
    out = "🐷 Копилки:\n"
    for jid, n, g, s in jars_rows():
        out += f"  • {n}: {bar(s, g or 0)}\n"
    return out


def jars_keyboard():
    buttons = []
    for jid, n, g, s in jars_rows():
        buttons.append([InlineKeyboardButton(
            text=f"🐷 {n}: {money(s)}", callback_data=f"jar:{jid}")])
    buttons.append([BACK_BTN])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def jar_info(jid):
    row = cur.execute("SELECT name, goal FROM jars WHERE id=?",
                      (jid,)).fetchone()
    if not row:
        return None, None, None
    bal = cur.execute("SELECT COALESCE(SUM(amount),0) FROM jar_ops "
                      "WHERE jar_id=?", (jid,)).fetchone()[0]
    return row[0], row[1] or 0, bal


# ---------------- долги ----------------

def contact_name(cid):
    row = cur.execute("SELECT name FROM contacts WHERE id=?",
                      (cid,)).fetchone()
    return row[0] if row else None


def debts_text():
    rows = cur.execute(
        "SELECT c.name, d.direction, SUM(d.amount) FROM debts d "
        "JOIN contacts c ON c.id=d.contact_id "
        "GROUP BY c.name, d.direction HAVING SUM(d.amount) > 0.005"
    ).fetchall()
    owe_us = {n: s for n, d, s in rows if d == "owe_us"}
    we_owe = {n: s for n, d, s in rows if d == "we_owe"}
    if not owe_us and not we_owe:
        return "Долгов нет. Свобода!"
    out = "🤝 Долги:\n"
    for n, s in sorted(owe_us.items(), key=lambda x: -x[1]):
        out += f"  • {n} должен нам: {money(s)}\n"
    for n, s in sorted(we_owe.items(), key=lambda x: -x[1]):
        out += f"  • мы должны {n}: {money(s)}\n"
    detail = cur.execute(
        "SELECT c.name, d.direction, d.amount, d.who, d.due_date, d.ts "
        "FROM debts d JOIN contacts c ON c.id=d.contact_id "
        "WHERE d.due_date != '' ORDER BY d.due_date").fetchall()
    if detail:
        out += "\n🗓 Сроки возврата:\n"
        for n, d, a, who, due, ts in detail:
            if d == "owe_us":
                line = f"  • {n} должен нам {money(a)}"
            else:
                line = f"  • мы должны {n} {money(a)}"
            if who:
                line += f" (записал(а): {who}"
                line += f", до {fmt_date(due)})" if due else ")"
            elif due:
                line += f" (до {fmt_date(due)})"
            out += line + "\n"
    return out


def debt_keyboard():
    contacts = cur.execute("SELECT id, name FROM contacts "
                           "ORDER BY name").fetchall()
    rows = [InlineKeyboardButton(text=n, callback_data=f"p:{cid}")
            for cid, n in contacts]
    buttons = [rows[i:i + 2] for i in range(0, len(rows), 2)]
    buttons.append([InlineKeyboardButton(text="➕ Новый человек",
                                         callback_data="pnew")])
    buttons.append([BACK_BTN])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def contact_balance_text(cid):
    name = contact_name(cid) or "???"
    rows = cur.execute(
        "SELECT direction, SUM(amount) FROM debts WHERE contact_id=? "
        "GROUP BY direction", (cid,)).fetchall()
    owe = sum(s for d, s in rows if d == "owe_us")
    we = sum(s for d, s in rows if d == "we_owe")
    net = owe - we
    if net > 0.005:
        return f"🤝 {name} должен нам {money(net)}"
    if net < -0.005:
        return f"🤝 мы должны {name} {money(-net)}"
    return f"✅ С {name} расчёты сходятся"


def dir_keyboard(cid):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Должен нам",
                              callback_data=f"dir:{cid}:owe_us"),
         InlineKeyboardButton(text="Мы должны",
                              callback_data=f"dir:{cid}:we_owe")],
        [InlineKeyboardButton(text="Вернул нам",
                              callback_data=f"dir:{cid}:back_owe"),
         InlineKeyboardButton(text="Мы вернули",
                              callback_data=f"dir:{cid}:back_we")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="debts")],
        [BACK_BTN],
    ])


def who_keyboard(cid, direction):
    rows = [InlineKeyboardButton(text=n,
                                 callback_data=f"who:{cid}:{direction}:{i}")
            for i, n in enumerate(WHO_NAMES)]
    return InlineKeyboardMarkup(inline_keyboard=[rows, [BACK_BTN]])


def due_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Через 7 дней", callback_data="due:w"),
         InlineKeyboardButton(text="Через 30 дней", callback_data="due:m")],
        [InlineKeyboardButton(text="Без срока", callback_data="due:none")],
        [InlineKeyboardButton(
            text="🗓 Своя дата — просто напиши в чат (например 05.12)",
            callback_data="due:custom")],
        [BACK_BTN],
    ])


def save_debt(uid, cid, direction, amount, who, due=""):
    cur.execute(
        "INSERT INTO debts(ts, user_id, contact_id, direction, amount, "
        "note, who, due_date, reminded) VALUES(?,?,?,?,?,?,?,?,?)",
        (datetime.now().strftime("%Y-%m-%d %H:%M"), uid, cid, direction,
         amount, "", who, due, ""))
    db.commit()


def debt_summary(direction, name, amount, who, due):
    if direction == "owe_us":
        text = f"🤝 {who} передал(а) деньги: {name} должен нам {money(amount)}"
    elif direction == "we_owe":
        text = f"🤝 {who} записал(а): мы должны {name} {money(amount)}"
    elif direction == "back_owe":
        text = f"✅ {name} вернул(а) нам {money(amount)} (отметил(а) {who})"
    else:
        text = f"✅ Мы вернули {name} {money(amount)} (отметил(а) {who})"
    if due:
        text += f"\n🗓 Срок: до {fmt_date(due)} — напомню заранее"
    return text


def check_reminders():
    today = datetime.now().date()
    today_s = today.strftime("%Y-%m-%d")
    rows = cur.execute(
        "SELECT d.id, c.name, d.direction, d.amount, d.due_date "
        "FROM debts d JOIN contacts c ON c.id=d.contact_id "
        "WHERE d.due_date != '' AND d.reminded != ? "
        "AND d.amount > 0", (today_s,)).fetchall()
    messages = []
    for did, name, direction, amount, due in rows:
        dd = datetime.strptime(due, "%Y-%m-%d").date()
        days = (dd - today).days
        if days > 3:
            continue
        if direction == "owe_us":
            base = f"{name} должен нам {money(amount)}"
        else:
            base = f"мы должны {name} {money(amount)}"
        if days < 0:
            when = f"просрочен на {-days} дн."
        elif days == 0:
            when = "срок СЕГОДНЯ"
        else:
            when = f"осталось {days} дн."
        messages.append(f"⏰ Напоминание: {base}. Срок {fmt_date(due)} ({when})")
        cur.execute("UPDATE debts SET reminded=? WHERE id=?", (today_s, did))
    if messages:
        db.commit()
    return messages


async def reminder_loop():
    while True:
        try:
            for text in check_reminders():
                for u in ALLOWED_USERS:
                    try:
                        await bot.send_message(u, text)
                    except Exception:
                        pass
        except Exception:
            pass
        await asyncio.sleep(3600)


# ---------------- отчёт ----------------

def report_text(offset=0):
    start, end = month_bounds(offset)
    title = MONTHS[int(start[5:7]) - 1] + " " + start[:4]
    args = (start, end)
    exp = cur.execute("SELECT COALESCE(SUM(amount),0) FROM entries "
                      "WHERE kind='expense' AND ts>=? AND ts<?",
                      args).fetchone()[0]
    inc = cur.execute("SELECT COALESCE(SUM(amount),0) FROM entries "
                      "WHERE kind='income' AND ts>=? AND ts<?",
                      args).fetchone()[0]
    owe_us, we_owe = debt_totals()
    out = f"📊 {title}\nДоходы: {money(inc)} | Расходы: {money(exp)}"
    if inc >= exp:
        out += f" | Осталось: {money(inc - exp)}\n"
    else:
        out += f" | Перерасход: {money(exp - inc)}\n"
    out += (f"\n🤝 Долги: нам должны {money(owe_us)}, "
            f"мы должны {money(we_owe)}\n")
    cats = cur.execute(
        "SELECT COALESCE(c.name,'Без категории') n, SUM(e.amount) s "
        "FROM entries e LEFT JOIN categories c ON c.id=e.cat_id "
        "WHERE e.kind='expense' AND e.ts>=? AND e.ts<? "
        "GROUP BY c.name ORDER BY s DESC", args).fetchall()
    if cats:
        out += "\nРасходы по категориям:\n"
        for n, s in cats:
            pct = round(s / exp * 100) if exp else 0
            out += f"  • {n}: {money(s)} ({pct}%)\n"
    who = cur.execute(
        "SELECT user, SUM(amount) FROM entries WHERE kind='expense' "
        "AND ts>=? AND ts<? GROUP BY user_id", args).fetchall()
    if who:
        out += "\nКто сколько потратил:\n"
        for u, s in who:
            out += f"  • {u}: {money(s)}\n"
    jars = jars_rows()
    if jars:
        out += "\n🐷 Копилки:\n"
        for jid, n, g, s in jars:
            out += f"  • {n}: {bar(s, g or 0)}\n"
    lines = debts_due_lines()
    if lines:
        out += "\n🗓 Долги и сроки:\n" + "\n".join(lines)
    return out


def report_keyboard():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Этот месяц", callback_data="rep:0"),
         InlineKeyboardButton(text="Прошлый месяц", callback_data="rep:1")],
        [BACK_BTN],
    ])


# ---------------- категории ----------------

def categories_text():
    cats = cur.execute(
        "SELECT c.name, COUNT(e.id) FROM categories c "
        "LEFT JOIN entries e ON e.cat_id=c.id "
        "GROUP BY c.id ORDER BY c.name").fetchall()
    return "📂 Категории:\n" + \
        "\n".join(f"  • {n} ({k})" for n, k in cats)


def categories_menu_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ Добавить категорию",
                              callback_data="cat_add"),
         InlineKeyboardButton(text="🗑 Удалить категорию",
                              callback_data="cat_del")],
        [BACK_BTN],
    ])


def cat_keyboard():
    cats = cur.execute("SELECT id, name FROM categories "
                       "ORDER BY name").fetchall()
    rows = [InlineKeyboardButton(text=n, callback_data=f"cat:{cid}")
            for cid, n in cats]
    buttons = [rows[i:i + 2] for i in range(0, len(rows), 2)]
    buttons.append([InlineKeyboardButton(text="➕ Другая категория",
                                         callback_data="newcat")])
    buttons.append([InlineKeyboardButton(text="❌ Отменить запись",
                                         callback_data="cancelexp")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


# ---------------- последние записи ----------------

def entries_view():
    rows = cur.execute(
        "SELECT e.id, e.ts, e.user, e.kind, e.amount, "
        "COALESCE(c.name,''), e.description "
        "FROM entries e LEFT JOIN categories c ON c.id=e.cat_id "
        "ORDER BY e.id DESC LIMIT 5").fetchall()
    if not rows:
        return "Записей пока нет.", InlineKeyboardMarkup(
            inline_keyboard=[[BACK_BTN]])
    text = "📋 Последние записи:\n"
    kb = []
    for i, (eid, ts, u, k, a, cn, d) in enumerate(rows, 1):
        sign = "−" if k == "expense" else "+"
        text += f"{i}. {ts[8:10]}.{ts[5:7]} {u}: {sign}{money(a)} {cn} «{d}»\n"
        kb.append([InlineKeyboardButton(text=f"⚙️ запись {i}",
                                        callback_data=f"e:{eid}")])
    kb.append([BACK_BTN])
    return text, InlineKeyboardMarkup(inline_keyboard=kb)


def entry_menu_kb(eid):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✏️ Сумма",
                              callback_data=f"eamount:{eid}"),
         InlineKeyboardButton(text="✏️ Описание",
                              callback_data=f"edesc:{eid}")],
        [InlineKeyboardButton(text="🗑 Удалить",
                              callback_data=f"edel:{eid}")],
        [InlineKeyboardButton(text="⬅️ К списку", callback_data="eback")],
    ])


# ---------------- справка ----------------

HELP = (
    "📖 Как пользоваться:\n"
    "Внизу экрана — кнопки меню, всё делается через них:\n"
    "💸 Расход — сумма и описание, потом категория\n"
    "💰 Доход — сумма и источник\n"
    "💵 Бюджет — баланс, долги и сроки возврата\n"
    "🐷 Копилки — пополнить/снять, цель и прогресс\n"
    "🤝 Долги — кто кому должен, кто из нас передал, срок и напоминания\n"
    "📊 Отчёт — сводка за месяц\n"
    "📂 Категории — добавить/удалить\n"
    "📋 Последние — править суммы/описания, удалять\n"
    "🗑 Сброс — стереть всё или только этот месяц (с подтверждением)\n\n"
    "Работают и команды: /расход 350 кофе, /доход 50000 зарплата"
)


def add_entry_flow(uid, uname, kind, args):
    amount, desc = parse_amount_desc(args or "")
    if not amount or not desc:
        return "Формат: /расход 350 кофе с молоком", None
    if kind == "income":
        eid = save_entry(uid, uname, kind, amount, None, desc)
        return ("✅ 💰 Доход: " + money(amount) + f"\n«{desc}»",
                saved_kb(eid))
    PENDING[uid] = {"kind": kind, "amount": amount, "desc": desc}
    return (f"💸 Расход {money(amount)} — «{desc}».\nВыбери категорию:",
            cat_keyboard())


# ---------------- кнопки меню ----------------

@dp.message(F.text == "💸 Расход")
@private
async def btn_expense(msg: Message, state: FSMContext):
    await state.clear()
    await state.set_state(St.exp_amount)
    await msg.answer("💸 Что купили? Напиши сумму и описание:\n"
                     "например: 350 кофе с молоком")


@dp.message(F.text == "💰 Доход")
@private
async def btn_income(msg: Message, state: FSMContext):
    await state.clear()
    await state.set_state(St.inc_amount)
    await msg.answer("💰 Откуда доход? Напиши сумму и источник:\n"
                     "например: 50000 зарплата")


@dp.message(F.text == "💵 Бюджет")
@private
async def btn_budget(msg: Message, state: FSMContext):
    await state.clear()
    await msg.answer(budget_text(), reply_markup=MAIN_KB)


@dp.message(F.text == "🐷 Копилки")
@private
async def btn_jars(msg: Message, state: FSMContext):
    await state.clear()
    await msg.answer(jars_text(), reply_markup=jars_keyboard())


@dp.message(F.text == "🤝 Долги")
@private
async def btn_debts(msg: Message, state: FSMContext):
    await state.clear()
    await msg.answer(debts_text() + "\nВыбери человека:",
                     reply_markup=debt_keyboard())


@dp.message(F.text == "📊 Отчёт")
@private
async def btn_report(msg: Message, state: FSMContext):
    await state.clear()
    await msg.answer("За какой месяц показать сводку?",
                     reply_markup=report_keyboard())


@dp.message(F.text == "📂 Категории")
@private
async def btn_categories(msg: Message, state: FSMContext):
    await state.clear()
    await msg.answer(categories_text(), reply_markup=categories_menu_kb())


@dp.message(F.text == "📋 Последние")
@private
async def btn_last(msg: Message, state: FSMContext):
    await state.clear()
    text, kb = entries_view()
    await msg.answer(text, reply_markup=kb)


@dp.message(F.text == "🗑 Сброс")
@private
async def btn_reset(msg: Message, state: FSMContext):
    await state.clear()
    counts = {
        "записей": cur.execute("SELECT COUNT(*) FROM entries").fetchone()[0],
        "операций с копилками":
            cur.execute("SELECT COUNT(*) FROM jar_ops").fetchone()[0],
        "долгов": cur.execute("SELECT COUNT(*) FROM debts").fetchone()[0],
        "контактов":
            cur.execute("SELECT COUNT(*) FROM contacts").fetchone()[0],
    }
    text = ("⚠️ Что стереть?\n\nСейчас в базе:\n" + "\n".join(
        f"  • {k}: {v}" for k, v in counts.items()) +
        "\n\nКопилки как список (Аня/Настя/Наша) останутся, "
        "но их балансы обнулятся.")
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🧹 Стереть только этот месяц",
                              callback_data="reset:month")],
        [InlineKeyboardButton(text="💣 Стереть ВСЁ",
                              callback_data="reset:all")],
        [InlineKeyboardButton(text="❌ Ничего не стирать",
                              callback_data="reset:no")],
    ])
    await msg.answer(text, reply_markup=kb)


# ---------------- состояния ----------------

@dp.message(St.exp_amount, F.text)
@private
async def st_exp_amount(msg: Message, state: FSMContext):
    uid = msg.from_user.id
    amount, desc = parse_amount_desc(msg.text or "")
    if not amount or not desc:
        await msg.answer("Нужны и сумма, и описание. Напиши так:\n"
                         "350 кофе с молоком")
        return
    uname = msg.from_user.first_name or "Кто-то"
    await state.clear()
    PENDING[uid] = {"kind": "expense", "amount": amount, "desc": desc}
    await msg.answer(f"💸 Расход {money(amount)} — «{desc}».\n"
                     "Выбери категорию:", reply_markup=cat_keyboard())


@dp.message(St.inc_amount, F.text)
@private
async def st_inc_amount(msg: Message, state: FSMContext):
    uid = msg.from_user.id
    uname = msg.from_user.first_name or "Кто-то"
    amount, desc = parse_amount_desc(msg.text or "")
    if not amount or not desc:
        await msg.answer("Нужны и сумма, и источник. Напиши так:\n"
                         "50000 зарплата")
        return
    await state.clear()
    eid = save_entry(uid, uname, "income", amount, None, desc)
    await msg.answer(f"✅ 💰 Доход: {money(amount)}\n«{desc}»",
                     reply_markup=saved_kb(eid))
    await notify(uid, uname, f"💰 Доход: {money(amount)} «{desc}»")


@dp.message(St.jar_op, F.text)
@private
async def st_jar_op(msg: Message, state: FSMContext):
    uid = msg.from_user.id
    uname = msg.from_user.first_name or "Кто-то"
    data = await state.get_data()
    jid, sign = data["jar"], data["sign"]
    m = re.match(r"\s*([\d\s.,]+)\s*(.*)", msg.text or "")
    if not m:
        await msg.answer("Напиши сумму, например: 500")
        return
    amount = parse_amount(m.group(1))
    if not amount:
        await msg.answer("Не понял сумму, напиши ещё раз, например: 500")
        return
    await state.clear()
    name, goal, _ = jar_info(jid)
    cur.execute(
        "INSERT INTO jar_ops(ts, user_id, jar_id, amount, note) "
        "VALUES(?,?,?,?,?)",
        (datetime.now().strftime("%Y-%m-%d %H:%M"), uid, jid,
         sign * amount, m.group(2).strip()))
    db.commit()
    _, _, bal = jar_info(jid)
    verb = "пополнила" if uname.lower().startswith("а") else "пополнил"
    if sign < 0:
        verb = "сняла из" if uname.lower().startswith("а") else "снял из"
    summary = (f"🐷 {uname} {verb} «{name}» {money(amount)}.\n"
               f"{bar(bal, goal)}")
    await msg.answer(summary, reply_markup=jars_keyboard())
    await notify(uid, uname, f"Копилка «{name}»: {bar(bal, goal)}")


@dp.message(St.jar_goal, F.text)
@private
async def st_jar_goal(msg: Message, state: FSMContext):
    data = await state.get_data()
    jid = data["jar"]
    goal = parse_amount(msg.text or "")
    if not goal:
        await msg.answer("Напиши цель числом, например: 30000")
        return
    await state.clear()
    cur.execute("UPDATE jars SET goal=? WHERE id=?", (goal, jid))
    db.commit()
    name, _, bal = jar_info(jid)
    await msg.answer(f"🎯 Цель копилки «{name}»: {money(goal)}\n"
                     f"{bar(bal, goal)}", reply_markup=jars_keyboard())


@dp.message(St.debt_amount, F.text)
@private
async def st_debt_amount(msg: Message, state: FSMContext):
    data = await state.get_data()
    cid, direction, who = data["cid"], data["direction"], data["who"]
    m = re.match(r"\s*([\d\s.,]+)\s*(.*)", msg.text or "")
    if not m:
        await msg.answer("Напиши сумму, например: 1000")
        return
    amount = parse_amount(m.group(1))
    if not amount:
        await msg.answer("Не понял сумму, напиши ещё раз, например: 1000")
        return
    await state.update_data(amount=amount)
    await state.set_state(St.debt_due)
    await msg.answer("🗓 До какого числа возвращать? Выбери кнопку или "
                     "напиши дату (например 05.12 или 05.12.2026):",
                     reply_markup=due_keyboard())


@dp.message(St.debt_due, F.text)
@private
async def st_debt_due(msg: Message, state: FSMContext):
    uid = msg.from_user.id
    uname = msg.from_user.first_name or "Кто-то"
    data = await state.get_data()
    due = parse_date_input(msg.text)
    if not due:
        await msg.answer("Не поняла дату. Напиши в формате 05.12 или "
                         "05.12.2026 — либо выбери кнопку.")
        return
    await state.clear()
    cid, direction, who, amount = (data["cid"], data["direction"],
                                   data["who"], data["amount"])
    if direction in ("back_owe", "back_we"):
        amount = -amount
        direction = "owe_us" if direction == "back_owe" else "we_owe"
    save_debt(uid, cid, direction, amount, who, due)
    name = contact_name(cid)
    summary = debt_summary(direction, name, abs(amount), who, due)
    await msg.answer(summary + "\n\n" + contact_balance_text(cid),
                     reply_markup=debt_keyboard())
    await notify(uid, uname, summary)


@dp.message(St.new_contact, F.text)
@private
async def st_new_contact(msg: Message, state: FSMContext):
    name = (msg.text or "").strip()[:40]
    if not name or name.startswith("/"):
        await msg.answer("Напиши имя человека, например: Саша")
        return
    await state.clear()
    cur.execute("INSERT OR IGNORE INTO contacts(name) VALUES(?)", (name,))
    db.commit()
    cid = cur.execute("SELECT id FROM contacts WHERE name=?",
                      (name,)).fetchone()[0]
    await msg.answer(f"🤝 {name} сохранён. Что делаем?",
                     reply_markup=dir_keyboard(cid))


@dp.message(St.edit_amount, F.text)
@private
async def st_edit_amount(msg: Message, state: FSMContext):
    data = await state.get_data()
    eid = data["eid"]
    amount = parse_amount(msg.text or "")
    if not amount:
        await msg.answer("Напиши новую сумму числом, например: 350")
        return
    await state.clear()
    cur.execute("UPDATE entries SET amount=? WHERE id=?", (amount, eid))
    db.commit()
    await msg.answer(f"✅ Сумма изменена на {money(amount)}")
    text, kb = entries_view()
    await msg.answer(text, reply_markup=kb)


@dp.message(St.edit_desc, F.text)
@private
async def st_edit_desc(msg: Message, state: FSMContext):
    data = await state.get_data()
    eid = data["eid"]
    desc = (msg.text or "").strip()
    if not desc or desc.startswith("/"):
        await msg.answer("Напиши новое описание, например: кофе с собой")
        return
    await state.clear()
    cur.execute("UPDATE entries SET description=? WHERE id=?", (desc, eid))
    db.commit()
    await msg.answer("✅ Описание обновлено")
    text, kb = entries_view()
    await msg.answer(text, reply_markup=kb)


# ---------------- команды ----------------

@dp.message(F.text.startswith("/расход"))
@private
async def cmd_expense(msg: Message, state: FSMContext):
    await state.clear()
    uid = msg.from_user.id
    uname = msg.from_user.first_name or "Кто-то"
    _, _, args = msg.text.partition(" ")
    if not args.strip():
        await state.set_state(St.exp_amount)
        await msg.answer("💸 Напиши сумму и описание:\n"
                         "например: 350 кофе с молоком")
        return
    res = add_entry_flow(uid, uname, "expense", args)
    await msg.answer(res[0], reply_markup=res[1])


@dp.message(F.text.startswith("/доход"))
@private
async def cmd_income(msg: Message, state: FSMContext):
    await state.clear()
    uid = msg.from_user.id
    uname = msg.from_user.first_name or "Кто-то"
    _, _, args = msg.text.partition(" ")
    if not args.strip():
        await state.set_state(St.inc_amount)
        await msg.answer("💰 Напиши сумму и источник:\n"
                         "например: 50000 зарплата")
        return
    res = add_entry_flow(uid, uname, "income", args)
    await msg.answer(res[0], reply_markup=res[1])
    if res[0].startswith("✅"):
        await notify(uid, uname, res[0][2:])


@dp.message(F.text.startswith("/отчет"))
@private
async def cmd_report(msg: Message, state: FSMContext):
    await state.clear()
    _, _, args = msg.text.partition(" ")
    await msg.answer(report_text(1 if "прошл" in args.lower() else 0))


@dp.message(F.text.startswith("/копилки"))
@private
async def cmd_jars(msg: Message, state: FSMContext):
    await state.clear()
    await msg.answer(jars_text(), reply_markup=jars_keyboard())


@dp.message(F.text.in_({"/start", "/помощь"}))
@private
async def cmd_start(msg: Message, state: FSMContext):
    await state.clear()
    await msg.answer("Привет! Это закрытый бот семейного бюджета.\n\n"
                     + HELP, reply_markup=MAIN_KB)


# ---------------- свободный текст ----------------

@dp.message(F.text)
@private
async def text_other(msg: Message, state: FSMContext):
    uid = msg.from_user.id
    uname = msg.from_user.first_name or "Кто-то"
    text = (msg.text or "").strip()
    if text.startswith("/"):
        await msg.answer("Неизвестная команда. Пользуйся кнопками меню 👇",
                         reply_markup=MAIN_KB)
        return
    if uid in PENDING:
        name = text[:40]
        cur.execute("INSERT OR IGNORE INTO categories(name) VALUES(?)",
                    (name,))
        db.commit()
        cid = cur.execute("SELECT id FROM categories WHERE name=?",
                          (name,)).fetchone()[0]
        p = PENDING.pop(uid)
        eid = save_entry(uid, uname, p["kind"], p["amount"], cid, p["desc"])
        label = "💸 Расход" if p["kind"] == "expense" else "💰 Доход"
        await msg.answer(
            f"✅ {label}: {money(p['amount'])} — «{p['desc']}»\n"
            f"📂 Категория: {name}", reply_markup=saved_kb(eid))
        await notify(uid, uname,
                     f"{label}: {money(p['amount'])} «{p['desc']}» ({name})")
        return
    if uid in CAT_ONLY:
        CAT_ONLY.pop(uid)
        name = text[:40]
        cur.execute("INSERT OR IGNORE INTO categories(name) VALUES(?)",
                    (name,))
        db.commit()
        await msg.answer(f"📂 Категория «{name}» добавлена.")
        await msg.answer(categories_text(), reply_markup=categories_menu_kb())
        return
    st = await state.get_state()
    if st:
        return
    await msg.answer("Не понял 🙂 Пользуйся кнопками меню внизу.",
                     reply_markup=MAIN_KB)


# ---------------- кнопки-колбэки ----------------

@dp.callback_query(F.data == "menu")
@private
async def cb_menu(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    PENDING.pop(cb.from_user.id, None)
    DELETE_MODE.pop(cb.from_user.id, None)
    await cb.message.answer("Главное меню 👇", reply_markup=MAIN_KB)
    await cb.answer()


@dp.callback_query(F.data.startswith("cat:"))
@private
async def cb_cat(cb: CallbackQuery):
    uid = cb.from_user.id
    cid = int(cb.data[4:])
    if DELETE_MODE.pop(uid, None):
        cur.execute("UPDATE entries SET cat_id=NULL WHERE cat_id=?", (cid,))
        cur.execute("DELETE FROM categories WHERE id=?", (cid,))
        db.commit()
        await cb.answer("🗑 Удалено")
        await cb.message.answer(categories_text(),
                                reply_markup=categories_menu_kb())
        return
    p = PENDING.pop(uid, None)
    if not p:
        await cb.answer("Эта запись уже сохранена")
        return
    uname = cb.from_user.first_name or "Кто-то"
    cname = cat_name(cid)
    eid = save_entry(uid, uname, p["kind"], p["amount"], cid, p["desc"])
    label = "💸 Расход" if p["kind"] == "expense" else "💰 Доход"
    text = (f"✅ {label}: {money(p['amount'])} — «{p['desc']}»\n"
            f"📂 Категория: {cname}")
    try:
        await cb.message.edit_text(text, reply_markup=saved_kb(eid))
    except Exception:
        await cb.message.answer(text, reply_markup=saved_kb(eid))
    await notify(uid, uname,
                 f"{label}: {money(p['amount'])} «{p['desc']}» ({cname})")
    await cb.answer()


@dp.callback_query(F.data == "cancelexp")
@private
async def cb_cancelexp(cb: CallbackQuery):
    PENDING.pop(cb.from_user.id, None)
    try:
        await cb.message.edit_text("❌ Запись отменена")
    except Exception:
        await cb.message.answer("❌ Запись отменена")
    await cb.answer()


@dp.callback_query(F.data == "newcat")
@private
async def cb_newcat(cb: CallbackQuery):
    if cb.from_user.id in PENDING:
        await cb.message.edit_text("Напиши название новой категории:")
    await cb.answer()


@dp.callback_query(F.data == "cat_add")
@private
async def cb_cat_add(cb: CallbackQuery):
    CAT_ONLY[cb.from_user.id] = True
    await cb.message.answer("Напиши название новой категории:")
    await cb.answer()


@dp.callback_query(F.data == "cat_del")
@private
async def cb_cat_del(cb: CallbackQuery):
    DELETE_MODE[cb.from_user.id] = True
    cats = cur.execute("SELECT id, name FROM categories "
                       "ORDER BY name").fetchall()
    rows = [InlineKeyboardButton(text=n, callback_data=f"cat:{cid}")
            for cid, n in cats]
    buttons = [rows[i:i + 2] for i in range(0, len(rows), 2)]
    buttons.append([InlineKeyboardButton(text="⬅️ Назад",
                                         callback_data="cats")])
    await cb.message.answer("Какую категорию удалить?",
                            reply_markup=InlineKeyboardMarkup(
                                inline_keyboard=buttons))
    await cb.answer()


@dp.callback_query(F.data == "cats")
@private
async def cb_cats_back(cb: CallbackQuery):
    DELETE_MODE.pop(cb.from_user.id, None)
    await cb.message.answer(categories_text(),
                            reply_markup=categories_menu_kb())
    await cb.answer()


@dp.callback_query(F.data.startswith("cancel:"))
@private
async def cb_cancel(cb: CallbackQuery):
    eid = int(cb.data.split(":")[1])
    cur.execute("DELETE FROM entries WHERE id=?", (eid,))
    db.commit()
    try:
        await cb.message.edit_text("↩️ Запись отменена")
    except Exception:
        await cb.message.answer("↩️ Запись отменена")
    await cb.answer()


@dp.callback_query(F.data.startswith("jar:"))
@private
async def cb_jar(cb: CallbackQuery):
    jid = int(cb.data[4:])
    name, goal, bal = jar_info(jid)
    if not name:
        await cb.answer("Копилка не найдена")
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ Пополнить",
                              callback_data=f"jop:{jid}:1"),
         InlineKeyboardButton(text="➖ Снять",
                              callback_data=f"jop:{jid}:-1")],
        [InlineKeyboardButton(text="🎯 Изменить цель",
                              callback_data=f"jgoal:{jid}")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="jars")],
    ])
    try:
        await cb.message.edit_text(f"🐷 {name}\n{bar(bal, goal)}",
                                   reply_markup=kb)
    except Exception:
        await cb.message.answer(f"🐷 {name}\n{bar(bal, goal)}",
                                reply_markup=kb)
    await cb.answer()


@dp.callback_query(F.data.startswith("jop:"))
@private
async def cb_jop(cb: CallbackQuery, state: FSMContext):
    _, jid, sign = cb.data.split(":")
    await state.set_state(St.jar_op)
    await state.update_data(jar=int(jid), sign=int(sign))
    await cb.message.answer("Напиши сумму (и комментарий, если хочешь):\n"
                            "например: 500 на отпуск")
    await cb.answer()


@dp.callback_query(F.data.startswith("jgoal:"))
@private
async def cb_jgoal(cb: CallbackQuery, state: FSMContext):
    jid = int(cb.data[6:])
    await state.set_state(St.jar_goal)
    await state.update_data(jar=jid)
    await cb.message.answer("Напиши новую цель в рублях, например: 30000")
    await cb.answer()


@dp.callback_query(F.data == "jars")
@private
async def cb_jars_back(cb: CallbackQuery):
    try:
        await cb.message.edit_text(jars_text(),
                                   reply_markup=jars_keyboard())
    except Exception:
        await cb.message.answer(jars_text(), reply_markup=jars_keyboard())
    await cb.answer()


@dp.callback_query(F.data.startswith("p:"))
@private
async def cb_person(cb: CallbackQuery):
    cid = int(cb.data[2:])
    name = contact_name(cid)
    if not name:
        await cb.answer("Контакт не найден")
        return
    try:
        await cb.message.edit_text(
            f"🤝 {name}\n{contact_balance_text(cid)}\n\nЧто делаем?",
            reply_markup=dir_keyboard(cid))
    except Exception:
        await cb.message.answer(
            f"🤝 {name}\n{contact_balance_text(cid)}\n\nЧто делаем?",
            reply_markup=dir_keyboard(cid))
    await cb.answer()


@dp.callback_query(F.data == "pnew")
@private
async def cb_pnew(cb: CallbackQuery, state: FSMContext):
    await state.set_state(St.new_contact)
    await cb.message.answer("Напиши имя человека, например: Саша")
    await cb.answer()


@dp.callback_query(F.data == "debts")
@private
async def cb_debts_back(cb: CallbackQuery):
    try:
        await cb.message.edit_text(debts_text() + "\nВыбери человека:",
                                   reply_markup=debt_keyboard())
    except Exception:
        await cb.message.answer(debts_text() + "\nВыбери человека:",
                                reply_markup=debt_keyboard())
    await cb.answer()


@dp.callback_query(F.data.startswith("dir:"))
@private
async def cb_dir(cb: CallbackQuery, state: FSMContext):
    _, cid, direction = cb.data.split(":")
    await state.set_state(St.debt_who)
    await state.update_data(cid=int(cid), direction=direction)
    name = contact_name(int(cid))
    prompts = {
        "owe_us": f"Кто передал деньги {name}?",
        "we_owe": f"Кто записывает: мы взяли у {name} в долг.",
        "back_owe": f"Кто отмечает: {name} вернул(а) нам часть долга.",
        "back_we": "Кто отмечает: мы вернули часть долга.",
    }
    await cb.message.answer(prompts.get(direction, "Кто из нас это сделал?")
                            + "\nВыбери:", reply_markup=who_keyboard(
                                int(cid), direction))
    await cb.answer()


@dp.callback_query(F.data.startswith("who:"))
@private
async def cb_who(cb: CallbackQuery, state: FSMContext):
    _, cid, direction, idx = cb.data.split(":")
    who = WHO_NAMES[int(idx)]
    await state.update_data(cid=int(cid), direction=direction, who=who)
    await state.set_state(St.debt_amount)
    await cb.message.answer(f"Отмечено: {who}. Теперь напиши сумму "
                            "(и комментарий, если хочешь):\n"
                            "например: 1000 заправка")
    await cb.answer()


@dp.callback_query(F.data.startswith("due:"))
@private
async def cb_due(cb: CallbackQuery, state: FSMContext):
    uid = cb.from_user.id
    data = await state.get_data()
    preset = cb.data[4:]
    if preset == "custom":
        await cb.message.answer("Напиши дату, например 05.12 или 05.12.2026")
        await cb.answer()
        return
    if preset == "w":
        due = (datetime.now() + timedelta(days=7)).strftime("%Y-%m-%d")
    elif preset == "m":
        due = (datetime.now() + timedelta(days=30)).strftime("%Y-%m-%d")
    else:
        due = ""
    await state.clear()
    cid, direction, who, amount = (data["cid"], data["direction"],
                                   data["who"], data["amount"])
    if direction in ("back_owe", "back_we"):
        amount = -amount
        direction = "owe_us" if direction == "back_owe" else "we_owe"
    save_debt(uid, cid, direction, amount, who, due)
    name = contact_name(cid)
    summary = debt_summary(direction, name, abs(amount), who, due)
    await cb.message.answer(summary + "\n\n" + contact_balance_text(cid),
                            reply_markup=debt_keyboard())
    await notify(uid, cb.from_user.first_name or "Кто-то", summary)
    await cb.answer()


@dp.callback_query(F.data.startswith("rep:"))
@private
async def cb_rep(cb: CallbackQuery):
    await cb.message.answer(report_text(int(cb.data[4:])))
    await cb.answer()


@dp.callback_query(F.data.startswith("e:"))
@private
async def cb_entry(cb: CallbackQuery):
    eid = int(cb.data[2:])
    row = cur.execute(
        "SELECT e.ts, e.user, e.kind, e.amount, COALESCE(c.name,''), "
        "e.description FROM entries e LEFT JOIN categories c "
        "ON c.id=e.cat_id WHERE e.id=?", (eid,)).fetchone()
    if not row:
        await cb.answer("Запись уже удалена")
        return
    ts, u, k, a, cn, d = row
    sign = "−" if k == "expense" else "+"
    text = (f"Запись #{eid}: {ts[8:10]}.{ts[5:7]} {u}: "
            f"{sign}{money(a)} {cn} «{d}»")
    try:
        await cb.message.edit_text(text, reply_markup=entry_menu_kb(eid))
    except Exception:
        await cb.message.answer(text, reply_markup=entry_menu_kb(eid))
    await cb.answer()


@dp.callback_query(F.data == "eback")
@private
async def cb_eback(cb: CallbackQuery):
    text, kb = entries_view()
    try:
        await cb.message.edit_text(text, reply_markup=kb)
    except Exception:
        await cb.message.answer(text, reply_markup=kb)
    await cb.answer()


@dp.callback_query(F.data.startswith("edel:"))
@private
async def cb_edel(cb: CallbackQuery):
    eid = int(cb.data[5:])
    cur.execute("DELETE FROM entries WHERE id=?", (eid,))
    db.commit()
    try:
        await cb.message.edit_text("🗑 Запись удалена")
    except Exception:
        await cb.message.answer("🗑 Запись удалена")
    await cb.answer()


@dp.callback_query(F.data.startswith("eamount:"))
@private
async def cb_eamount(cb: CallbackQuery, state: FSMContext):
    await state.set_state(St.edit_amount)
    await state.update_data(eid=int(cb.data[8:]))
    await cb.message.answer("Напиши новую сумму числом, например: 350")
    await cb.answer()


@dp.callback_query(F.data.startswith("edesc:"))
@private
async def cb_edesc(cb: CallbackQuery, state: FSMContext):
    await state.set_state(St.edit_desc)
    await state.update_data(eid=int(cb.data[6:]))
    await cb.message.answer("Напиши новое описание, например: кофе с собой")
    await cb.answer()


# ---------------- сброс ----------------

@dp.callback_query(F.data.startswith("reset:"))
@private
async def cb_reset(cb: CallbackQuery, state: FSMContext):
    uid = cb.from_user.id
    uname = cb.from_user.first_name or "Кто-то"
    action = cb.data[6:]
    await state.clear()
    PENDING.pop(uid, None)
    if action == "no":
        try:
            await cb.message.edit_text("❌ Отменено, ничего не стёрто.")
        except Exception:
            await cb.message.answer("❌ Отменено, ничего не стёрто.")
        await cb.answer()
        return
    if action == "all":
        reset_all()
        done = ("💣 База стёрта полностью: записи, копилки, долги, "
                "контакты. Категории и копилки вернулись к стартовым.")
    else:
        reset_month()
        done = ("🧹 Записи этого месяца стёрты: расходы, доходы, "
                "операции с копилками и долги за текущий месяц.")
    try:
        await cb.message.edit_text(done)
    except Exception:
        await cb.message.answer(done)
    await notify(uid, uname, "Сброс данных: " + done.split(" ", 1)[1])
    await cb.answer()


@dp.callback_query()
@private
async def cb_fallback(cb: CallbackQuery):
    await cb.answer()


async def main():
    init_db()
    asyncio.create_task(reminder_loop())
    await dp.start_polling(bot)


if __name__ == "__main__":
    print("Бот запущен")
    asyncio.run(main())
