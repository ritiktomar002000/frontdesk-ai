"""Tiny SQLite data layer. One database serves all of your clients (businesses)."""
import json
import os
import secrets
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
    faq TEXT,
    business_type TEXT DEFAULT 'custom',
    playbook_json TEXT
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
CREATE TABLE IF NOT EXISTS service_conversations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    business_id TEXT NOT NULL, lead_id INTEGER NOT NULL, call_sid TEXT UNIQUE NOT NULL,
    recording_sid TEXT, status TEXT NOT NULL DEFAULT 'recording', call_status TEXT NOT NULL DEFAULT 'ringing',
    transcript TEXT, summary TEXT, error TEXT, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS work_tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    business_id TEXT NOT NULL, lead_id INTEGER NOT NULL, conversation_id INTEGER,
    title TEXT NOT NULL, description TEXT, due_date TEXT, assigned_to TEXT,
    status TEXT NOT NULL DEFAULT 'todo', created_at TEXT NOT NULL, updated_at TEXT NOT NULL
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
CREATE TABLE IF NOT EXISTS staff (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    business_id TEXT NOT NULL,
    name TEXT NOT NULL,
    phone TEXT,
    role TEXT NOT NULL DEFAULT 'technician',
    active INTEGER DEFAULT 1,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS appointments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    business_id TEXT NOT NULL,
    lead_id INTEGER,
    staff_id INTEGER,
    starts_at TEXT NOT NULL,
    ends_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'scheduled',
    customer_name TEXT,
    customer_phone TEXT,
    notes TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS appointment_blockouts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    business_id TEXT NOT NULL,
    starts_at TEXT NOT NULL,
    ends_at TEXT NOT NULL,
    reason TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS estimates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    business_id TEXT NOT NULL,
    lead_id INTEGER NOT NULL,
    title TEXT NOT NULL,
    description TEXT,
    amount REAL NOT NULL,
    deposit_amount REAL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'draft',
    customer_token TEXT UNIQUE,
    stripe_checkout_id TEXT,
    approved_at TEXT,
    paid_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS locations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    business_id TEXT NOT NULL,
    name TEXT NOT NULL,
    address TEXT,
    phone TEXT,
    active INTEGER DEFAULT 1,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sched_due ON scheduled(status, send_at);
CREATE INDEX IF NOT EXISTS idx_leads_phone ON leads(business_id, customer_phone);
CREATE INDEX IF NOT EXISTS idx_messages_lead ON messages(lead_id);
CREATE INDEX IF NOT EXISTS idx_conversations_lead ON service_conversations(lead_id, id);
CREATE INDEX IF NOT EXISTS idx_tasks_business_status ON work_tasks(business_id, status, due_date);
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
        "public_booking_enabled": "INTEGER DEFAULT 1",
        "booking_interval_minutes": "INTEGER DEFAULT 60",
        "booking_window_days": "INTEGER DEFAULT 30",
        "booking_lead_days": "INTEGER DEFAULT 0",
        "business_hours_json": "TEXT",
        "location_id": "INTEGER",
        "business_type": "TEXT DEFAULT 'custom'",
        "playbook_json": "TEXT",
    },
    "leads": {
        "quote_amount": "REAL",
        "quoted_at": "TEXT",
        "appointment_at": "TEXT",
        "notes": "TEXT",
        "lost_reason": "TEXT",
        "source_detail": "TEXT",
        "estimated_value": "REAL",
        "assigned_to": "TEXT",
        "dispatch_status": "TEXT DEFAULT 'unassigned'",
        "sla_due_at": "TEXT",
        "customer_confirmed": "INTEGER DEFAULT 0",
        "assigned_staff_id": "INTEGER",
        "work_status": "TEXT DEFAULT 'not_posted'",
        "intake_data": "TEXT DEFAULT '{}'",
    },
    "staff": {"user_id": "INTEGER"},
    "calls": {
        "lead_id": "INTEGER",
        "recording_consent": "INTEGER DEFAULT 0",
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
    "business_type", "playbook_json",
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
               "quote_amount", "quoted_at", "appointment_at", "notes", "lost_reason", "source_detail",
               "estimated_value", "assigned_to", "dispatch_status", "sla_due_at", "customer_confirmed",
               "assigned_staff_id", "work_status", "intake_data"}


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


