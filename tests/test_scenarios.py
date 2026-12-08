"""Test cases TC-01 ... TC-22. Scenarios from the assignment (Section 4) are marked S1..S9."""
import concurrent.futures as cf
import threading
import time
from datetime import date

import pytest

from app import create_app, gateway
from app import services as sv
from app.db import connect
from tests.conftest import Client, FAST, ids, pass_code_of, pay, select_and_checkout


def code_for(app, db, roll):
    with app.app_context():
        row = db.execute("SELECT p.* FROM passes p JOIN users u ON u.id=p.user_id WHERE u.login_id=? "
                         "ORDER BY p.id DESC LIMIT 1", (roll,)).fetchone()
        return sv.pass_code(row)


def verify(app, db, code, route_id):
    with app.app_context():
        return sv.verify_pass(db, code, route_id)


def payment(db, pid):
    return db.execute("SELECT * FROM payments WHERE id=?", (pid,)).fetchone()


# ---------- S1 ----------
def test_tc01_pay_before_due_date(app, db, mk):                       # S1
    s = mk()
    pid, rid = select_and_checkout(s, db)
    pay(s, pid)
    p = payment(db, pid)
    assert p["status"] == "SUCCESS" and p["amount"] == 25000 and p["late_fee"] == 0
    assert p["receipt_no"].startswith("RC-")
    assert db.execute("SELECT status FROM passes").fetchone()["status"] == "ACTIVE"
    assert b"E-receipt" in s.get("/student/receipt/%d" % pid).data
    assert verify(app, db, code_for(app, db, "23K-0001"), rid)["valid"]


# ---------- S2 ----------
def test_tc02_late_fee_added_after_due_date(app, db, mk):             # S2
    app.config["TODAY"] = date(2026, 12, 8)          # 3 days late, Rs.100/day
    s = mk()
    pid, _ = select_and_checkout(s, db)
    p = payment(db, pid)
    assert (p["base_fee"], p["late_fee"], p["amount"]) == (25000, 300, 25300)


def test_tc03_late_fee_is_capped(app, db, mk):
    app.config["TODAY"] = date(2027, 1, 10)
    pid, _ = select_and_checkout(mk(), db)
    assert payment(db, pid)["late_fee"] == 1000


def test_tc04_no_late_fee_on_due_date_itself(app, db, mk):
    app.config["TODAY"] = date(2026, 12, 5)
    pid, _ = select_and_checkout(mk(), db)
    assert payment(db, pid)["late_fee"] == 0


# ---------- S3 : constraint A ----------
def test_tc05_timeout_then_gateway_confirms(app, db, mk):             # S3
    s = mk()
    pid, _ = select_and_checkout(s, db)
    pay(s, pid, "timeout")
    p = payment(db, pid)
    assert p["status"] == "PENDING_CONFIRMATION"                      # NOT paid yet
    assert db.execute("SELECT COUNT(*) FROM passes").fetchone()[0] == 0
    pay(s, pid, "ok")                                                 # student presses Pay again
    pay(s, pid, "ok")
    assert gateway.count_charges(db) == 1                             # money taken exactly once
    assert payment(db, pid)["status"] == "SUCCESS"                    # confirmed by gateway status
    assert db.execute("SELECT COUNT(*) FROM passes WHERE status='ACTIVE'").fetchone()[0] == 1


def test_tc06_timeout_then_gateway_reverses(app, db, mk):             # S3 (reversal branch)
    s = mk()
    pid, _ = select_and_checkout(s, db)
    pay(s, pid, "timeout")
    gateway.reverse(db, payment(db, pid)["idem_key"])
    with app.app_context():
        sv.reconcile_all(db)
    p = payment(db, pid)
    assert p["status"] == "FAILED" and "reversed" in p["note"]
    assert db.execute("SELECT COUNT(*) FROM passes").fetchone()[0] == 0
    # student can start again with a NEW idempotency key
    pid2, _ = select_and_checkout(s, db)
    pay(s, pid2)
    assert pid2 != pid and payment(db, pid2)["status"] == "SUCCESS"


