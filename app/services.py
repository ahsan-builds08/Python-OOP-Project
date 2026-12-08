"""All business rules live here (views stay thin, tests call these directly)."""
import hashlib
import hmac
import re
import sqlite3
import time
import uuid
from datetime import date, datetime

from flask import current_app
from werkzeug.security import check_password_hash, generate_password_hash

from . import gateway
from .db import tx

OPEN = ("CREATED", "PROCESSING", "PENDING_CONFIRMATION")
ROLL_RE = re.compile(r"^\d{2}[A-Za-z]-\d{4}$")
_DUMMY_HASH = generate_password_hash("dummy-password")


class ServiceError(Exception):
    pass


# ---------- helpers ----------
def today():
    return current_app.config.get("TODAY") or date.today()


def now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def setting(db, key):
    r = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return r["value"] if r else None


def audit(db, actor, action, detail=""):
    db.execute("INSERT INTO audit_log(actor,action,detail,ts) VALUES(?,?,?,?)",
               (actor, action, detail, now_str()))


def hash_pw(pw):
    m = current_app.config.get("PASSWORD_HASH_METHOD")
    return generate_password_hash(pw, method=m) if m else generate_password_hash(pw)


# ---------- accounts / login ----------
def register_student(db, roll, name, password):
    roll = (roll or "").strip()
    if not ROLL_RE.match(roll):
        raise ServiceError("Roll number must look like 23K-0001.")
    if not (name or "").strip():
        raise ServiceError("Name is required.")
    if len(password or "") < 8:
        raise ServiceError("Password must be at least 8 characters.")
    try:
        db.execute("INSERT INTO users(login_id,name,password_hash,role) VALUES(?,?,?,'student')",
                   (roll.upper(), name.strip(), hash_pw(password)))
    except sqlite3.IntegrityError:
        raise ServiceError("This roll number is already registered.")


def authenticate(db, login_id, password, ip="-"):
    """Returns (user, None) or (None, 'locked'|'invalid'). Same message for unknown id and bad password."""
    cfg = current_app.config
    lid = (login_id or "").strip().upper()
    key = "%s|%s" % (lid, ip)
    now = time.time()
    att = db.execute("SELECT * FROM login_attempts WHERE k=?", (key,)).fetchone()
    if att and att["locked_until"] > now:
        return None, "locked"
    user = db.execute("SELECT * FROM users WHERE login_id=?", (lid,)).fetchone()
    # always verify a hash so timing does not reveal whether the roll number exists
    ok = check_password_hash(user["password_hash"] if user else _DUMMY_HASH, password or "")
    if user and ok:
        db.execute("DELETE FROM login_attempts WHERE k=?", (key,))
        return user, None
    if att and now - att["first_ts"] <= cfg["LOCK_SECONDS"]:
        fails, first = att["fails"] + 1, att["first_ts"]
    else:
        fails, first = 1, now
    locked = now + cfg["LOCK_SECONDS"] if fails >= cfg["MAX_LOGIN_FAILS"] else 0
    db.execute("INSERT OR REPLACE INTO login_attempts VALUES(?,?,?,?)", (key, fails, first, locked))
    return None, "invalid"


# ---------- fees ----------
def late_fee_for(db, on=None):
    on = on or today()
    due = date.fromisoformat(setting(db, "due_date"))
    if on <= due:
        return 0
    days = (on - due).days
    return min(days * int(setting(db, "late_fee_per_day")), int(setting(db, "late_fee_cap")))


def _target(db, route_id, stop_id):
    try:
        route_id, stop_id = int(route_id), int(stop_id)
    except (TypeError, ValueError):
        raise ServiceError("Invalid route or stop.")
    r = db.execute("SELECT * FROM routes WHERE id=? AND active=1", (route_id,)).fetchone()
    s = db.execute("SELECT * FROM stops WHERE id=? AND route_id=?", (stop_id, route_id)).fetchone()
    if not r or not s:
        raise ServiceError("Invalid route or stop.")
    return r


def enrollment(db, user_id):
    return db.execute("SELECT * FROM enrollments WHERE user_id=? AND semester=?",
                      (user_id, setting(db, "semester"))).fetchone()