def set_call_recording_consent(call_sid, lead_id):
    with connect() as c:
        c.execute("UPDATE calls SET recording_consent=1, lead_id=? WHERE call_sid=?", (lead_id, call_sid))


# ---------- recorded service conversations ----------
def create_conversation(business_id, lead_id, call_sid):
    with connect() as c:
        c.execute(
            "INSERT OR IGNORE INTO service_conversations "
            "(business_id, lead_id, call_sid, status, call_status, created_at) "
            "VALUES (?,?,?,'recording','ringing',?)",
            (business_id, lead_id, call_sid, now_iso()),
        )
        return _row(c.execute("SELECT * FROM service_conversations WHERE call_sid=?", (call_sid,)).fetchone())


def get_conversation(conversation_id, conn=None):
    if conn is not None:
        return _row(conn.execute("SELECT * FROM service_conversations WHERE id=?",
                                 (conversation_id,)).fetchone())
    with connect() as c:
        return _row(c.execute("SELECT * FROM service_conversations WHERE id=?",
                              (conversation_id,)).fetchone())


def conversation_for_call(call_sid):
    with connect() as c:
        return _row(c.execute("SELECT * FROM service_conversations WHERE call_sid=?", (call_sid,)).fetchone())


def finish_conversation_call(call_sid, answered):
    with connect() as c:
        row = c.execute("SELECT * FROM service_conversations WHERE call_sid=?", (call_sid,)).fetchone()
        if not row:
            return None
        if answered:
            c.execute(
                "UPDATE service_conversations SET call_status='answered', "
                "status=CASE WHEN recording_sid IS NOT NULL THEN 'queued' ELSE status END "
                "WHERE call_sid=?",
                (call_sid,),
            )
        else:
            c.execute(
                "UPDATE service_conversations SET call_status='missed', status='skipped' WHERE call_sid=?",
                (call_sid,),
            )
        return _row(c.execute("SELECT * FROM service_conversations WHERE call_sid=?", (call_sid,)).fetchone())


def attach_conversation_recording(call_sid, recording_sid):
    with connect() as c:
        row = c.execute("SELECT * FROM service_conversations WHERE call_sid=?", (call_sid,)).fetchone()
        if not row:
            return None
        status = "queued" if row["call_status"] == "answered" else row["status"]
        if row["call_status"] == "missed":
            status = "skipped"
        c.execute(
            "UPDATE service_conversations SET recording_sid=?, status=? WHERE call_sid=?",
            (recording_sid, status, call_sid),
        )
        return _row(c.execute("SELECT * FROM service_conversations WHERE call_sid=?", (call_sid,)).fetchone())


def update_conversation_status(conversation_id, status, error=None):
    with connect() as c:
        c.execute("UPDATE service_conversations SET status=?, error=? WHERE id=?",
                  (status, error, conversation_id))
        return get_conversation(conversation_id, conn=c)


def claim_conversation(conversation_id):
    with connect() as c:
        changed = c.execute(
            "UPDATE service_conversations SET status='processing', error=NULL "
            "WHERE id=? AND status='queued'",
            (conversation_id,),
        ).rowcount
        return get_conversation(conversation_id, conn=c) if changed else None


def save_conversation_transcript(conversation_id, transcript):
    with connect() as c:
        c.execute("UPDATE service_conversations SET transcript=? WHERE id=?",
                  (transcript, conversation_id))


