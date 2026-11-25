"""Sending texts. In demo mode (or to fictional +1555 numbers) nothing leaves the server."""
import contextvars
import logging

from . import db
from .config import settings
from .phones import is_fictional

log = logging.getLogger("frontdesk.messaging")

# The /demo page sets this so demo actions never text a real phone, even on a live server.
force_demo = contextvars.ContextVar("force_demo", default=False)

_client = None


def _twilio():
    global _client
    if _client is None:
        from twilio.rest import Client
        _client = Client(settings.twilio_sid, settings.twilio_token)
    return _client


def _use_demo_channel(to):
    return (
        force_demo.get()
        or settings.demo_mode
        or is_fictional(to)
        or not (settings.twilio_sid and settings.twilio_token)
    )


def send_sms(business, to, body, lead_id=None):
    """Send a text from the business's number and log it. Returns the channel used."""
    from_number = business["twilio_number"]
    if to != business["owner_phone"] and db.is_opted_out(business["id"], to):
        db.add_message(business["id"], lead_id, "out", from_number, to, body, "skipped")
        log.info("Skipped text to opted-out %s", to)
        return "skipped"

    channel = "demo" if _use_demo_channel(to) else "twilio"
    if channel == "twilio":
        try:
            kwargs = dict(to=to, from_=from_number, body=body)
            if settings.twilio_messaging_service_sid:
                kwargs["messaging_service_sid"] = settings.twilio_messaging_service_sid
            _twilio().messages.create(**kwargs)
        except Exception:  # keep the webhook alive; the failure is logged and visible in the dashboard
            log.exception("Twilio send failed to %s", to)
            channel = "failed"
    else:
        log.info("[demo text] %s -> %s: %s", from_number, to, body)
    db.add_message(business["id"], lead_id, "out", from_number, to, body, channel)
    return channel


def notify_owner(business, body, lead_id=None):
    return send_sms(business, business["owner_phone"], body, lead_id=lead_id)
