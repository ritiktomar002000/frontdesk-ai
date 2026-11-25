"""FrontDesk AI: missed-call text-back + AI text receptionist for small service businesses."""
import asyncio
import logging
import re
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware
from twilio.twiml.voice_response import Gather, VoiceResponse

from . import ai, auth, billing, db, provisioning, services
from .auth import LoginRequired, check_csrf, csrf_token, require_admin, require_user
from .config import settings
from .messaging import force_demo, send_sms
from .phones import normalize, pretty

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("frontdesk")

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
templates.env.filters["pretty"] = pretty
templates.env.filters["money"] = services.money


def _local(iso_value, business, fmt="%a %b %-d, %-I:%M %p"):
    return services.format_local(business, iso_value, fmt) if iso_value else ""


templates.env.filters["local"] = _local


async def _scheduler():
    while True:
        try:
            await asyncio.to_thread(services.process_scheduled)
            await asyncio.to_thread(services.send_daily_summaries)
        except Exception:
            log.exception("scheduler loop failed")
        await asyncio.sleep(60)


@asynccontextmanager
async def lifespan(app):
    settings.validate()
    db.init_db()
    n = db.load_businesses_from_file()  # the fictional demo business used on /demo
    auth.ensure_admin()
    if settings.secret_key == "dev-only-change-me" and not settings.demo_mode:
        log.warning("SECRET_KEY is not set: set a long random SECRET_KEY before going live")
    log.info("Demo mode: %s. Seeded %s demo business(es). AI: %s", settings.demo_mode, n,
             "Claude" if settings.anthropic_key else "scripted fallback")
    task = asyncio.create_task(_scheduler()) if settings.enable_scheduler else None
    yield
    if task:
        task.cancel()


app = FastAPI(title="FrontDesk AI", lifespan=lifespan, docs_url=None, redoc_url=None)
app.add_middleware(SessionMiddleware, secret_key=settings.secret_key, same_site="lax",
                   https_only=settings.public_base_url.startswith("https"), max_age=60 * 60 * 24 * 30)


@app.exception_handler(LoginRequired)
async def _login_redirect(request: Request, exc):
    return RedirectResponse(f"/login?next={request.url.path}", status_code=303)


def render(request, name, **ctx):
    ctx.setdefault("user", auth.current_user(request))
    ctx.setdefault("site", settings.site())
    ctx.setdefault("csrf", csrf_token(request))
    ctx.setdefault("demo_mode", settings.demo_mode)
    return templates.TemplateResponse(request, name, ctx)


# ------------------------------------------------------------------ public: sales site
@app.get("/", response_class=HTMLResponse)
def site_home(request: Request, booked: int = 0):
    return render(request, "site.html", booked=booked)


@app.post("/book-demo")
def book_demo(request: Request, name: str = Form(""), business_name: str = Form(""), phone: str = Form(""),
              email: str = Form(""), trade: str = Form(""), message: str = Form(""), website: str = Form("")):
    if website:  # honeypot field: bots fill it, people never see it
        return RedirectResponse("/?booked=1#demo", status_code=303)
    if not (name.strip() and (phone.strip() or email.strip())):
        raise HTTPException(400, "Please add your name and a phone number or email.")
    db.add_demo_request(name=name[:100], business_name=business_name[:120], phone=phone[:30],
                        email=email[:120], trade=trade[:60], message=message[:1000])
    if settings.admin_notify_phone:
        sender = next(iter(db.list_businesses(active_only=True)), None)
        if sender:
            send_sms(sender, normalize(settings.admin_notify_phone),
                     f"New demo request: {name} ({business_name or trade}) {phone} {email}")
    return RedirectResponse("/?booked=1#demo", status_code=303)


@app.get("/register", response_class=HTMLResponse)
def register_page(request: Request, plan: str = "", submitted: int = 0):
    plans = settings.site().get("plans", [])
    selected_plan = next((p["id"] for p in plans if p.get("id") == plan), "")
    if not selected_plan:
        selected_plan = next((p["id"] for p in plans if p.get("highlight")), plans[0]["id"] if plans else "")
    return render(request, "register.html", plans=plans, selected_plan=selected_plan, submitted=submitted)


