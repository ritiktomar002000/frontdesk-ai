"""Tiny SQLite data layer. One database serves all of your clients (businesses)."""
import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from .config import settings

SCHEMA = """
CREATE TABLE IF NOT EXISTS businesses (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    trade TEXT,
    twilio_number TEXT UNIQUE NOT NULL,
    owner_name TEXT,
    owner_phone TEXT NOT NULL,
    timezone TEXT DEFAULT 'America/Chicago',
    service_area TEXT,
    hours TEXT,
    google_review_url TEXT,
    forward_mode TEXT DEFAULT 'ring_owner',  -- ring_owner | missed_only
    ring_seconds INTEGER DEFAULT 18,
    screen_calls INTEGER DEFAULT 1,
    pass_caller_id INTEGER DEFAULT 1,
    notify_owner_on_missed_call INTEGER DEFAULT 1,
    daily_summary_hour INTEGER DEFAULT 19,
    faq TEXT
);
CREATE TABLE IF NOT EXISTS leads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    business_id TEXT NOT NULL,
    customer_phone TEXT NOT NULL,
    name TEXT, issue TEXT, address TEXT, urgency TEXT, preferred_time TEXT,
    status TEXT DEFAULT 'collecting',   -- collecting -> new -> booked -> done | lost
    source TEXT,                        -- missed_call | sms | voicemail
    review_requested_at TEXT,
    created_at TEXT, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    business_id TEXT, lead_id INTEGER,
    direction TEXT,                     -- in | out
    from_number TEXT, to_number TEXT, body TEXT,
    channel TEXT,                       -- twilio | demo | skipped
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    call_sid TEXT UNIQUE, business_id TEXT, caller TEXT,
    status TEXT, accepted INTEGER DEFAULT 0, created_at TEXT
);
CREATE TABLE IF NOT EXISTS optouts (
    business_id TEXT, phone TEXT, created_at TEXT,
    PRIMARY KEY (business_id, phone)
);
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    email TEXT UNIQUE NOT NULL,
    name TEXT,
    password_hash TEXT,
    role TEXT NOT NULL,                 -- admin | owner
    business_id TEXT,
    invite_token TEXT,
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS scheduled (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    business_id TEXT, lead_id INTEGER,
    kind TEXT,                          -- followup | reminder | maintenance
    send_at TEXT, body TEXT,
    status TEXT DEFAULT 'pending',      -- pending | sent | cancelled
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS demo_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT, business_name TEXT, phone TEXT, email TEXT, trade TEXT, message TEXT,
    created_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_sched_due ON scheduled(status, send_at);
CREATE INDEX IF NOT EXISTS idx_leads_phone ON leads(business_id, customer_phone);
CREATE INDEX IF NOT EXISTS idx_messages_lead ON messages(lead_id);
"""

OPEN_STATUSES = ("collecting", "new", "quoted", "booked")