def test_tc07_never_paid_without_money(app, db, mk):                  # S3 / constraint A
    s = mk()
    pid, _ = select_and_checkout(s, db)
    pay(s, pid, "decline")
    assert payment(db, pid)["status"] == "FAILED"
    assert gateway.count_charges(db) == 0
    assert db.execute("SELECT COUNT(*) FROM passes").fetchone()[0] == 0


# ---------- S4 ----------
def test_tc08_double_click_sequential(app, db, mk):                   # S4
    s = mk()
    pid, _ = select_and_checkout(s, db)
    pay(s, pid)
    pay(s, pid)
    assert gateway.count_charges(db) == 1
    assert db.execute("SELECT COUNT(*) FROM payments WHERE status='SUCCESS'").fetchone()[0] == 1
    assert db.execute("SELECT COUNT(*) FROM passes").fetchone()[0] == 1


def test_tc09_double_click_concurrent(app, db, mk):                   # S4 (real race)
    s = mk()
    pid, _ = select_and_checkout(s, db)
    uid = db.execute("SELECT id FROM users WHERE login_id='23K-0001'").fetchone()["id"]
    barrier = threading.Barrier(8)

    def click():
        c = connect(app.config["DATABASE"])
        with app.app_context():
            barrier.wait()
            sv.pay(c, pid, uid)
        c.close()

    with cf.ThreadPoolExecutor(8) as ex:
        list(ex.map(lambda _: click(), range(8)))
    assert gateway.count_charges(db) == 1
    assert db.execute("SELECT COUNT(*) FROM passes").fetchone()[0] == 1
    assert payment(db, pid)["status"] == "SUCCESS"


# ---------- S5 : constraint B ----------
def test_tc10_route_change_upgrade_pays_difference(app, db, mk):      # S5
    s = mk()
    pid, r1 = select_and_checkout(s, db, "Route 1")                   # Rs 25,000
    pay(s, pid)
    old = code_for(app, db, "23K-0001")
    r3, st3 = ids(db, "Route 3")                                      # Rs 30,000
    resp = s.post("/student/route", {"route_id": r3, "stop_id": st3})
    assert "/student/pay/" in resp.headers["Location"]
    pid2 = int(resp.headers["Location"].rsplit("/", 1)[1])
    p2 = payment(db, pid2)
    assert (p2["kind"], p2["amount"], p2["late_fee"]) == ("change", 5000, 0)
    assert verify(app, db, old, r1)["valid"]                          # old pass still works until paid
    pay(s, pid2)
    assert payment(db, pid2)["status"] == "SUCCESS"
    res = verify(app, db, old, r1)
    assert not res["valid"] and "cancelled" in res["reason"].lower()   # old pass rejected
    new = code_for(app, db, "23K-0001")
    assert verify(app, db, new, r3)["valid"]                          # new pass accepted
    assert not verify(app, db, new, r1)["valid"]
    assert db.execute("SELECT paid_fee FROM enrollments").fetchone()["paid_fee"] == 30000


def test_tc11_route_change_downgrade_refunds_difference(app, db, mk):  # S5
    s = mk()
    pid, _ = select_and_checkout(s, db, "Route 3")                    # Rs 30,000
    pay(s, pid)
    old = code_for(app, db, "23K-0001")
    r2, st2 = ids(db, "Route 2")                                      # Rs 22,000
    s.post("/student/route", {"route_id": r2, "stop_id": st2})
    ref = db.execute("SELECT * FROM payments WHERE kind='change'").fetchone()
    assert ref["amount"] == -8000 and ref["status"] == "SUCCESS"
    assert not verify(app, db, old, ids(db, "Route 3")[0])["valid"]
    assert verify(app, db, code_for(app, db, "23K-0001"), r2)["valid"]


