import os
import secrets

from flask import Flask, abort, request, session, render_template

from . import db as dbm


def create_app(config=None):
    app = Flask(__name__)
    base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    app.config.update(
        SECRET_KEY=os.environ.get("SECRET_KEY", "dev-only-change-me"),
        DATABASE=os.environ.get("DATABASE", os.path.join(base, "transport.db")),
        SANDBOX=True,                 # show the "simulate gateway behaviour" dropdown
        TODAY=None,                   # tests can pin the date
        PASSWORD_HASH_METHOD=None,    # tests use a cheaper hash
        QUOTE_TTL_SECONDS=1800,       # a quoted price is locked for 30 minutes
        MAX_LOGIN_FAILS=5,
        LOCK_SECONDS=900,
        STUCK_SECONDS=60,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
    )
    if config:
        app.config.update(config)

    dbm.init_app(app)
    with app.app_context():
        dbm.init_schema()
        from .seed import seed          # safe to repeat: only fills what is missing
        seed()

    from .views import bp
    app.register_blueprint(bp)

    @app.before_request
    def csrf_protect():
        if "csrf" not in session:
            session["csrf"] = secrets.token_hex(16)
        if request.method == "POST":
            sent = request.form.get("csrf", "").encode()
            if not secrets.compare_digest(sent, session["csrf"].encode()):
                abort(400)

    app.jinja_env.globals["csrf_token"] = lambda: session.get("csrf", "")
    app.jinja_env.filters["rs"] = lambda n: "Rs. {:,}".format(int(n))

    @app.errorhandler(403)
    def forbidden(e):
        return render_template("error.html", code=403, msg="You are not allowed to open this page."), 403

    @app.errorhandler(400)
    def bad(e):
        return render_template("error.html", code=400, msg="Bad request (form expired?). Go back and try again."), 400

    @app.errorhandler(500)
    def server_error(e):
        return render_template("error.html", code=500,
                               msg="Something went wrong on our side. Check the terminal for the error details."), 500

    @app.cli.command("seed")
    def seed_cmd():
        from .seed import seed
        seed()
        print("Seeded. office / Office@123 , bus1 / Staff@123")

    return app
