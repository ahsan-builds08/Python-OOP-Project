from flask import current_app
from .db import connect
from .services import hash_pw


def seed(db=None):
    own = db is None
    db = db or connect(current_app.config["DATABASE"])
    for k, v in {"semester": "Fall 2026", "due_date": "2026-12-05", "semester_end": "2027-01-31",
                 "late_fee_per_day": "100", "late_fee_cap": "1000"}.items():
        db.execute("INSERT OR IGNORE INTO settings VALUES(?,?)", (k, v))
    for login, name, pw, role in [("OFFICE", "Transport Office", "Office@123", "office"),
                                  ("BUS1", "Bus Staff 1", "Staff@123", "staff")]:
        db.execute("INSERT OR IGNORE INTO users(login_id,name,password_hash,role) VALUES(?,?,?,?)",
                   (login, name, hash_pw(pw), role))
    if db.execute("SELECT COUNT(*) FROM routes").fetchone()[0] == 0:
        data = {"Route 1 - North Nazimabad": (25000, ["Nagan Chowrangi", "Hyderi", "Board Office"]),
                "Route 2 - Gulshan-e-Iqbal": (22000, ["Johar Mor", "Aladin Park", "Safoora"]),
                "Route 3 - Clifton / DHA": (30000, ["Do Talwar", "Khayaban-e-Shahbaz", "Zamzama"])}
        for name, (fee, stops) in data.items():
            rid = db.execute("INSERT INTO routes(name,fee) VALUES(?,?)", (name, fee)).lastrowid
            for s in stops:
                db.execute("INSERT INTO stops(route_id,name) VALUES(?,?)", (rid, s))
    if own:
        db.close()
