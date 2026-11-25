from types import SimpleNamespace

from conftest import ADMIN, BIZ_NUMBER, CUSTOMER, OWNER, call, login, sms, texts_to


def test_customer_signup_request_is_held_for_admin_review(client):
    page = client.get("/register?plan=starter")
    assert page.status_code == 200 and "Starter - $197/month + $299 setup" in page.text

    r = client.post("/register", data={
        "name": "Pat Owner", "business_name": "Pat's Plumbing", "trade": "Plumbing",
        "service_area": "Des Moines", "phone": "515-555-0101", "email": "PAT@example.test",
        "plan": "starter", "consent": "1",
    }, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/register?submitted=1"
    assert "no account or phone number is activated" in client.get(r.headers["location"]).text

    from app import db
    request = db.list_demo_requests()[0]
    assert request["email"] == "pat@example.test" and request["phone"] == "+15155550101"
    assert "Customer signup request" in request["message"] and "Starter ($197/mo + $299 setup)" in request["message"]
    assert db.get_user_by_email("pat@example.test") is None
    assert db.get_business("pats-plumbing") is None


def test_signup_request_rejects_missing_consent_and_unknown_plan(client):
    form = {
        "name": "Pat Owner", "business_name": "Pat's Plumbing", "trade": "Plumbing",
        "phone": "515-555-0101", "email": "pat@example.test", "plan": "starter",
    }
    assert client.post("/register", data=form).status_code == 400
    form.update(consent="1", plan="not-a-plan")
    assert client.post("/register", data=form).status_code == 400


def test_signup_honeypot_discards_submission(client):
    r = client.post("/register", data={"website": "filled by bot"}, follow_redirects=False)
    assert r.status_code == 303
    from app import db
    assert db.list_demo_requests() == []


def test_incoming_call_rings_owner_with_screening(client):
    r = client.post("/twilio/voice", data={"To": BIZ_NUMBER, "From": CUSTOMER, "CallSid": "CA1"})
    assert r.status_code == 200
    assert "<Dial" in r.text and OWNER in r.text
    assert 'timeout="18"' in r.text and "/twilio/voice/screen" in r.text


def test_missed_call_texts_customer_and_owner(client):
    r = call(client, status="no-answer")
    assert "<Record" in r.text
    assert "Sorry we missed your call" in texts_to(CUSTOMER)[0]
    assert "Missed call" in texts_to(OWNER)[0]


def test_answered_and_accepted_call_sends_nothing(client):
    client.post("/twilio/voice", data={"To": BIZ_NUMBER, "From": CUSTOMER, "CallSid": "CA2"})
    client.post("/twilio/voice/screen-result?parent=CA2", data={"Digits": "1"})
    r = client.post("/twilio/voice/after-dial",
                    data={"To": BIZ_NUMBER, "From": CUSTOMER, "CallSid": "CA2", "DialCallStatus": "completed"})
    assert "<Hangup" in r.text
    assert texts_to(CUSTOMER) == []


def test_owner_voicemail_pickup_still_counts_as_missed(client):
    # "completed" but nobody pressed 1 => the owner's voicemail answered.
    call(client, sid="CA3", status="completed")
    assert texts_to(CUSTOMER), "customer should still get the text-back"


def test_full_intake_conversation_notifies_owner(client):
    call(client)
    sms(client, "My furnace is not heating at all")
    sms(client, "Sarah Jones")
    sms(client, "123 Main St, Ankeny")
    sms(client, "Tomorrow morning")
    from app import db
    lead = db.list_leads("hawkeye-hvac")[0]
    assert lead["status"] == "new"
    assert lead["name"] == "Sarah Jones" and "Ankeny" in lead["address"]
    assert lead["urgency"] == "urgent"
    summary = texts_to(OWNER)[-1]
    assert "Sarah Jones" in summary and "123 Main St" in summary and "URGENT" in summary
    assert "sent your request" in texts_to(CUSTOMER)[-1]


def test_gas_smell_gets_safety_warning(client):
    sms(client, "I smell gas near my furnace")
    assert "911" in texts_to(CUSTOMER)[-1]
    from app import db
    assert db.list_leads("hawkeye-hvac")[0]["urgency"] == "emergency"


def test_owner_done_sends_review_request(client):
    sms(client, "AC not cooling")
    sms(client, "Tom")
    sms(client, "5 Oak Ave, Clive")
    sms(client, "Friday")
    from app import db
    lead_id = db.list_leads("hawkeye-hvac")[0]["id"]
    sms(client, f"DONE {lead_id}", sender=OWNER)
    assert "g.page" in texts_to(CUSTOMER)[-1]
    assert db.get_lead(lead_id)["status"] == "done"
    # Customer feedback after the review request is relayed to the owner.
    sms(client, "The tech left a mess")
    assert "Feedback from Tom" in texts_to(OWNER)[-1]


def test_owner_leads_command(client):
    sms(client, "Water heater leaking")
    sms(client, "LEADS", sender=OWNER)
    assert "Open requests" in texts_to(OWNER)[-1]


def test_stop_blocks_future_texts(client):
    sms(client, "STOP")
    call(client, sid="CA9")
    from app import db
    with db.connect() as c:
        channels = [r[0] for r in c.execute("SELECT channel FROM messages WHERE to_number=?", (CUSTOMER,))]
    assert channels and all(ch == "skipped" for ch in channels)


def test_daily_summary_requires_secret(client):
    assert client.post("/tasks/daily-summary?key=wrong").status_code == 403
    r = client.post("/tasks/daily-summary?key=cronkey&force=true")
    assert r.json()["sent"] == ["hawkeye-hvac"]
    assert "Missed calls caught" in texts_to(OWNER)[-1]


def test_admin_pages_need_login(client):
    r = client.get("/admin", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login")
    login(client, *ADMIN)
    assert client.get("/admin").status_code == 200
    assert client.get("/demo").status_code == 200


def test_demo_endpoints(client):
    login(client, *ADMIN)
    s = client.post("/demo/api/missed-call", data={"business": "hawkeye-hvac"}).json()
    assert s["customer"] and s["owner"]
    s = client.post("/demo/api/sms", data={"business": "hawkeye-hvac", "body": "No AC"}).json()
    assert s["lead"]["issue"] == "No AC"
    s = client.post("/demo/api/reset", data={"business": "hawkeye-hvac"}).json()
    assert s["customer"] == [] and s["owner"] == [] and s["lead"] is None


def test_claude_path_uses_tool_output(client, monkeypatch):
    from app import ai, config
    config.settings.demo_mode = False
    config.settings.anthropic_key = "sk-test"

    class FakeMessages:
        def create(self, **kw):
            assert kw["tool_choice"]["name"] == "respond_to_customer"
            assert kw["messages"][0]["role"] == "user"
            block = SimpleNamespace(type="tool_use", input={
                "reply": "Thanks Ana! Mike will call you shortly.", "name": "Ana Ruiz",
                "issue": "No heat", "address": "9 Elm St, Urbandale", "preferred_time": "ASAP",
                "urgency": "urgent"})
            return SimpleNamespace(content=[block])

    monkeypatch.setattr(ai, "_claude", lambda: SimpleNamespace(messages=FakeMessages()))
    call(client)
    sms(client, "Hi it's Ana at 9 Elm St Urbandale, no heat, need someone asap")
    from app import db
    lead = db.list_leads("hawkeye-hvac")[0]
    assert lead["status"] == "new" and lead["name"] == "Ana Ruiz"
    assert "Ana Ruiz" in texts_to(OWNER)[-1]
    config.settings.anthropic_key = ""
    config.settings.demo_mode = True


def test_missed_only_mode_skips_ringing_owner(client):
    from app import db
    with db.connect() as c:
        c.execute("UPDATE businesses SET forward_mode='missed_only'")
    r = client.post("/twilio/voice", data={"To": BIZ_NUMBER, "From": CUSTOMER, "CallSid": "CA7"})
    assert "<Dial" not in r.text and "<Record" in r.text
    assert "Sorry we missed your call" in texts_to(CUSTOMER)[0]
