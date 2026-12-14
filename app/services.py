"""Core flows: missed calls, customer texts, owner commands, reviews, daily summary."""
import logging
import re
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx

from . import ai, db, playbooks
from .messaging import force_demo, notify_owner, send_sms
from .config import settings
from .phones import pretty

log = logging.getLogger("frontdesk.services")

MAX_TRANSCRIPTION_BYTES = 25 * 1024 * 1024

STOP_WORDS = {"stop", "stopall", "unsubscribe", "cancel", "end", "quit", "revoke", "optout"}
START_WORDS = {"start", "unstop", "yes"}


def _first(name):
    return (name or "").split(" ")[0]


def lead_label(lead):
    parts = [f"#{lead['id']}", lead.get("name") or pretty(lead["customer_phone"])]
    if lead.get("issue"):
        parts.append(lead["issue"][:60])
    if lead.get("urgency") in ("urgent", "emergency"):
        parts.append(lead["urgency"].upper())
    return " - ".join(parts)


def lead_summary_for_owner(lead):
    tag = {"emergency": "EMERGENCY ", "urgent": "URGENT "}.get(lead.get("urgency") or "", "")
    summary = (
        f"{tag}New request #{lead['id']}\n"
        f"Name: {lead.get('name') or '-'}\n"
        f"Phone: {pretty(lead['customer_phone'])}\n"
        f"Issue: {lead.get('issue') or '-'}\n"
        f"Address: {lead.get('address') or '-'}\n"
        f"Wants: {lead.get('preferred_time') or '-'}\n"
    )
    extras = playbooks.custom_answers(lead)
    if extras:
        summary += "".join(f"{key.replace('_', ' ').title()}: {value}\n" for key, value in extras.items())
    return summary + f"Reply BOOKED {lead['id']} or DONE {lead['id']} when finished."


# ------------------------------------------------------------------ calls
def text_back_message(business):
    return (
        f"Hi, this is {business['name']}. Sorry we missed your call; we couldn't take it right now. "
        f"What can we help you with? You can text us right here. (Reply STOP to opt out)"
    )


def handle_missed_call(business, caller, call_sid=None):
    """Caller couldn't reach the owner: open a lead, text them, tell the owner."""
    if call_sid:
        db.upsert_call(call_sid, business["id"], caller, "missed")
    lead = db.find_open_lead(business["id"], caller)
    is_new = lead is None
    if is_new:
        lead = db.create_lead(business["id"], caller, "missed_call")
    if lead["status"] == "collecting":
        send_sms(business, caller, text_back_message(business), lead_id=lead["id"])
    if business.get("notify_owner_on_missed_call"):
        who = lead.get("name") or pretty(caller)
        extra = "" if is_new else f" (open request #{lead['id']})"
        notify_owner(
            business,
            f"Missed call from {who}{extra}. I texted them and I'm collecting their details.",
            lead_id=lead["id"],
        )
    return lead


def handle_voicemail(business, caller, recording_url):
    lead = db.find_open_lead(business["id"], caller) or db.create_lead(business["id"], caller, "voicemail")
    notify_owner(business, f"Voicemail from {lead.get('name') or pretty(caller)}: {recording_url}", lead_id=lead["id"])
    return lead


def _twilio_recording_url(recording_sid):
    if not re.fullmatch(r"RE[0-9a-fA-F]{32}", recording_sid or ""):
        raise ValueError("Invalid Twilio recording ID.")
    if not settings.twilio_sid or not settings.twilio_token:
        raise RuntimeError("Twilio recording access is not configured.")
    return f"https://api.twilio.com/2010-04-01/Accounts/{settings.twilio_sid}/Recordings/{recording_sid}.mp3"