def choose_route(db, user_id, route_id, stop_id):
    """Returns ('selected'|'checkout'|'changed', payment_or_None)."""
    route = _target(db, route_id, stop_id)
    stop_id = int(stop_id)
    sem = setting(db, "semester")
    enr = enrollment(db, user_id)
    if enr and enr["status"] == "PAID":
        return _change_route(db, enr, route, stop_id)
    busy = db.execute("SELECT 1 FROM payments WHERE user_id=? AND semester=? AND kind='initial' "
                      "AND status IN ('PROCESSING','PENDING_CONFIRMATION')", (user_id, sem)).fetchone()
    if busy:
        raise ServiceError("A payment is being confirmed. Please wait until it finishes.")
    db.execute("""INSERT INTO enrollments(user_id,semester,route_id,stop_id,status,paid_fee)
                  VALUES(?,?,?,?, 'SELECTED',0)
                  ON CONFLICT(user_id,semester) DO UPDATE SET route_id=excluded.route_id,
                  stop_id=excluded.stop_id, status='SELECTED', paid_fee=0""",
               (user_id, sem, route["id"], stop_id))
    return "selected", None


def start_checkout(db, user_id):
    enr = enrollment(db, user_id)
    if not enr or enr["status"] != "SELECTED":
        raise ServiceError("Choose a route first (or you have already paid).")
    route = db.execute("SELECT * FROM routes WHERE id=?", (enr["route_id"],)).fetchone()
    return _open_intent(db, user_id, "initial", route, enr["stop_id"], route["fee"], late_fee_for(db))


def _open_intent(db, user_id, kind, route, stop_id, base, late):
    """Create the payment intent. The amount is LOCKED here (scenario 8 rule): later fee edits do not
    change an intent that already exists; it expires after QUOTE_TTL_SECONDS and is re-quoted."""
    sem = setting(db, "semester")
    cur = db.execute("SELECT * FROM payments WHERE user_id=? AND semester=? AND kind=? AND status IN (?,?,?)",
                     (user_id, sem, kind) + OPEN).fetchone()
    if cur:
        stale = (cur["status"] == "CREATED" and
                 (cur["route_id"] != route["id"] or cur["stop_id"] != stop_id or
                  time.time() - cur["ts"] > current_app.config["QUOTE_TTL_SECONDS"]))
        if not stale:
            return cur
        db.execute("UPDATE payments SET status='EXPIRED' WHERE id=? AND status='CREATED'", (cur["id"],))
    ts = time.time()
    try:
        db.execute("""INSERT INTO payments(user_id,semester,kind,route_id,stop_id,route_fee,base_fee,late_fee,
                      amount,status,idem_key,created_at,ts,updated_ts) VALUES(?,?,?,?,?,?,?,?,?,'CREATED',?,?,?,?)""",
                   (user_id, sem, kind, route["id"], stop_id, route["fee"], base, late, base + late,
                    uuid.uuid4().hex, now_str(), ts, ts))
    except sqlite3.IntegrityError:        # another request created it first
        pass
    return db.execute("SELECT * FROM payments WHERE user_id=? AND semester=? AND kind=? AND status IN (?,?,?)",
                      (user_id, sem, kind) + OPEN).fetchone()


# ---------- payment flow (constraint A) ----------
def get_payment(db, pid, user_id=None):
    p = db.execute("SELECT * FROM payments WHERE id=?", (pid,)).fetchone()
    if not p or (user_id is not None and p["user_id"] != user_id):
        raise ServiceError("Payment not found.")
    return p


def pay(db, pid, user_id, mode="ok"):
    p = get_payment(db, pid, user_id)
    if p["status"] == "PENDING_CONFIRMATION":
        return reconcile(db, pid)                         # never charge again; ask the gateway
    if p["status"] != "CREATED":
        return p                                          # double click / already done: no-op
    # atomic claim: only ONE request can move CREATED -> PROCESSING
    n = db.execute("UPDATE payments SET status='PROCESSING', updated_ts=? WHERE id=? AND status='CREATED'",
                   (time.time(), pid)).rowcount
    if n == 0:
        return get_payment(db, pid)
    try:
        res = gateway.charge(db, p["idem_key"], p["amount"], mode if current_app.config["SANDBOX"] else "ok")
    except gateway.Declined:
        _fail(db, pid, "Payment was declined. You were not charged.")
    except gateway.GatewayTimeout:
        db.execute("UPDATE payments SET status='PENDING_CONFIRMATION', note=?, updated_ts=? WHERE id=?",
                   ("Gateway timed out; confirming with the gateway.", time.time(), pid))
    else:
        if res == "CAPTURED":
            finalize_success(db, pid)
        else:
            _fail(db, pid, "Gateway reported: %s." % res)
    return get_payment(db, pid)