def complete_conversation(conversation_id, summary, tasks):
    ts = now_iso()
    with connect() as c:
        row = c.execute("SELECT business_id, lead_id FROM service_conversations WHERE id=?",
                        (conversation_id,)).fetchone()
        if not row:
            raise ValueError("Conversation not found")
        c.execute("DELETE FROM work_tasks WHERE conversation_id=?", (conversation_id,))
        for task in tasks:
            c.execute(
                "INSERT INTO work_tasks "
                "(business_id, lead_id, conversation_id, title, description, due_date, assigned_to, "
                "status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,'todo',?,?)",
                (row["business_id"], row["lead_id"], conversation_id, task["title"],
                 task.get("description", ""), task.get("due_date"), task.get("assigned_to", ""), ts, ts),
            )
        c.execute(
            "UPDATE service_conversations SET summary=?, status='completed', error=NULL WHERE id=?",
            (summary, conversation_id),
        )
        return get_conversation(conversation_id, conn=c)


def lead_conversations(lead_id):
    with connect() as c:
        return [dict(r) for r in c.execute(
            "SELECT * FROM service_conversations WHERE lead_id=? AND status!='skipped' ORDER BY id DESC",
            (lead_id,),
        )]


# ---------- work tasks ----------
def create_task(business_id, lead_id, title, description="", due_date=None, assigned_to="",
                conversation_id=None):
    ts = now_iso()
    with connect() as c:
        cur = c.execute(
            "INSERT INTO work_tasks "
            "(business_id, lead_id, conversation_id, title, description, due_date, assigned_to, "
            "status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,'todo',?,?)",
            (business_id, lead_id, conversation_id, title, description, due_date, assigned_to, ts, ts),
        )
        return _row(c.execute("SELECT * FROM work_tasks WHERE id=?", (cur.lastrowid,)).fetchone())


def get_task(task_id):
    with connect() as c:
        return _row(c.execute("SELECT * FROM work_tasks WHERE id=?", (task_id,)).fetchone())


def update_task(task_id, **fields):
    allowed = {"title", "description", "due_date", "assigned_to", "status"}
    fields = {k: v for k, v in fields.items() if k in allowed}
    if fields:
        fields["updated_at"] = now_iso()
        with connect() as c:
            c.execute(f"UPDATE work_tasks SET {','.join(f'{k}=?' for k in fields)} WHERE id=?",
                      (*fields.values(), task_id))
    return get_task(task_id)


def list_tasks(business_id, lead_id=None):
    query = (
        "SELECT t.*, l.name AS customer_name, l.customer_phone, l.issue AS customer_issue "
        "FROM work_tasks t JOIN leads l ON l.id=t.lead_id WHERE t.business_id=?"
    )
    args = [business_id]
    if lead_id is not None:
        query += " AND t.lead_id=?"
        args.append(lead_id)
    query += (
        " ORDER BY CASE t.status WHEN 'todo' THEN 0 WHEN 'in_progress' THEN 1 ELSE 2 END, "
        "CASE WHEN t.due_date IS NULL THEN 1 ELSE 0 END, t.due_date, t.id DESC"
    )
    with connect() as c:
        return [dict(r) for r in c.execute(query, args)]


# ---------- staff, appointments, blockouts, estimates ----------
def list_staff(business_id, active_only=True):
    q = ("SELECT s.*,u.email,u.invite_token,u.id AS linked_user_id "
         "FROM staff s LEFT JOIN users u ON u.id=s.user_id WHERE s.business_id=?")
    args = [business_id]
    if active_only:
        q += " AND active=1"
    q += " ORDER BY s.name"
    with connect() as c:
        return [dict(r) for r in c.execute(q, args)]


def create_staff(business_id, name, phone="", role="technician", user_id=None):
    ts = now_iso()
    with connect() as c:
        cur = c.execute(
            "INSERT INTO staff (business_id,name,phone,role,user_id,active,created_at) "
            "VALUES (?,?,?,?,?,1,?)",
            (business_id, name, phone, role, user_id, ts),
        )
        return _row(c.execute(
            "SELECT s.*,u.email,u.invite_token,u.id AS linked_user_id "
            "FROM staff s LEFT JOIN users u ON u.id=s.user_id WHERE s.id=?",
            (cur.lastrowid,),
        ).fetchone())


