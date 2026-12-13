from conftest import ADMIN, BIZ_NUMBER, CUSTOMER, csrf, login


def enable_call_recaps():
    from app import config

    config.settings.demo_mode = False
    config.settings.twilio_sid = "AC" + "1" * 32
    config.settings.twilio_token = "test-twilio-token"
    config.settings.validate_twilio = False
    config.settings.openai_key = "test-openai-key"
    config.settings.anthropic_key = "test-anthropic-key"


def test_call_recording_requires_explicit_caller_consent(client):
    enable_call_recaps()
    incoming = client.post("/twilio/voice", data={"To": BIZ_NUMBER, "From": CUSTOMER, "CallSid": "CA1"})
    assert "<Gather" in incoming.text
    assert "Press 1 to agree" in incoming.text

    declined = client.post(
        "/twilio/voice/consent?parent=CA1",
        data={"To": BIZ_NUMBER, "From": CUSTOMER, "Digits": "2"},
    )
    assert "<Dial" in declined.text
    assert "record=" not in declined.text

    from app import db

    assert db.conversation_for_call("CA1") is None
    assert db.get_call("CA1")["recording_consent"] == 0


def test_consented_call_is_transcribed_and_creates_vendor_tasks(client, monkeypatch):
    enable_call_recaps()
    from app import ai, db, services

    monkeypatch.setattr(services, "transcribe_call_recording", lambda _: "Replace the leaking valve by Friday.")

    def fake_recap(transcript, business, reference_time):
        assert transcript == "Replace the leaking valve by Friday."
        assert business["name"] and reference_time
        return {
            "summary": "Customer needs a leaking valve replaced by Friday.",
            "customer_name": "Jamie Customer",
            "requested_work": "Replace the leaking valve",
            "service_address": "10 Main Street",
            "preferred_time": "By Friday",
            "tasks": [{
                "title": "Replace leaking valve",
                "description": "Bring a compatible replacement valve.",
                "due_date": "2026-11-27",
                "assigned_to": "Jordan",
            }],
        }

    monkeypatch.setattr(ai, "conversation_recap", fake_recap)

    client.post("/twilio/voice", data={"To": BIZ_NUMBER, "From": CUSTOMER, "CallSid": "CA2"})
    connected = client.post(
        "/twilio/voice/consent?parent=CA2",
        data={"To": BIZ_NUMBER, "From": CUSTOMER, "Digits": "1"},
    )
    assert 'record="record-from-answer-dual"' in connected.text
    assert "recordingStatusCallback=" in connected.text

    conversation = db.conversation_for_call("CA2")
    assert conversation and conversation["status"] == "recording"
    call = db.get_call("CA2")
    assert call["recording_consent"] == 1
    assert db.get_lead(conversation["lead_id"])["source"] == "call"

    client.post("/twilio/voice/screen-result?parent=CA2", data={"Digits": "1"})
    client.post(
        "/twilio/voice/after-dial",
        data={"To": BIZ_NUMBER, "From": CUSTOMER, "CallSid": "CA2", "DialCallStatus": "completed"},
    )
    recording_sid = "RE" + "a" * 32
    completed = client.post(
        "/twilio/voice/recording?parent=CA2",
        data={"RecordingSid": recording_sid, "RecordingStatus": "completed", "RecordingDuration": "42"},
    )
    assert completed.status_code == 200

    conversation = db.conversation_for_call("CA2")
    assert conversation["status"] == "completed"
    assert "leaking valve" in conversation["summary"]
    task = db.list_tasks(conversation["business_id"], conversation["lead_id"])[0]
    assert task["title"] == "Replace leaking valve"
    assert task["due_date"] == "2026-11-27"
    assert task["assigned_to"] == "Jordan"
    assert task["status"] == "todo"
    lead = db.get_lead(conversation["lead_id"])
    assert lead["name"] == "Jamie Customer"
    assert lead["issue"] == "Replace the leaking valve"
    assert lead["address"] == "10 Main Street"

    login(client, *ADMIN)
    tasks_page = client.get("/app/tasks?b=" + conversation["business_id"])
    assert tasks_page.status_code == 200
    assert "Replace leaking valve" in tasks_page.text
    assert "Jordan" in tasks_page.text


