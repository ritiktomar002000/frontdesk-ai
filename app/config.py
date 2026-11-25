"""Settings, read from environment variables (see .env.example)."""
import os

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

    def site(self):
        import json
        try:
            with open(self.site_config_file) as f:
                return json.load(f)
        except FileNotFoundError:
            return {"brand": "FrontDesk AI", "plans": []}


settings = Settings()
