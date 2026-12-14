import json
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from conftest import ADMIN, CUSTOMER, OWNER, complete_intake, csrf, login, sms, texts_to

CHI = ZoneInfo("America/Chicago")


def test_local_datetime_format_is_portable(client):
    from app import db, services

    biz = db.get_business("hawkeye-hvac")
    assert services.format_local(biz, "2025-01-03T09:05:00-06:00") == "Fri Jan 3 at 9:05 AM"


# ---------------------------------------------------------------- onboarding + owner app
def create_client(client, email="owner@acme.test", name="Acme Plumbing"):
    login(client, *ADMIN)
    token = csrf(client, "/admin/clients/new")
    r = client.post("/admin/clients/new", data={
        "csrf": token, "name": name, "trade": "Plumbing", "owner_name": "Jo", "owner_email": email,
        "owner_phone": "515-555-0177", "number_choice": "buy", "area_code": "515", "forward_mode": "missed_only",
        "plan": "pro"}, follow_redirects=False)
    assert r.status_code == 303, r.text
    return r.headers["location"].split("/admin/clients/")[1].split("?")[0]


def test_admin_creates_client_and_owner_accepts_invite(client):
    biz_id = create_client(client)
    from app import db
    biz = db.get_business(biz_id)
    assert biz["twilio_number"].startswith("+1555") and biz["owner_phone"] == "+15155550177"
    page = client.get(f"/admin/clients/{biz_id}").text
    token = re.search(r"/invite/([\w-]+)", page).group(1)

    client.get("/logout")
    r = client.post(f"/invite/{token}", data={"password": "short"})
    assert "at least 8" in r.text
    r = client.post(f"/invite/{token}", data={"password": "longenough1", "name": "Jo"}, follow_redirects=False)
    assert r.headers["location"].startswith("/app")
    home = client.get("/app").text
    assert "Acme Plumbing" in home and "all caught up" in home
    # invite can't be reused
    assert "expired" in client.get(f"/invite/{token}").text
    # owner can log in later with the password
    client.get("/logout")
    login(client, "owner@acme.test", "longenough1")


def test_owner_cannot_see_other_business_leads(client):
    biz_id = create_client(client)
    complete_intake(client)  # lead on the demo business, not Acme
    from app import db, auth
    lead = db.list_leads("hawkeye-hvac")[0]
    owner = db.business_users(biz_id)[0]
    db.update_user(owner["id"], password_hash=auth.hash_password("pw123456"), invite_token=None)
    client.get("/logout")
    login(client, "owner@acme.test", "pw123456")
    assert client.get(f"/app/lead/{lead['id']}").status_code == 404
    assert client.get("/admin").status_code == 403


def test_owner_reply_and_settings(client):
    lead = complete_intake(client)
    login(client, *ADMIN)
    token = csrf(client, f"/app/lead/{lead['id']}")
    client.post(f"/app/lead/{lead['id']}/reply", data={"csrf": token, "body": "Hi Tom, I can come at 3pm"})
    assert texts_to(CUSTOMER)[-1] == "Hi Tom, I can come at 3pm"
    # CSRF is enforced
    assert client.post(f"/app/lead/{lead['id']}/reply", data={"csrf": "bad", "body": "x"}).status_code == 400

    token = csrf(client, "/app/settings?b=hawkeye-hvac")
    client.post("/app/settings", data={
        "csrf": token, "b": "hawkeye-hvac", "name": "Hawkeye HVAC", "owner_name": "Mike", "hours": "24/7",
        "faq": "Service call $79\n- Free estimates", "ring_seconds": "60", "followups_enabled": "1",
        "avg_job_value": "500", "forward_mode": "missed_only"})
    from app import db
    b = db.get_business("hawkeye-hvac")
    assert b["name"] == "Hawkeye HVAC" and b["hours"] == "24/7" and b["ring_seconds"] == 30
    assert json.loads(b["faq"]) == ["Service call $79", "Free estimates"]
    assert b["reminders_enabled"] == 0 and b["followups_enabled"] == 1 and b["forward_mode"] == "missed_only"
    assert client.get("/app/report?b=hawkeye-hvac").status_code == 200


# ---------------------------------------------------------------- follow-ups / reminders
def test_quote_schedules_followups_and_reply_cancels(client):
    lead = complete_intake(client)
    sms(client, f"QUOTED {lead['id']} $4,500", sender=OWNER)
    from app import db
    pending = [s for s in db.lead_scheduled(lead["id"]) if s["status"] == "pending"]
    assert [s["kind"] for s in pending] == ["followup"] * 3
    assert "$4,500" in pending[0]["body"]
    first = datetime.fromisoformat(pending[0]["send_at"]).astimezone(CHI)
    assert first.hour == 10
    assert "follow up" in texts_to(OWNER)[-1]

    sms(client, "Can you do it for 4000?")
    assert all(s["status"] == "cancelled" for s in db.lead_scheduled(lead["id"]))
    assert "4000" in texts_to(OWNER)[-1]