def create_staff_invite(business_id, name, phone, staff_role, email, invite_token):
    ts = now_iso()
    with connect() as c:
        user_cur = c.execute(
            "INSERT INTO users (email,name,password_hash,role,business_id,invite_token,created_at) "
            "VALUES (?,?,NULL,'staff',?,?,?)",
            (email, name, business_id, invite_token, ts),
        )
        staff_cur = c.execute(
            "INSERT INTO staff (business_id,name,phone,role,user_id,active,created_at) "
            "VALUES (?,?,?,?,?,1,?)",
            (business_id, name, phone, staff_role, user_cur.lastrowid, ts),
        )
        staff = _row(c.execute(
            "SELECT s.*,u.email,u.invite_token,u.id AS linked_user_id "
            "FROM staff s JOIN users u ON u.id=s.user_id WHERE s.id=?",
            (staff_cur.lastrowid,),
        ).fetchone())
    return staff


def invite_existing_staff(staff_id, business_id, email, invite_token):
    ts = now_iso()
    with connect() as c:
        staff = c.execute(
            "SELECT id,name FROM staff WHERE id=? AND business_id=? AND active=1 AND user_id IS NULL",
            (staff_id, business_id),
        ).fetchone()
        if not staff:
            return None
        user_cur = c.execute(
            "INSERT INTO users (email,name,password_hash,role,business_id,invite_token,created_at) "
            "VALUES (?,?,NULL,'staff',?,?,?)",
            (email, staff["name"], business_id, invite_token, ts),
        )
        updated = c.execute(
            "UPDATE staff SET user_id=? WHERE id=? AND business_id=? AND user_id IS NULL",
            (user_cur.lastrowid, staff_id, business_id),
        ).rowcount
        if not updated:
            c.execute("DELETE FROM users WHERE id=?", (user_cur.lastrowid,))
            return None
        return _row(c.execute(
            "SELECT s.*,u.email,u.invite_token,u.id AS linked_user_id "
            "FROM staff s JOIN users u ON u.id=s.user_id WHERE s.id=?",
            (staff_id,),
        ).fetchone())


def staff_for_user(user_id, business_id=None):
    q = "SELECT * FROM staff WHERE user_id=? AND active=1"
    args = [user_id]
    if business_id:
        q += " AND business_id=?"
        args.append(business_id)
    with connect() as c:
        return _row(c.execute(q, args).fetchone())


def get_staff(staff_id, business_id=None):
    q = "SELECT * FROM staff WHERE id=?"
    args = [staff_id]
    if business_id:
        q += " AND business_id=?"
        args.append(business_id)
    with connect() as c:
        return _row(c.execute(q, args).fetchone())


def available_jobs(business_id):
    with connect() as c:
        return [dict(r) for r in c.execute(
            "SELECT l.*,a.starts_at AS appointment_starts_at "
            "FROM leads l LEFT JOIN appointments a ON a.lead_id=l.id AND a.status='scheduled' "
            "WHERE l.business_id=? AND l.status='booked' AND l.work_status='available' "
            "AND l.assigned_staff_id IS NULL ORDER BY COALESCE(a.starts_at,l.appointment_at),l.id",
            (business_id,),
        )]


def staff_jobs(business_id, staff_id):
    with connect() as c:
        return [dict(r) for r in c.execute(
            "SELECT l.*,a.starts_at AS appointment_starts_at "
            "FROM leads l LEFT JOIN appointments a ON a.lead_id=l.id AND a.status='scheduled' "
            "WHERE l.business_id=? AND l.assigned_staff_id=? "
            "ORDER BY CASE l.work_status WHEN 'claimed' THEN 0 WHEN 'in_progress' THEN 1 "
            "WHEN 'blocked' THEN 2 ELSE 3 END,COALESCE(a.starts_at,l.appointment_at),l.id",
            (business_id, staff_id),
        )]


