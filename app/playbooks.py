"""Industry starting points and business-specific receptionist workflows."""
import json
import re


_TEMPLATES = {
    "home_services": {
        "label": "Home services",
        "status_labels": {
            "available": "Available", "claimed": "Claimed", "in_progress": "In progress",
            "blocked": "Blocked", "completed": "Complete",
        },
        "required_fields": ["issue", "name", "address", "preferred_time"],
        "intake_questions": [
            {"key": "issue", "question": "What can we help you with?"},
            {"key": "name", "question": "Can I get your name?"},
            {"key": "address", "question": "What's the service address?"},
            {"key": "preferred_time", "question": "What day and time works best?"},
        ],
        "workflow_steps": [
            "Check for immediate safety concerns and give the approved emergency guidance.",
            "Identify the service needed and collect the customer's name.",
            "Confirm the service address is in the business's service area.",
            "Collect the preferred visit time; the business confirms availability.",
            "Send the complete request to the owner for confirmation and assignment.",
        ],
        "routing_rules": "Escalate safety emergencies immediately. Flag urgent no-heat, active leak, or similar requests for the owner.",
    },
    "auto_repair": {
        "label": "Auto repair",
        "status_labels": {
            "available": "Ready to claim", "claimed": "Assigned", "in_progress": "Diagnosing / repairing",
            "blocked": "Waiting on customer or parts", "completed": "Ready for pickup",
        },
        "required_fields": ["issue", "name", "vehicle", "preferred_time"],
        "intake_questions": [
            {"key": "issue", "question": "What is happening with the vehicle?"},
            {"key": "name", "question": "Can I get your name?"},
            {"key": "vehicle", "question": "What is the vehicle year, make, and model?"},
            {"key": "preferred_time", "question": "When would you like to bring it in?"},
        ],
        "workflow_steps": [
            "Ask what the vehicle is doing and whether it is safe to drive; do not diagnose or promise a repair.",
            "Collect the customer's name and vehicle year, make, and model.",
            "Ask when they would like to bring the vehicle in.",
            "Route safety or breakdown concerns to shop staff; staff confirms appointment availability and next steps.",
        ],
        "routing_rules": "Never tell a customer an unsafe vehicle is safe to drive. Escalate breakdowns, collision damage, and safety concerns to shop staff.",
    },
    "repair_shop": {
        "label": "Repair shop",
        "status_labels": {
            "available": "Ready to claim", "claimed": "Accepted", "in_progress": "Repair underway",
            "blocked": "Waiting on parts or approval", "completed": "Ready for pickup",
        },
        "required_fields": ["issue", "name", "item", "preferred_time"],
        "intake_questions": [
            {"key": "issue", "question": "What needs to be repaired?"},
            {"key": "name", "question": "Can I get your name?"},
            {"key": "item", "question": "What is the item or equipment make and model, if known?"},
            {"key": "preferred_time", "question": "When can you bring it in, or when should we contact you?"},
        ],
        "workflow_steps": [
            "Identify the item, equipment, and reported problem without promising a diagnosis.",
            "Collect the customer's name and available make/model information.",
            "Ask about drop-off or contact timing.",
            "Route warranty, safety, and complex repair questions to shop staff.",
        ],
        "routing_rules": "Do not promise a repair price, warranty coverage, or completion time; shop staff must confirm these.",
    },
    "restaurant": {
        "label": "Restaurant",
        "status_labels": {
            "available": "Needs staff", "claimed": "Staff assigned", "in_progress": "Being handled",
            "blocked": "Awaiting confirmation", "completed": "Resolved",
        },
        "required_fields": ["issue", "name", "preferred_time", "party_size"],
        "intake_questions": [
            {"key": "issue", "question": "Are you asking about a reservation, catering, an event, or something else?"},
            {"key": "name", "question": "Can I get the name for the request?"},
            {"key": "preferred_time", "question": "What date and time are you interested in?"},
            {"key": "party_size", "question": "How many guests should we plan for?"},
        ],
        "workflow_steps": [
            "Identify whether the request is a reservation, catering, private event, or general question.",
            "Collect the customer's name, requested date/time, and party size.",
            "Use only the business's approved hours, menu, and policies when answering questions.",
            "Send the request to restaurant staff; staff confirms availability and any special arrangements.",
        ],
        "routing_rules": "Do not claim a reservation, order, or event is confirmed. Staff must verify availability. This playbook does not connect to POS or ordering systems.",
    },
    "general_repair": {
        "label": "General repair",
        "required_fields": ["issue", "name", "item", "preferred_time"],
        "intake_questions": [
            {"key": "issue", "question": "What needs attention?"},
            {"key": "name", "question": "Can I get your name?"},
            {"key": "item", "question": "What item, equipment, or location is involved?"},
            {"key": "preferred_time", "question": "When should the team contact you or schedule the work?"},
        ],
        "workflow_steps": [
            "Identify the requested repair and any immediate safety concerns.",
            "Collect the customer's name and the item or location involved.",
            "Ask when the customer prefers service or a callback.",
            "Route diagnosis, pricing, and scheduling decisions to the responsible staff member.",
        ],
        "routing_rules": "Escalate safety concerns. Do not promise diagnosis, price, parts availability, or completion time.",
    },
    "custom": {
        "label": "Custom business",
        "status_labels": {
            "available": "Available", "claimed": "Claimed", "in_progress": "In progress",
            "blocked": "Blocked", "completed": "Complete",
        },
        "required_fields": ["issue", "name", "preferred_time"],
        "intake_questions": [
            {"key": "issue", "question": "How can we help you?"},
            {"key": "name", "question": "Can I get your name?"},
            {"key": "preferred_time", "question": "When should our team contact you?"},
        ],
        "workflow_steps": [
            "Understand the customer's request.",
            "Collect the information listed in this business's intake questions.",
            "Follow the business's routing rules and send the request to its team.",
        ],
        "routing_rules": "When information or approval is missing, tell the customer the team will follow up. Do not invent prices, availability, or commitments.",
    },
}