def _download_twilio_recording(recording_sid):
    url = _twilio_recording_url(recording_sid)
    chunks = []
    size = 0
    with httpx.Client(timeout=60, follow_redirects=False) as client:
        with client.stream("GET", url, auth=(settings.twilio_sid, settings.twilio_token)) as response:
            if response.status_code != 200:
                raise RuntimeError(f"Twilio recording download failed ({response.status_code}).")
            length = response.headers.get("content-length")
            if length and int(length) > MAX_TRANSCRIPTION_BYTES:
                raise RuntimeError("Recording exceeds the 25 MB transcription limit.")
            for chunk in response.iter_bytes():
                size += len(chunk)
                if size > MAX_TRANSCRIPTION_BYTES:
                    raise RuntimeError("Recording exceeds the 25 MB transcription limit.")
                chunks.append(chunk)
    return b"".join(chunks)


def transcribe_call_recording(recording_sid):
    if not settings.openai_key:
        raise RuntimeError("Call transcription requires OPENAI_API_KEY.")
    audio = _download_twilio_recording(recording_sid)
    response = httpx.post(
        "https://api.openai.com/v1/audio/transcriptions",
        headers={"Authorization": f"Bearer {settings.openai_key}"},
        data={"model": settings.openai_transcription_model},
        files={"file": (f"{recording_sid}.mp3", audio, "audio/mpeg")},
        timeout=180,
    )
    if response.status_code != 200:
        raise RuntimeError(f"OpenAI transcription failed ({response.status_code}).")
    transcript = str(response.json().get("text") or "").strip()
    if not transcript:
        raise RuntimeError("OpenAI returned an empty transcript.")
    return transcript


def delete_call_recording(recording_sid):
    url = _twilio_recording_url(recording_sid).removesuffix(".mp3")
    response = httpx.delete(url, auth=(settings.twilio_sid, settings.twilio_token), timeout=30)
    if response.status_code not in (200, 204):
        raise RuntimeError(f"Twilio recording deletion failed ({response.status_code}).")


def call_recording_audio(recording_sid):
    return _download_twilio_recording(recording_sid)


def process_call_recording(conversation_id):
    conversation = db.claim_conversation(conversation_id)
    if not conversation:
        return
    try:
        transcript = conversation.get("transcript") or transcribe_call_recording(conversation["recording_sid"])
        if not conversation.get("transcript"):
            db.save_conversation_transcript(conversation_id, transcript)
        business = db.get_business(conversation["business_id"])
        if not business:
            raise RuntimeError("The business for this conversation no longer exists.")
        recap = ai.conversation_recap(transcript, business, conversation["created_at"])
        lead = db.get_lead(conversation["lead_id"])
        lead_updates = {}
        for field, recap_field in (
            ("name", "customer_name"),
            ("issue", "requested_work"),
            ("address", "service_address"),
            ("preferred_time", "preferred_time"),
        ):
            if not lead.get(field) and recap.get(recap_field):
                lead_updates[field] = recap[recap_field]
        if lead_updates:
            db.update_lead(lead["id"], **lead_updates)
        db.complete_conversation(conversation_id, recap["summary"], recap["tasks"])
    except Exception as exc:
        log.exception("call recording processing failed for conversation %s", conversation_id)
        db.update_conversation_status(conversation_id, "failed", str(exc)[:300])


# ------------------------------------------------------------------ texts
def _log_in(business, lead_id, sender, body):
    channel = "demo" if force_demo.get() else "inbound"
    db.add_message(business["id"], lead_id, "in", sender, business["twilio_number"], body, channel)