def test_due_followup_sends_and_respects_send_window(client):
    from app import db, services
    lead = complete_intake(client)
    biz = db.get_business("hawkeye-hvac")
    services.set_lead_status(biz, lead, "quoted", quote_amount=900)
    first = db.lead_scheduled(lead["id"])[0]
    due = datetime.fromisoformat(first["send_at"])

    # Run at 11pm Chicago after it was due: deferred to 8am next day, not sent.
    late = due.astimezone(CHI).replace(hour=23, minute=0)
    assert services.process_scheduled(now=late.astimezone(timezone.utc)) == 0
    moved = db.lead_scheduled(lead["id"])[0]
    assert datetime.fromisoformat(moved["send_at"]).astimezone(CHI).hour == 8

    # At 8:05am it goes out.
    morning = datetime.fromisoformat(moved["send_at"]) + timedelta(minutes=5)
    before = len(texts_to(CUSTOMER))
    assert services.process_scheduled(now=morning) == 1
    assert len(texts_to(CUSTOMER)) == before + 1 and "estimate" in texts_to(CUSTOMER)[-1]


def test_booking_confirms_and_schedules_reminder_then_done_requests_review(client):
    from app import db, services
    lead = complete_intake(client)
    db.update_business("hawkeye-hvac", maintenance_reminder_months=12)
    login(client, *ADMIN)
    token = csrf(client, f"/app/lead/{lead['id']}")
    appt = (datetime.now(CHI) + timedelta(days=3)).replace(hour=9, minute=0).strftime("%Y-%m-%dT%H:%M")
    client.post(f"/app/lead/{lead['id']}/action",
                data={"csrf": token, "action": "booked", "appointment_at": appt, "notify_customer": "1"})
    assert "you're booked" in texts_to(CUSTOMER)[-1] and "9 AM" in texts_to(CUSTOMER)[-1]
    reminders = [s for s in db.lead_scheduled(lead["id"]) if s["kind"] == "reminder" and s["status"] == "pending"]
    assert len(reminders) == 1

    client.post(f"/app/lead/{lead['id']}/onmyway", data={"csrf": token, "minutes": "30"})
    assert "on the way" in texts_to(CUSTOMER)[-1] and "30 minutes" in texts_to(CUSTOMER)[-1]

    client.post(f"/app/lead/{lead['id']}/action", data={"csrf": token, "action": "done"})
    assert "Google review" in texts_to(CUSTOMER)[-1]
    sched = db.lead_scheduled(lead["id"])
    assert any(s["kind"] == "maintenance" and s["status"] == "pending" for s in sched)
    assert all(s["status"] == "cancelled" for s in sched if s["kind"] == "reminder")


# ---------------------------------------------------------------- sales site
def test_sales_site_and_demo_request(client):
    page = client.get("/").text
    assert "Never lose another job" in page and "$397" in page and 'id="roi"' in page
    assert "estimate, not a promise" in page
    assert "free two-week missed-call count" not in page
    r = client.post("/book-demo", data={"name": "Pat", "business_name": "Pat's Pest", "phone": "5155550111"},
                    follow_redirects=False)
    assert r.headers["location"].startswith("/?booked=1")
    client.post("/book-demo", data={"name": "Bot", "phone": "1", "website": "spam.com"})
    from app import db
    reqs = db.list_demo_requests()
    assert [d["name"] for d in reqs] == ["Pat"]
    login(client, *ADMIN)
    assert "Pat&#39;s Pest" in client.get("/admin").text or "Pat's Pest" in client.get("/admin").text
    assert client.get("/manifest.webmanifest").json()["start_url"] == "/app"


