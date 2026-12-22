"""Christmas Best Dressed voting website.

On Render:         votes are saved in the Postgres database in DATABASE_URL.
On your computer:  run  python app.py  and votes are saved in votes.db.
"""
import hmac
import json
import os
import secrets
import socket
import sqlite3
import time
from contextlib import closing
from socketserver import ThreadingMixIn
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

# ---- Change these if you want ----
ON_RENDER = bool(os.environ.get("RENDER"))
DATABASE_URL = os.environ.get("DATABASE_URL", "")
ADMIN_USER = os.environ.get("ADMIN_USER") or "santhu"
# On Render the password comes only from the ADMIN_PASS setting there.
# 2808 works only when you run this on your own computer.
ADMIN_PASS = os.environ.get("ADMIN_PASS", "").strip() or ("" if ON_RENDER or DATABASE_URL else "2808")
PORT = int(os.environ.get("PORT", 8000))

# Used only the first time, to fill the list. After that, use the admin panel.
BOYS = ["Santhosh", "Satish", "Manoj", "Adithya", "Vishal"]
GIRLS = ["Suchithra", "Dharshinipriya", "Rakshitha", "Archana", "Sana", "Mahalaksmi",
         "Janvi", "Deepaharini", "Aachal", "Rashmika", "Aishwarya"]
# ----------------------------------

HERE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(HERE, "votes.db")
LOGIN_HOURS = 6
MAX_WRONG = 8
LOCK_SECONDS = 300


class Problem(Exception):
    """An error message that is shown to the person using the page."""


class Database:
    """The same few commands for Postgres (Render) and SQLite (your computer)."""

    def __init__(self):
        if DATABASE_URL:
            import psycopg
            from psycopg.rows import dict_row
            self.db = psycopg.connect(DATABASE_URL, autocommit=True, row_factory=dict_row, connect_timeout=10)
        else:
            self.db = sqlite3.connect(DB, timeout=20, isolation_level=None)
            self.db.row_factory = sqlite3.Row

    def execute(self, sql, values=()):
        return self.db.execute(sql.replace("?", "%s") if DATABASE_URL else sql, values)

    def begin(self):
        """Start a change. Only one runs at a time, so nobody can vote twice."""
        if DATABASE_URL:
            self.db.execute("BEGIN")
            self.db.execute("SELECT pg_advisory_xact_lock(25122026)")
        else:
            self.db.execute("BEGIN IMMEDIATE")

    def close(self):
        self.db.close()


def setup():
    number = "SERIAL PRIMARY KEY" if DATABASE_URL else "INTEGER PRIMARY KEY AUTOINCREMENT"
    with closing(Database()) as db:
        db.begin()
        db.execute("CREATE TABLE IF NOT EXISTS people(id " + number + ", name TEXT NOT NULL, grp TEXT NOT NULL)")
        # name_key is the primary key, so the database itself refuses a second vote.
        db.execute("CREATE TABLE IF NOT EXISTS votes(name_key TEXT PRIMARY KEY, name TEXT NOT NULL, boy INTEGER, girl INTEGER, device TEXT, at DOUBLE PRECISION)")
        db.execute("CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT NOT NULL)")
        db.execute("CREATE TABLE IF NOT EXISTS logins(token TEXT PRIMARY KEY, expires DOUBLE PRECISION)")
        db.execute("CREATE TABLE IF NOT EXISTS wrong(at DOUBLE PRECISION)")
        if not db.execute("SELECT k FROM settings").fetchone():
            for pair in [("title", "Best dressed this Christmas"), ("open", "1"), ("onePerPhone", "1")]:
                db.execute("INSERT INTO settings VALUES(?,?)", pair)
            for pair in [(n, "boy") for n in BOYS] + [(n, "girl") for n in GIRLS]:
                db.execute("INSERT INTO people(name,grp) VALUES(?,?)", pair)
        db.execute("COMMIT")


def setup_with_retry():
    """A new database can take a moment to answer, so try for about 30 seconds."""
    for attempt in range(10):
        try:
            return setup()
        except Exception as e:
            if attempt == 9:
                raise
            print("Waiting for the database:", type(e).__name__, flush=True)
            time.sleep(3)


