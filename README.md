# FrontDesk AI

Missed-call text-back, an AI text receptionist, and follow-up automation for local businesses. One server runs your whole agency: a sales website, your admin area, and a mobile app for each client's owner.

## What's inside

| Part | URL | Who uses it |
|---|---|---|
| Sales website with ROI calculator and "book a demo" form | `/` | Business owners you're pitching |
| Signup request with admin review | `/register` | New customers requesting a plan |
| Admin: clients, onboarding, billing, demo requests | `/admin` | You |
| Live sales demo (two phones side by side, nothing really sent) | `/demo` | You, in meetings |
| Owner app: requests, texting, booking, results, settings | `/app` | Each client (add to home screen) |

**For each client, automatically:**
- Missed call → instant text-back → AI collects problem, name, address, and time → the owner gets one text with everything
- Gas, smoke, or CO mentions always get a "leave and call 911" reply, plus an urgent flag for the owner
- Estimate follow-ups after 2, 5, and 10 days (they stop as soon as the customer replies)
- Booking confirmation, a day-before reminder, and an "On my way" text with ETA
- Google review request when a job is marked done, sent to every customer (Google policy-safe)
- Optional maintenance reminder 6 or 12 months later
- Evening summary text; results page showing jobs won and estimated value
- With Twilio, OpenAI, and Anthropic configured in live mode, callers can opt in to call recording; each recording is transcribed, recapped, and turned into editable work tasks with deadlines, assignees, and progress
- Automated texts only go out between 8am and 8pm local time
- The owner can run everything by text: `LEADS`, `QUOTED 12 4500`, `BOOKED 12`, `DONE 12`, `LOST 12`, `SUMMARY`
- Industry playbooks tailor intake and routing for home services, auto repair, repair shops, restaurants, and custom businesses

## Business playbooks and onboarding

When creating a client, select the closest business template. The owner can change it later under **Settings → Business playbook**. Templates provide ordered intake questions, workflow guidance, escalation rules, and industry-specific team progress labels; owners can edit those and add required fields using `field_key|Question to ask` lines. Additional answers are saved on the request and included in the owner alert.

Use the onboarding checklist to review the business's service and safety rules, add only approved facts and policies to the FAQ, and practice normal, urgent, and unclear customer requests with the owner and staff before forwarding live calls. The receptionist does not invent prices, diagnose vehicles or equipment, or confirm availability. Restaurant playbooks support inquiries and reservation requests but do not integrate with POS or order systems.

The underlying request and job-progress transitions stay consistent across templates for predictable team tracking, while displayed job-status labels can be customized. Playbook steps guide customer intake and routing; they do not yet define a different operational transition machine for each business.

## Run locally

### Windows PowerShell

From the workspace folder, enter the project directory and create a local environment:

```powershell
Set-Location .\frontdesk-ai
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
$env:ADMIN_EMAIL = Read-Host "Your admin email"
$securePassword = Read-Host "Create a unique admin password (at least 12 characters)" -AsSecureString
$env:ADMIN_PASSWORD = (New-Object System.Net.NetworkCredential("", $securePassword)).Password
$env:SECRET_KEY = (& .\.venv\Scripts\python.exe -c "import secrets; print(secrets.token_urlsafe(48))")
.\.venv\Scripts\python.exe -m uvicorn app.main:app --reload
```

Keep the server running in that terminal and open http://localhost:8000. Start the app through Uvicorn as shown; do not run `app\main.py` directly.

### macOS / Linux

```bash
pip install -r requirements.txt
read -r -p "Your admin email: " ADMIN_EMAIL
export ADMIN_EMAIL
read -r -s -p "Create a unique admin password (at least 12 characters): " ADMIN_PASSWORD
printf '\n'
export ADMIN_PASSWORD
export SECRET_KEY="$(python -c 'import secrets; print(secrets.token_urlsafe(48))')"
uvicorn app.main:app --reload
```

Log in at `/login`, then try `/demo`. Run the tests with `pytest -q` (or `.\.venv\Scripts\python.exe -m pytest -q` in the Windows environment above).

## Adding a client (about 2 minutes, from your phone)

1. **Admin → + New client.** Enter the business, the owner's email and cell, and a plan. In live mode with Twilio configured, the app can buy and configure a local 515 number.
2. **Forward unanswered calls** from the owner's cell to that number (the carrier's "conditional call forwarding"). Test it on the spot.
3. **Text the owner their invite.** They set a password, then add the app to their home screen.
4. **Create a payment link** (if Stripe is on) and text it to them.

## Going live (one-time)

1. **Twilio**
   - Create an account and upgrade it from trial.
   - Register for **A2P 10DLC**: Messaging → Regulatory Compliance. Register your brand and a "Customer care" campaign that honestly describes texting people who called the business. Approval takes days to a few weeks, so start now; until it's approved, texts to US numbers get blocked.
   - Create a **Messaging Service** linked to the campaign and copy its `MG...` SID.
2. **Anthropic:** create an API key at console.anthropic.com and add a few dollars of credit.
3. **Stripe (optional):** create one Product per plan, each with a monthly recurring Price and a one-time setup Price. Put the price IDs in `site_config.json`. Add a webhook endpoint `https://YOUR-URL/stripe/webhook` for these events: `checkout.session.completed`, `customer.subscription.*`, `invoice.payment_failed`.
4. **Render:** for production, use a paid instance with persistent storage for the database. Configure the environment variables listed in `.env.example`; only set `DEMO_MODE=false` after Twilio credentials, approved A2P messaging, HTTPS `PUBLIC_BASE_URL`, admin credentials, and webhook settings are ready. Test inbound and outbound messaging with numbers you control first.

## Free Render demo

The included `render.yaml` deploys a free, demo-only service. Keep `DEMO_MODE=true`; provider integrations are not configured. Free services sleep when idle and have an ephemeral filesystem, so the SQLite database and all demo-created accounts and data can be erased on sleep, restart, or redeploy. Cold starts can take about a minute. This setup is for temporary testing, not real business data or production use.

## Customize

- `site_config.json`: brand name, tagline, city, contract terms, plans and prices, Stripe price IDs.
- `businesses.json`: the fictional demo business shown on `/demo` (uses fake 555 numbers).

## Notes

- Startup rejects weak or missing admin credentials and session secrets. When `DEMO_MODE=false`, it also requires an HTTPS `PUBLIC_BASE_URL` and Twilio credentials; Stripe secret and webhook keys must be configured together.
- Demo mode disables outbound calls/texts, Anthropic API calls, Stripe checkout, and number purchases, even if provider keys are present.
- Call recaps require `OPENAI_API_KEY` and `ANTHROPIC_API_KEY` in live mode. Callers hear a recording notice and must press 1 to agree; calls continue normally without recording if they decline. Recordings remain in Twilio for in-app playback, while transcripts, recaps, and editable task lists are stored in the app. Follow applicable recording-consent laws and your providers' data-retention policies.
- Twilio webhooks are signature-checked when `DEMO_MODE=false`. Make sure `PUBLIC_BASE_URL` exactly matches your URL.
- Maintenance reminders count as marketing texts, so only turn them on for customers who've done business with the client. Every one includes "Reply STOP to opt out."
- Signup requests from `/register` appear in the admin website-requests list. Review them and create approved clients from Admin; requests do not charge customers or purchase a phone number.
- Avoid medical and dental clients until every vendor that touches patient data has signed a HIPAA BAA.
- SQLite on a persistent disk comfortably handles dozens of clients. Move to Postgres when you need multiple servers.
