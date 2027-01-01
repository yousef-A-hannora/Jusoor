"""Client accounts: scrypt password hashes and random tokens (only their SHA-256 is stored)."""

import hashlib
import hmac
import secrets

from shared import plans

SESSION_DAYS = 14
SCRYPT = {"n": 2 ** 14, "r": 8, "p": 5}
NO_USER = "00" * 16 + "$" + "00" * 64      # checked when the email is unknown, so both answers take as long


def hash_password(password, salt=None):
    salt = salt or secrets.token_bytes(16)
    return salt.hex() + "$" + hashlib.scrypt(password.encode(), salt=salt, **SCRYPT).hex()


def password_ok(password, stored):
    try:
        salt_hex = stored.split("$")[0]
        return hmac.compare_digest(hash_password(password, bytes.fromhex(salt_hex)), stored)
    except (ValueError, AttributeError):
        return False


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def register(conn, email, password, name=None):
    """user_id, or None when the email already has an account."""
    hashed = hash_password(password)
    with conn.transaction():
        row = conn.execute("""INSERT INTO app.users (email, password_hash, name) VALUES (%s, %s, %s)
                              ON CONFLICT (email) DO NOTHING RETURNING user_id""",
                           (email.strip().lower(), hashed, name)).fetchone()
        if row:
            plans.ensure_plan(conn, row["user_id"])
    return row and row["user_id"]


def login(conn, email, password):
    """A new token, or None."""
    user = conn.execute("SELECT user_id, password_hash FROM app.users WHERE email = %s",
                        (email.strip().lower(),)).fetchone()
    if not password_ok(password, user["password_hash"] if user else NO_USER) or user is None:
        return None
    token = secrets.token_urlsafe(32)
    conn.execute("DELETE FROM app.sessions WHERE expires_at < now()")
    conn.execute("INSERT INTO app.sessions (token_hash, user_id, expires_at) "
                 "VALUES (%s, %s, now() + make_interval(days => %s))", (digest(token), user["user_id"], SESSION_DAYS))
    return token


def user_of(conn, token):
    row = conn.execute("SELECT user_id FROM app.sessions WHERE token_hash = %s AND expires_at > now()",
                       (digest(token),)).fetchone()
    return row and row["user_id"]