_CORE_FIELDS = {"issue", "name", "address", "preferred_time"}
_WORK_STATUSES = ("available", "claimed", "in_progress", "blocked", "completed")
_FIELD_KEY = re.compile(r"^[a-z][a-z0-9_]{0,39}$")


def template_options():
    return [{"id": key, "label": value["label"]} for key, value in _TEMPLATES.items()]


def infer_type(trade):
    value = (trade or "").lower()
    if any(word in value for word in ("hvac", "heating", "cooling", "plumb", "electric", "roof", "pest", "clean")):
        return "home_services"
    if any(word in value for word in ("auto", "automotive", "car", "vehicle")):
        return "auto_repair"
    if any(word in value for word in ("restaurant", "cafe", "café", "food", "catering")):
        return "restaurant"
    if "repair" in value or "appliance" in value:
        return "repair_shop"
    return "custom"


def default_playbook(business_type="custom"):
    selected = business_type if business_type in _TEMPLATES else "custom"
    return {"type": selected, **json.loads(json.dumps(_TEMPLATES[selected]))}


def get_playbook(business):
    business_type = business.get("business_type") or infer_type(business.get("trade"))
    if business_type == "custom" and infer_type(business.get("trade")) != "custom":
        business_type = infer_type(business.get("trade"))
    result = default_playbook(business_type)
    raw = business.get("playbook_json")
    if not raw:
        return result
    try:
        configured = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid saved playbook for business {business.get('id', '')}.") from exc
    if not isinstance(configured, dict):
        raise ValueError(f"Invalid saved playbook for business {business.get('id', '')}.")
    if isinstance(configured.get("intake_questions"), list):
        result["intake_questions"] = configured["intake_questions"]
    if isinstance(configured.get("workflow_steps"), list):
        result["workflow_steps"] = configured["workflow_steps"]
    if isinstance(configured.get("routing_rules"), str):
        result["routing_rules"] = configured["routing_rules"]
    if isinstance(configured.get("status_labels"), dict):
        for key in _WORK_STATUSES:
            label = configured["status_labels"].get(key)
            if isinstance(label, str) and label.strip():
                result["status_labels"][key] = label.strip()[:60]
    result["required_fields"] = list(dict.fromkeys(
        result["required_fields"] + [
            question["key"] for question in result["intake_questions"]
            if isinstance(question, dict) and question.get("required")
        ]
    ))
    return result