def handle_inbound_sms(business, sender, body):
    body = (body or "").strip()
    word = body.lower().strip(" .!")

    # Carrier-required keywords. (Twilio also handles these for you on most numbers.)
    if word in STOP_WORDS:
        _log_in(business, None, sender, body)
        db.set_optout(business["id"], sender, True)
        return "opted_out"
    if word in START_WORDS and db.is_opted_out(business["id"], sender):
        _log_in(business, None, sender, body)
        db.set_optout(business["id"], sender, False)
        send_sms(business, sender, f"You're re-subscribed to texts from {business['name']}.")
        return "opted_in"

    if sender == business["owner_phone"]:
        _log_in(business, None, sender, body)
        return handle_owner_command(business, body)

    lead = db.find_open_lead(business["id"], sender)
    if lead is None:
        reviewed = db.find_recent_reviewed_lead(business["id"], sender)
        if reviewed:
            _log_in(business, reviewed["id"], sender, body)
            notify_owner(business, f"Feedback from {reviewed.get('name') or pretty(sender)} (#{reviewed['id']}): {body}",
                         lead_id=reviewed["id"])
            send_sms(business, sender, f"Thank you, I've passed that along to {business.get('owner_name') or 'the owner'}.",
                     lead_id=reviewed["id"])
            return "feedback"
        lead = db.create_lead(business["id"], sender, "sms")

    _log_in(business, lead["id"], sender, body)

    if word in {"cancel", "cancel appointment", "cancel booking"}:
        appointment = db.appointment_for_lead(lead["id"])
        if appointment:
            db.update_appointment(appointment["id"], status="cancelled")
            db.update_lead(lead["id"], status="lost", lost_reason="Customer cancelled")
            send_sms(business, sender,
                     f"Your appointment with {business['name']} was cancelled. Reply here if you'd like to rebook.",
                     lead_id=lead["id"])
            notify_owner(business, f"Customer cancelled #{lead['id']}.", lead_id=lead["id"])
            return "cancelled"

    if lead["status"] != "collecting":
        # Request already with the owner: just relay. A reply stops estimate follow-ups.
        if lead["status"] == "quoted":
            db.cancel_scheduled(lead["id"], kinds=("followup",))
        notify_owner(business, f"Text from {lead.get('name') or pretty(sender)} (#{lead['id']}): {body}", lead_id=lead["id"])
        send_sms(business, sender, f"Got it, I've passed that along to {business.get('owner_name') or 'the team'}.",
                 lead_id=lead["id"])
        return "relayed"

    history = [m for m in db.lead_messages(lead["id"]) if business["owner_phone"] not in (m["to_number"], m["from_number"])]
    result = ai.receptionist_turn(business, lead, history, body)
    fields = dict(result.get("fields") or {})
    if result.get("complete"):
        fields["status"] = "new"
    urgency = fields.get("urgency") or lead.get("urgency")
    if urgency in ("urgent", "emergency"):
        minutes = 5 if urgency == "emergency" else 15
        fields["sla_due_at"] = _iso(
            datetime.now(timezone.utc) + timedelta(minutes=minutes)
        )
    lead = db.update_lead(lead["id"], **fields)
    send_sms(business, sender, result["reply"], lead_id=lead["id"])
    if result.get("complete"):
        notify_owner(business, lead_summary_for_owner(lead), lead_id=lead["id"])
        return "complete"
    return "collecting"


# ------------------------------------------------------------------ owner
OWNER_HELP = (
    "Commands: LEADS (open requests), QUOTED 12 4500 (starts estimate follow-ups), BOOKED 12, "
    "DONE 12 (sends a review request), LOST 12, SUMMARY (today's summary)."
)