def claim_job(business_id, lead_id, staff_id):
    with connect() as c:
        result = c.execute(
            "UPDATE leads SET assigned_staff_id=?,assigned_to=(SELECT name FROM staff "
            "WHERE id=? AND business_id=?),work_status='claimed',updated_at=? "
            "WHERE id=? AND business_id=? AND status='booked' AND work_status='available' "
            "AND assigned_staff_id IS NULL AND EXISTS "
            "(SELECT 1 FROM staff WHERE id=? AND business_id=? AND active=1)",
            (staff_id, staff_id, business_id, now_iso(), lead_id, business_id, staff_id, business_id),
        )
        return result.rowcount == 1


def transition_job(business_id, lead_id, staff_id, from_statuses, to_status):
    if not from_statuses:
        return False
    placeholders = ",".join("?" for _ in from_statuses)
    with connect() as c:
        result = c.execute(
            f"UPDATE leads SET work_status=?,updated_at=? WHERE id=? AND business_id=? "
            f"AND assigned_staff_id=? AND work_status IN ({placeholders})",
            (to_status, now_iso(), lead_id, business_id, staff_id, *from_statuses),
        )
        return result.rowcount == 1


def update_staff(staff_id, **fields):
    allowed = {"name", "phone", "role", "active"}
    fields = {k: v for k, v in fields.items() if k in allowed}
    if fields:
        with connect() as c:
            c.execute(f"UPDATE staff SET {','.join(f'{k}=?' for k in fields)} WHERE id=?",
                      (*fields.values(), staff_id))
    with connect() as c:
        return _row(c.execute("SELECT * FROM staff WHERE id=?", (staff_id,)).fetchone())


def create_appointment(business_id, lead_id, starts_at, ends_at, staff_id=None, customer_name=None,
                      customer_phone=None, notes=""):
    ts = now_iso()
    with connect() as c:
        cur = c.execute(
            "INSERT INTO appointments "
            "(business_id,lead_id,staff_id,starts_at,ends_at,status,customer_name,customer_phone,notes,created_at,updated_at) "
            "VALUES (?,?,?,?,?,'scheduled',?,?,?,?,?)",
            (business_id, lead_id, staff_id, starts_at, ends_at, customer_name, customer_phone, notes, ts, ts),
        )
        return _row(c.execute("SELECT * FROM appointments WHERE id=?", (cur.lastrowid,)).fetchone())


def update_appointment(appointment_id, **fields):
    allowed = {"lead_id", "staff_id", "starts_at", "ends_at", "status", "customer_name",
               "customer_phone", "notes"}
    fields = {k: v for k, v in fields.items() if k in allowed}
    if fields:
        fields["updated_at"] = now_iso()
        with connect() as c:
            c.execute(f"UPDATE appointments SET {','.join(f'{k}=?' for k in fields)} WHERE id=?",
                      (*fields.values(), appointment_id))
    with connect() as c:
        return _row(c.execute("SELECT * FROM appointments WHERE id=?", (appointment_id,)).fetchone())


def get_appointment(appointment_id):
    with connect() as c:
        return _row(c.execute("SELECT * FROM appointments WHERE id=?", (appointment_id,)).fetchone())


def appointment_for_lead(lead_id):
    with connect() as c:
        return _row(c.execute(
            "SELECT * FROM appointments WHERE lead_id=? AND status!='cancelled' ORDER BY id DESC LIMIT 1",
            (lead_id,),
        ).fetchone())