# ---------------------------------------------------------------- billing
def test_stripe_checkout_and_webhook(client, monkeypatch):
    from app import billing, config, db
    config.settings.demo_mode = False
    config.settings.stripe_secret_key = "sk_test_x"
    config.settings.stripe_webhook_secret = "whsec_x"
    site = config.settings.site()
    site["plans"][1]["stripe_monthly_price_id"] = "price_month"
    site["plans"][1]["stripe_setup_price_id"] = "price_setup"
    monkeypatch.setattr(config.settings, "site", lambda: site)

    created = {}

    class FakeSession:
        @staticmethod
        def create(**kw):
            created.update(kw)
            return SimpleNamespace(url="https://checkout.stripe.test/abc")

    def construct_event(payload, sig, secret):
        assert sig == "good" and secret == "whsec_x"
        return json.loads(payload)

    fake = SimpleNamespace(checkout=SimpleNamespace(Session=FakeSession),
                           Webhook=SimpleNamespace(construct_event=construct_event))
    monkeypatch.setattr(billing, "_stripe", lambda: fake)

    login(client, *ADMIN)
    token = csrf(client, "/admin/clients/hawkeye-hvac")
    r = client.post("/admin/clients/hawkeye-hvac/payment-link", data={"csrf": token, "plan": "pro", "send_text": "1"},
                    follow_redirects=False)
    assert "checkout.stripe.test" in r.headers["location"]
    assert [i["price"] for i in created["line_items"]] == ["price_month", "price_setup"]
    assert created["client_reference_id"] == "hawkeye-hvac"
    assert "checkout.stripe.test" in texts_to(OWNER)[-1]

    event = {"type": "checkout.session.completed", "data": {"object": {
        "client_reference_id": "hawkeye-hvac", "customer": "cus_1", "subscription": "sub_1"}}}
    assert client.post("/stripe/webhook", content=json.dumps(event), headers={"stripe-signature": "good"}).status_code == 200
    b = db.get_business("hawkeye-hvac")
    assert b["billing_status"] == "active" and b["stripe_customer_id"] == "cus_1"

    event = {"type": "customer.subscription.updated", "data": {"object": {
        "id": "sub_1", "customer": "cus_1", "status": "past_due", "metadata": {"business_id": "hawkeye-hvac"}}}}
    client.post("/stripe/webhook", content=json.dumps(event), headers={"stripe-signature": "good"})
    assert db.get_business("hawkeye-hvac")["billing_status"] == "past_due"
    config.settings.stripe_secret_key = ""
    config.settings.stripe_webhook_secret = ""
    config.settings.demo_mode = True


def test_industry_playbooks_collect_their_own_required_details(client):
    from app import ai, playbooks

    profile = playbooks.default_playbook("restaurant")
    assert "address" not in profile["required_fields"]
    assert "party_size" in profile["required_fields"]

    business = {
        "name": "Northside Cafe",
        "trade": "Restaurant",
        "business_type": "restaurant",
    }
    lead = {"name": "", "issue": "", "address": "", "preferred_time": "", "intake_data": "{}"}
    replies = []
    for incoming in ("Reservation", "Taylor Reed", "Friday at 7", "4"):
        result = ai.scripted_turn(business, lead, incoming)
        replies.append(result["reply"])
        lead.update(result["fields"])

    assert result["complete"] is True
    assert lead["name"] == "Taylor Reed"
    assert lead["issue"] == "Reservation"
    assert json.loads(lead["intake_data"])["party_size"] == "4"
    assert "How many guests" in replies[-2]
    assert "POS or ordering systems" in ai.system_prompt(business, lead)


def test_custom_industry_answers_are_saved_on_the_customer_request(client):
    from app import db, playbooks

    profile = playbooks.default_playbook("restaurant")
    db.update_business(
        "hawkeye-hvac",
        business_type="restaurant",
        trade="Restaurant",
        playbook_json=json.dumps(profile),
    )
    for message in ("Reservation", "Taylor Reed", "Friday at 7", "4"):
        sms(client, message)

    lead = db.latest_lead("hawkeye-hvac", CUSTOMER)
    assert lead["status"] == "new"
    assert not lead["address"]
    assert json.loads(lead["intake_data"])["party_size"] == "4"
    login(client, *ADMIN)
    detail = client.get(f"/app/lead/{lead['id']}").text
    assert "Party Size:</span> 4" in detail
    assert "Party Size: 4" in texts_to(OWNER)[-1]


