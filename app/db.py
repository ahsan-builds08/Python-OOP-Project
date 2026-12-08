import sqlite3
from contextlib import contextmanager

from flask import current_app, g

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY,
  login_id TEXT UNIQUE NOT NULL,
  name TEXT NOT NULL,
  password_hash TEXT NOT NULL,
  role TEXT NOT NULL CHECK(role IN ('student','office','staff'))
);
CREATE TABLE IF NOT EXISTS routes(
  id INTEGER PRIMARY KEY,
  name TEXT UNIQUE NOT NULL,
  fee INTEGER NOT NULL CHECK(fee >= 0),
  active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS stops(
  id INTEGER PRIMARY KEY,
  route_id INTEGER NOT NULL REFERENCES routes(id),
  name TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS enrollments(
  id INTEGER PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id),
  semester TEXT NOT NULL,
  route_id INTEGER NOT NULL REFERENCES routes(id),
  stop_id INTEGER NOT NULL REFERENCES stops(id),
  status TEXT NOT NULL CHECK(status IN ('SELECTED','PAID','CANCELLED')),
  paid_fee INTEGER NOT NULL DEFAULT 0,
  UNIQUE(user_id, semester)
);
CREATE TABLE IF NOT EXISTS payments(
  id INTEGER PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id),
  semester TEXT NOT NULL,
  kind TEXT NOT NULL CHECK(kind IN ('initial','change')),
  route_id INTEGER NOT NULL REFERENCES routes(id),
  stop_id INTEGER NOT NULL REFERENCES stops(id),
  route_fee INTEGER NOT NULL,          -- full fee of the target route when quoted
  base_fee INTEGER NOT NULL,           -- amount for the fee itself (difference for route change)
  late_fee INTEGER NOT NULL DEFAULT 0,
  amount INTEGER NOT NULL,             -- what the gateway is asked to charge (locked at quote time)
  status TEXT NOT NULL CHECK(status IN
     ('CREATED','PROCESSING','PENDING_CONFIRMATION','SUCCESS','FAILED','EXPIRED','REFUNDED')),
  idem_key TEXT UNIQUE NOT NULL,       -- idempotency key sent to the gateway
  receipt_no TEXT,
  verified_by TEXT,
  note TEXT,
  created_at TEXT NOT NULL,
  ts REAL NOT NULL,
  updated_ts REAL NOT NULL
);
-- Only one open payment per student, semester and kind
CREATE UNIQUE INDEX IF NOT EXISTS uq_open_payment ON payments(user_id, semester, kind)
  WHERE status IN ('CREATED','PROCESSING','PENDING_CONFIRMATION');
-- Only one successful initial payment per student and semester
CREATE UNIQUE INDEX IF NOT EXISTS uq_initial_paid ON payments(user_id, semester)
  WHERE kind='initial' AND status='SUCCESS';
CREATE TABLE IF NOT EXISTS passes(
  id INTEGER PRIMARY KEY,
  user_id INTEGER NOT NULL REFERENCES users(id),
  route_id INTEGER NOT NULL REFERENCES routes(id),
  payment_id INTEGER REFERENCES payments(id),
  status TEXT NOT NULL CHECK(status IN ('ACTIVE','REVOKED')),
  expires_on TEXT NOT NULL,
  revoked_reason TEXT
);
CREATE TABLE IF NOT EXISTS violations(
  id INTEGER PRIMARY KEY,
  roll_text TEXT NOT NULL,
  route_id INTEGER REFERENCES routes(id),
  reported_by TEXT NOT NULL,
  note TEXT,
  created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS login_attempts(
  k TEXT PRIMARY KEY, fails INTEGER NOT NULL, first_ts REAL NOT NULL, locked_until REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS gateway_charges(      -- the MOCK bank/wallet side
  key TEXT PRIMARY KEY, amount INTEGER NOT NULL, status TEXT NOT NULL, kind TEXT NOT NULL, created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_log(
  id INTEGER PRIMARY KEY, actor TEXT, action TEXT, detail TEXT, ts TEXT
);
"""


def connect(path):
    c = sqlite3.connect(path, timeout=30, isolation_level=None)  # autocommit; we use explicit tx()
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA foreign_keys=ON")
    c.execute("PRAGMA busy_timeout=30000")
    return c


def get_db():
    if "db" not in g:
        g.db = connect(current_app.config["DATABASE"])
    return g.db


def close_db(exc=None):
    d = g.pop("db", None)
    if d is not None:
        d.close()


def init_app(app):
    app.teardown_appcontext(close_db)


def init_schema():
    db = connect(current_app.config["DATABASE"])
    db.executescript(SCHEMA)
    db.close()


@contextmanager
def tx(db):
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK")
        raise