def test_tc12_route_change_timeout_keeps_old_pass_until_confirmed(app, db, mk):  # S5 + A
    s = mk()
    pid, r1 = select_and_checkout(s, db, "Route 1")
    pay(s, pid)
    old = code_for(app, db, "23K-0001")
    r3, st3 = ids(db, "Route 3")
    pid2 = int(s.post("/student/route", {"route_id": r3, "stop_id": st3}).headers["Location"].rsplit("/", 1)[1])
    pay(s, pid2, "timeout")
    assert verify(app, db, old, r1)["valid"]                          # nothing changed yet
    pay(s, pid2)
    assert payment(db, pid2)["status"] == "SUCCESS" and gateway.count_charges(db) == 2
    assert not verify(app, db, old, r1)["valid"]


# ---------- S6 ----------
def test_tc13_pass_rejections(app, db, mk):                           # S6
    s = mk()
    pid, r1 = select_and_checkout(s, db, "Route 1")
    pay(s, pid)
    code = code_for(app, db, "23K-0001")
    r2 = ids(db, "Route 2")[0]
    assert verify(app, db, code, r1)["valid"]
    assert "Wrong route" in verify(app, db, code, r2)["reason"]       # other-route pass
    assert "Fake" in verify(app, db, code[:-3] + "abc", r1)["reason"]  # tampered signature
    assert "Fake" in verify(app, db, "hello", r1)["reason"]           # garbage
    assert "Fake" in verify(app, db, "999.20270131.deadbeef", r1)["reason"]  # unknown pass
    app.config["TODAY"] = date(2027, 2, 2)
    assert "expired" in verify(app, db, code, r1)["reason"].lower()   # expired


def test_tc14_staff_page_shows_clear_reason(app, db, mk, staff):      # S6 via UI
    s = mk()
    pid, r1 = select_and_checkout(s, db)
    pay(s, pid)
    r2 = ids(db, "Route 2")[0]
    html = staff.post("/staff", {"code": code_for(app, db, "23K-0001"), "bus_route_id": r2}).data
    assert b"REJECTED" in html and b"Wrong route" in html


# ---------- S7 ----------
def test_tc15_login_no_detail_leak_and_rate_limit(app, db, mk):       # S7
    mk("23K-0002", "Sara", "Passw0rd!", login=False)
    a = Client(app).login("23K-9999", "whatever1")                    # unregistered
    b = Client(app).login("23K-0002", "wrong-password")               # wrong password
    assert a.status_code == b.status_code == 200
    assert b"Invalid roll number or password." in a.data and b"Invalid roll number or password." in b.data
    c = Client(app)
    for _ in range(5):
        c.login("23K-0002", "bad-guess")
    r = c.login("23K-0002", "Passw0rd!")                              # correct password, but locked
    assert b"Too many attempts" in r.data
    assert c.get("/student").status_code == 302                       # still not logged in


def test_tc16_role_protection(app, db, mk, staff):
    s = mk()
    assert s.get("/office").status_code == 403
    assert s.get("/staff").status_code == 403
    assert staff.get("/student").status_code == 403
    assert Client(app).get("/student").status_code == 302             # anonymous -> login
    assert s.c.post("/student/checkout").status_code == 400           # missing CSRF token


# ---------- S8 ----------
def test_tc17_fee_change_while_paying(app, db, mk, office):           # S8
    """RULE: the price is locked when checkout starts. Office edits apply only to NEW checkouts."""
    s = mk()
    pid, rid = select_and_checkout(s, db, "Route 1")                  # quoted Rs 25,000
    office.post("/office/route", {"id": rid, "name": "Route 1 - North Nazimabad", "fee": 28000, "active": "1"})
    pay(s, pid)
    assert payment(db, pid)["amount"] == 25000                        # one consistent amount
    assert gateway.status(db, payment(db, pid)["idem_key"]) == ("CAPTURED", 25000)
    s2 = mk("23K-0003", "Bilal")
    pid2, _ = select_and_checkout(s2, db, "Route 1")
    assert payment(db, pid2)["amount"] == 28000                       # new checkouts use the new fee