def test_owner_can_customize_business_playbook(client):
    from app import db, playbooks

    login(client, *ADMIN)
    token = csrf(client, "/app/settings?b=hawkeye-hvac")
    restaurant = playbooks.default_playbook("restaurant")
    intake = "\n".join(f"{field['key']}|{field['question']}" for field in restaurant["intake_questions"])
    workflow = "Identify the reservation request.\nSend it to the host for confirmation."
    labels = "\n".join(f"{key}|{value}" for key, value in restaurant["status_labels"].items())
    response = client.post("/app/settings", data={
        "csrf": token,
        "b": "hawkeye-hvac",
        "business_type": "restaurant",
        "original_business_type": "home_services",
        "intake_questions": intake,
        "workflow_steps": workflow,
        "routing_rules": "Staff confirms every reservation.",
        "status_labels": labels,
        "name": "Hawkeye Cafe",
        "trade": "Restaurant",
        "owner_name": "Mike",
        "faq": "Hours: 9am-9pm",
        "forward_mode": "missed_only",
    }, follow_redirects=False)
    assert response.status_code == 303

    business = db.get_business("hawkeye-hvac")
    saved = playbooks.get_playbook(business)
    assert saved["type"] == "restaurant"
    assert "party_size" in saved["required_fields"]
    assert saved["workflow_steps"] == workflow.splitlines()
    assert saved["routing_rules"] == "Staff confirms every reservation."
    assert saved["status_labels"]["claimed"] == "Staff assigned"
    page = client.get("/app/settings?b=hawkeye-hvac")
    assert "Business playbook" in page.text and "party_size|How many guests" in page.text


def test_demo_mode_disables_paid_ai_and_billing(client, monkeypatch):
    from app import ai, billing, config, db

    config.settings.anthropic_key = "sk-test"
    config.settings.stripe_secret_key = "sk_test"
    config.settings.stripe_webhook_secret = "whsec_test"
    monkeypatch.setattr(ai, "_claude", lambda: pytest.fail("demo mode must not call Anthropic"))

    assert not ai.enabled()
    assert not billing.enabled()
    result = ai.receptionist_turn(db.get_business("hawkeye-hvac"), {}, [], "No heat")
    assert result["reply"] and result["fields"]["issue"] == "No heat"
    assert client.get("/health").json()["ai"] is False

    login(client, *ADMIN)
    token = csrf(client, "/admin/clients/hawkeye-hvac")
    response = client.post("/admin/clients/hawkeye-hvac/payment-link",
                           data={"csrf": token, "plan": "pro"}, follow_redirects=False)
    assert response.status_code == 404


def test_settings_validation_rejects_unsafe_production_configuration(client):
    from app import config

    settings = config.settings
    settings.admin_password = "changeme"
    settings.secret_key = "dev-only-change-me"
    with pytest.raises(RuntimeError, match="ADMIN_PASSWORD.*SECRET_KEY"):
        settings.validate()

    settings.admin_password = ADMIN[1]
    settings.secret_key = "test-session-secret-key-long-enough"
    settings.demo_mode = False
    settings.public_base_url = "http://example.test"
    settings.twilio_sid = ""
    settings.twilio_token = ""
    with pytest.raises(RuntimeError, match="HTTPS origin.*Twilio credentials"):
        settings.validate()


def test_paused_client_ignores_calls(client):
    from app import db
    db.update_business("hawkeye-hvac", active=0)
    r = client.post("/twilio/voice", data={"To": "+15555550100", "From": CUSTOMER, "CallSid": "CAx"})
    assert "not in service" in r.text


def test_public_booking_estimate_dispatch_and_team(client):
    from app import db

    page = client.get("/b/hawkeye-hvac")
    assert page.status_code == 200
    assert "Choose an available time" in page.text

    matches = re.findall(r'<option value="([^"]+)">', page.text)
    assert matches
    r = client.post("/b/hawkeye-hvac/book", data={
        "name": "Jamie Lee",
        "phone": "515-555-0199",
        "issue": "Furnace not starting",
        "address": "10 Maple St",
        "appointment_at": matches[0],
    }, follow_redirects=False)
    assert r.status_code == 303
    lead = db.latest_lead("hawkeye-hvac", "+15155550199")
    assert lead["status"] == "booked"
    assert db.appointment_for_lead(lead["id"])

    login(client, *ADMIN)
    token = csrf(client, f"/app/lead/{lead['id']}")
    r = client.post(f"/app/lead/{lead['id']}/estimate", data={
        "csrf": token, "title": "Furnace repair", "amount": "$850", "deposit": "$200",
        "description": "Replace ignitor and inspect venting",
    }, follow_redirects=False)
    assert r.status_code == 303
    estimate = db.list_estimates(lead_id=lead["id"])[0]
    estimate_page = client.get(f"/estimate/{estimate['customer_token']}")
    assert estimate_page.status_code == 200 and "$850" in estimate_page.text
    client.post(f"/estimate/{estimate['customer_token']}/approve")
    assert db.get_estimate(estimate["id"])["status"] == "approved"

    token = csrf(client, "/app/staff")
    client.post("/app/staff", data={
        "csrf": token, "name": "Alex Smith", "email": "alex@acme.test", "role": "technician",
        "b": "hawkeye-hvac",
    })
    staff = next(s for s in db.list_staff("hawkeye-hvac") if s["email"] == "alex@acme.test")
    token = csrf(client, f"/app/lead/{lead['id']}")
    dispatch = client.post(f"/app/lead/{lead['id']}/dispatch", data={
        "csrf": token, "assigned_staff_id": str(staff["id"]), "dispatch_status": "en_route",
    }, follow_redirects=False)
    assert dispatch.status_code == 303, dispatch.text
    assert db.get_lead(lead["id"])["dispatch_status"] == "en_route"
    assert db.get_lead(lead["id"])["assigned_to"] == "Alex Smith"

    staff_page = client.get("/app/staff")
    assert staff_page.status_code == 200
    assert any(s["name"] == "Alex Smith" for s in db.list_staff("hawkeye-hvac"))