def handle_owner_command(business, body):
    parts = body.strip().split()
    cmd = parts[0].upper() if parts else ""
    arg = parts[1].lstrip("#") if len(parts) > 1 else ""

    if cmd == "LEADS":
        leads = db.list_leads(business["id"], statuses=db.OPEN_STATUSES, limit=8)
        text = "Open requests:\n" + "\n".join(lead_label(l) for l in leads) if leads else "No open requests right now."
        notify_owner(business, text)
        return "leads"

    if cmd == "SUMMARY":
        notify_owner(business, daily_summary_text(business))
        return "summary"

    if cmd in {"BOOKED", "DONE", "LOST", "QUOTED"}:
        lead = db.get_lead(int(arg)) if arg.isdigit() else None
        if not lead or lead["business_id"] != business["id"]:
            notify_owner(business, f"I couldn't find request #{arg}. Text LEADS to see open requests.")
            return "not_found"
        amount = None
        if cmd == "QUOTED" and len(parts) > 2:
            try:
                amount = float(parts[2].replace("$", "").replace(",", ""))
            except ValueError:
                amount = None
        set_lead_status(business, lead, cmd.lower(), quote_amount=amount)
        msg = {"booked": "marked booked", "done": "marked done", "lost": "closed",
               "quoted": "marked quoted"}[cmd.lower()]
        tail = ""
        if cmd == "DONE" and business.get("google_review_url"):
            tail = " and sent a review request"
        if cmd == "QUOTED" and business.get("followups_enabled"):
            tail = ". I'll follow up with them in 2, 5 and 10 days unless they reply"
        notify_owner(business, f"#{lead['id']} {msg}{tail}.", lead_id=lead["id"])
        return cmd.lower()

    notify_owner(business, OWNER_HELP)
    return "help"


def set_lead_status(business, lead, status, quote_amount=None, appointment_at=None, notify_customer=True):
    """Change a request's status and start/stop the automations that go with it."""
    fields = {"status": status}
    if status == "booked" and not lead.get("assigned_staff_id") and lead.get("work_status") not in {
        "claimed", "in_progress", "blocked", "completed",
    }:
        fields["work_status"] = "available"
    elif status == "done":
        fields["work_status"] = "completed"
    elif status == "lost":
        fields["work_status"] = "cancelled"
    if status == "quoted":
        fields["quoted_at"] = db.now_iso()
        if quote_amount is not None:
            fields["quote_amount"] = quote_amount
    if appointment_at:
        fields["appointment_at"] = appointment_at
    lead = db.update_lead(lead["id"], **fields)

    if status != "quoted":
        db.cancel_scheduled(lead["id"], kinds=("followup",))
    if status in ("done", "lost"):
        db.cancel_scheduled(lead["id"], kinds=("reminder",))

    if status == "quoted" and business.get("followups_enabled"):
        schedule_estimate_followups(business, lead)
    if status == "booked" and appointment_at:
        db.cancel_scheduled(lead["id"], kinds=("reminder",))
        if notify_customer:
            send_sms(business, lead["customer_phone"], booking_confirmation(business, lead), lead_id=lead["id"])
        if business.get("reminders_enabled"):
            schedule_appointment_reminder(business, lead)
    if status == "done":
        if not lead.get("review_requested_at"):
            send_review_request(business, lead)
        schedule_maintenance_reminder(business, lead)
    return db.get_lead(lead["id"])


# ------------------------------------------------------------------ automations
def _tz(business):
    return ZoneInfo(business.get("timezone") or "America/Chicago")


def _iso(dt):
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _strftime(dt, fmt):
    fmt = fmt.replace("%-d", str(dt.day)).replace("%-I", str(int(dt.strftime("%I"))))
    return dt.strftime(fmt)


def parse_local(business, value):
    """'2026-11-07T09:00' from an <input type=datetime-local> -> UTC ISO string."""
    if not value:
        return None
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_tz(business))
    return _iso(dt)


def format_local(business, iso_value, fmt="%a %b %-d at %-I:%M %p"):
    if not iso_value:
        return ""
    local_dt = datetime.fromisoformat(iso_value).astimezone(_tz(business))
    return _strftime(local_dt, fmt).replace(":00 ", " ")


def money(amount):
    if amount is None:
        return ""
    return f"${amount:,.0f}" if float(amount).is_integer() else f"${amount:,.2f}"


FOLLOWUP_DAYS = (2, 5, 10)