def list_appointments(business_id, start_iso=None, end_iso=None):
    q = "SELECT * FROM appointments WHERE business_id=?"
    args = [business_id]
    if start_iso:
        q += " AND ends_at>=?"
        args.append(start_iso)
    if end_iso:
        q += " AND starts_at<=?"
        args.append(end_iso)
    q += " ORDER BY starts_at"
    with connect() as c:
        return [dict(r) for r in c.execute(q, args)]


def appointment_conflicts(business_id, starts_at, ends_at, appointment_id=None):
    q = ("SELECT 1 FROM appointments WHERE business_id=? AND status!='cancelled' "
         "AND starts_at<? AND ends_at>?")
    args = [business_id, ends_at, starts_at]
    if appointment_id:
        q += " AND id!=?"
        args.append(appointment_id)
    q += " LIMIT 1"
    with connect() as c:
        return c.execute(q, args).fetchone() is not None


def blockout_conflicts(business_id, starts_at, ends_at):
    with connect() as c:
        return c.execute(
            "SELECT 1 FROM appointment_blockouts WHERE business_id=? "
            "AND starts_at<? AND ends_at>? LIMIT 1",
            (business_id, ends_at, starts_at),
        ).fetchone() is not None


def create_blockout(business_id, starts_at, ends_at, reason=""):
    with connect() as c:
        cur = c.execute(
            "INSERT INTO appointment_blockouts (business_id,starts_at,ends_at,reason,created_at) "
            "VALUES (?,?,?,?,?)",
            (business_id, starts_at, ends_at, reason, now_iso()),
        )
        return _row(c.execute("SELECT * FROM appointment_blockouts WHERE id=?", (cur.lastrowid,)).fetchone())


def list_blockouts(business_id, start_iso=None, end_iso=None):
    q = "SELECT * FROM appointment_blockouts WHERE business_id=?"
    args = [business_id]
    if start_iso:
        q += " AND ends_at>=?"
        args.append(start_iso)
    if end_iso:
        q += " AND starts_at<=?"
        args.append(end_iso)
    q += " ORDER BY starts_at"
    with connect() as c:
        return [dict(r) for r in c.execute(q, args)]


def create_estimate(business_id, lead_id, title, amount, description="", deposit_amount=0):
    ts = now_iso()
    token = secrets.token_urlsafe(24)
    with connect() as c:
        cur = c.execute(
            "INSERT INTO estimates "
            "(business_id,lead_id,title,description,amount,deposit_amount,status,customer_token,"
            "created_at,updated_at) VALUES (?,?,?,?,?,?, 'sent',?,?,?)",
            (business_id, lead_id, title, description, amount, deposit_amount, token, ts, ts),
        )
        return _row(c.execute("SELECT * FROM estimates WHERE id=?", (cur.lastrowid,)).fetchone())


def get_estimate(estimate_id):
    with connect() as c:
        return _row(c.execute("SELECT * FROM estimates WHERE id=?", (estimate_id,)).fetchone())


def get_estimate_by_token(token):
    with connect() as c:
        return _row(c.execute("SELECT * FROM estimates WHERE customer_token=?", (token,)).fetchone())


def update_estimate(estimate_id, **fields):
    allowed = {"title", "description", "amount", "deposit_amount", "status", "stripe_checkout_id",
               "approved_at", "paid_at"}
    fields = {k: v for k, v in fields.items() if k in allowed}
    if fields:
        fields["updated_at"] = now_iso()
        with connect() as c:
            c.execute(f"UPDATE estimates SET {','.join(f'{k}=?' for k in fields)} WHERE id=?",
                      (*fields.values(), estimate_id))
    return get_estimate(estimate_id)


def list_estimates(business_id=None, lead_id=None):
    q = "SELECT * FROM estimates WHERE 1=1"
    args = []
    if business_id:
        q += " AND business_id=?"
        args.append(business_id)
    if lead_id:
        q += " AND lead_id=?"
        args.append(lead_id)
    q += " ORDER BY id DESC"
    with connect() as c:
        return [dict(r) for r in c.execute(q, args)]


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