def reconcile(db, pid):
    """Ask the gateway what really happened. Only a CAPTURED charge of the right amount marks paid."""
    p = get_payment(db, pid)
    if p["status"] not in ("PENDING_CONFIRMATION", "PROCESSING"):
        return p
    if p["status"] == "PROCESSING" and time.time() - p["updated_ts"] < current_app.config["STUCK_SECONDS"]:
        return p                                          # another request is still working on it
    st, amt = gateway.status(db, p["idem_key"])
    if st == "CAPTURED" and amt == p["amount"]:
        finalize_success(db, pid)
    elif st == "CAPTURED":
        _fail(db, pid, "Amount mismatch - sent to office for manual review.")
    elif st == "REVERSED":
        _fail(db, pid, "The gateway reversed the charge. You were not charged.")
    else:
        _fail(db, pid, "No money was received by the gateway.")
    return get_payment(db, pid)


def reconcile_all(db):
    n = 0
    for r in db.execute("SELECT id FROM payments WHERE status IN ('PENDING_CONFIRMATION','PROCESSING')").fetchall():
        before = r["id"]
        reconcile(db, before)
        n += 1
    return n


def _fail(db, pid, note):
    db.execute("UPDATE payments SET status='FAILED', note=?, updated_ts=? WHERE id=? "
               "AND status IN ('PROCESSING','PENDING_CONFIRMATION')", (note, time.time(), pid))


def finalize_success(db, pid):
    """Mark paid + issue pass in ONE transaction. Safe to call twice."""
    with tx(db):
        n = db.execute("UPDATE payments SET status='SUCCESS', receipt_no='RC-'||printf('%06d',id), "
                       "note=NULL, updated_ts=? WHERE id=? AND status IN ('PROCESSING','PENDING_CONFIRMATION')",
                       (time.time(), pid)).rowcount
        if n == 0:
            return False
        p = db.execute("SELECT * FROM payments WHERE id=?", (pid,)).fetchone()
        db.execute("UPDATE enrollments SET route_id=?, stop_id=?, status='PAID', paid_fee=? "
                   "WHERE user_id=? AND semester=?",
                   (p["route_id"], p["stop_id"], p["route_fee"], p["user_id"], p["semester"]))
        _reissue_pass(db, p["user_id"], p["route_id"], p["id"],
                      "Route changed" if p["kind"] == "change" else "Replaced")
    return True


# ---------- route change (constraint B) ----------
def _change_route(db, enr, route, stop_id):
    """Rule: fee difference = new route full fee - fee already paid for the semester.
    Higher fee -> pay the difference. Lower fee -> refund the difference. No late fee on a change.
    The old pass is revoked in the same transaction in which the new one is issued."""
    uid, sem = enr["user_id"], enr["semester"]
    busy = db.execute("SELECT 1 FROM payments WHERE user_id=? AND semester=? AND kind='change' "
                      "AND status IN ('PROCESSING','PENDING_CONFIRMATION')", (uid, sem)).fetchone()
    if busy:
        raise ServiceError("A route-change payment is being confirmed. Please wait.")
    if route["id"] == enr["route_id"]:
        if stop_id == enr["stop_id"]:
            raise ServiceError("You are already on this route and stop.")
        db.execute("UPDATE enrollments SET stop_id=? WHERE id=?", (stop_id, enr["id"]))
        return "changed", None
    diff = route["fee"] - enr["paid_fee"]
    if diff > 0:
        return "checkout", _open_intent(db, uid, "change", route, stop_id, diff, 0)
    with tx(db):
        db.execute("UPDATE payments SET status='EXPIRED' WHERE user_id=? AND semester=? AND kind='change' "
                   "AND status='CREATED'", (uid, sem))
        db.execute("UPDATE enrollments SET route_id=?, stop_id=?, paid_fee=? WHERE id=?",
                   (route["id"], stop_id, route["fee"], enr["id"]))
        if diff < 0:
            key = uuid.uuid4().hex
            gateway.refund(db, key, -diff)
            ts = time.time()
            db.execute("""INSERT INTO payments(user_id,semester,kind,route_id,stop_id,route_fee,base_fee,late_fee,
                          amount,status,idem_key,note,created_at,ts,updated_ts)
                          VALUES(?,?,'change',?,?,?,?,0,?,'SUCCESS',?,?,?,?,?)""",
                       (uid, sem, route["id"], stop_id, route["fee"], diff, diff, key,
                        "Refund of fee difference for cheaper route", now_str(), ts, ts))
            pid = db.execute("SELECT last_insert_rowid()").fetchone()[0]
            db.execute("UPDATE payments SET receipt_no='RC-'||printf('%06d',id) WHERE id=?", (pid,))
        else:
            pid = None
        _reissue_pass(db, uid, route["id"], pid, "Route changed")
    return "changed", None


