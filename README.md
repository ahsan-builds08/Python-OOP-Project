# Campus Transport Fee Payment System

A web application for managing campus bus transport fees, built for FAST-NUCES Karachi (assignment D4).
Students choose a bus route and pay the semester transport fee online, the transport office manages
routes, fees and rules, and bus staff verify student passes.

> **Note:** The payment gateway is a **mock**. No real money is ever processed.

## Features

- **Students**: register, choose a route and stop, pay online, download an e-receipt, view payment history, change route.
- **Transport office**: manage routes, stops, fees and late-fee rules; view students, payments and reports; reconcile or refund payments.
- **Bus staff**: verify a student's pass for a route and report violations.
- **Payment safety**: idempotent payments, timeout recovery, locked prices and one-active-pass-per-student (see below).
- **Security**: hashed passwords, CSRF protection, login rate limiting, role-based access control.

## Tech Stack

Python 3, Flask 3, SQLite (WAL mode), Jinja2 templates, pytest.

## Getting Started

### Prerequisites

- Python 3.9 or newer

### Installation

```bash
git clone https://github.com/ahsan-builds08/Python-OOP-Project.git
cd Python-OOP-Project

python -m venv venv
source venv/bin/activate        # Windows: venv\Scripts\activate

pip install -r requirements.txt
```

### Run the application

```bash
python run.py
```

Open <http://127.0.0.1:5000>. The database is created and seeded automatically on first start.

### Demo accounts

| Role      | Login        | Password     |
|-----------|--------------|--------------|
| Office    | `office`     | `Office@123` |
| Bus staff | `bus1`       | `Staff@123`  |
| Student   | Self sign-up | Roll number such as `23K-0001` |

Change these credentials before any real deployment.

### Configuration

| Environment variable | Purpose                          | Default                  |
|----------------------|----------------------------------|--------------------------|
| `SECRET_KEY`         | Flask session signing key        | `dev-only-change-me`     |
| `DATABASE`           | Path to the SQLite database file | `transport.db` in the project root |

## Testing

```bash
python -m pytest tests -q          # 24 tests covering all 9 assignment scenarios
python tests/loadtest.py 200 50    # scenario 9: 200 students, 50 at a time
```

The load test writes its summary to `tests/load_result.txt`.

## How the Two Hard Constraints Are Solved

### A. Timeout after money is deducted

1. Checkout creates a payment record with a unique **idempotency key** and a **locked amount**.
2. Pressing "Pay" atomically moves the payment from `CREATED` to `PROCESSING`
   (`UPDATE ... WHERE status='CREATED'`), so a double click can only ever start one charge.
   The gateway also ignores a repeated key.
3. If the gateway times out, the payment becomes `PENDING_CONFIRMATION`, not paid. Pressing "Pay" again,
   "Check status", or the office "Reconcile" button asks the gateway what really happened:
   `CAPTURED` with the correct amount leads to `SUCCESS` and a pass; `REVERSED` or not found leads to `FAILED`.
4. Payment success, enrolment update and pass issue happen in a single database transaction.
   Unique indexes forbid two open payments, or two successful initial payments, for the same student and semester.

### B. Route change

The fee difference is the new route fee minus the fee already paid.
If higher, the student pays the difference; if lower, the difference is refunded. No late fee applies.
The old pass is revoked in the same transaction that issues the new one
(for a paid difference, only after the payment is confirmed).

### Fee changes during payment (scenario 8)

The price is locked when checkout starts and stays valid for 30 minutes.
Fee edits made by the office affect new checkouts only.

## Project Structure

```
app/
  __init__.py     App factory, CSRF protection, error handlers
  views.py        Routes and pages (kept thin)
  services.py     All business rules
  gateway.py      Mock payment gateway
  db.py           SQLite schema and transaction helper
  seed.py         Default settings, accounts and routes
  templates/      Jinja2 templates
  static/         CSS
tests/            Scenario tests and load test
run.py            Application entry point
```

## Contributing

Issues and pull requests are welcome. Please run `python -m pytest tests -q` before submitting a change.