def clean(text, limit=40):
    return " ".join(str(text or "").replace("\x00", "").split())[:limit]


def key(name):
    return clean(name).casefold()


def settings(db):
    s = {r["k"]: r["v"] for r in db.execute("SELECT k,v FROM settings")}
    return {"title": s["title"], "open": s["open"] == "1", "onePerPhone": s["onePerPhone"] == "1"}


def people(db):
    return [{"id": str(r["id"]), "name": r["name"], "group": r["grp"], "order": r["id"]}
            for r in db.execute("SELECT * FROM people ORDER BY id")]


def check_voter(db, p):
    name, s = clean(p.get("name")), settings(db)
    if len(name) < 2:
        raise Problem("Enter your name to vote.")
    if not s["open"]:
        raise Problem("Voting is closed.")
    if db.execute("SELECT 1 FROM votes WHERE name_key=?", (key(name),)).fetchone():
        raise Problem(name + " has already voted. Each person votes once.")
    device = clean(p.get("device"))
    if s["onePerPhone"] and device:
        used = db.execute("SELECT name FROM votes WHERE device=?", (device,)).fetchone()
        if used:
            raise Problem("This phone has already been used to vote, by " + used["name"] + ".")
    return name, device


def vote(db, p):
    name, device = check_voter(db, p)
    everyone, picks = people(db), {}
    for group in ("boy", "girl"):
        ids = [x["id"] for x in everyone if x["group"] == group]
        if ids and str(p.get(group)) not in ids:
            raise Problem("Choose one " + group + " to finish your vote.")
        picks[group] = int(p[group]) if ids else None
    if not everyone:
        raise Problem("Nobody has been added yet.")
    db.execute("INSERT INTO votes VALUES(?,?,?,?,?,?)",
               (key(name), name, picks["boy"], picks["girl"], device, time.time()))
    return {"ok": True}


def login(db, p):
    if not ADMIN_PASS:
        raise Problem("No admin password is set. In Render, open Environment, add ADMIN_PASS and save.")
    now = time.time()
    db.execute("DELETE FROM wrong WHERE at<?", (now - LOCK_SECONDS,))
    if db.execute("SELECT COUNT(*) AS n FROM wrong").fetchone()["n"] >= MAX_WRONG:
        raise Problem("Too many wrong tries. Wait 5 minutes, then try again.")
    user_ok = hmac.compare_digest(clean(p.get("user")).lower().encode(), ADMIN_USER.lower().encode())
    pass_ok = hmac.compare_digest(str(p.get("pass") or "").strip().encode(), ADMIN_PASS.encode())
    if not (user_ok and pass_ok):
        db.execute("INSERT INTO wrong VALUES(?)", (now,))
        return {"ok": False, "error": "Wrong username or password."}
    db.execute("DELETE FROM wrong")
    db.execute("DELETE FROM logins WHERE expires<?", (now,))
    token = secrets.token_urlsafe(32)
    db.execute("INSERT INTO logins VALUES(?,?)", (token, now + LOGIN_HOURS * 3600))
    return {"ok": True, "token": token}


def admin_state(db):
    votes = [dict(r) for r in db.execute("SELECT * FROM votes ORDER BY at DESC")]
    count = {}
    for v in votes:
        for who in (v["boy"], v["girl"]):
            count[str(who)] = count.get(str(who), 0) + 1
    listed = people(db)
    for x in listed:
        x["votes"] = count.get(x["id"], 0)
    text = lambda v: "" if v is None else str(v)
    return dict(settings(db), ok=True, unsafe=ON_RENDER and not DATABASE_URL, people=listed, votes=[
        {"name": v["name"], "boy": text(v["boy"]), "girl": text(v["girl"]), "at": int(v["at"] * 1000)} for v in votes])