# ---------- passes ----------
def _sig(pass_id, user_id, route_id, exp):
    msg = ("%s|%s|%s|%s" % (pass_id, user_id, route_id, exp)).encode()
    return hmac.new(current_app.config["SECRET_KEY"].encode(), msg, hashlib.sha256).hexdigest()[:20]


def pass_code(row):
    exp = row["expires_on"].replace("-", "")
    return "%s.%s.%s" % (row["id"], exp, _sig(row["id"], row["user_id"], row["route_id"], exp))


def _reissue_pass(db, user_id, route_id, payment_id, reason):
    db.execute("UPDATE passes SET status='REVOKED', revoked_reason=? WHERE user_id=? AND status='ACTIVE'",
               (reason, user_id))
    db.execute("INSERT INTO passes(user_id,route_id,payment_id,status,expires_on) VALUES(?,?,?,'ACTIVE',?)",
               (user_id, route_id, payment_id, setting(db, "semester_end")))


def active_pass(db, user_id):
    return db.execute("SELECT p.*, r.name AS route_name FROM passes p JOIN routes r ON r.id=p.route_id "
                      "WHERE p.user_id=? AND p.status='ACTIVE' ORDER BY p.id DESC LIMIT 1", (user_id,)).fetchone()


def verify_pass(db, code, bus_route_id):
    bad = lambda why: {"valid": False, "reason": why}
    parts = (code or "").strip().split(".")
    if len(parts) != 3 or not parts[0].isdigit():
        return bad("Fake pass: code is not a valid pass.")
    row = db.execute("SELECT p.*, u.name, u.login_id, r.name AS route_name FROM passes p "
                     "JOIN users u ON u.id=p.user_id JOIN routes r ON r.id=p.route_id WHERE p.id=?",
                     (int(parts[0]),)).fetchone()
    if not row or not hmac.compare_digest(parts[2], _sig(row["id"], row["user_id"], row["route_id"], parts[1])) \
            or parts[1] != row["expires_on"].replace("-", ""):
        return bad("Fake pass: signature does not match.")
    if row["status"] != "ACTIVE":
        return bad("Pass cancelled (%s). Student must show the new pass." % (row["revoked_reason"] or "revoked"))
    if today() > date.fromisoformat(row["expires_on"]):
        return bad("Pass expired on %s." % row["expires_on"])
    try:
        bus = int(bus_route_id)
    except (TypeError, ValueError):
        return bad("Select the bus route.")
    if row["route_id"] != bus:
        bus_name = db.execute("SELECT name FROM routes WHERE id=?", (bus,)).fetchone()
        return bad("Wrong route: pass is for %s, this bus is %s." %
                   (row["route_name"], bus_name["name"] if bus_name else "unknown"))
    return {"valid": True, "reason": "Valid pass", "student": row["name"], "roll": row["login_id"],
            "route": row["route_name"]}