# ---------- other functional tests ----------
def test_tc18_office_reports_and_refund(app, db, mk, office):
    s1, s2 = mk("23K-0001"), mk("23K-0002", "Sara")
    pid, rid = select_and_checkout(s1, db)
    pay(s1, pid)
    select_and_checkout(s2, db, "Route 2")                            # selected, unpaid
    assert b"PAID" in office.get("/office/students").data and b"UNPAID" in office.get("/office/students").data
    rep = office.get("/office/reports").data
    assert b"Rs. 25,000" in rep and b"23K-0002" in rep
    office.post("/office/payments/%d/verify" % pid)
    assert payment(db, pid)["verified_by"] == "OFFICE"
    code = code_for(app, db, "23K-0001")
    office.post("/office/payments/%d/refund" % pid)
    assert payment(db, pid)["status"] == "REFUNDED"
    assert not verify(app, db, code, rid)["valid"]
    office.post("/office/payments/%d/refund" % pid)                   # second refund is a no-op
    assert gateway.count_charges(db, "REFUNDED") == 0 and db.execute(
        "SELECT COUNT(*) FROM gateway_charges WHERE kind='refund'").fetchone()[0] == 1


def test_tc19_office_manage_routes_stops_rules(app, db, office):
    office.post("/office/route", {"name": "Route 4 - Malir", "fee": "20000", "active": "1"})
    rid = db.execute("SELECT id FROM routes WHERE name LIKE 'Route 4%'").fetchone()["id"]
    office.post("/office/stop", {"route_id": rid, "name": "Malir Halt"})
    assert db.execute("SELECT COUNT(*) FROM stops WHERE route_id=?", (rid,)).fetchone()[0] == 1
    office.post("/office/settings", {"due_date": "2026-12-20", "semester_end": "2027-02-15",
                                     "late_fee_per_day": "50", "late_fee_cap": "500"})
    assert sv.setting(db, "due_date") == "2026-12-20" and sv.setting(db, "late_fee_cap") == "500"
    office.post("/office/settings", {"due_date": "not-a-date", "semester_end": "x",
                                     "late_fee_per_day": "1", "late_fee_cap": "1"})
    assert sv.setting(db, "due_date") == "2026-12-20"                 # invalid input rejected


def test_tc20_bus_staff_reports_violation(app, db, staff, office):
    staff.post("/staff/report", {"roll": "23K-0077", "bus_route_id": ids(db, "Route 1")[0], "note": "No pass"})
    assert b"23K-0077" in office.get("/office/reports").data


def test_tc21_registration_validation(app, db, mk):
    c = Client(app)
    assert b"Roll number must look like" in c.post("/register", {"roll": "abc", "name": "X", "password": "Passw0rd!"}).data
    assert b"at least 8" in c.post("/register", {"roll": "23K-0009", "name": "X", "password": "short"}).data
    mk("23K-0010", "Dup", login=False)
    assert b"already registered" in c.post("/register", {"roll": "23k-0010", "name": "Dup", "password": "Passw0rd!"}).data


def test_tc22_invalid_route_stop_rejected(app, db, mk):
    s = mk()
    r1, _ = ids(db, "Route 1")
    _, stop_of_r2 = ids(db, "Route 2")
    s.post("/student/route", {"route_id": r1, "stop_id": stop_of_r2})   # stop belongs to another route
    assert db.execute("SELECT COUNT(*) FROM enrollments").fetchone()[0] == 0


def test_tc23_cannot_pay_another_students_payment(app, db, mk):
    a = mk("23K-0001")
    pid, _ = select_and_checkout(a, db)
    b = mk("23K-0002", "Sara")
    assert pay(b, pid).status_code == 403
    assert payment(db, pid)["status"] == "CREATED"


def test_tc24_all_pages_render(app, db, mk, office, staff):
    assert b"Pay for your point bus" in Client(app).get("/login").data
    assert b"Get your bus pass" in Client(app).get("/register").data
    s = mk()
    pid, _ = select_and_checkout(s, db)
    for url in ("/student", "/student/history", "/student/pay/%d" % pid):
        assert s.get(url).status_code == 200
    pay(s, pid)
    assert b"Digital bus pass" in s.get("/student").data
    for url in ("/office", "/office/students", "/office/payments", "/office/reports"):
        assert office.get(url).status_code == 200
    assert staff.get("/staff").status_code == 200