def handle(db, action, p):
    if action == "state":  # voters never receive scores
        s = settings(db)
        return {"ok": True, "title": s["title"], "open": s["open"], "people": people(db)}
    if action == "check":
        return {"ok": True, "name": check_voter(db, p)[0]}
    if action == "vote":
        return vote(db, p)
    if action == "login":
        return login(db, p)

    # Everything below needs an admin login.
    token = str(p.get("token") or "")
    if not db.execute("SELECT 1 FROM logins WHERE token=? AND expires>?", (token, time.time())).fetchone():
        return {"ok": False, "login": True, "error": "Please log in again."}
    if action == "logout":
        db.execute("DELETE FROM logins WHERE token=?", (token,))
        return {"ok": True}
    if action == "add":
        name, group = clean(p.get("name")), p.get("group")
        if not name:
            raise Problem("Type a name first.")
        if group not in ("boy", "girl"):
            raise Problem("Choose boy or girl.")
        if any(x["group"] == group and key(x["name"]) == key(name) for x in people(db)):
            raise Problem(name + " is already on the list.")
        db.execute("INSERT INTO people(name,grp) VALUES(?,?)", (name, group))
    elif action == "remove":
        if str(p.get("id")).isdecimal() and len(str(p["id"])) < 10:
            db.execute("DELETE FROM people WHERE id=?", (int(p["id"]),))
    elif action == "settings":
        for k in ("open", "onePerPhone"):
            if isinstance(p.get(k), bool):
                db.execute("UPDATE settings SET v=? WHERE k=?", ("1" if p[k] else "0", k))
        if "title" in p:
            title = clean(p["title"], 60)
            if not title:
                raise Problem("The title cannot be empty.")
            db.execute("UPDATE settings SET v=? WHERE k='title'", (title,))
    elif action == "deleteVote":
        db.execute("DELETE FROM votes WHERE name_key=?", (key(p.get("name")),))
    elif action == "reset":
        db.execute("DELETE FROM votes")
    elif action != "admin":
        raise Problem("Unknown action.")
    return admin_state(db)


def run_action(body):
    try:
        request = json.loads(body)
        action, p = request["action"], request.get("payload") or {}
        if not isinstance(p, dict):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        return {"ok": False, "error": "Bad request."}
    with closing(Database()) as db:
        db.begin()
        try:
            result = handle(db, action, p)
            db.execute("COMMIT")
            return result
        except Problem as e:
            db.execute("ROLLBACK")
            return {"ok": False, "error": str(e)}
        except BaseException:
            db.execute("ROLLBACK")
            raise


def application(environ, start_response):
    """The website. Hosting services such as PythonAnywhere load this."""
    path, method = environ.get("PATH_INFO", "/"), environ["REQUEST_METHOD"]
    status, kind = "200 OK", "application/json; charset=utf-8"
    if path == "/api" and method == "POST":
        try:
            size = int(environ.get("CONTENT_LENGTH") or 0)
        except ValueError:
            size = 0
        if size > 10000:
            result = {"ok": False, "error": "Too much text."}
        else:
            try:
                result = run_action(environ["wsgi.input"].read(size))
            except Exception as e:
                print("Error:", repr(e), file=environ["wsgi.errors"])
                result = {"ok": False, "error": "Something went wrong. Please try again."}
        out = json.dumps(result).encode()
    elif path in ("/", "/index.html") and method in ("GET", "HEAD"):
        kind = "text/html; charset=utf-8"
        with open(os.path.join(HERE, "index.html"), "rb") as f:
            out = f.read()
    else:  # no other file, votes.db included, can be opened from the web
        status, kind, out = "404 Not Found", "text/plain; charset=utf-8", b"Page not found"
    start_response(status, [("Content-Type", kind), ("Content-Length", str(len(out))),
                            ("Cache-Control", "no-store"), ("X-Content-Type-Options", "nosniff")])
    return [] if method == "HEAD" else [out]


class Server(ThreadingMixIn, WSGIServer):
    daemon_threads = True


class Quiet(WSGIRequestHandler):
    def address_string(self):
        return self.client_address[0]

    def log_message(self, *args):
        pass


def wifi_address():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))  # sends nothing, only finds this computer's address
        return s.getsockname()[0]
    except OSError:
        return None
    finally:
        s.close()


setup_with_retry()

if __name__ == "__main__":
    with make_server("0.0.0.0", PORT, application, Server, Quiet) as server:
        print("\nThe voting website is running.")
        print("  On this computer:          http://localhost:%d" % PORT)
        address = wifi_address()
        if address:
            print("  Phones on the same Wi-Fi:  http://%s:%d" % (address, PORT))
        print("Keep this window open. Press Ctrl+C to stop.\n", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("Stopped. The votes are saved.")