def test_recorded_call_without_vendor_acceptance_falls_back_to_missed_call(client, monkeypatch):
    enable_call_recaps()
    from app import db, services

    deleted = []
    monkeypatch.setattr(services, "delete_call_recording", lambda recording_sid: deleted.append(recording_sid))
    client.post("/twilio/voice", data={"To": BIZ_NUMBER, "From": CUSTOMER, "CallSid": "CA3"})
    client.post(
        "/twilio/voice/consent?parent=CA3",
        data={"To": BIZ_NUMBER, "From": CUSTOMER, "Digits": "1"},
    )
    missed = client.post(
        "/twilio/voice/after-dial",
        data={"To": BIZ_NUMBER, "From": CUSTOMER, "CallSid": "CA3", "DialCallStatus": "completed"},
    )
    assert "<Record" in missed.text
    assert "Sorry we missed your call" in db.phone_messages("hawkeye-hvac", CUSTOMER)[-1]["body"]
    assert db.conversation_for_call("CA3")["status"] == "skipped"

    client.post(
        "/twilio/voice/recording?parent=CA3",
        data={"RecordingSid": "RE" + "b" * 32, "RecordingStatus": "completed", "RecordingDuration": "20"},
    )
    assert db.conversation_for_call("CA3")["status"] == "skipped"
    assert deleted == ["RE" + "b" * 32]


def test_failed_transcription_can_be_retried(client, monkeypatch):
    enable_call_recaps()
    from app import ai, db, services

    attempts = []

    def transcribe(_recording_sid):
        attempts.append(True)
        if len(attempts) == 1:
            raise RuntimeError("Transcription service unavailable.")
        return "Replace the leaking valve."

    monkeypatch.setattr(services, "transcribe_call_recording", transcribe)
    monkeypatch.setattr(ai, "conversation_recap", lambda transcript, business, reference_time: {
        "summary": "Replace the leaking valve.",
        "customer_name": "",
        "requested_work": "Replace the leaking valve",
        "service_address": "",
        "preferred_time": "",
        "tasks": [],
    })
    client.post("/twilio/voice", data={"To": BIZ_NUMBER, "From": CUSTOMER, "CallSid": "CA4"})
    client.post(
        "/twilio/voice/consent?parent=CA4",
        data={"To": BIZ_NUMBER, "From": CUSTOMER, "Digits": "1"},
    )
    client.post("/twilio/voice/screen-result?parent=CA4", data={"Digits": "1"})
    client.post(
        "/twilio/voice/after-dial",
        data={"To": BIZ_NUMBER, "From": CUSTOMER, "CallSid": "CA4", "DialCallStatus": "completed"},
    )
    client.post(
        "/twilio/voice/recording?parent=CA4",
        data={"RecordingSid": "RE" + "c" * 32, "RecordingStatus": "completed", "RecordingDuration": "20"},
    )
    conversation = db.conversation_for_call("CA4")
    assert conversation["status"] == "failed"
    assert "Transcription service unavailable" in conversation["error"]

    login(client, *ADMIN)
    response = client.post(
        f"/app/conversation/{conversation['id']}/retry",
        data={"csrf": csrf(client, f"/app/lead/{conversation['lead_id']}")},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert db.conversation_for_call("CA4")["status"] == "completed"
    assert len(attempts) == 2


def test_vendor_can_update_task_progress_and_assignment(client):
    from app import db

    lead = db.create_lead("hawkeye-hvac", CUSTOMER, "sms")
    task = db.create_task("hawkeye-hvac", lead["id"], "Inspect the furnace")
    login(client, *ADMIN)
    response = client.post(
        f"/app/tasks/{task['id']}",
        data={
            "csrf": csrf(client, f"/app/lead/{lead['id']}"),
            "title": "Inspect the furnace",
            "description": "Check the heat exchanger.",
            "due_date": "2026-12-01",
            "assigned_to": "Alex",
            "status": "in_progress",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    updated = db.get_task(task["id"])
    assert updated["status"] == "in_progress"
    assert updated["assigned_to"] == "Alex"
    assert updated["due_date"] == "2026-12-01"


def test_vendor_cannot_update_another_business_task(client):
    from app import auth, db

    db.create_business({
        "id": "other-business", "name": "Other Business",
        "twilio_number": "+15555550200", "owner_phone": "+15555550299",
    })
    other_lead = db.create_lead("other-business", "+15555550298", "sms")
    task = db.create_task("other-business", other_lead["id"], "Private work")
    own_lead = db.create_lead("hawkeye-hvac", CUSTOMER, "sms")
    db.create_user(
        "owner@test.dev", "owner", password_hash=auth.hash_password("Owner-password-91"),
        business_id="hawkeye-hvac",
    )
    login(client, "owner@test.dev", "Owner-password-91")
    response = client.post(
        f"/app/tasks/{task['id']}",
        data={
            "csrf": csrf(client, f"/app/lead/{own_lead['id']}"),
            "title": "Private work",
            "status": "done",
        },
    )
    assert response.status_code == 404
