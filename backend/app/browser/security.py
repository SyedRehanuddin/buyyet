"""Versioned, purpose-separated CSRF MACs and matching host-only cookies."""
import hashlib
import hmac
import re
import secrets
import time

SESSION_COOKIE = '__Host-stocktracker_session'
PREAUTH_COOKIE = '__Host-stocktracker_preauth'
TOKEN_PATTERN = re.compile(r'[A-Za-z0-9_-]{43}\Z')
TTL = 600


def sign_csrf(key: bytes, purpose: str, binding: str, *, now=None, mark=None):
    """`mark` makes every proof another one, so the same proof again means the same request again: see FrontDoor.once()."""
    issued = int(time.time() if now is None else now)
    prefix = f'v2.{purpose}.{issued}.{mark or secrets.token_urlsafe(9)}'
    mac = hmac.new(key, (prefix + '\0' + binding).encode('ascii'), hashlib.sha256).hexdigest()
    return prefix + '.' + mac


def valid_csrf(key, token, purpose, binding, *, now=None):
    if not isinstance(token, str) or len(token) > 256:
        return False
    try:
        version, supplied_purpose, issued, mark, mac = token.split('.')
        timestamp = int(issued)
        current = int(time.time() if now is None else now)
        if version != 'v2' or not mark or supplied_purpose != purpose or not 0 <= current - timestamp < TTL:
            return False
        expected = sign_csrf(key, purpose, binding, now=timestamp, mark=mark)
        return hmac.compare_digest(token, expected)
    except (ValueError, TypeError, UnicodeError):
        return False


def set_cookie(response, name, value, max_age):
    response.set_cookie(name, value, max_age=max_age, path='/', secure=True, httponly=True,
                        samesite='strict' if name == PREAUTH_COOKIE else 'lax')


def clear_cookies(response):
    set_cookie(response, SESSION_COOKIE, '', 0)
    set_cookie(response, PREAUTH_COOKIE, '', 0)
