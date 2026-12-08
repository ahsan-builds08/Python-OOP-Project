from functools import wraps

from flask import (Blueprint, abort, current_app, flash, g, redirect, render_template,
                   request, session, url_for)

from . import services as sv
from .db import get_db

bp = Blueprint("main", __name__)


@bp.before_app_request
def load_user():
    g.user = None
    if session.get("uid"):
        g.user = get_db().execute("SELECT * FROM users WHERE id=?", (session["uid"],)).fetchone()


def role_required(role):
    def deco(f):
        @wraps(f)
        def w(*a, **k):
            if not g.user:
                return redirect(url_for("main.login"))
            if g.user["role"] != role:
                abort(403)
            return f(*a, **k)
        return w
    return deco


def home_for(u):
    return url_for({"student": "main.student", "office": "main.office", "staff": "main.staff"}[u["role"]])


@bp.route("/")
def index():
    return redirect(home_for(g.user) if g.user else url_for("main.login"))


@bp.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        user, err = sv.authenticate(get_db(), request.form.get("login_id"), request.form.get("password"),
                                    request.remote_addr or "-")
        if user:
            session.clear()
            session["uid"] = user["id"]
            return redirect(home_for(user))
        flash("Too many attempts. Try again later." if err == "locked" else "Invalid roll number or password.")
    return render_template("login.html")


@bp.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        try:
            sv.register_student(get_db(), request.form.get("roll"), request.form.get("name"),
                                request.form.get("password"))
            flash("Account created. Please log in.")
            return redirect(url_for("main.login"))
        except sv.ServiceError as e:
            flash(str(e))
    return render_template("register.html")


@bp.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("main.login"))


# ---------------- student ----------------
@bp.route("/student")
@role_required("student")
def student():
    db = get_db()
    sem = sv.setting(db, "semester")
    routes = db.execute("SELECT * FROM routes WHERE active=1 ORDER BY name").fetchall()
    stops = {r["id"]: db.execute("SELECT * FROM stops WHERE route_id=?", (r["id"],)).fetchall() for r in routes}
    enr = db.execute("SELECT e.*, r.name AS route_name, r.fee AS route_fee, s.name AS stop_name FROM enrollments e "
                     "JOIN routes r ON r.id=e.route_id JOIN stops s ON s.id=e.stop_id "
                     "WHERE e.user_id=? AND e.semester=?", (g.user["id"], sem)).fetchone()
    openp = db.execute("SELECT * FROM payments WHERE user_id=? AND semester=? AND status IN "
                       "('CREATED','PROCESSING','PENDING_CONFIRMATION') ORDER BY id DESC",
                       (g.user["id"], sem)).fetchall()
    ps = sv.active_pass(db, g.user["id"])
    return render_template("student.html", sem=sem, routes=routes, stops=stops, enr=enr, openp=openp,
                           ps=ps, code=sv.pass_code(ps) if ps else None, due=sv.setting(db, "due_date"),
                           late_now=sv.late_fee_for(db))


@bp.route("/student/route", methods=["POST"])
@role_required("student")
def student_route():
    try:
        kind, p = sv.choose_route(get_db(), g.user["id"], request.form.get("route_id"), request.form.get("stop_id"))
    except sv.ServiceError as e:
        flash(str(e))
        return redirect(url_for("main.student"))
    if kind == "checkout":
        return redirect(url_for("main.pay_page", pid=p["id"]))
    flash("Route updated. Your new pass is ready." if kind == "changed" else "Route selected. Proceed to payment.")
    return redirect(url_for("main.student"))


@bp.route("/student/checkout", methods=["POST"])
@role_required("student")
def checkout():
    try:
        p = sv.start_checkout(get_db(), g.user["id"])
    except sv.ServiceError as e:
        flash(str(e))
        return redirect(url_for("main.student"))
    return redirect(url_for("main.pay_page", pid=p["id"]))


@bp.route("/student/pay/<int:pid>")
@role_required("student")
def pay_page(pid):
    try:
        p = sv.get_payment(get_db(), pid, g.user["id"])
    except sv.ServiceError:
        abort(403)
    route = get_db().execute("SELECT name FROM routes WHERE id=?", (p["route_id"],)).fetchone()
    return render_template("pay.html", p=p, route=route, sandbox=current_app.config["SANDBOX"])


@bp.route("/student/pay/<int:pid>", methods=["POST"])
@role_required("student")
def pay_do(pid):
    try:
        if request.form.get("action") == "refresh":
            sv.get_payment(get_db(), pid, g.user["id"])
            p = sv.reconcile(get_db(), pid)
        else:
            p = sv.pay(get_db(), pid, g.user["id"], request.form.get("mode", "ok"))
    except sv.ServiceError:
        abort(403)
    if p["status"] == "SUCCESS":
        return redirect(url_for("main.receipt", pid=pid))
    return redirect(url_for("main.pay_page", pid=pid))