def followup_texts(business, lead):
    first = _first(lead.get("name"))
    hi = f"Hi {first}" if first else "Hi"
    amount = f" for {money(lead['quote_amount'])}" if lead.get("quote_amount") else ""
    owner = business.get("owner_name") or "we"
    return [
        f"{hi}, it's {business['name']}. Just checking in on the estimate we sent{amount}. Any questions I can answer?",
        f"{hi}, {owner} from {business['name']} wanted to see if you'd like to get on the schedule. Just reply here and we'll set it up.",
        f"{hi}, last check-in from {business['name']} about your estimate. If now isn't the right time, no problem. Reply whenever you're ready.",
    ]


def schedule_estimate_followups(business, lead, now=None):
    db.cancel_scheduled(lead["id"], kinds=("followup",))
    base = (now or datetime.now(timezone.utc)).astimezone(_tz(business))
    for days, body in zip(FOLLOWUP_DAYS, followup_texts(business, lead)):
        local = (base + timedelta(days=days)).replace(hour=10, minute=0, second=0, microsecond=0)
        db.schedule(business["id"], lead["id"], "followup", _iso(local), body)


def booking_confirmation(business, lead):
    when = format_local(business, lead["appointment_at"])
    first = _first(lead.get("name"))
    tail = " We'll text you a reminder the day before." if business.get("reminders_enabled") else ""
    return f"Hi{' ' + first if first else ''}, you're booked with {business['name']} for {when}.{tail} Reply here if you need to change it."


def schedule_appointment_reminder(business, lead, now=None):
    now = now or datetime.now(timezone.utc)
    appt = datetime.fromisoformat(lead["appointment_at"])
    send_at = appt - timedelta(days=1)
    if send_at <= now + timedelta(hours=2):
        return None  # appointment is too soon for a day-before reminder
    first = _first(lead.get("name"))
    body = (f"Reminder{', ' + first if first else ''}: {business['name']} is scheduled to see you "
            f"{format_local(business, lead['appointment_at'])}. Reply here if you need to reschedule.")
    db.schedule(business["id"], lead["id"], "reminder", _iso(send_at), body)
    return send_at


def schedule_maintenance_reminder(business, lead, now=None):
    months = int(business.get("maintenance_reminder_months") or 0)
    if months <= 0:
        return None
    local = (now or datetime.now(timezone.utc)).astimezone(_tz(business))
    send = (local + timedelta(days=round(months * 30.4))).replace(hour=10, minute=0, second=0, microsecond=0)
    first = _first(lead.get("name"))
    service = business.get("maintenance_service_name") or "tune-up"
    body = (f"Hi{' ' + first if first else ''}, it's {business['name']}. It's been about "
            f"{'a year' if months == 12 else f'{months} months'} since we were out. Want to schedule your {service}? "
            f"Just reply here. (Reply STOP to opt out)")
    db.schedule(business["id"], lead["id"], "maintenance", _iso(send), body)
    return send


def next_send_time(business, when_utc):
    """Push automated texts into the allowed window (default 8am-8pm local time)."""
    local = when_utc.astimezone(_tz(business))
    start, end = settings.send_window_start, settings.send_window_end
    if local.hour < start:
        local = local.replace(hour=start, minute=0, second=0, microsecond=0)
    elif local.hour >= end:
        local = (local + timedelta(days=1)).replace(hour=start, minute=0, second=0, microsecond=0)
    return local


def process_scheduled(now=None):
    """Send every due automated text (respecting the send window). Returns how many were sent."""
    now = now or datetime.now(timezone.utc)
    sent = 0
    for item in db.due_scheduled(_iso(now)):
        business = db.get_business(item["business_id"])
        lead = db.get_lead(item["lead_id"]) if item["lead_id"] else None
        if not business or not business.get("active", 1) or not lead:
            db.mark_scheduled(item["id"], "cancelled")
            continue
        # Safety net: skip follow-ups that no longer make sense.
        if item["kind"] == "followup" and lead["status"] != "quoted":
            db.mark_scheduled(item["id"], "cancelled")
            continue
        if item["kind"] == "reminder" and lead["status"] != "booked":
            db.mark_scheduled(item["id"], "cancelled")
            continue
        allowed = next_send_time(business, now)
        if allowed > now.astimezone(allowed.tzinfo) + timedelta(minutes=1):
            db.mark_scheduled(item["id"], "pending", send_at=_iso(allowed))
            continue
        send_sms(business, lead["customer_phone"], item["body"], lead_id=lead["id"])
        db.mark_scheduled(item["id"], "sent")
        sent += 1
    return sent


