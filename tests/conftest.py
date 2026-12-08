import os
import re
import sys
from datetime import date

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import create_app          # noqa: E402
from app.db import connect          # noqa: E402
from app.seed import seed           # noqa: E402

FAST = "pbkdf2:sha256:1000"          # cheap hash so tests run fast


@pytest.fixture()
def app(tmp_path):
    app = create_app({"DATABASE": str(tmp_path / "t.db"), "TESTING": True,
                      "TODAY": date(2026, 11, 20), "PASSWORD_HASH_METHOD": FAST})
    with app.app_context():
        seed()
    return app


@pytest.fixture()
def db(app):
    c = connect(app.config["DATABASE"])
    yield c
    c.close()


class Client:
    """Thin wrapper that adds the CSRF token to every POST."""
    def __init__(self, app):
        self.c = app.test_client()

    def get(self, url, **kw):
        return self.c.get(url, **kw)

    def post(self, url, data=None, **kw):
        self.c.get("/login")
        with self.c.session_transaction() as s:
            tok = s["csrf"]
        return self.c.post(url, data=dict(data or {}, csrf=tok), **kw)

    def login(self, uid, pw):
        return self.post("/login", {"login_id": uid, "password": pw})


@pytest.fixture()
def mk(app):
    def make(roll="23K-0001", name="Ali Khan", pw="Passw0rd!", login=True):
        c = Client(app)
        c.post("/register", {"roll": roll, "name": name, "password": pw})
        if login:
            c.login(roll, pw)
        return c
    return make


@pytest.fixture()
def office(app):
    c = Client(app)
    c.login("office", "Office@123")
    return c


@pytest.fixture()
def staff(app):
    c = Client(app)
    c.login("bus1", "Staff@123")
    return c


def ids(db, route_name_part):
    r = db.execute("SELECT id FROM routes WHERE name LIKE ?", ("%" + route_name_part + "%",)).fetchone()
    s = db.execute("SELECT id FROM stops WHERE route_id=? ORDER BY id LIMIT 1", (r["id"],)).fetchone()
    return r["id"], s["id"]


def select_and_checkout(client, db, route="Route 1"):
    rid, sid = ids(db, route)
    client.post("/student/route", {"route_id": rid, "stop_id": sid})
    resp = client.post("/student/checkout")
    return int(re.search(r"/student/pay/(\d+)", resp.headers["Location"]).group(1)), rid


def pay(client, pid, mode="ok"):
    return client.post("/student/pay/%d" % pid, {"mode": mode})


def pass_code_of(db, roll):
    from app import services as sv
    row = db.execute("SELECT p.* FROM passes p JOIN users u ON u.id=p.user_id WHERE u.login_id=? "
                     "ORDER BY p.id DESC LIMIT 1", (roll,)).fetchone()
    return row, row["id"]