@app.post("/register")
def register_request(name: str = Form(""), business_name: str = Form(""), phone: str = Form(""),
                     email: str = Form(""), trade: str = Form(""), service_area: str = Form(""),
                     plan: str = Form(""), consent: str = Form(""), website: str = Form("")):
    if website:
        return RedirectResponse("/register?submitted=1", status_code=303)
    if not consent:
        raise HTTPException(400, "Please agree to be contacted about your signup request.")

    name = name.strip()
    business_name = business_name.strip()
    email = email.strip().lower()
    phone = normalize(phone)
    trade = trade.strip()
    service_area = service_area.strip()
    if not name or not business_name or not trade or not re.fullmatch(r"\+\d{10,15}", phone):
        raise HTTPException(400, "Please provide your name, business, trade, and a valid phone number.")
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        raise HTTPException(400, "Please provide a valid email address.")

    plans = settings.site().get("plans", [])
    selected_plan = next((p for p in plans if p.get("id") == plan), None)
    if not selected_plan:
        raise HTTPException(400, "Please choose an available plan.")
    request_note = (
        f"Customer signup request · Plan: {selected_plan['name']} "
        f"(${selected_plan['monthly']}/mo + ${selected_plan['setup']} setup). "
        "Pending admin review; no charge or account activated."
    )
    if service_area:
        request_note += f"\nService area: {service_area[:120]}"
    db.add_demo_request(name=name[:100], business_name=business_name[:120], phone=phone[:30],
                        email=email[:120], trade=trade[:60], message=request_note)
    if settings.admin_notify_phone:
        sender = next(iter(db.list_businesses(active_only=True)), None)
        if sender:
            send_sms(sender, normalize(settings.admin_notify_phone),
                     f"New signup request: {name} ({business_name}) chose {selected_plan['name']}.")
    return RedirectResponse("/register?submitted=1", status_code=303)


@app.get("/health")
def health():
    return {"ok": True, "demo_mode": settings.demo_mode, "ai": ai.enabled(),
            "billing": billing.enabled()}


@app.get("/manifest.webmanifest")
def manifest():
    brand = settings.site().get("brand", "FrontDesk AI")
    return JSONResponse({
        "name": brand, "short_name": "FrontDesk", "start_url": "/app", "display": "standalone",
        "background_color": "#f5f7fb", "theme_color": "#1847d8",
        "icons": [{"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any"}],
    }, media_type="application/manifest+json")


