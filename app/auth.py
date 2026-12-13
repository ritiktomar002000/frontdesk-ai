"""Logins: you (admin) and each business owner. Session cookies, PBKDF2 password hashes."""
import hashlib
import hmac
import secrets

from fastapi import HTTPException, Request

from . import db
from .config import settings

ITERATIONS = 260_000


def hash_password(password):
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), ITERATIONS).hex()
    return f"pbkdf2${ITERATIONS}${salt}${digest}"


def verify_password(password, stored):
    try:
        _, iters, salt, digest = (stored or "").split("$")
    except ValueError:
        return False
    test = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), int(iters)).hex()
    return hmac.compare_digest(test, digest)


def new_token():
    return secrets.token_urlsafe(24)


def ensure_admin():
    """Create (or update the password of) the admin account from env vars."""
    user = db.get_user_by_email(settings.admin_email)
    if user is None:
        db.create_user(settings.admin_email, "admin", hash_password(settings.admin_password), name="Admin")
    elif not verify_password(settings.admin_password, user["password_hash"]):
        db.update_user(user["id"], password_hash=hash_password(settings.admin_password))


class LoginRequired(Exception):
    pass


def current_user(request: Request):
    uid = request.session.get("uid")
    return db.get_user(uid) if uid else None


def require_user(request: Request):
    user = current_user(request)
    if not user:
        raise LoginRequired()
    return user


def require_admin(request: Request):
    user = require_user(request)
    if user["role"] != "admin":
        raise HTTPException(status_code=403)
    return user


def require_manager(request: Request):
    user = require_user(request)
    if user["role"] not in {"admin", "owner"}:
        raise HTTPException(status_code=403)
    return user


def business_for_user(user, business_id=None):
    """Owners only ever see their own business; the admin can open any."""
    if user["role"] == "admin":
        if business_id:
            biz = db.get_business(business_id)
        else:
            all_b = db.list_businesses()
            biz = all_b[0] if all_b else None
    else:
        biz = db.get_business(user["business_id"])
    if not biz:
        raise HTTPException(status_code=404, detail="Business not found")
    return biz


def check_csrf(request: Request, token: str):
    if not token or not hmac.compare_digest(token, request.session.get("csrf", "")):
        raise HTTPException(status_code=400, detail="Form expired, please go back and try again.")


def csrf_token(request: Request):
    if "csrf" not in request.session:
        request.session["csrf"] = secrets.token_urlsafe(16)
    return request.session["csrf"]
