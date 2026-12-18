# -*- coding: utf-8 -*-
"""Общая база данных (SQLite) для Telegram- и MAX-ботов.

Оба бота работают с одним файлом data.sqlite — запись, созданная в MAX,
сразу видна в Telegram (и наоборот): занятые слоты, списки записей и т.д.
При первом запуске старые JSON-файлы (bookings.json, users.json) переносятся сюда.
"""
import json
import os
import sqlite3
from pathlib import Path

BASE = Path(__file__).resolve().parent
if os.environ.get("DATA_DIR"):
    DATA_DIR = Path(os.environ["DATA_DIR"])
elif Path("/app/data").is_dir():
    DATA_DIR = Path("/app/data")
else:
    DATA_DIR = BASE
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_FILE = DATA_DIR / "data.sqlite"


def _conn():
    con = sqlite3.connect(str(DB_FILE), timeout=30, isolation_level=None)
    con.execute("PRAGMA busy_timeout=30000")
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    return con


def init():
    con = _conn()
    try:
        con.execute("CREATE TABLE IF NOT EXISTS bookings (id TEXT PRIMARY KEY, data TEXT NOT NULL)")
        con.execute("CREATE TABLE IF NOT EXISTS users (id TEXT PRIMARY KEY, data TEXT NOT NULL)")
        # миграция из JSON, если таблицы пустые
        if con.execute("SELECT COUNT(*) FROM bookings").fetchone()[0] == 0:
            bf = BASE / "bookings.json"
            if bf.exists():
                try:
                    arr = json.loads(bf.read_text(encoding="utf-8"))
                except Exception:
                    arr = []
                if arr:
                    con.execute("BEGIN IMMEDIATE")
                    for n, b in enumerate(arr):
                        bid = str(b.get("id") or f"legacy{n}")
                        con.execute(
                            "INSERT OR REPLACE INTO bookings(id, data) VALUES(?,?)",
                            (bid, json.dumps(b, ensure_ascii=False)),
                        )
                    con.execute("COMMIT")
        if con.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0:
            uf = BASE / "users.json"
            if uf.exists():
                try:
                    users = json.loads(uf.read_text(encoding="utf-8"))
                except Exception:
                    users = {}
                if users:
                    con.execute("BEGIN IMMEDIATE")
                    for k, v in users.items():
                        con.execute(
                            "INSERT OR REPLACE INTO users(id, data) VALUES(?,?)",
                            (str(k), json.dumps(v, ensure_ascii=False)),
                        )
                    con.execute("COMMIT")
    finally:
        con.close()


def load_bookings() -> list:
    con = _conn()
    try:
        return [json.loads(r[0]) for r in con.execute("SELECT data FROM bookings ORDER BY rowid")]
    except Exception:
        return []
    finally:
        con.close()


def save_bookings(bookings: list):
    con = _conn()
    try:
        con.execute("BEGIN IMMEDIATE")
        con.execute("DELETE FROM bookings")
        for n, b in enumerate(bookings):
            bid = str(b.get("id") or f"nosql{n}")
            con.execute(
                "INSERT INTO bookings(id, data) VALUES(?,?)",
                (bid, json.dumps(b, ensure_ascii=False)),
            )
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    finally:
        con.close()


def load_users() -> dict:
    con = _conn()
    try:
        out = {}
        for k, data in con.execute("SELECT id, data FROM users"):
            try:
                out[k] = json.loads(data)
            except Exception:
                pass
        return out
    except Exception:
        return {}
    finally:
        con.close()


def save_users(data: dict):
    con = _conn()
    try:
        con.execute("BEGIN IMMEDIATE")
        con.execute("DELETE FROM users")
        for k, v in data.items():
            con.execute(
                "INSERT INTO users(id, data) VALUES(?,?)",
                (str(k), json.dumps(v, ensure_ascii=False)),
            )
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    finally:
        con.close()


def _dur_minutes(s: str) -> int:
    total = 0
    mh = None
    mm = None
    import re as _re
    mh = _re.search(r"(\d+)\s*ч", s or "")
    mm = _re.search(r"(\d+)\s*мин", s or "")
    if mh:
        total += int(mh.group(1)) * 60
    if mm:
        total += int(mm.group(1))
    return total or 60


def _parse_hhmm(t: str):
    import re as _re
    m = _re.fullmatch(r"(\d{1,2}):(\d{2})", (t or "").strip())
    if not m:
        return None
    return int(m.group(1)) * 60 + int(m.group(2))


def try_book(rec: dict, dur_min: int) -> bool:
    """Атомарно: проверить, свободен ли слот, и добавить запись.
    Возвращает True, если запись добавлена (слот был свободен)."""
    con = _conn()
    try:
        con.execute("BEGIN IMMEDIATE")
        start = _parse_hhmm(rec.get("time"))
        if start is None:
            con.execute("ROLLBACK")
            return False
        end = start + (dur_min or 60)
        for (data_str,) in con.execute("SELECT data FROM bookings"):
            b = json.loads(data_str)
            if b.get("status") == "cancelled":
                continue
            if b.get("date") != rec.get("date"):
                continue
            s = _parse_hhmm(b.get("time"))
            if s is None:
                continue
            e = s + _dur_minutes(b.get("duration", ""))
            if start < e and s < end:
                con.execute("ROLLBACK")
                return False
        con.execute(
            "INSERT INTO bookings(id, data) VALUES(?,?)",
            (str(rec.get("id")), json.dumps(rec, ensure_ascii=False)),
        )
        con.execute("COMMIT")
        return True
    except Exception:
        try:
            con.execute("ROLLBACK")
        except Exception:
            pass
        return False
    finally:
        con.close()


init()
