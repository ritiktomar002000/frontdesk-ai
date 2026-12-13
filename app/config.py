"""Settings, read from environment variables (see .env.example)."""
import os
import re
from urllib.parse import urlsplit

try:  # read a local .env file if present
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass


def _bool(value, default=False):
    if value is None or value == "":
        return default
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


class Settings:
    def __init__(self):
        self.reload()

    def reload(self):
        self.database_path = os.getenv("DATABASE_PATH", "data/frontdesk.db")
        self.businesses_file = os.getenv("BUSINESSES_FILE", "businesses.json")

        # DEMO_MODE=true: no real texts are sent; everything is logged to the database
        # so you can try the whole flow on the /demo page.
        self.demo_mode = _bool(os.getenv("DEMO_MODE"), True)

        self.twilio_sid = os.getenv("TWILIO_ACCOUNT_SID", "")
        self.twilio_token = os.getenv("TWILIO_AUTH_TOKEN", "")
        self.validate_twilio = _bool(os.getenv("VALIDATE_TWILIO_SIGNATURE"), not self.demo_mode)

        # Without an API key the receptionist falls back to a simple scripted flow.
        self.anthropic_key = os.getenv("ANTHROPIC_API_KEY", "")
        self.anthropic_model = os.getenv("ANTHROPIC_MODEL", "claude-sonnet-5-5")
        self.openai_key = os.getenv("OPENAI_API_KEY", "")
        self.openai_transcription_model = os.getenv("OPENAI_TRANSCRIPTION_MODEL", "whisper-1")

        # Your own login (the agency admin). Created/updated on startup.
        self.admin_email = os.getenv("ADMIN_EMAIL", "admin@example.com")
        self.admin_password = os.getenv("ADMIN_PASSWORD", "changeme")
        self.secret_key = os.getenv("SECRET_KEY", "dev-only-change-me")
        self.admin_notify_phone = os.getenv("ADMIN_NOTIFY_PHONE", "")  # texts you about new demo requests

        self.twilio_messaging_service_sid = os.getenv("TWILIO_MESSAGING_SERVICE_SID", "")  # your A2P campaign
        self.stripe_secret_key = os.getenv("STRIPE_SECRET_KEY", "")
        self.stripe_webhook_secret = os.getenv("STRIPE_WEBHOOK_SECRET", "")
        self.site_config_file = os.getenv("SITE_CONFIG_FILE", "site_config.json")

        # Automated (not reply) texts only go out between these local hours.
        self.send_window_start = int(os.getenv("SEND_WINDOW_START_HOUR", "8"))
        self.send_window_end = int(os.getenv("SEND_WINDOW_END_HOUR", "20"))
        self.cron_secret = os.getenv("CRON_SECRET", "")
        self.public_base_url = os.getenv("PUBLIC_BASE_URL", "").rstrip("/")
        self.enable_scheduler = _bool(os.getenv("ENABLE_SCHEDULER"), True)

    def call_recording_enabled(self):
        return bool(not self.demo_mode and self.twilio_sid and self.twilio_token
                    and self.openai_key and self.anthropic_key)

    def validate(self):
        problems = []
        if (not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", self.admin_email)
                or self.admin_email.lower() in {"admin@example.com", "you@example.com"}):
            problems.append("ADMIN_EMAIL must be a valid email address")
        password_lower = self.admin_password.lower()
        if (len(self.admin_password) < 12
                or password_lower in {"changeme", "password", "admin", "pick-one"}
                or password_lower.startswith(("replace-with-", "use-a-unique-password"))):
            problems.append("ADMIN_PASSWORD must be a unique password of at least 12 characters")
        if len(self.secret_key) < 32 or self.secret_key == "dev-only-change-me":
            problems.append("SECRET_KEY must be a random value of at least 32 characters")
        if bool(self.twilio_sid) != bool(self.twilio_token):
            problems.append("TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN must be configured together")
        if bool(self.stripe_secret_key) != bool(self.stripe_webhook_secret):
            problems.append("STRIPE_SECRET_KEY and STRIPE_WEBHOOK_SECRET must be configured together")

        if not self.demo_mode:
            parsed_url = urlsplit(self.public_base_url)
            if (parsed_url.scheme != "https" or not parsed_url.netloc or parsed_url.path not in ("", "/")
                    or parsed_url.query or parsed_url.fragment):
                problems.append("PUBLIC_BASE_URL must be an HTTPS origin without a path or query")
            if not self.twilio_sid or not self.twilio_token:
                problems.append("Twilio credentials are required when DEMO_MODE=false")
            if not self.validate_twilio:
                problems.append("VALIDATE_TWILIO_SIGNATURE must be enabled when DEMO_MODE=false")

        if problems:
            raise RuntimeError("Invalid application configuration: " + "; ".join(problems))

    def site(self):
        import json
        try:
            with open(self.site_config_file) as f:
                return json.load(f)
        except FileNotFoundError:
            return {"brand": "FrontDesk AI", "plans": []}


settings = Settings()
