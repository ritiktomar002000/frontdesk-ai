"""The text-message receptionist.

Uses Claude when ANTHROPIC_API_KEY is set; otherwise a simple scripted flow so the
product still works (and demos) with no AI account.
"""
import json
import logging
import re

from .config import settings

log = logging.getLogger("frontdesk.ai")

REQUIRED_FIELDS = ["issue", "name", "address", "preferred_time"]

SAFETY_PATTERNS = re.compile(
    r"\b(smell(s|ing)? (of )?gas|gas smell|gas leak|carbon monoxide|co alarm|co detector|"
    r"sparks?|sparking|smoke|smoking|on fire|burning smell)\b",
    re.I,
)
SAFETY_REPLY = (
    "Safety first: if you smell gas, see smoke or sparks, or your carbon monoxide alarm is going off, "
    "leave the home now and call 911 (or your gas utility) from outside. "
)

URGENT_PATTERNS = re.compile(
    r"\b(no heat|not heating|furnace (is )?(out|dead|not working)|no (hot )?water|flood(ing|ed)?|"
    r"burst|leak(ing)?|no (ac|a/c|air)|emergency|asap|urgent|right now|today)\b",
    re.I,
)

QUESTIONS = {
    "issue": "What's going on, and what can we help you with?",
    "name": "Got it. Can I get your name?",
    "address": "Thanks{name}! What's the address where you need service?",
    "preferred_time": "What day and time works best for a visit?",
}


def needs_safety_warning(text):
    return bool(SAFETY_PATTERNS.search(text or ""))


def guess_urgency(text):
    if needs_safety_warning(text):
        return "emergency"
    if URGENT_PATTERNS.search(text or ""):
        return "urgent"
    return ""


def missing_fields(lead):
    return [f for f in REQUIRED_FIELDS if not (lead.get(f) or "").strip()]


def completion_message(business, lead):
    first = (lead.get("name") or "").split(" ")[0]
    urgent = lead.get("urgency") in ("urgent", "emergency")
    msg = f"Thanks{', ' + first if first else ''}! I've sent your request to {business.get('owner_name') or 'our team'}"
    msg += " and flagged it as urgent." if urgent else "."
    msg += " They'll call you back shortly to confirm a time."
    return msg


# ---------------------------------------------------------------- scripted fallback
def scripted_turn(business, lead, incoming):
    """Fill the first missing field with the customer's message, then ask for the next one."""
    fields = {}
    text = (incoming or "").strip()
    missing = missing_fields(lead)
    if missing and text:
        target = missing[0]
        if target == "issue" and len(text) < 3:
            target = None
        if target:
            fields[target] = text[:300]
    urgency = guess_urgency(text)
    if urgency and lead.get("urgency") != "emergency":
        fields["urgency"] = urgency

    merged = {**lead, **fields}
    still_missing = missing_fields(merged)
    if not still_missing:
        return {"reply": completion_message(business, merged), "fields": fields, "complete": True}

    nxt = still_missing[0]
    first = (merged.get("name") or "").split(" ")[0]
    question = QUESTIONS[nxt].format(name=f", {first}" if first else "")
    if nxt == "name" and merged.get("urgency") in ("urgent", "emergency"):
        question = "Sorry to hear that, we'll get you taken care of fast. " + question
    return {"reply": question, "fields": fields, "complete": False}


# ---------------------------------------------------------------- Claude
TOOL = {
    "name": "respond_to_customer",
    "description": "Send the next text message to the customer and record any details learned so far.",
    "input_schema": {
        "type": "object",
        "properties": {
            "reply": {"type": "string", "description": "The text message to send. 1-3 short sentences, friendly, plain text."},
            "name": {"type": "string", "description": "Customer's name if known, else empty."},
            "issue": {"type": "string", "description": "Short description of the problem / service needed, else empty."},
            "address": {"type": "string", "description": "Service address (street + city) if given, else empty."},
            "preferred_time": {"type": "string", "description": "When they'd like service, in their words, else empty."},
            "urgency": {"type": "string", "enum": ["", "flexible", "soon", "urgent", "emergency"]},
        },
        "required": ["reply", "name", "issue", "address", "preferred_time", "urgency"],
    },
}


