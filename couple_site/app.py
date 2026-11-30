"""Сайт для двоих: узнавание друг друга, желания с совпадениями, планы.

Два пользователя, вход по личной ссылке /enter/<token>. Данные в SQLite (DATA_DIR/couple.db).
"""
import json
import os
import secrets
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse

BASE = Path(__file__).parent
DATA = Path(os.environ.get("DATA_DIR", BASE / "data"))
DATA.mkdir(parents=True, exist_ok=True)
DB = DATA / "couple.db"
BASE_URL = os.environ.get("BASE_URL", "").rstrip("/")
COOKIE = "sid"
SEED = json.loads((BASE / "seed.json").read_text(encoding="utf-8"))
MSK = timezone(timedelta(hours=3))  # один календарь для обоих
VOTES = {"want", "maybe", "no"}
VERDICTS = {"hit", "near", "miss"}

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


def connect():
    conn = sqlite3.connect(DB, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def init():
    conn = connect()
    with conn:
        conn.executescript(
            """
            create table if not exists users(id integer primary key, token text unique not null, name text not null default '');
            create table if not exists settings(key text primary key, value text not null);
            create table if not exists questions(id integer primary key autoincrement, deck text not null, text text not null, author_id integer, created integer not null);
            create table if not exists answers(question_id integer not null, user_id integer not null, own text not null, guess text not null, created integer not null, primary key(question_id, user_id));
            create table if not exists verdicts(question_id integer not null, rater_id integer not null, verdict text not null, primary key(question_id, rater_id));
            create table if not exists wishes(id integer primary key autoincrement, cat text not null, text text not null, author_id integer, created integer not null);
            create table if not exists votes(wish_id integer not null, user_id integer not null, vote text not null, primary key(wish_id, user_id));
            create table if not exists plans(id integer primary key autoincrement, wish_id integer, text text not null, date text not null default '', done integer not null default 0, note text not null default '', by_id integer not null, created integer not null, done_at integer);
            """
        )
        if not conn.execute("select 1 from users").fetchone():
            for uid in (1, 2):
                conn.execute("insert into users(id, token, name) values(?, ?, ?)",
                             (uid, secrets.token_urlsafe(18), SEED.get("names", {}).get(str(uid), "")))
        now = int(time.time())
        if not conn.execute("select 1 from questions").fetchone():
            for deck, items in SEED["questions"].items():
                conn.executemany("insert into questions(deck, text, created) values(?, ?, ?)", [(deck, t, now) for t in items])
        if not conn.execute("select 1 from wishes").fetchone():
            for cat, items in SEED["wishes"].items():
                conn.executemany("insert into wishes(cat, text, created) values(?, ?, ?)", [(cat, t, now) for t in items])
    links = entry_links(conn)
    conn.close()
    print("Личные ссылки для входа (никому, кроме вас двоих):", flush=True)
    for line in links:
        print("  " + line, flush=True)


def entry_links(conn):
    return [f"Человек {r['id']}: {BASE_URL}/enter/{r['token']}" for r in conn.execute("select id, token from users order by id")]


init()


def auth(request: Request, conn):
    token = request.cookies.get(COOKIE)
    row = conn.execute("select id, name from users where token = ?", (token,)).fetchone() if token else None
    if not row:
        raise HTTPException(401, "Открой свою личную ссылку для входа.")
    return row["id"]


def clean(value, limit, what, required=True):
    text = (value or "").strip() if isinstance(value, str) else ""
    if required and not text:
        raise HTTPException(400, f"Заполни поле: {what}.")
    if len(text) > limit:
        raise HTTPException(400, f"Слишком длинно: {what} (до {limit} знаков).")
    return text


def valid_date(value, allow_empty=True):
    text = (value or "").strip() if isinstance(value, str) else ""
    if not text:
        if allow_empty:
            return ""
        raise HTTPException(400, "Укажи дату.")
    try:
        time.strptime(text, "%Y-%m-%d")
    except ValueError:
        raise HTTPException(400, "Дата должна быть в формате ГГГГ-ММ-ДД.")
    return text


def wish_status(mine, theirs):
    if mine and theirs and mine != "no" and theirs != "no":
        return "match" if mine == theirs == "want" else "near"
    return "open"


def state(conn, uid):
    other = 3 - uid
    users = {r["id"]: r for r in conn.execute("select id, name from users")}
    met = conn.execute("select value from settings where key = 'met'").fetchone()
    answers = {(r["question_id"], r["user_id"]): r for r in conn.execute("select * from answers")}
    verdicts = {(r["question_id"], r["rater_id"]): r["verdict"] for r in conn.execute("select * from verdicts")}
    questions = []
    for q in conn.execute("select * from questions order by id"):
        mine, theirs = answers.get((q["id"], uid)), answers.get((q["id"], other))
        item = {
            "id": q["id"], "deck": q["deck"], "text": q["text"],
            "mine": {"own": mine["own"], "guess": mine["guess"]} if mine else None,
            "partner_answered": bool(theirs),
            "revealed": bool(mine and theirs),
        }
        if item["revealed"]:
            # Ответ партнёра уходит в браузер только после того, как ответили оба.
            item["theirs"] = {"own": theirs["own"], "guess": theirs["guess"]}
            item["my_verdict"] = verdicts.get((q["id"], uid))        # как я оценил(а) догадку партнёра обо мне
            item["their_verdict"] = verdicts.get((q["id"], other))   # как партнёр оценил мою догадку
        questions.append(item)

    votes = {(r["wish_id"], r["user_id"]): r["vote"] for r in conn.execute("select * from votes")}
    planned = {r["wish_id"] for r in conn.execute("select wish_id from plans where wish_id is not null")}
    wishes = []
    for w in conn.execute("select * from wishes order by id"):
        mine, theirs = votes.get((w["id"], uid)), votes.get((w["id"], other))
        wishes.append({
            "id": w["id"], "cat": w["cat"], "text": w["text"],
            "by": "me" if w["author_id"] == uid else ("partner" if w["author_id"] == other else None),
            "my_vote": mine,
            # Чужой голос не раскрывается: наружу идёт только итог, и только если никто не сказал «нет».
            "status": wish_status(mine, theirs),
            "planned": w["id"] in planned,
        })
    plans = [
        {"id": p["id"], "text": p["text"], "date": p["date"], "done": bool(p["done"]), "note": p["note"],
         "by": "me" if p["by_id"] == uid else "partner", "done_at": p["done_at"]}
        for p in conn.execute("select * from plans order by id desc")
    ]
    today = datetime.now(MSK).date()
    quote = SEED["quotes"][today.toordinal() % len(SEED["quotes"])]
    return {
        "today": today.isoformat(),
        "daily": {
            "compliment": SEED["compliments"][today.toordinal() % len(SEED["compliments"])],
            "compliment_for_me": uid == SEED["compliment_for"],
            "quote": {"text": quote[0], "by": quote[1]},
        },
        "me": {"id": uid, "name": users[uid]["name"]},
        "partner": {"name": users[other]["name"]},
        "met": met["value"] if met else "",
        "decks": SEED["decks"], "cats": SEED["cats"],
        "questions": questions, "wishes": wishes, "plans": plans,
    }


async def body(request: Request):
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(400, "Не удалось прочитать запрос.")
    if not isinstance(data, dict):
        raise HTTPException(400, "Не удалось прочитать запрос.")
    return data


def run(request, fn):
    conn = connect()
    try:
        with conn:
            uid = auth(request, conn)
            fn(conn, uid)
        return state(conn, uid)
    finally:
        conn.close()


@app.get("/api/state")
def get_state(request: Request):
    return run(request, lambda conn, uid: None)


@app.post("/api/profile")
async def set_profile(request: Request):
    data = await body(request)

    def fn(conn, uid):
        if "name" in data:
            conn.execute("update users set name = ? where id = ?", (clean(data["name"], 40, "имя"), uid))
        if "met" in data:
            met = valid_date(data["met"], allow_empty=False)
            conn.execute("insert into settings(key, value) values('met', ?) on conflict(key) do update set value = excluded.value", (met,))
    return run(request, fn)


@app.post("/api/answer")
async def answer(request: Request):
    data = await body(request)

    def fn(conn, uid):
        qid = data.get("question_id")
        if not conn.execute("select 1 from questions where id = ?", (qid,)).fetchone():
            raise HTTPException(404, "Такого вопроса нет.")
        own = clean(data.get("own"), 2000, "твой ответ")
        guess = clean(data.get("guess"), 2000, "догадка об ответе партнёра")
        if conn.execute("select count(*) c from answers where question_id = ?", (qid,)).fetchone()["c"] == 2:
            raise HTTPException(409, "Ответы уже открыты, изменить их нельзя.")
        conn.execute(
            "insert into answers(question_id, user_id, own, guess, created) values(?, ?, ?, ?, ?) "
            "on conflict(question_id, user_id) do update set own = excluded.own, guess = excluded.guess",
            (qid, uid, own, guess, int(time.time())),
        )
    return run(request, fn)


@app.post("/api/verdict")
async def verdict(request: Request):
    data = await body(request)

    def fn(conn, uid):
        qid, value = data.get("question_id"), data.get("verdict")
        if value not in VERDICTS:
            raise HTTPException(400, "Выбери оценку: в точку, почти или мимо.")
        if conn.execute("select count(*) c from answers where question_id = ?", (qid,)).fetchone()["c"] != 2:
            raise HTTPException(409, "Оценить догадку можно после того, как ответите оба.")
        conn.execute(
            "insert into verdicts(question_id, rater_id, verdict) values(?, ?, ?) "
            "on conflict(question_id, rater_id) do update set verdict = excluded.verdict", (qid, uid, value))
    return run(request, fn)


@app.post("/api/question")
async def add_question(request: Request):
    data = await body(request)

    def fn(conn, uid):
        conn.execute("insert into questions(deck, text, author_id, created) values('own', ?, ?, ?)",
                     (clean(data.get("text"), 300, "вопрос"), uid, int(time.time())))
    return run(request, fn)


@app.post("/api/vote")
async def vote(request: Request):
    data = await body(request)

    def fn(conn, uid):
        wid, value = data.get("wish_id"), data.get("vote")
        if value not in VOTES:
            raise HTTPException(400, "Выбери: хочу, может быть или нет.")
        if not conn.execute("select 1 from wishes where id = ?", (wid,)).fetchone():
            raise HTTPException(404, "Такого желания нет.")
        conn.execute("insert into votes(wish_id, user_id, vote) values(?, ?, ?) "
                     "on conflict(wish_id, user_id) do update set vote = excluded.vote", (wid, uid, value))
    return run(request, fn)


@app.post("/api/wish")
async def add_wish(request: Request):
    data = await body(request)

    def fn(conn, uid):
        cat = data.get("cat")
        if cat not in {c["id"] for c in SEED["cats"]}:
            raise HTTPException(400, "Выбери раздел для желания.")
        cur = conn.execute("insert into wishes(cat, text, author_id, created) values(?, ?, ?, ?)",
                           (cat, clean(data.get("text"), 200, "желание"), uid, int(time.time())))
        conn.execute("insert into votes(wish_id, user_id, vote) values(?, ?, 'want')", (cur.lastrowid, uid))
    return run(request, fn)


@app.post("/api/plan")
async def add_plan(request: Request):
    data = await body(request)

    def fn(conn, uid):
        wid = data.get("wish_id")
        date = valid_date(data.get("date"))
        if wid is not None:
            wish = conn.execute("select text from wishes where id = ?", (wid,)).fetchone()
            if not wish:
                raise HTTPException(404, "Такого желания нет.")
            votes = {r["user_id"]: r["vote"] for r in conn.execute("select user_id, vote from votes where wish_id = ?", (wid,))}
            if wish_status(votes.get(uid), votes.get(3 - uid)) == "open":
                raise HTTPException(409, "В планы попадают только совпавшие желания.")
            if conn.execute("select 1 from plans where wish_id = ?", (wid,)).fetchone():
                raise HTTPException(409, "Это желание уже в планах.")
            text = wish["text"]
        else:
            text = clean(data.get("text"), 200, "план")
        conn.execute("insert into plans(wish_id, text, date, by_id, created) values(?, ?, ?, ?, ?)",
                     (wid, text, date, uid, int(time.time())))
    return run(request, fn)


@app.post("/api/plan/{pid}")
async def update_plan(pid: int, request: Request):
    data = await body(request)

    def fn(conn, uid):
        if not conn.execute("select 1 from plans where id = ?", (pid,)).fetchone():
            raise HTTPException(404, "Такого плана нет.")
        if "date" in data:
            conn.execute("update plans set date = ? where id = ?", (valid_date(data["date"]), pid))
        if "note" in data:
            conn.execute("update plans set note = ? where id = ?", (clean(data["note"], 1000, "заметка", required=False), pid))
        if "done" in data:
            done = bool(data["done"])
            conn.execute("update plans set done = ?, done_at = ? where id = ?", (int(done), int(time.time()) if done else None, pid))
    return run(request, fn)


@app.delete("/api/plan/{pid}")
def delete_plan(pid: int, request: Request):
    return run(request, lambda conn, uid: conn.execute("delete from plans where id = ?", (pid,)))


GATE = """<!DOCTYPE html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Мы вдвоём</title><style>body{font-family:system-ui,sans-serif;background:#f1eff7;color:#1e1a2e;display:grid;place-items:center;min-height:100vh;margin:0;padding:24px}
@media(prefers-color-scheme:dark){body{background:#16131f;color:#ece8f5}}div{max-width:420px}</style></head>
<body><div><h1>Это место для двоих</h1><p>Чтобы войти, откройте свою личную ссылку. Если она потерялась, её можно снова посмотреть на сервере.</p></div></body></html>"""


@app.get("/enter/{token}")
def enter(token: str):
    conn = connect()
    try:
        ok = conn.execute("select 1 from users where token = ?", (token,)).fetchone()
    finally:
        conn.close()
    if not ok:
        return HTMLResponse(GATE, status_code=404)
    resp = RedirectResponse("/", status_code=303)
    resp.set_cookie(COOKIE, token, max_age=60 * 60 * 24 * 400, httponly=True, samesite="lax",
                    secure=BASE_URL.startswith("https://"))
    return resp


@app.get("/")
def index(request: Request):
    conn = connect()
    try:
        auth(request, conn)
    except HTTPException:
        return HTMLResponse(GATE, status_code=401)
    finally:
        conn.close()
    return FileResponse(BASE / "static" / "index.html", headers={"Cache-Control": "no-cache"})
