"""MOCK payment gateway (sandbox). No real money is ever involved.

It behaves like a real one in the ways that matter for the assignment:
  * charge() is idempotent on `key` - the same key never charges twice.
  * mode 'timeout' captures the money and then raises GatewayTimeout (constraint A).
  * status() lets us ask the gateway what really happened (reconciliation).
  * reverse() simulates the bank auto-reversing a charge.
"""
import time


class GatewayTimeout(Exception):
    pass


class Declined(Exception):
    pass


def charge(db, key, amount, mode="ok"):
    row = db.execute("SELECT * FROM gateway_charges WHERE key=?", (key,)).fetchone()
    if row:                                   # idempotent replay
        if row["amount"] != amount:
            raise ValueError("idempotency key reused with a different amount")
        return row["status"]
    if mode == "decline":
        raise Declined()
    db.execute("INSERT OR IGNORE INTO gateway_charges VALUES(?,?,?,?,?)",
               (key, amount, "CAPTURED", "charge", time.time()))
    if mode == "timeout":
        raise GatewayTimeout()                # money taken, answer lost
    return "CAPTURED"


def status(db, key):
    row = db.execute("SELECT status, amount FROM gateway_charges WHERE key=?", (key,)).fetchone()
    return (row["status"], row["amount"]) if row else (None, None)


def reverse(db, key):
    db.execute("UPDATE gateway_charges SET status='REVERSED' WHERE key=? AND status='CAPTURED'", (key,))


def refund(db, key, amount):
    db.execute("INSERT OR IGNORE INTO gateway_charges VALUES(?,?,?,?,?)",
               (key, -abs(amount), "REFUNDED", "refund", time.time()))


def count_charges(db, status="CAPTURED"):
    return db.execute("SELECT COUNT(*) FROM gateway_charges WHERE kind='charge' AND status=?",
                      (status,)).fetchone()[0]
