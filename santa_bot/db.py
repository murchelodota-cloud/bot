"""Хранилище игр «Тайный Санта» (SQLite, без внешних зависимостей)."""
import os
import random
import secrets
import sqlite3
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS games (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    code TEXT UNIQUE NOT NULL,
    title TEXT NOT NULL,
    budget TEXT DEFAULT '',
    date TEXT DEFAULT '',
    rules TEXT DEFAULT '',
    owner_id INTEGER NOT NULL,
    drawn INTEGER DEFAULT 0,
    created INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS players (
    game_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    wishes TEXT DEFAULT '',
    target_id INTEGER,
    sent INTEGER DEFAULT 0,
    received INTEGER DEFAULT 0,
    PRIMARY KEY (game_id, user_id)
);
CREATE TABLE IF NOT EXISTS exclusions (
    game_id INTEGER NOT NULL,
    a INTEGER NOT NULL,
    b INTEGER NOT NULL,
    PRIMARY KEY (game_id, a, b)
);
CREATE TABLE IF NOT EXISTS chats (
    chat_id INTEGER PRIMARY KEY,
    title TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS chat_stats (
    chat_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    msgs INTEGER DEFAULT 0,
    first_seen INTEGER NOT NULL,
    PRIMARY KEY (chat_id, user_id)
);
"""

# Колонки, добавленные после первой версии: докидываются в уже существующую базу.
MIGRATIONS = [
    ("games", "price_from", "INTEGER"),
    ("games", "price_to", "INTEGER"),
    ("games", "chat_id", "INTEGER DEFAULT 0"),
    ("games", "chat_title", "TEXT DEFAULT ''"),
    ("games", "min_msgs", "INTEGER DEFAULT 50"),
    ("games", "min_days", "INTEGER DEFAULT 7"),
    ("players", "gift_type", "TEXT DEFAULT ''"),
    ("players", "gift_details", "TEXT DEFAULT ''"),
    ("players", "pvz", "TEXT DEFAULT ''"),
]
GAME_FIELDS = ("title", "date", "rules", "price_from", "price_to", "min_msgs", "min_days")


class DB:
    def __init__(self, path: str, stats_path: str = ""):
        """stats_path — необязательная база бота-модератора (таблица users: chat_id, user_id, msgs, joined_at),
        из которой берётся история сообщений, накопленная до появления этого бота в чате."""
        self.stats_path = stats_path
        self.c = sqlite3.connect(path)
        self.c.row_factory = sqlite3.Row
        self.c.executescript(SCHEMA)
        for table, col, decl in MIGRATIONS:
            if col not in [r["name"] for r in self.c.execute(f"PRAGMA table_info({table})")]:
                self.c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
        self.c.commit()

    def _q(self, sql, *a):
        cur = self.c.execute(sql, a)
        self.c.commit()
        return cur

    # ---------- игры ----------
    def create_game(self, owner_id: int, title: str, price_from, price_to, date: str) -> int:
        code = secrets.token_urlsafe(6).replace("-", "x").replace("_", "y")
        return self._q(
            "INSERT INTO games (code, title, price_from, price_to, date, owner_id, created) VALUES (?,?,?,?,?,?,?)",
            code, title, price_from, price_to, date, owner_id, int(time.time()),
        ).lastrowid

    def game(self, game_id: int):
        return self._q("SELECT * FROM games WHERE id=?", game_id).fetchone()

    def game_by_code(self, code: str):
        return self._q("SELECT * FROM games WHERE code=?", code).fetchone()

    def games_of(self, user_id: int):
        return self._q(
            "SELECT DISTINCT g.* FROM games g LEFT JOIN players p ON p.game_id=g.id "
            "WHERE g.owner_id=? OR p.user_id=? ORDER BY g.id DESC",
            user_id, user_id,
        ).fetchall()

    def set_game_field(self, game_id: int, field: str, value):
        assert field in GAME_FIELDS
        self._q(f"UPDATE games SET {field}=? WHERE id=?", value, game_id)

    def set_game_chat(self, game_id: int, chat_id: int, title: str):
        self._q("UPDATE games SET chat_id=?, chat_title=? WHERE id=?", chat_id, title, game_id)

    def delete_game(self, game_id: int):
        for t, col in (("players", "game_id"), ("exclusions", "game_id"), ("games", "id")):
            self._q(f"DELETE FROM {t} WHERE {col}=?", game_id)

    # ---------- участники ----------
    def players(self, game_id: int):
        return self._q("SELECT * FROM players WHERE game_id=? ORDER BY rowid", game_id).fetchall()

    def player(self, game_id: int, user_id: int):
        return self._q("SELECT * FROM players WHERE game_id=? AND user_id=?", game_id, user_id).fetchone()

    def santa_of(self, game_id: int, user_id: int):
        """Кто дарит подарок этому участнику."""
        return self._q("SELECT * FROM players WHERE game_id=? AND target_id=?", game_id, user_id).fetchone()

    def save_player(self, game_id: int, user_id: int, name: str, wishes: str,
                    gift_type: str = "", gift_details: str = "", pvz: str = ""):
        if self.player(game_id, user_id):
            self._q("UPDATE players SET name=?, wishes=?, gift_type=?, gift_details=?, pvz=? WHERE game_id=? AND user_id=?",
                    name, wishes, gift_type, gift_details, pvz, game_id, user_id)
        else:
            self._q("INSERT INTO players (game_id, user_id, name, wishes, gift_type, gift_details, pvz) VALUES (?,?,?,?,?,?,?)",
                    game_id, user_id, name, wishes, gift_type, gift_details, pvz)

    def remove_player(self, game_id: int, user_id: int):
        self._q("DELETE FROM players WHERE game_id=? AND user_id=?", game_id, user_id)
        self._q("DELETE FROM exclusions WHERE game_id=? AND (a=? OR b=?)", game_id, user_id, user_id)

    def mark(self, game_id: int, user_id: int, field: str):
        assert field in ("sent", "received")
        self._q(f"UPDATE players SET {field}=1 WHERE game_id=? AND user_id=?", game_id, user_id)

    # ---------- чаты и активность ----------
    def touch_chat(self, chat_id: int, title: str):
        self._q("INSERT INTO chats (chat_id, title) VALUES (?,?) ON CONFLICT(chat_id) DO UPDATE SET title=excluded.title",
                chat_id, title)

    def forget_chat(self, chat_id: int):
        self._q("DELETE FROM chats WHERE chat_id=?", chat_id)

    def chats(self):
        return self._q("SELECT * FROM chats ORDER BY title").fetchall()

    def count_message(self, chat_id: int, user_id: int):
        self._q("INSERT INTO chat_stats (chat_id, user_id, msgs, first_seen) VALUES (?,?,1,?) "
                "ON CONFLICT(chat_id, user_id) DO UPDATE SET msgs=msgs+1", chat_id, user_id, int(time.time()))

    def chat_stat(self, chat_id: int, user_id: int) -> tuple[int, int | None]:
        """(сколько сообщений написал, когда впервые замечен в чате). Берётся лучшее из своей
        статистики и статистики бота-модератора, если она подключена."""
        r = self._q("SELECT msgs, first_seen FROM chat_stats WHERE chat_id=? AND user_id=?", chat_id, user_id).fetchone()
        msgs, first = (r["msgs"], r["first_seen"]) if r else (0, None)
        if self.stats_path and os.path.exists(self.stats_path):
            try:
                ext = sqlite3.connect(f"file:{self.stats_path}?mode=ro", uri=True, timeout=2)
                row = ext.execute("SELECT msgs, joined_at FROM users WHERE chat_id=? AND user_id=?", (chat_id, user_id)).fetchone()
                ext.close()
                if row:
                    msgs = max(msgs, row[0] or 0)
                    known = [t for t in (first, row[1]) if t]
                    first = min(known) if known else None
            except sqlite3.Error:
                pass  # чужая база недоступна — считаем только по своей
        return msgs, first

    # ---------- исключения ----------
    def exclusions(self, game_id: int):
        return [(r["a"], r["b"]) for r in self._q("SELECT a, b FROM exclusions WHERE game_id=?", game_id)]

    def add_exclusion(self, game_id: int, a: int, b: int):
        a, b = sorted((a, b))
        self._q("INSERT OR IGNORE INTO exclusions (game_id, a, b) VALUES (?,?,?)", game_id, a, b)

    def del_exclusion(self, game_id: int, a: int, b: int):
        a, b = sorted((a, b))
        self._q("DELETE FROM exclusions WHERE game_id=? AND a=? AND b=?", game_id, a, b)

    # ---------- жеребьёвка ----------
    def draw(self, game_id: int) -> bool:
        ids = [p["user_id"] for p in self.players(game_id)]
        pairs = make_draw(ids, self.exclusions(game_id))
        if not pairs:
            return False
        for giver, receiver in pairs.items():
            self.c.execute("UPDATE players SET target_id=?, sent=0, received=0 WHERE game_id=? AND user_id=?", (receiver, game_id, giver))
        self.c.execute("UPDATE games SET drawn=1 WHERE id=?", (game_id,))
        self.c.commit()
        return True


def make_draw(ids: list[int], exclusions: list[tuple[int, int]]) -> dict[int, int] | None:
    """Каждому — ровно один подопечный, не он сам и не из списка исключений
    (исключение действует в обе стороны). None, если так распределить нельзя."""
    banned = {(a, b) for a, b in exclusions} | {(b, a) for a, b in exclusions}
    options = {g: [r for r in ids if r != g and (g, r) not in banned] for g in ids}
    for opts in options.values():
        random.shuffle(opts)
    order = sorted(ids, key=lambda g: (len(options[g]), random.random()))
    result: dict[int, int] = {}
    taken: set[int] = set()

    def place(i: int) -> bool:
        if i == len(order):
            return True
        g = order[i]
        for r in options[g]:
            if r in taken:
                continue
            taken.add(r)
            result[g] = r
            if place(i + 1):
                return True
            taken.discard(r)
            del result[g]
        return False

    return result if len(ids) >= 2 and place(0) else None