@bp.route("/student/receipt/<int:pid>")
@role_required("student")
def receipt(pid):
    db = get_db()
    try:
        p = sv.get_payment(db, pid, g.user["id"])
    except sv.ServiceError:
        abort(403)
    if p["status"] not in ("SUCCESS", "REFUNDED"):
        return redirect(url_for("main.pay_page", pid=pid))
    route = db.execute("SELECT name FROM routes WHERE id=?", (p["route_id"],)).fetchone()
    stop = db.execute("SELECT name FROM stops WHERE id=?", (p["stop_id"],)).fetchone()
    return render_template("receipt.html", p=p, route=route, stop=stop)


@bp.route("/student/history")
@role_required("student")
def history():
    rows = get_db().execute("SELECT p.*, r.name AS route_name FROM payments p JOIN routes r ON r.id=p.route_id "
                            "WHERE p.user_id=? ORDER BY p.id DESC", (g.user["id"],)).fetchall()
    return render_template("history.html", rows=rows)


# ---------------- office ----------------
@bp.route("/office")
@role_required("office")
def office():
    db = get_db()
    routes = db.execute("SELECT * FROM routes ORDER BY name").fetchall()
    stops = {r["id"]: db.execute("SELECT * FROM stops WHERE route_id=?", (r["id"],)).fetchall() for r in routes}
    st = {k: sv.setting(db, k) for k in ("semester", "due_date", "semester_end", "late_fee_per_day", "late_fee_cap")}
    return render_template("office.html", routes=routes, stops=stops, st=st)


@bp.route("/office/route", methods=["POST"])
@role_required("office")
def office_route():
    try:
        sv.save_route(get_db(), request.form, g.user["login_id"])
        flash("Route saved.")
    except sv.ServiceError as e:
        flash(str(e))
    return redirect(url_for("main.office"))


@bp.route("/office/stop", methods=["POST"])
@role_required("office")
def office_stop():
    try:
        sv.add_stop(get_db(), request.form.get("route_id"), request.form.get("name"))
        flash("Stop added.")
    except sv.ServiceError as e:
        flash(str(e))
    return redirect(url_for("main.office"))


@bp.route("/office/settings", methods=["POST"])
@role_required("office")
def office_settings():
    try:
        sv.update_settings(get_db(), request.form, g.user["login_id"])
        flash("Settings saved.")
    except sv.ServiceError as e:
        flash(str(e))
    return redirect(url_for("main.office"))


@bp.route("/office/students")
@role_required("office")
def office_students():
    return render_template("office_students.html", rows=sv.roster(get_db()))


@bp.route("/office/payments")
@role_required("office")
def office_payments():
    rows = get_db().execute("SELECT p.*, u.login_id, u.name FROM payments p JOIN users u ON u.id=p.user_id "
                            "ORDER BY p.id DESC LIMIT 300").fetchall()
    return render_template("office_payments.html", rows=rows)


@bp.route("/office/payments/<int:pid>/<action>", methods=["POST"])
@role_required("office")
def office_payment_action(pid, action):
    db = get_db()
    try:
        if action == "verify":
            db.execute("UPDATE payments SET verified_by=? WHERE id=? AND status='SUCCESS'",
                       (g.user["login_id"], pid))
            flash("Payment verified.")
        elif action == "refund":
            sv.refund_payment(db, pid, g.user["login_id"])
            flash("Payment refunded and pass cancelled.")
        elif action == "reconcile":
            sv.reconcile(db, pid)
            flash("Reconciled with gateway.")
        else:
            abort(404)
    except sv.ServiceError as e:
        flash(str(e))
    return redirect(url_for("main.office_payments"))


@bp.route("/office/reports")
@role_required("office")
def office_reports():
    db = get_db()
    viol = db.execute("SELECT v.*, r.name AS route_name FROM violations v LEFT JOIN routes r ON r.id=v.route_id "
                      "ORDER BY v.id DESC LIMIT 100").fetchall()
    return render_template("office_reports.html", r=sv.report(db), viol=viol)


# ---------------- bus staff ----------------
@bp.route("/staff", methods=["GET", "POST"])
@role_required("staff")
def staff():
    db = get_db()
    routes = db.execute("SELECT * FROM routes WHERE active=1 ORDER BY name").fetchall()
    result = None
    if request.method == "POST":
        result = sv.verify_pass(db, request.form.get("code"), request.form.get("bus_route_id"))
    return render_template("staff.html", routes=routes, result=result)


@bp.route("/staff/report", methods=["POST"])
@role_required("staff")
def staff_report():
    roll = (request.form.get("roll") or "").strip()[:20]
    if not roll:
        flash("Enter the student's roll number or name.")
    else:
        get_db().execute("INSERT INTO violations(roll_text,route_id,reported_by,note,created_at) VALUES(?,?,?,?,?)",
                         (roll, request.form.get("bus_route_id") or None, g.user["login_id"],
                          (request.form.get("note") or "")[:200], sv.now_str()))
        flash("Report submitted to the transport office.")
    return redirect(url_for("main.staff"))
