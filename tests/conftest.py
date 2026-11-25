import importlib
import os
import re
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

BIZ_NUMBER = "+15555550100"
OWNER = "+15555550199"
CUSTOMER = "+15555550123"
ADMIN = ("admin@test.dev", "Test-passphrase-91")


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.chdir(ROOT)
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "test.db"))
    monkeypatch.setenv("BUSINESSES_FILE", os.path.join(ROOT, "businesses.json"))
    monkeypatch.setenv("DEMO_MODE", "true")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    monkeypatch.setenv("ADMIN_EMAIL", ADMIN[0])
    monkeypatch.setenv("ADMIN_PASSWORD", ADMIN[1])
    monkeypatch.setenv("SECRET_KEY", "test-session-secret-key-long-enough")
    monkeypatch.setenv("CRON_SECRET", "cronkey")
    monkeypatch.setenv("ENABLE_SCHEDULER", "false")
    monkeypatch.setenv("STRIPE_SECRET_KEY", "")
    from app import config
    config.settings.reload()
    from app import main
    importlib.reload(main)
    from fastapi.testclient import TestClient
    with TestClient(main.app) as c:
        yield c


def login(client, email, password):
    r = client.post("/login", data={"email": email, "password": password}, follow_redirects=False)
    assert r.status_code == 303 and "error" not in r.headers["location"], r.headers.get("location")
    return r


def csrf(client, path):
    html = client.get(path).text
    m = re.search(r'name="csrf" value="([^"]+)"', html)
    assert m, f"no csrf token on {path}"
    return m.group(1)


def texts_to(phone):
    from app import db
    with db.connect() as c:
        return [r["body"] for r in c.execute(
            "SELECT body FROM messages WHERE to_number=? AND direction='out' ORDER BY id", (phone,))]


def call(client, sid="CA1", status="no-answer"):
    client.post("/twilio/voice", data={"To": BIZ_NUMBER, "From": CUSTOMER, "CallSid": sid})
    return client.post("/twilio/voice/after-dial",
                       data={"To": BIZ_NUMBER, "From": CUSTOMER, "CallSid": sid, "DialCallStatus": status})


def sms(client, body, sender=CUSTOMER, to=BIZ_NUMBER):
    return client.post("/twilio/sms", data={"To": to, "From": sender, "Body": body})


def complete_intake(client, name="Tom Smith", issue="AC not cooling"):
    sms(client, issue)
    sms(client, name)
    sms(client, "5 Oak Ave, Clive")
    sms(client, "Friday")
    from app import db
    return db.list_leads("hawkeye-hvac")[0]