def parse_intake_questions(value, business_type):
    defaults = default_playbook(business_type)["intake_questions"]
    questions = {}
    for line in (value or "").splitlines():
        line = line.strip()
        if not line:
            continue
        key, separator, prompt = line.partition("|")
        key = key.strip().lower()
        prompt = prompt.strip()
        if not separator or not _FIELD_KEY.fullmatch(key) or not prompt:
            raise ValueError("Each intake question must use key|question format with a simple field key.")
        if key in questions:
            raise ValueError(f"Intake field '{key}' is listed more than once.")
        questions[key] = {"key": key, "question": prompt[:240], "required": True}

    template = default_playbook(business_type)
    for field in template["intake_questions"]:
        questions.setdefault(field["key"], {**field, "required": True})
    for field in questions.values():
        if field["key"] in _CORE_FIELDS:
            field["required"] = field["key"] in template["required_fields"]
    return list(questions.values())


def build_playbook(business_type, intake_text, workflow_text, routing_rules, status_text="", previous_type=""):
    if business_type not in _TEMPLATES:
        raise ValueError("Choose a supported business template.")
    if previous_type in _TEMPLATES and previous_type != business_type:
        old_fields = {field["key"] for field in default_playbook(previous_type)["intake_questions"]}
        new_fields = {field["key"] for field in default_playbook(business_type)["intake_questions"]}
        retained = []
        for line in (intake_text or "").splitlines():
            key = line.partition("|")[0].strip().lower()
            if key not in old_fields or key in new_fields:
                retained.append(line)
        intake_text = "\n".join(retained)
        old_labels = default_playbook(previous_type)["status_labels"]
        new_labels = default_playbook(business_type)["status_labels"]
        retained = []
        for line in (status_text or "").splitlines():
            key, separator, label = line.partition("|")
            key, label = key.strip(), label.strip()
            if not (separator and key in old_labels and old_labels[key] == label
                    and new_labels.get(key) != old_labels[key]):
                retained.append(line)
        status_text = "\n".join(retained)
    questions = parse_intake_questions(intake_text, business_type)
    required = default_playbook(business_type)["required_fields"]
    extra_required = [field["key"] for field in questions
                      if field.get("required") and field["key"] not in _CORE_FIELDS]
    status_labels = default_playbook(business_type)["status_labels"]
    for line in (status_text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        key, separator, label = line.partition("|")
        key, label = key.strip(), label.strip()
        if not separator or key not in _WORK_STATUSES or not label:
            raise ValueError("Each progress label must use a supported status_key|label format.")
        status_labels[key] = label[:60]
    return {
        "type": business_type,
        "intake_questions": questions,
        "required_fields": list(dict.fromkeys(required + extra_required)),
        "workflow_steps": [line.strip()[:240] for line in (workflow_text or "").splitlines() if line.strip()][:20],
        "routing_rules": (routing_rules or "").strip()[:2000],
        "status_labels": status_labels,
    }


def editor_values(business):
    playbook = get_playbook(business)
    intake = "\n".join(
        f"{field['key']}|{field['question']}" for field in playbook["intake_questions"]
    )
    workflow = "\n".join(playbook["workflow_steps"])
    status_labels = "\n".join(f"{key}|{playbook['status_labels'][key]}" for key in _WORK_STATUSES)
    return playbook, intake, workflow, status_labels


def custom_answers(lead):
    try:
        value = lead.get("intake_data") or "{}"
        parsed = json.loads(value) if isinstance(value, str) else value
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError):
        return {}


def field_value(lead, key):
    if key in _CORE_FIELDS:
        return lead.get(key)
    return custom_answers(lead).get(key)