def test_employee_claims_and_progresses_booked_job(client):
    from app import db, services

    lead = complete_intake(client, name="Jamie Lee", issue="Furnace repair")
    biz = db.get_business("hawkeye-hvac")
    services.set_lead_status(biz, lead, "booked")
    assert db.get_lead(lead["id"])["work_status"] == "available"

    login(client, *ADMIN)
    token = csrf(client, "/app/staff")
    client.post("/app/staff", data={
        "csrf": token, "name": "Alex Smith", "email": "alex@acme.test",
        "phone": "515-555-0188", "role": "technician", "b": "hawkeye-hvac",
    }, follow_redirects=False)
    client.post("/app/staff", data={
        "csrf": token, "name": "Sam Jones", "email": "sam@acme.test",
        "role": "technician", "b": "hawkeye-hvac",
    }, follow_redirects=False)
    alex, sam = db.list_staff("hawkeye-hvac")
    invite = client.get(f"/invite/{alex['invite_token']}")
    assert invite.status_code == 200
    client.post(f"/invite/{alex['invite_token']}", data={"password": "alex-password-1", "name": "Alex"})
    assert client.get("/app/board").status_code == 200
    assert client.get("/app/lead/" + str(lead["id"])).status_code == 403
    assert client.get("/app/settings").status_code == 403

    board = client.get("/app/board")
    assert "Furnace repair" in board.text and "Claim this job" in board.text
    token = csrf(client, "/app/board")
    result = client.post(f"/app/jobs/{lead['id']}/claim", data={"csrf": token}, follow_redirects=False)
    assert result.status_code == 303 and result.headers["location"].startswith("/app/my-jobs")
    claimed = db.get_lead(lead["id"])
    assert claimed["assigned_staff_id"] == alex["id"] and claimed["work_status"] == "claimed"

    # A different employee cannot claim an already claimed job or change its status.
    other_lead = db.create_lead("hawkeye-hvac", "+15155550234", "sms")
    other_lead = db.update_lead(other_lead["id"], name="Taylor", issue="Water heater repair", status="new")
    services.set_lead_status(biz, other_lead, "booked")
    client.get("/logout")
    client.post(f"/invite/{sam['invite_token']}",
                data={"password": "sam-password-123", "name": "Sam"})
    client.get("/logout")
    login(client, "sam@acme.test", "sam-password-123")
    assert "Furnace repair" not in client.get("/app/board").text
    token = csrf(client, "/app/board")
    assert client.post(f"/app/jobs/{lead['id']}/claim", data={"csrf": token}).status_code == 409
    assert client.post(f"/app/jobs/{lead['id']}/status",
                       data={"csrf": token, "action": "start"}).status_code == 409

    # The assignee advances the job through the allowed progress states.
    client.get("/logout")
    login(client, "alex@acme.test", "alex-password-1")
    token = csrf(client, "/app/my-jobs")
    assert client.post(f"/app/jobs/{lead['id']}/status",
                       data={"csrf": token, "action": "start"}, follow_redirects=False).status_code == 303
    assert db.get_lead(lead["id"])["work_status"] == "in_progress"
    assert client.post(f"/app/jobs/{lead['id']}/status",
                       data={"csrf": token, "action": "block"}, follow_redirects=False).status_code == 303
    assert db.get_lead(lead["id"])["work_status"] == "blocked"
    assert client.post(f"/app/jobs/{lead['id']}/status",
                       data={"csrf": token, "action": "resume"}, follow_redirects=False).status_code == 303
    assert client.post(f"/app/jobs/{lead['id']}/status",
                       data={"csrf": token, "action": "complete"}, follow_redirects=False).status_code == 303
    completed = db.get_lead(lead["id"])
    assert completed["work_status"] == "completed" and completed["status"] == "done"