# Columns added after the first version; created automatically on startup.
MIGRATIONS = {
    "businesses": {
        "active": "INTEGER DEFAULT 1",
        "plan": "TEXT",
        "billing_status": "TEXT DEFAULT 'none'",
        "stripe_customer_id": "TEXT",
        "stripe_subscription_id": "TEXT",
        "avg_job_value": "INTEGER DEFAULT 350",
        "followups_enabled": "INTEGER DEFAULT 1",
        "reminders_enabled": "INTEGER DEFAULT 1",
        "maintenance_reminder_months": "INTEGER DEFAULT 0",
        "maintenance_service_name": "TEXT DEFAULT 'tune-up'",
        "created_at": "TEXT",
    },
    "leads": {
        "quote_amount": "REAL",
        "quoted_at": "TEXT",
        "appointment_at": "TEXT",
        "notes": "TEXT",
    },
}


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextmanager
def connect():
    path = settings.database_path
    if os.path.dirname(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db():
    with connect() as c:
        c.executescript(SCHEMA)
        for table, cols in MIGRATIONS.items():
            have = {r["name"] for r in c.execute(f"PRAGMA table_info({table})")}
            for col, ddl in cols.items():
                if col not in have:
                    c.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")


def _row(r):
    return dict(r) if r else None


# ---------- businesses ----------
BUSINESS_FIELDS = [
    "id", "name", "trade", "twilio_number", "owner_name", "owner_phone", "timezone",
    "service_area", "hours", "google_review_url", "forward_mode", "ring_seconds", "screen_calls",
    "pass_caller_id", "notify_owner_on_missed_call", "daily_summary_hour", "faq",
    "active", "plan", "avg_job_value", "followups_enabled", "reminders_enabled",
    "maintenance_reminder_months", "maintenance_service_name",
]
EDITABLE_BUSINESS_FIELDS = [f for f in BUSINESS_FIELDS if f not in ("id",)] + [
    "billing_status", "stripe_customer_id", "stripe_subscription_id"]
BOOL_FIELDS = ("screen_calls", "pass_caller_id", "notify_owner_on_missed_call", "active",
               "followups_enabled", "reminders_enabled")


def load_businesses_from_file(path=None):
    """Upsert every business in businesses.json into the database."""
    from .phones import normalize

    path = path or settings.businesses_file
    if not os.path.exists(path):
        return 0
    with open(path) as f:
        items = json.load(f)
    with connect() as c:
        for b in items:
            b = dict(b)
            b["twilio_number"] = normalize(b["twilio_number"])
            b["owner_phone"] = normalize(b["owner_phone"])
            if isinstance(b.get("faq"), (list, dict)):
                b["faq"] = json.dumps(b["faq"])
            for flag in BOOL_FIELDS:
                if flag in b:
                    b[flag] = 1 if b[flag] else 0
            cols = [k for k in BUSINESS_FIELDS if k in b]
            placeholders = ",".join("?" for _ in cols)
            updates = ",".join(f"{k}=excluded.{k}" for k in cols if k != "id")
            c.execute(
                f"INSERT INTO businesses ({','.join(cols)}) VALUES ({placeholders}) "
                f"ON CONFLICT(id) DO UPDATE SET {updates}",
                [b[k] for k in cols],
            )
    return len(items)


def get_business(business_id):
    with connect() as c:
        return _row(c.execute("SELECT * FROM businesses WHERE id=?", (business_id,)).fetchone())


def get_business_by_number(number):
    with connect() as c:
        return _row(c.execute("SELECT * FROM businesses WHERE twilio_number=?", (number,)).fetchone())


def list_businesses(active_only=False):
    q = "SELECT * FROM businesses" + (" WHERE active=1" if active_only else "") + " ORDER BY name"
    with connect() as c:
        return [dict(r) for r in c.execute(q)]


def create_business(data):
    data = {k: v for k, v in data.items() if k in BUSINESS_FIELDS}
    data.setdefault("created_at", now_iso())
    cols = list(data)
    with connect() as c:
        c.execute(f"INSERT INTO businesses ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})",
                  [data[k] for k in cols])
    return get_business(data["id"])


def update_business(business_id, **fields):
    fields = {k: v for k, v in fields.items() if k in EDITABLE_BUSINESS_FIELDS}
    if fields:
        with connect() as c:
            c.execute(f"UPDATE businesses SET {','.join(f'{k}=?' for k in fields)} WHERE id=?",
                      (*fields.values(), business_id))
    return get_business(business_id)


# ---------- leads ----------
def find_open_lead(business_id, phone, within_days=14):
    cutoff = (datetime.now(timezone.utc) - timedelta(days=within_days)).isoformat(timespec="seconds")
    with connect() as c:
        return _row(c.execute(
            f"SELECT * FROM leads WHERE business_id=? AND customer_phone=? "
            f"AND status IN ({','.join('?' for _ in OPEN_STATUSES)}) AND updated_at>=? "
            f"ORDER BY id DESC LIMIT 1",
            (business_id, phone, *OPEN_STATUSES, cutoff),
        ).fetchone())


def find_recent_reviewed_lead(business_id, phone, within_days=7):
    cutoff = (datetime.now(timezone.utc) - timedelta(days=within_days)).isoformat(timespec="seconds")
    with connect() as c:
        return _row(c.execute(
            "SELECT * FROM leads WHERE business_id=? AND customer_phone=? AND status='done' "
            "AND review_requested_at>=? ORDER BY id DESC LIMIT 1",
            (business_id, phone, cutoff),
        ).fetchone())


def latest_lead(business_id, phone):
    with connect() as c:
        return _row(c.execute(
            "SELECT * FROM leads WHERE business_id=? AND customer_phone=? ORDER BY id DESC LIMIT 1",
            (business_id, phone)).fetchone())


def create_lead(business_id, phone, source):
    ts = now_iso()
    with connect() as c:
        cur = c.execute(
            "INSERT INTO leads (business_id, customer_phone, source, status, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?)",
            (business_id, phone, source, "collecting", ts, ts),
        )
        return get_lead(cur.lastrowid, conn=c)


def get_lead(lead_id, conn=None):
    if conn is not None:
        return _row(conn.execute("SELECT * FROM leads WHERE id=?", (lead_id,)).fetchone())
    with connect() as c:
        return _row(c.execute("SELECT * FROM leads WHERE id=?", (lead_id,)).fetchone())


LEAD_FIELDS = {"name", "issue", "address", "urgency", "preferred_time", "status", "review_requested_at",
               "quote_amount", "quoted_at", "appointment_at", "notes"}


def update_lead(lead_id, **fields):
    fields = {k: v for k, v in fields.items() if k in LEAD_FIELDS}
    if not fields:
        return get_lead(lead_id)
    fields["updated_at"] = now_iso()
    sets = ",".join(f"{k}=?" for k in fields)
    with connect() as c:
        c.execute(f"UPDATE leads SET {sets} WHERE id=?", (*fields.values(), lead_id))
        return get_lead(lead_id, conn=c)


def list_leads(business_id=None, statuses=None, limit=200):
    q, args = "SELECT * FROM leads WHERE 1=1", []
    if business_id:
        q += " AND business_id=?"
        args.append(business_id)
    if statuses:
        q += f" AND status IN ({','.join('?' for _ in statuses)})"
        args.extend(statuses)
    q += " ORDER BY id DESC LIMIT ?"
    args.append(limit)
    with connect() as c:
        return [dict(r) for r in c.execute(q, args)]


# ---------- messages ----------
def add_message(business_id, lead_id, direction, from_number, to_number, body, channel):
    with connect() as c:
        c.execute(
            "INSERT INTO messages (business_id, lead_id, direction, from_number, to_number, body, channel, created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (business_id, lead_id, direction, from_number, to_number, body, channel, now_iso()),
        )


def lead_messages(lead_id):
    with connect() as c:
        return [dict(r) for r in c.execute("SELECT * FROM messages WHERE lead_id=? ORDER BY id", (lead_id,))]


def phone_messages(business_id, phone, limit=100):
    with connect() as c:
        return [dict(r) for r in c.execute(
            "SELECT * FROM messages WHERE business_id=? AND (from_number=? OR to_number=?) "
            "ORDER BY id DESC LIMIT ?",
            (business_id, phone, phone, limit),
        )][::-1]


# ---------- calls ----------
def upsert_call(call_sid, business_id, caller, status):
    with connect() as c:
        c.execute(
            "INSERT INTO calls (call_sid, business_id, caller, status, created_at) VALUES (?,?,?,?,?) "
            "ON CONFLICT(call_sid) DO UPDATE SET status=excluded.status",
            (call_sid, business_id, caller, status, now_iso()),
        )


def mark_call_accepted(call_sid):
    with connect() as c:
        c.execute("UPDATE calls SET accepted=1 WHERE call_sid=?", (call_sid,))


def get_call(call_sid):
    with connect() as c:
        return _row(c.execute("SELECT * FROM calls WHERE call_sid=?", (call_sid,)).fetchone())


# ---------- opt-outs ----------
def set_optout(business_id, phone, opted_out=True):
    with connect() as c:
        if opted_out:
            c.execute("INSERT OR IGNORE INTO optouts VALUES (?,?,?)", (business_id, phone, now_iso()))
        else:
            c.execute("DELETE FROM optouts WHERE business_id=? AND phone=?", (business_id, phone))


def is_opted_out(business_id, phone):
    with connect() as c:
        return c.execute("SELECT 1 FROM optouts WHERE business_id=? AND phone=?", (business_id, phone)).fetchone() is not None


# ---------- key/value ----------
def kv_get(k):
    with connect() as c:
        r = c.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
        return r["v"] if r else None


def kv_set(k, v):
    with connect() as c:
        c.execute("INSERT INTO kv VALUES (?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, v))


# ---------- stats ----------
def stats(business_id, since_iso):
    with connect() as c:
        def one(q, *a):
            return c.execute(q, a).fetchone()[0]
        return {
            "calls": one("SELECT COUNT(*) FROM calls WHERE business_id=? AND created_at>=?", business_id, since_iso),
            "missed_calls_caught": one(
                "SELECT COUNT(*) FROM calls WHERE business_id=? AND status='missed' AND created_at>=?", business_id, since_iso),
            "leads": one("SELECT COUNT(*) FROM leads WHERE business_id=? AND created_at>=?", business_id, since_iso),
            "leads_complete": one(
                "SELECT COUNT(*) FROM leads WHERE business_id=? AND status!='collecting' AND created_at>=?", business_id, since_iso),
            "booked_or_done": one(
                "SELECT COUNT(*) FROM leads WHERE business_id=? AND status IN ('booked','done') AND created_at>=?", business_id, since_iso),
            "quoted": one(
                "SELECT COUNT(*) FROM leads WHERE business_id=? AND quoted_at>=?", business_id, since_iso),
            "followups_sent": one(
                "SELECT COUNT(*) FROM scheduled WHERE business_id=? AND status='sent' AND send_at>=?", business_id, since_iso),
            "reviews_requested": one(
                "SELECT COUNT(*) FROM leads WHERE business_id=? AND review_requested_at>=?", business_id, since_iso),
        }


def delete_phone_data(business_id, phone):
    """Used by the demo page's Reset button."""
    with connect() as c:
        ids = [r[0] for r in c.execute(
            "SELECT id FROM leads WHERE business_id=? AND customer_phone=?", (business_id, phone))]
        for i in ids:
            c.execute("DELETE FROM messages WHERE lead_id=?", (i,))
        c.execute("DELETE FROM leads WHERE business_id=? AND customer_phone=?", (business_id, phone))
        c.execute("DELETE FROM messages WHERE business_id=? AND (from_number=? OR to_number=?)", (business_id, phone, phone))
        c.execute("DELETE FROM calls WHERE business_id=? AND caller=?", (business_id, phone))
        c.execute("DELETE FROM optouts WHERE business_id=? AND phone=?", (business_id, phone))
        for i in ids:
            c.execute("DELETE FROM scheduled WHERE lead_id=?", (i,))


# ---------- users ----------
def get_user(user_id):
    with connect() as c:
        return _row(c.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone())


def get_user_by_email(email):
    with connect() as c:
        return _row(c.execute("SELECT * FROM users WHERE lower(email)=lower(?)", (email.strip(),)).fetchone())


def get_user_by_invite(token):
    if not token:
        return None
    with connect() as c:
        return _row(c.execute("SELECT * FROM users WHERE invite_token=?", (token,)).fetchone())


def create_user(email, role, password_hash=None, business_id=None, name=None, invite_token=None):
    with connect() as c:
        cur = c.execute(
            "INSERT INTO users (email, name, password_hash, role, business_id, invite_token, created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (email.strip().lower(), name, password_hash, role, business_id, invite_token, now_iso()))
        return _row(c.execute("SELECT * FROM users WHERE id=?", (cur.lastrowid,)).fetchone())


def update_user(user_id, **fields):
    allowed = {k: v for k, v in fields.items() if k in {"password_hash", "invite_token", "name", "email"}}
    if allowed:
        with connect() as c:
            c.execute(f"UPDATE users SET {','.join(f'{k}=?' for k in allowed)} WHERE id=?",
                      (*allowed.values(), user_id))
    return get_user(user_id)


def business_users(business_id):
    with connect() as c:
        return [dict(r) for r in c.execute("SELECT * FROM users WHERE business_id=? ORDER BY id", (business_id,))]


# ---------- scheduled messages ----------
def schedule(business_id, lead_id, kind, send_at_iso, body):
    with connect() as c:
        c.execute("INSERT INTO scheduled (business_id, lead_id, kind, send_at, body, status, created_at) "
                  "VALUES (?,?,?,?,?,'pending',?)", (business_id, lead_id, kind, send_at_iso, body, now_iso()))


def cancel_scheduled(lead_id, kinds=None):
    q, args = "UPDATE scheduled SET status='cancelled' WHERE lead_id=? AND status='pending'", [lead_id]
    if kinds:
        q += f" AND kind IN ({','.join('?' for _ in kinds)})"
        args += list(kinds)
    with connect() as c:
        return c.execute(q, args).rowcount


def due_scheduled(now_iso_str):
    with connect() as c:
        return [dict(r) for r in c.execute(
            "SELECT * FROM scheduled WHERE status='pending' AND send_at<=? ORDER BY send_at", (now_iso_str,))]


def mark_scheduled(sched_id, status, send_at=None):
    with connect() as c:
        if send_at:
            c.execute("UPDATE scheduled SET status=?, send_at=? WHERE id=?", (status, send_at, sched_id))
        else:
            c.execute("UPDATE scheduled SET status=? WHERE id=?", (status, sched_id))


def lead_scheduled(lead_id):
    with connect() as c:
        return [dict(r) for r in c.execute(
            "SELECT * FROM scheduled WHERE lead_id=? ORDER BY send_at", (lead_id,))]


# ---------- demo requests (from the sales site) ----------
def add_demo_request(**f):
    cols = ["name", "business_name", "phone", "email", "trade", "message"]
    with connect() as c:
        c.execute(f"INSERT INTO demo_requests ({','.join(cols)}, created_at) VALUES ({','.join('?' for _ in cols)},?)",
                  [f.get(k, "") for k in cols] + [now_iso()])


def list_demo_requests(limit=50):
    with connect() as c:
        return [dict(r) for r in c.execute("SELECT * FROM demo_requests ORDER BY id DESC LIMIT ?", (limit,))]
