"""Scenario 9: 200 students pay in the first hour. Run: python tests/loadtest.py [N]
Each simulated student registers, logs in, picks a route, starts checkout and pays (real password hashing).
Prints response-time statistics and verifies no double charges."""
import concurrent.futures as cf
import os
import re
import statistics
import sys
import tempfile
import time
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import create_app, gateway          # noqa: E402
from app.db import connect                   # noqa: E402
from app.seed import seed                    # noqa: E402

N = int(sys.argv[1]) if len(sys.argv) > 1 else 200
WORKERS = int(sys.argv[2]) if len(sys.argv) > 2 else 50      # 50 simultaneous users

path = os.path.join(tempfile.mkdtemp(), "load.db")
app = create_app({"DATABASE": path, "TESTING": True, "TODAY": date(2026, 11, 20)})
with app.app_context():
    seed()
rows = connect(path).execute("SELECT r.id rid, MIN(s.id) sid FROM routes r JOIN stops s ON s.route_id=r.id GROUP BY r.id").fetchall()
timings = {"register": [], "login": [], "route": [], "checkout": [], "pay": []}


def student(i):
    c = app.test_client()
    roll = "23K-%04d" % i
    rid, sid = rows[i % len(rows)]["rid"], rows[i % len(rows)]["sid"]

    def post(name, url, data):
        c.get("/login")
        with c.session_transaction() as s:
            data = dict(data, csrf=s["csrf"])
        t = time.perf_counter()
        r = c.post(url, data=data)
        timings[name].append(time.perf_counter() - t)
        return r

    post("register", "/register", {"roll": roll, "name": "Student %d" % i, "password": "Passw0rd!"})
    post("login", "/login", {"login_id": roll, "password": "Passw0rd!"})
    post("route", "/student/route", {"route_id": rid, "stop_id": sid})
    pid = re.search(r"/pay/(\d+)", post("checkout", "/student/checkout", {}).headers["Location"]).group(1)
    r = post("pay", "/student/pay/" + pid, {"mode": "ok"})
    return r.status_code == 302 and "/receipt/" in r.headers["Location"]


t0 = time.perf_counter()
with cf.ThreadPoolExecutor(WORKERS) as ex:
    ok = list(ex.map(student, range(1, N + 1)))
total = time.perf_counter() - t0
db = connect(path)
out = ["Load test: %d students, %d concurrent, total %.1f s" % (N, WORKERS, total),
       "Successful payments: %d / %d" % (sum(ok), N),
       "Gateway charges: %d (must equal successful payments)" % gateway.count_charges(db),
       "Active passes: %d" % db.execute("SELECT COUNT(*) FROM passes WHERE status='ACTIVE'").fetchone()[0],
       "%-10s %8s %8s %8s" % ("step", "median", "p95", "max")]
for k, v in timings.items():
    v = sorted(v)
    out.append("%-10s %7.0fms %7.0fms %7.0fms" % (k, statistics.median(v) * 1000, v[int(len(v) * .95) - 1] * 1000, v[-1] * 1000))
print("\n".join(out))
open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "load_result.txt"), "w").write("\n".join(out) + "\n")
