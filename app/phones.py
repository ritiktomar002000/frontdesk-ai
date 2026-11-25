import re


def normalize(number):
    """Normalize a US phone number to E.164 (+15155551234). Leaves other formats alone."""
    if not number:
        return ""
    number = str(number).strip()
    digits = re.sub(r"\D", "", number)
    if number.startswith("+") and len(digits) > 10 and not number.startswith("+1"):
        return "+" + digits
    if len(digits) == 10:
        return "+1" + digits
    if len(digits) == 11 and digits.startswith("1"):
        return "+" + digits
    return "+" + digits if digits else number


def is_fictional(number):
    """555-01xx style numbers are fictional; we never send real texts to +1555 numbers."""
    return normalize(number).startswith("+1555")


def pretty(number):
    n = normalize(number)
    if n.startswith("+1") and len(n) == 12:
        return f"({n[2:5]}) {n[5:8]}-{n[8:]}"
    return n
