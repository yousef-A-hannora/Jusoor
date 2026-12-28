"""API keys of clients are encrypted before they reach the database. The key is CRM_SECRET_KEY in .env:

    python -m integrations.odoo.secret        prints a new one

Whoever has only the database, or a backup of it, cannot read them."""

from cryptography.fernet import Fernet, InvalidToken

from shared.config import setting


def box():
    try:
        return Fernet(setting("CRM_SECRET_KEY").encode())
    except (RuntimeError, ValueError):
        raise RuntimeError("set CRM_SECRET_KEY in .env (python -m integrations.odoo.secret)") from None


def lock(text):
    return box().encrypt(text.encode("utf-8"))


def unlock(data):
    try:
        return box().decrypt(bytes(data)).decode("utf-8")
    except InvalidToken:
        raise RuntimeError("this API key was saved with another CRM_SECRET_KEY: the client must connect again") from None


if __name__ == "__main__":
    print(Fernet.generate_key().decode())