# ---------- office ----------
def refund_payment(db, pid, actor):
    p = get_payment(db, pid)
    if p["status"] != "SUCCESS" or p["amount"] <= 0:
        raise ServiceError("Only a successful payment can be refunded.")
    later = db.execute("SELECT 1 FROM payments WHERE user_id=? AND semester=? AND kind='change' "
                       "AND status='SUCCESS'", (p["user_id"], p["semester"])).fetchone()
    if p["kind"] == "initial" and later:
        raise ServiceError("This student changed route; refund is not supported for this case.")
    with tx(db):
        n = db.execute("UPDATE payments SET status='REFUNDED', updated_ts=? WHERE id=? AND status='SUCCESS'",
                       (time.time(), pid)).rowcount
        if n == 0:
            raise ServiceError("Already refunded.")
        gateway.refund(db, "refund-%s" % p["idem_key"], p["amount"])
        db.execute("UPDATE passes SET status='REVOKED', revoked_reason='Payment refunded' "
                   "WHERE user_id=? AND status='ACTIVE'", (p["user_id"],))
        db.execute("UPDATE enrollments SET status='CANCELLED', paid_fee=0 WHERE user_id=? AND semester=?",
                   (p["user_id"], p["semester"]))
        audit(db, actor, "refund", "payment %s amount %s" % (pid, p["amount"]))


def update_settings(db, form, actor):
    try:
        date.fromisoformat(form["due_date"])
        date.fromisoformat(form["semester_end"])
        per_day, cap = int(form["late_fee_per_day"]), int(form["late_fee_cap"])
    except (KeyError, ValueError):
        raise ServiceError("Invalid dates or numbers.")
    if per_day < 0 or cap < 0:
        raise ServiceError("Late fee values cannot be negative.")
    with tx(db):
        for k in ("due_date", "semester_end", "late_fee_per_day", "late_fee_cap"):
            db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (k, str(form[k]).strip()))
        audit(db, actor, "settings", str(dict(form)))


def save_route(db, form, actor):
    name = (form.get("name") or "").strip()
    try:
        fee = int(form.get("fee"))
    except (TypeError, ValueError):
        raise ServiceError("Fee must be a whole number.")
    if not name or fee < 0:
        raise ServiceError("Route name and a non-negative fee are required.")
    active = 1 if form.get("active") else 0
    try:
        if form.get("id"):
            db.execute("UPDATE routes SET name=?, fee=?, active=? WHERE id=?", (name, fee, active, form["id"]))
        else:
            db.execute("INSERT INTO routes(name,fee,active) VALUES(?,?,?)", (name, fee, active))
    except sqlite3.IntegrityError:
        raise ServiceError("A route with this name already exists.")
    audit(db, actor, "route", "%s fee=%s active=%s" % (name, fee, active))


def add_stop(db, route_id, name):
    if not (name or "").strip():
        raise ServiceError("Stop name required.")
    db.execute("INSERT INTO stops(route_id,name) VALUES(?,?)", (route_id, name.strip()))


def roster(db):
    return db.execute("""SELECT r.name AS route, u.login_id, u.name, s.name AS stop, e.status, e.paid_fee
        FROM enrollments e JOIN users u ON u.id=e.user_id JOIN routes r ON r.id=e.route_id
        JOIN stops s ON s.id=e.stop_id WHERE e.semester=? ORDER BY r.name, u.login_id""",
        (setting(db, "semester"),)).fetchall()


def report(db):
    sem = setting(db, "semester")
    q = lambda sql, *a: db.execute(sql, a).fetchone()[0] or 0
    out = {
        "net": q("SELECT SUM(amount) FROM payments WHERE semester=? AND status='SUCCESS'", sem),
        "late": q("SELECT SUM(late_fee) FROM payments WHERE semester=? AND status='SUCCESS'", sem),
        "refunded": q("SELECT SUM(amount) FROM payments WHERE semester=? AND status='REFUNDED'", sem),
        "paid_students": q("SELECT COUNT(*) FROM enrollments WHERE semester=? AND status='PAID'", sem),
        "by_route": db.execute("""SELECT r.name, COALESCE(SUM(p.amount),0) AS total, COUNT(DISTINCT p.user_id) AS students
            FROM routes r LEFT JOIN payments p ON p.route_id=r.id AND p.status='SUCCESS' AND p.semester=?
            GROUP BY r.id ORDER BY r.name""", (sem,)).fetchall(),
        "defaulters": db.execute("""SELECT u.login_id, u.name, COALESCE(e.status,'NO ROUTE') AS status
            FROM users u LEFT JOIN enrollments e ON e.user_id=u.id AND e.semester=?
            WHERE u.role='student' AND COALESCE(e.status,'') != 'PAID' ORDER BY u.login_id""", (sem,)).fetchall(),
        "past_due": today() > date.fromisoformat(setting(db, "due_date")),
    }
    return out