def _faq_text(business):
    faq = business.get("faq") or ""
    try:
        items = json.loads(faq)
        if isinstance(items, list):
            return "\n".join(f"- {i}" for i in items)
    except (ValueError, TypeError):
        pass
    return faq


def system_prompt(business, lead):
    known = {f: lead.get(f) or "" for f in REQUIRED_FIELDS + ["urgency"]}
    return f"""You are the text-message receptionist for {business['name']}, a {business.get('trade') or 'local service'} business.
The owner is {business.get('owner_name') or 'the owner'}. They're usually out on jobs, so you handle texts and pass complete requests to them.

Business info:
- Service area: {business.get('service_area') or 'not specified'}
- Hours: {business.get('hours') or 'not specified'}
- FAQ (the ONLY prices or policies you may state):
{_faq_text(business) or '- (none)'}

Your job: collect, one question at a time, the customer's problem (issue), name, service address, and preferred day/time.
Details collected so far: {json.dumps(known)}

Rules:
- Texts are short: 1-3 sentences, no lists, no emojis, no markdown.
- Ask for only ONE missing detail per message. Don't re-ask for details you already have.
- Answer quick questions using the business info above. If you don't know, say {business.get('owner_name') or 'the owner'} will answer when they call.
- Never invent prices, availability, arrival times or promises. Never say a time is confirmed; the owner confirms.
- If they mention gas smell, smoke, sparks or a carbon monoxide alarm, tell them to leave the home and call 911 or their gas utility from outside, set urgency to "emergency", and still collect their details.
- If they're outside the service area, politely say so and that the owner will follow up.
- When every detail is collected, thank them and say the owner will call shortly to confirm.
Always reply by calling the respond_to_customer tool."""


def _to_claude_messages(history):
    """Turn our message log into alternating user/assistant turns."""
    turns = []
    for m in history:
        role = "user" if m["direction"] == "in" else "assistant"
        if turns and turns[-1]["role"] == role:
            turns[-1]["content"] += "\n" + m["body"]
        else:
            turns.append({"role": role, "content": m["body"]})
    if not turns or turns[0]["role"] != "user":
        turns.insert(0, {"role": "user", "content": "(The customer called the business, the call was missed, and an automatic text was sent.)"})
    if turns[-1]["role"] != "user":
        turns.append({"role": "user", "content": "(no new message)"})
    return turns


_anthropic_client = None


def enabled():
    return bool(settings.anthropic_key and not settings.demo_mode)


def _claude():
    global _anthropic_client
    if _anthropic_client is None:
        import anthropic
        _anthropic_client = anthropic.Anthropic(api_key=settings.anthropic_key)
    return _anthropic_client


def claude_turn(business, lead, history):
    resp = _claude().messages.create(
        model=settings.anthropic_model,
        max_tokens=400,
        system=system_prompt(business, lead),
        tools=[TOOL],
        tool_choice={"type": "tool", "name": TOOL["name"]},
        messages=_to_claude_messages(history),
    )
    block = next(b for b in resp.content if getattr(b, "type", "") == "tool_use")
    data = dict(block.input)
    fields = {k: str(data.get(k) or "").strip() for k in REQUIRED_FIELDS + ["urgency"]}
    fields = {k: v for k, v in fields.items() if v}
    merged = {**lead, **fields}
    complete = not missing_fields(merged)
    reply = (data.get("reply") or "").strip()
    if complete and not reply:
        reply = completion_message(business, merged)
    return {"reply": reply, "fields": fields, "complete": complete}


# ---------------------------------------------------------------- entry point
def receptionist_turn(business, lead, history, incoming):
    """Return {'reply', 'fields', 'complete'} for the latest customer text."""
    result = None
    if enabled():
        try:
            result = claude_turn(business, lead, history)
        except Exception:
            log.exception("Claude call failed; using scripted fallback")
    if result is None or not result.get("reply"):
        result = scripted_turn(business, lead, incoming)

    # Hard safety rule that doesn't depend on the AI.
    if needs_safety_warning(incoming):
        result["fields"]["urgency"] = "emergency"
        if "911" not in result["reply"]:
            result["reply"] = SAFETY_REPLY + result["reply"]
    return result
