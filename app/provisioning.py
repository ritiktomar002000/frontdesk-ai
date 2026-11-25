"""Buy and wire up a Twilio number for a new client in one click."""
import logging
import random

from .config import settings
from .messaging import _twilio

log = logging.getLogger("frontdesk.provisioning")


def webhook_urls():
    base = settings.public_base_url or "https://YOUR-APP-URL"
    return {"voice": f"{base}/twilio/voice", "sms": f"{base}/twilio/sms"}


def can_buy_numbers():
    return bool(settings.twilio_sid and settings.twilio_token and not settings.demo_mode)


def buy_number(area_code="515"):
    """Buy a local number, point it at this server and add it to the A2P messaging service.

    In demo mode returns a fictional +1555 number instead of spending money.
    """
    if not can_buy_numbers():
        return f"+1555555{random.randint(1000, 9999)}"
    client = _twilio()
    available = client.available_phone_numbers("US").local.list(
        area_code=area_code, sms_enabled=True, voice_enabled=True, limit=1)
    if not available:
        raise ValueError(f"No numbers available in area code {area_code}. Try a nearby one.")
    urls = webhook_urls()
    bought = client.incoming_phone_numbers.create(
        phone_number=available[0].phone_number,
        voice_url=urls["voice"], voice_method="POST",
        sms_url=urls["sms"], sms_method="POST",
    )
    if settings.twilio_messaging_service_sid:
        try:
            client.messaging.v1.services(settings.twilio_messaging_service_sid).phone_numbers.create(
                phone_number_sid=bought.sid)
        except Exception:
            log.exception("Bought %s but could not add it to the messaging service", bought.phone_number)
    return bought.phone_number