def send_on_my_way(business, lead, minutes=None):
    who = business.get("owner_name") or "Our technician"
    eta = f" We should be there in about {minutes} minutes." if minutes else ""
    body = f"{who} from {business['name']} is on the way!{eta}"
    send_sms(business, lead["customer_phone"], body, lead_id=lead["id"])
    return body


def owner_reply(business, lead, body):
    """The owner texts the customer from the app, through the business number."""
    body = body.strip()
    if not body:
        return None
    if lead["status"] == "collecting":
        db.update_lead(lead["id"], status="new")  # a human took over the conversation
    send_sms(business, lead["customer_phone"], body, lead_id=lead["id"])
    return body


def send_review_request(business, lead):
    """Every finished customer gets the same review link (no 'review gating', per Google policy)."""
    url = business.get("google_review_url")
    if not url:
        return None
    first = _first(lead.get("name"))
    body = (
        f"Hi{' ' + first if first else ''}, thanks for choosing {business['name']}! "
        f"If you have a minute, a quick Google review helps a small local business a lot: {url} "
        f"If anything wasn't right, just reply here and {business.get('owner_name') or 'the owner'} will make it right."
    )
    send_sms(business, lead["customer_phone"], body, lead_id=lead["id"])
    db.update_lead(lead["id"], review_requested_at=db.now_iso())
    return body


# ------------------------------------------------------------------ summaries
def _local_day_start_utc(business, now=None):
    tz = ZoneInfo(business.get("timezone") or "America/Chicago")
    local_now = (now or datetime.now(timezone.utc)).astimezone(tz)
    start = datetime.combine(local_now.date(), time.min, tzinfo=tz)
    return start.astimezone(timezone.utc).isoformat(timespec="seconds"), local_now


def daily_summary_text(business, now=None):
    since, local_now = _local_day_start_utc(business, now)
    s = db.stats(business["id"], since)
    open_leads = db.list_leads(business["id"], statuses=("new", "collecting"), limit=5)
    lines = [
        f"{business['name']} - today ({_strftime(local_now, '%a %b %-d')}):",
        f"Missed calls caught: {s['missed_calls_caught']}",
        f"New requests: {s['leads']} ({s['leads_complete']} with full details)",
        f"Review requests sent: {s['reviews_requested']}",
    ]
    if open_leads:
        lines.append("Needs a call back:")
        lines += [lead_label(l) for l in open_leads]
    else:
        lines.append("Nobody waiting on a call back.")
    return "\n".join(lines)


def send_daily_summaries(now=None, force=False):
    sent = []
    now = now or datetime.now(timezone.utc)
    for b in db.list_businesses(active_only=True):
        tz = ZoneInfo(b.get("timezone") or "America/Chicago")
        local = now.astimezone(tz)
        key = f"summary:{b['id']}"
        today = local.date().isoformat()
        due = local.hour >= int(b.get("daily_summary_hour") or 19)
        if force or (due and db.kv_get(key) != today):
            notify_owner(b, daily_summary_text(b, now))
            db.kv_set(key, today)
            sent.append(b["id"])
    return sent


def monthly_report(business, days=30):
    since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    return db.stats(business["id"], since)


def faq_lines(business):
    import json
    raw = business.get("faq") or ""
    try:
        items = json.loads(raw)
        if isinstance(items, list):
            return [str(i) for i in items]
    except (ValueError, TypeError):
        pass
    return [l for l in raw.splitlines() if l.strip()]