ICON = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128"><rect width="128" height="128" rx="28" fill="#1847d8"/>
<path d="M38 44a10 10 0 0 1 10-10h32a10 10 0 0 1 10 10v26a10 10 0 0 1-10 10H60l-14 12V80h-2a10 10 0 0 1-6-4z" fill="#fff"/>
<circle cx="52" cy="57" r="5" fill="#1847d8"/><circle cx="64" cy="57" r="5" fill="#1847d8"/><circle cx="76" cy="57" r="5" fill="#1847d8"/></svg>"""


@app.get("/icon.svg")
def icon():
    return Response(ICON, media_type="image/svg+xml")


# ------------------------------------------------------------------ login / invites
@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = "/app", error: str = ""):
    return render(request, "login.html", next=next, error=error)


def _safe_next(nxt):
    return nxt if nxt.startswith("/") and not nxt.startswith("//") else "/app"


@app.post("/login")
def login(request: Request, email: str = Form(...), password: str = Form(...), next: str = Form("/app")):
    user = db.get_user_by_email(email)
    if not user or not auth.verify_password(password, user["password_hash"]):
        return RedirectResponse(f"/login?error=1&next={_safe_next(next)}", status_code=303)
    request.session.clear()
    request.session["uid"] = user["id"]
    dest = _safe_next(next)
    if user["role"] == "admin" and dest == "/app":
        dest = "/admin"
    return RedirectResponse(dest, status_code=303)


@app.get("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


@app.get("/invite/{token}", response_class=HTMLResponse)
def invite_page(request: Request, token: str):
    user = db.get_user_by_invite(token)
    if not user:
        return render(request, "message.html", title="Link expired",
                      text="This invite link was already used or has expired. Ask for a new one.")
    biz = db.get_business(user["business_id"]) if user["business_id"] else None
    return render(request, "invite.html", invitee=user, biz=biz, token=token)


@app.post("/invite/{token}")
def invite_accept(request: Request, token: str, password: str = Form(...), name: str = Form("")):
    user = db.get_user_by_invite(token)
    if not user:
        raise HTTPException(404)
    if len(password) < 8:
        return render(request, "invite.html", invitee=user, biz=db.get_business(user["business_id"]),
                      token=token, error="Use at least 8 characters.")
    db.update_user(user["id"], password_hash=auth.hash_password(password), invite_token=None,
                   name=name.strip() or user.get("name"))
    request.session.clear()
    request.session["uid"] = user["id"]
    return RedirectResponse("/app?welcome=1", status_code=303)


# ------------------------------------------------------------------ owner app
TABS = {
    "action": ("Needs you", ("new", "collecting")),
    "quoted": ("Quoted", ("quoted",)),
    "booked": ("Booked", ("booked",)),
    "done": ("Done", ("done", "lost")),
}


def _owner_lead(user, lead_id):
    lead = db.get_lead(lead_id)
    if not lead:
        raise HTTPException(404)
    biz = db.get_business(lead["business_id"])
    if user["role"] != "admin" and user["business_id"] != lead["business_id"]:
        raise HTTPException(404)
    return biz, lead


def _bq(user, biz):
    """Query-string suffix so the admin stays on the same client while browsing the owner app."""
    return f"?b={biz['id']}" if user["role"] == "admin" else ""


@app.get("/app", response_class=HTMLResponse)
def owner_home(request: Request, tab: str = "action", b: str = "", welcome: int = 0, paid: int = 0,
               user=Depends(require_user)):
    biz = auth.business_for_user(user, b)
    tab = tab if tab in TABS else "action"
    counts = {k: len(db.list_leads(biz["id"], statuses=v[1], limit=500)) for k, v in TABS.items()}
    leads = db.list_leads(biz["id"], statuses=TABS[tab][1], limit=100)
    week = services.monthly_report(biz, days=7)
    return render(request, "app_home.html", biz=biz, tab=tab, tabs=TABS, counts=counts, leads=leads,
                  week=week, welcome=welcome, paid=paid, bq=_bq(user, biz))


@app.get("/app/lead/{lead_id}", response_class=HTMLResponse)
def owner_lead(request: Request, lead_id: int, user=Depends(require_user)):
    biz, lead = _owner_lead(user, lead_id)
    msgs = db.lead_messages(lead_id)
    scheduled = [s for s in db.lead_scheduled(lead_id) if s["status"] == "pending"]
    return render(request, "app_lead.html", biz=biz, lead=lead, messages=msgs, scheduled=scheduled,
                  bq=_bq(user, biz))


@app.post("/app/lead/{lead_id}/action")
def owner_lead_action(request: Request, lead_id: int, action: str = Form(...), csrf: str = Form(""),
                      quote_amount: str = Form(""), appointment_at: str = Form(""),
                      notify_customer: str = Form(""), user=Depends(require_user)):
    check_csrf(request, csrf)
    biz, lead = _owner_lead(user, lead_id)
    if action not in {"new", "quoted", "booked", "done", "lost"}:
        raise HTTPException(400)
    amount = None
    if quote_amount.strip():
        try:
            amount = float(re.sub(r"[^\d.]", "", quote_amount))
        except ValueError:
            amount = None
    appt = services.parse_local(biz, appointment_at) if appointment_at else None
    services.set_lead_status(biz, lead, action, quote_amount=amount, appointment_at=appt,
                             notify_customer=bool(notify_customer))
    return RedirectResponse(f"/app/lead/{lead_id}?saved={action}", status_code=303)


@app.post("/app/lead/{lead_id}/reply")
def owner_lead_reply(request: Request, lead_id: int, body: str = Form(...), csrf: str = Form(""),
                     user=Depends(require_user)):
    check_csrf(request, csrf)
    biz, lead = _owner_lead(user, lead_id)
    services.owner_reply(biz, lead, body[:1000])
    return RedirectResponse(f"/app/lead/{lead_id}#bottom", status_code=303)


@app.post("/app/lead/{lead_id}/onmyway")
def owner_on_my_way(request: Request, lead_id: int, minutes: str = Form(""), csrf: str = Form(""),
                    user=Depends(require_user)):
    check_csrf(request, csrf)
    biz, lead = _owner_lead(user, lead_id)
    services.send_on_my_way(biz, lead, int(minutes) if minutes.isdigit() else None)
    return RedirectResponse(f"/app/lead/{lead_id}?saved=onmyway", status_code=303)


@app.post("/app/lead/{lead_id}/notes")
def owner_lead_notes(request: Request, lead_id: int, notes: str = Form(""), csrf: str = Form(""),
                     user=Depends(require_user)):
    check_csrf(request, csrf)
    _owner_lead(user, lead_id)
    db.update_lead(lead_id, notes=notes[:2000])
    return RedirectResponse(f"/app/lead/{lead_id}?saved=notes", status_code=303)


SETTINGS_FIELDS = {
    "text": ["name", "owner_name", "trade", "service_area", "hours", "google_review_url",
             "maintenance_service_name", "timezone"],
    "int": ["ring_seconds", "daily_summary_hour", "avg_job_value", "maintenance_reminder_months"],
    "bool": ["screen_calls", "notify_owner_on_missed_call", "followups_enabled", "reminders_enabled"],
}


@app.get("/app/settings", response_class=HTMLResponse)
def owner_settings(request: Request, b: str = "", saved: int = 0, user=Depends(require_user)):
    biz = auth.business_for_user(user, b)
    faq = services.faq_lines(biz)
    return render(request, "app_settings.html", biz=biz, faq="\n".join(faq), saved=saved, bq=_bq(user, biz),
                  billing_on=billing.enabled())


@app.post("/app/settings")
async def owner_settings_save(request: Request, user=Depends(require_user)):
    form = dict(await request.form())
    check_csrf(request, form.get("csrf", ""))
    biz = auth.business_for_user(user, form.get("b", ""))
    updates = {}
    for f in SETTINGS_FIELDS["text"]:
        if f in form:
            updates[f] = str(form[f]).strip()[:500]
    for f in SETTINGS_FIELDS["int"]:
        if str(form.get(f, "")).strip().isdigit():
            updates[f] = int(form[f])
    for f in SETTINGS_FIELDS["bool"]:
        updates[f] = 1 if form.get(f) else 0
    if form.get("owner_phone"):
        updates["owner_phone"] = normalize(form["owner_phone"])
    if form.get("forward_mode") in ("ring_owner", "missed_only"):
        updates["forward_mode"] = form["forward_mode"]
    lines = [l.strip(" -•\t") for l in str(form.get("faq", "")).splitlines() if l.strip()]
    import json
    updates["faq"] = json.dumps(lines[:30])
    if not updates.get("name"):
        updates.pop("name", None)
    updates["ring_seconds"] = min(max(int(updates.get("ring_seconds", biz["ring_seconds"] or 18)), 8), 30)
    db.update_business(biz["id"], **updates)
    return RedirectResponse(f"/app/settings{_bq(user, biz) or '?'}{'&' if _bq(user, biz) else ''}saved=1",
                            status_code=303)


@app.get("/app/report", response_class=HTMLResponse)
def owner_report(request: Request, b: str = "", days: int = 30, user=Depends(require_user)):
    biz = auth.business_for_user(user, b)
    days = days if days in (7, 30, 90) else 30
    report = services.monthly_report(biz, days=days)
    est = report["booked_or_done"] * int(biz.get("avg_job_value") or 0)
    return render(request, "app_report.html", biz=biz, report=report, days=days, est=est, bq=_bq(user, biz))


@app.get("/app/billing")
def owner_billing(request: Request, b: str = "", user=Depends(require_user)):
    biz = auth.business_for_user(user, b)
    if not billing.enabled():
        raise HTTPException(404)
    try:
        url = billing.portal_link(biz) if biz.get("stripe_customer_id") else billing.create_checkout_link(
            biz, owner_email=user["email"])
    except Exception as e:
        log.exception("billing link failed")
        return render(request, "message.html", title="Billing isn't set up yet", text=str(e))
    return RedirectResponse(url, status_code=303)


# ------------------------------------------------------------------ admin (you)
@app.get("/admin", response_class=HTMLResponse)
def admin_home(request: Request, user=Depends(require_admin)):
    rows = []
    for b in db.list_businesses():
        rows.append({"biz": b, "stats": services.monthly_report(b, days=30),
                     "open": len(db.list_leads(b["id"], statuses=("new",), limit=500))})
    return render(request, "admin_home.html", rows=rows, demo_requests=db.list_demo_requests(),
                  billing_on=billing.enabled())


@app.get("/admin/clients/new", response_class=HTMLResponse)
def admin_new_client(request: Request, error: str = "", user=Depends(require_admin)):
    return render(request, "admin_new.html", plans=settings.site().get("plans", []), error=error,
                  can_buy=provisioning.can_buy_numbers())


def _slug(text):
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40] or "client"
    base, n = s, 2
    while db.get_business(s):
        s, n = f"{base}-{n}", n + 1
    return s


@app.post("/admin/clients/new")
def admin_create_client(request: Request, csrf: str = Form(""), name: str = Form(...), trade: str = Form(""),
                        owner_name: str = Form(""), owner_email: str = Form(...), owner_phone: str = Form(...),
                        service_area: str = Form(""), hours: str = Form(""), google_review_url: str = Form(""),
                        number_choice: str = Form("buy"), area_code: str = Form("515"),
                        existing_number: str = Form(""), forward_mode: str = Form("missed_only"),
                        plan: str = Form(""), user=Depends(require_admin)):
    check_csrf(request, csrf)
    if db.get_user_by_email(owner_email):
        return RedirectResponse("/admin/clients/new?error=That+owner+email+already+has+an+account", status_code=303)
    try:
        if number_choice == "existing" and existing_number.strip():
            number = normalize(existing_number)
        else:
            number = provisioning.buy_number(re.sub(r"\D", "", area_code)[:3] or "515")
    except Exception as e:
        log.exception("number purchase failed")
        return RedirectResponse(f"/admin/clients/new?error=Could+not+get+a+number:+{str(e)[:80]}", status_code=303)
    if db.get_business_by_number(number):
        return RedirectResponse("/admin/clients/new?error=That+number+is+already+used+by+another+client",
                                status_code=303)
    biz_id = _slug(name)
    db.create_business({
        "id": biz_id, "name": name.strip(), "trade": trade.strip(), "twilio_number": number,
        "owner_name": owner_name.strip() or "the owner", "owner_phone": normalize(owner_phone),
        "service_area": service_area.strip(), "hours": hours.strip(), "google_review_url": google_review_url.strip(),
        "forward_mode": forward_mode if forward_mode in ("ring_owner", "missed_only") else "missed_only",
        "plan": plan or None, "faq": "[]",
        "maintenance_reminder_months": 12 if "hvac" in trade.lower() or "heat" in trade.lower() else 0,
    })
    db.create_user(owner_email, "owner", business_id=biz_id, name=owner_name.strip(), invite_token=auth.new_token())
    return RedirectResponse(f"/admin/clients/{biz_id}?created=1", status_code=303)


@app.get("/admin/clients/{biz_id}", response_class=HTMLResponse)
def admin_client(request: Request, biz_id: str, created: int = 0, link: str = "", user=Depends(require_admin)):
    biz = db.get_business(biz_id)
    if not biz:
        raise HTTPException(404)
    base = settings.public_base_url or str(request.base_url).rstrip("/")
    owners = db.business_users(biz_id)
    return render(request, "admin_client.html", biz=biz, owners=owners, created=created, base=base,
                  urls=provisioning.webhook_urls(), report=services.monthly_report(biz),
                  plans=settings.site().get("plans", []), billing_on=billing.enabled(), payment_link=link)


@app.post("/admin/clients/{biz_id}/invite")
def admin_reinvite(request: Request, biz_id: str, user_id: int = Form(...), csrf: str = Form(""),
                   send_text: str = Form(""), user=Depends(require_admin)):
    check_csrf(request, csrf)
    owner = db.get_user(user_id)
    biz = db.get_business(biz_id)
    if not owner or owner["business_id"] != biz_id:
        raise HTTPException(404)
    token = auth.new_token()
    db.update_user(owner["id"], invite_token=token)
    if send_text and biz:
        base = settings.public_base_url or str(request.base_url).rstrip("/")
        send_sms(biz, biz["owner_phone"],
                 f"Welcome to FrontDesk! Set your password and open your app here: {base}/invite/{token}")
    return RedirectResponse(f"/admin/clients/{biz_id}", status_code=303)


@app.post("/admin/clients/{biz_id}/payment-link")
def admin_payment_link(request: Request, biz_id: str, plan: str = Form(""), csrf: str = Form(""),
                       send_text: str = Form(""), user=Depends(require_admin)):
    check_csrf(request, csrf)
    if not billing.enabled():
        raise HTTPException(404)
    biz = db.get_business(biz_id)
    if not biz:
        raise HTTPException(404)
    owners = db.business_users(biz_id)
    try:
        url = billing.create_checkout_link(biz, owner_email=owners[0]["email"] if owners else None, plan_id=plan)
    except Exception as e:
        log.exception("payment link failed")
        return render(request, "message.html", title="Couldn't create the payment link", text=str(e))
    if send_text:
        send_sms(biz, biz["owner_phone"], f"Here's your secure link to start FrontDesk for {biz['name']}: {url}")
    from urllib.parse import quote
    return RedirectResponse(f"/admin/clients/{biz_id}?link={quote(url, safe='')}", status_code=303)


@app.post("/admin/clients/{biz_id}/active")
def admin_toggle_active(request: Request, biz_id: str, csrf: str = Form(""), user=Depends(require_admin)):
    check_csrf(request, csrf)
    biz = db.get_business(biz_id)
    if not biz:
        raise HTTPException(404)
    db.update_business(biz_id, active=0 if biz.get("active", 1) else 1)
    return RedirectResponse(f"/admin/clients/{biz_id}", status_code=303)


# ------------------------------------------------------------------ Twilio webhooks
def twiml(resp):
    return Response(content=str(resp), media_type="application/xml")


async def twilio_form(request: Request):
    """Parse a Twilio webhook and (in live mode) verify it really came from Twilio."""
    form = dict(await request.form())
    if settings.validate_twilio:
        from twilio.request_validator import RequestValidator

        url = str(request.url)
        if settings.public_base_url:
            url = settings.public_base_url + request.url.path + (f"?{request.url.query}" if request.url.query else "")
        signature = request.headers.get("X-Twilio-Signature", "")
        if not RequestValidator(settings.twilio_token).validate(url, form, signature):
            raise HTTPException(status_code=403, detail="Invalid Twilio signature")
    return form


def business_for(form):
    biz = db.get_business_by_number(normalize(form.get("To", "")))
    return biz if biz and biz.get("active", 1) else None


@app.post("/twilio/voice")
async def voice_incoming(request: Request):
    """Ring the owner's cell first. If they don't take the call, /after-dial handles it."""
    form = await twilio_form(request)
    biz = business_for(form)
    resp = VoiceResponse()
    if not biz:
        resp.say("Sorry, this number is not in service. Goodbye.")
        return twiml(resp)

    call_sid, caller = form.get("CallSid", ""), normalize(form.get("From", ""))
    db.upsert_call(call_sid, biz["id"], caller, "ringing")

    if biz.get("forward_mode") == "missed_only":
        # The owner's own phone already rang: their carrier forwards unanswered calls here.
        await asyncio.to_thread(services.handle_missed_call, biz, caller, call_sid)
        return twiml(_missed_call_greeting(biz))

    dial_kwargs = dict(timeout=int(biz.get("ring_seconds") or 18), action="/twilio/voice/after-dial", method="POST")
    if biz.get("pass_caller_id") and caller:
        dial_kwargs["caller_id"] = caller
    dial = resp.dial(**dial_kwargs)
    if biz.get("screen_calls"):
        # Owner hears "press 1 to take it". If their voicemail answers instead, nobody presses 1,
        # so the call is still treated as missed.
        dial.number(biz["owner_phone"], url=f"/twilio/voice/screen?parent={call_sid}&b={biz['id']}", method="POST")
    else:
        dial.number(biz["owner_phone"])
    return twiml(resp)


@app.post("/twilio/voice/screen")
async def voice_screen(request: Request, parent: str = "", b: str = ""):
    await twilio_form(request)
    biz = db.get_business(b)
    resp = VoiceResponse()
    gather = Gather(num_digits=1, timeout=6, action=f"/twilio/voice/screen-result?parent={parent}", method="POST")
    gather.say(f"Customer call for {biz['name'] if biz else 'your business'}. Press 1 to take it.")
    resp.append(gather)
    resp.hangup()
    return twiml(resp)


@app.post("/twilio/voice/screen-result")
async def voice_screen_result(request: Request, parent: str = ""):
    form = await twilio_form(request)
    resp = VoiceResponse()
    if form.get("Digits") == "1":
        db.mark_call_accepted(parent)
        return twiml(resp)  # empty response = connect the two calls
    resp.hangup()
    return twiml(resp)


@app.post("/twilio/voice/after-dial")
async def voice_after_dial(request: Request):
    form = await twilio_form(request)
    biz = business_for(form)
    resp = VoiceResponse()
    if not biz:
        resp.hangup()
        return twiml(resp)

    call_sid, caller = form.get("CallSid", ""), normalize(form.get("From", ""))
    status = form.get("DialCallStatus", "")
    call = db.get_call(call_sid) or {}
    answered = status == "completed" and (not biz.get("screen_calls") or call.get("accepted"))

    if answered:
        db.upsert_call(call_sid, biz["id"], caller, "answered")
        resp.hangup()
        return twiml(resp)

    await asyncio.to_thread(services.handle_missed_call, biz, caller, call_sid)
    return twiml(_missed_call_greeting(biz))


def _missed_call_greeting(biz):
    resp = VoiceResponse()
    resp.say(
        f"Thanks for calling {biz['name']}. Sorry, {biz.get('owner_name') or 'we'} can't get to the phone right now. "
        f"We just sent you a text message so we can help you right away. "
        f"Or leave a short message after the tone."
    )
    resp.record(max_length=120, play_beep=True, action="/twilio/voice/voicemail", method="POST")
    resp.hangup()
    return resp


@app.post("/twilio/voice/voicemail")
async def voice_voicemail(request: Request):
    form = await twilio_form(request)
    biz = business_for(form)
    url = form.get("RecordingUrl")
    if biz and url and int(form.get("RecordingDuration") or 0) >= 2:
        await asyncio.to_thread(services.handle_voicemail, biz, normalize(form.get("From", "")), url)
    resp = VoiceResponse()
    resp.say("Thanks, we got your message. Goodbye.")
    resp.hangup()
    return twiml(resp)


@app.post("/twilio/sms")
async def sms_incoming(request: Request):
    form = await twilio_form(request)
    biz = business_for(form)
    if biz:
        await asyncio.to_thread(services.handle_inbound_sms, biz, normalize(form.get("From", "")), form.get("Body", ""))
    return Response(content="<Response/>", media_type="application/xml")


# ------------------------------------------------------------------ Stripe
@app.post("/stripe/webhook")
async def stripe_webhook(request: Request):
    if not (billing.enabled() and settings.stripe_webhook_secret):
        raise HTTPException(404)
    payload = await request.body()
    try:
        etype = billing.handle_webhook(payload, request.headers.get("stripe-signature", ""))
    except Exception:
        log.exception("stripe webhook rejected")
        raise HTTPException(400)
    return {"received": etype}


# ------------------------------------------------------------------ cron (optional; the built-in scheduler also runs these)
def _check_cron(key):
    if not settings.cron_secret or not secrets.compare_digest(key, settings.cron_secret):
        raise HTTPException(status_code=403)


@app.post("/tasks/daily-summary")
def task_daily_summary(key: str = "", force: bool = False):
    _check_cron(key)
    return {"sent": services.send_daily_summaries(force=force)}


@app.post("/tasks/run-scheduled")
def task_run_scheduled(key: str = ""):
    _check_cron(key)
    return {"sent": services.process_scheduled()}


# ------------------------------------------------------------------ demo (sales demo / testing; admin only)
DEMO_CUSTOMER = "+15555550123"


@app.get("/demo", response_class=HTMLResponse)
def demo_page(request: Request, business: str = "", user=Depends(require_admin)):
    businesses = db.list_businesses()
    current = db.get_business(business) if business else (businesses[0] if businesses else None)
    return render(request, "demo.html", businesses=businesses, current=current, customer=DEMO_CUSTOMER,
                  ai_on=ai.enabled())


def _demo_biz(business_id):
    biz = db.get_business(business_id)
    if not biz:
        raise HTTPException(404, "Unknown business")
    return biz


def _demo_state(biz, phone):
    def view(m):
        return {"dir": m["direction"], "body": m["body"], "at": m["created_at"]}
    customer = [view(m) for m in db.phone_messages(biz["id"], phone)]
    owner = [view(m) for m in db.phone_messages(biz["id"], biz["owner_phone"], limit=40)]
    return {"customer": customer, "owner": owner, "lead": db.latest_lead(biz["id"], phone)}


@app.get("/demo/api/state")
def demo_state(business: str, phone: str = DEMO_CUSTOMER, user=Depends(require_admin)):
    return JSONResponse(_demo_state(_demo_biz(business), normalize(phone)))


@app.post("/demo/api/missed-call")
def demo_missed_call(business: str = Form(...), phone: str = Form(DEMO_CUSTOMER), user=Depends(require_admin)):
    biz, phone = _demo_biz(business), normalize(phone)
    token = force_demo.set(True)
    try:
        sid = f"DEMO{datetime.now(timezone.utc).timestamp():.0f}{secrets.token_hex(3)}"
        db.upsert_call(sid, biz["id"], phone, "ringing")
        services.handle_missed_call(biz, phone, sid)
    finally:
        force_demo.reset(token)
    return _demo_state(biz, phone)


@app.post("/demo/api/sms")
def demo_sms(business: str = Form(...), body: str = Form(...), phone: str = Form(DEMO_CUSTOMER),
             as_owner: bool = Form(False), user=Depends(require_admin)):
    biz, phone = _demo_biz(business), normalize(phone)
    token = force_demo.set(True)
    try:
        sender = biz["owner_phone"] if as_owner else phone
        services.handle_inbound_sms(biz, sender, body)
    finally:
        force_demo.reset(token)
    return _demo_state(biz, phone)


@app.post("/demo/api/reset")
def demo_reset(business: str = Form(...), phone: str = Form(DEMO_CUSTOMER), user=Depends(require_admin)):
    biz, phone = _demo_biz(business), normalize(phone)
    if not phone.startswith("+1555"):
        raise HTTPException(400, "Reset only works for fictional +1555 demo numbers")
    db.delete_phone_data(biz["id"], phone)
    with db.connect() as c:  # clear the demo texts on the owner's side too
        c.execute("DELETE FROM messages WHERE business_id=? AND channel='demo' AND (to_number=? OR from_number=?)",
                  (biz["id"], biz["owner_phone"], biz["owner_phone"]))
    return _demo_state(biz, phone)


@app.get("/robots.txt", response_class=PlainTextResponse)
def robots():
    return "User-agent: *\nDisallow: /app\nDisallow: /admin\nDisallow: /demo\n"
