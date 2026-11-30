"""Хранилище игр «Тайный Санта» (SQLite, без внешних зависимостей)."""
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
"""


class DB:
    def __init__(self, path: str):
        self.c = sqlite3.connect(path)
        self.c.row_factory = sqlite3.Row
        self.c.executescript(SCHEMA)
        self.c.commit()

    def _q(self, sql, *a):
        cur = self.c.execute(sql, a)
        self.c.commit()
        return cur

    # ---------- игры ----------
    def create_game(self, owner_id: int, title: str, budget: str, date: str, rules: str = "") -> int:
        code = secrets.token_urlsafe(6).replace("-", "x").replace("_", "y")
        return self._q(
            "INSERT INTO games (code, title, budget, date, rules, owner_id, created) VALUES (?,?,?,?,?,?,?)",
            code, title, budget, date, rules, owner_id, int(time.time()),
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

    def set_game_field(self, game_id: int, field: str, value: str):
        assert field in ("title", "budget", "date", "rules")
        self._q(f"UPDATE games SET {field}=? WHERE id=?", value, game_id)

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

    def save_player(self, game_id: int, user_id: int, name: str, wishes: str):
        if self.player(game_id, user_id):
            self._q("UPDATE players SET name=?, wishes=? WHERE game_id=? AND user_id=?", name, wishes, game_id, user_id)
        else:
            self._q("INSERT INTO players (game_id, user_id, name, wishes) VALUES (?,?,?,?)", game_id, user_id, name, wishes)

    def remove_player(self, game_id: int, user_id: int):
        self._q("DELETE FROM players WHERE game_id=? AND user_id=?", game_id, user_id)
        self._q("DELETE FROM exclusions WHERE game_id=? AND (a=? OR b=?)", game_id, user_id, user_id)

    def mark(self, game_id: int, user_id: int, field: str):
        assert field in ("sent", "received")
        self._q(f"UPDATE players SET {field}=1 WHERE game_id=? AND user_id=?", game_id, user_id)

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
