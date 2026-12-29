"""Email through Brevo's web address. Render's free plan blocks the usual mail ports, but not this."""
from html import escape, unescape
import re
from urllib.parse import quote

import httpx2

from .database.base import utc_now
from .tracker import limits
from .tracker.chart import INK, TONES
from .tracker.providers import Away, CheckFailed, Lost, Refused, request_json

BREVO = 'https://api.brevo.com/v3/smtp/email'
ARRIVED = 'https://api.brevo.com/v3/smtp/statistics/events'
STOPPED = 'https://api.brevo.com/v3/smtp/blockedContacts'
# Mail apps drop web fonts and style sheets. Everything is a table with its style on it, which even old Outlook can draw,
# and the big letters use a heavy font that the device has: Windows and Mac, then iPhone, then Android. Each is heavy by
# itself, so nothing may ask for bold: that smears them.
BIG = f"font-family:Impact,HelveticaNeue-CondensedBlack,sans-serif-black,'Arial Black',Arial,sans-serif;font-weight:400;color:{INK};line-height:1.08"
TABLE = 'role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"'


class NoneLeft(CheckFailed):
    """A daily limit is reached. Nothing was sent."""


def ready(keys):
    return 'BREVO_API_KEY' in keys and 'MAIL_FROM' in keys


def page(content, origin='', first=''):
    """The website's black bar over the content. The logo is a file of the website, so it needs its address.
    first: plain text that only a mail app's list shows, after the subject. Without it the list repeats the subject."""
    logo = f'<img src="{escape(origin)}/touch-icon.png" alt="" width="28" height="28" style="vertical-align:middle;border-radius:7px;margin-right:10px">' if origin else ''
    return ('<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
            '<meta name="color-scheme" content="light"><meta name="supported-color-schemes" content="light"></head>'
            '<body style="margin:0;padding:0;background:#fbf6ea">'
            + (f'<div style="display:none;max-height:0;overflow:hidden;mso-hide:all">{escape(first)}</div>' if first else '')
            + f'<table {TABLE} bgcolor="#fbf6ea"><tr><td align="center" style="padding:20px 12px 32px">'
            f'<table {TABLE} style="max-width:560px;font-family:Arial,sans-serif;font-size:16px;line-height:1.5;color:{INK};text-align:left">'
            f'<tr><td bgcolor="{INK}" style="padding:14px 28px;border-radius:14px 14px 0 0;color:#ffffff;font-size:18px;font-weight:700">{logo}'
            f'<span style="vertical-align:middle;letter-spacing:.035em">BuyYet</span></td></tr>{content}</table></td></tr></table></body></html>')


def card(tone, headline, words, parts, small=''):
    """The content of an email: a headline on the colour of the answer, as on the website, and the parts on white below it.
    headline and words are plain text; parts and small are HTML."""
    size = 46 if len(headline) < 18 else 34
    return (f'<tr><td bgcolor="{TONES[tone]}" style="padding:26px 28px 24px"><div style="{BIG};font-size:{size}px">{escape(headline)}</div>'
            + (f'<div style="margin-top:8px;font-size:18px;font-weight:700;line-height:1.35">{escape(words)}</div>' if words else '')
            + f'</td></tr><tr><td bgcolor="#ffffff" style="padding:24px 28px 28px;border-radius:0 0 14px 14px">{"".join(parts)}</td></tr>'
            + (f'<tr><td style="padding:18px 28px 0;font-size:13px;color:#5a5344">{small}</td></tr>' if small else ''))


def line(html, more=''):
    return f'<p style="margin:0 0 6px;{more}">{html}</p>'


def button(words, address):
    return (f'<table role="presentation" cellpadding="0" cellspacing="0" border="0" style="margin:20px 0 0"><tr><td bgcolor="{INK}" style="border-radius:10px">'
            f'<a href="{escape(address)}" style="display:inline-block;padding:14px 24px;color:#ffffff;font-size:16px;font-weight:700;text-decoration:none">'
            f'{escape(words)}</a></td></tr></table>')


def plain(html):
    """What an email says, for programs that show no HTML."""
    html = re.sub(r'<a href="([^"]+)"[^>]*>(.*?)</a>', r'\2 (\1)', html)
    lines = re.sub(r'<[^>]+>', '', re.sub(r'<br>|</(?:p|div|tr)>', '\n', html)).splitlines()
    return unescape('\n'.join(line.strip() for line in lines if line.strip()))


def post(session_scope, client, keys, to, subject, html, uses=(), origin='', *, first='', once=None):
    """Send one finished email. `uses` are smaller daily limits, as (name, limit), that it counts against too. first: see page().
    once: the id of an email that is sent again later when this try fails. So it uses up nothing while Brevo is away, and
    carries its id, by which Brevo refuses a second one within half an hour and arrived() finds it after that."""
    day = f'{utc_now():%Y-%m-%d}'
    counted = [(f'{name}:{day}', limit) for name, limit in (*uses, ('mail', limits.MAILS_PER_DAY_ALL))]
    with session_scope() as session:  # Saved before sending, so a crash can never overspend.
        if not all(limits.take(session, name, limit) for name, limit in counted):
            session.rollback()
            raise NoneLeft('Today\'s free emails are used up')
    letter = {'sender': {'name': 'BuyYet', 'email': keys['MAIL_FROM']}, 'to': [{'email': to}], 'subject': subject,
              'htmlContent': page(html, origin, first), 'textContent': plain(html)}
    named = {'headers': {'idempotencyKey': str(once)}, 'tags': [str(once)]} if once else {}

    def deliver(**more):
        request_json('Brevo', client, 'POST', BREVO, timeout=20, headers={'api-key': keys['BREVO_API_KEY']}, json=letter | more)
    try:
        try:
            deliver(**named)
        except Refused as error:
            if not once:
                raise
            if 'duplicate_' not in error.answer:  # With that answer Brevo has this one already. With any other nothing was sent,
                deliver()                         # and should the id ever be the reason, the email matters more.
    except Away:
        if once:
            with session_scope() as session:
                for name, _ in counted:
                    limits.give_back(session, name)
        raise


def arrived(client, keys, to, once):
    """Whether Brevo has taken this email before, although no answer came. False also when Brevo does not know. Raises Away
    when Brevo could not be asked: a later email is better than a second one."""
    try:
        _, found = request_json('Brevo', client, 'GET', ARRIVED, timeout=20, headers={'api-key': keys['BREVO_API_KEY']},
                                params={'email': to, 'event': 'requests', 'days': 5, 'limit': 500})
        return any(str(once) in str(event.get('tag')) for event in found.get('events') or ())
    except Away:
        raise
    except Lost as error:
        raise Away(str(error)) from None
    except (CheckFailed, AttributeError):
        return False


def stopped(client, keys):
    """The addresses that Brevo writes to no more: somebody pressed Unsubscribe in their mail app, which tells only Brevo, or
    reported spam, or the mailbox does not exist. Brevo still says yes to an email for them, and then leaves it out."""
    ours, found = keys['MAIL_FROM'].partition('@')[0], set()
    try:
        for start in range(0, 1000, 100):
            _, answer = request_json('Brevo', client, 'GET', STOPPED, timeout=20, headers={'api-key': keys['BREVO_API_KEY']},
                                     params={'limit': 100, 'offset': start})
            rows = answer.get('contacts') or ()
            # Other projects can share the account. Brevo may put another domain behind our name, so only the name counts.
            found |= {row['email'].lower() for row in rows if (row.get('senderEmail') or ours).partition('@')[0] == ours}
            if len(rows) < 100:
                break
    except (AttributeError, KeyError, TypeError):
        raise CheckFailed('Brevo sent an unreadable answer') from None
    return found


def is_stopped(client, keys, to):
    """False also when Brevo does not say. Most addresses never were."""
    try:
        return to in stopped(client, keys)
    except CheckFailed as error:
        print(f'Stopped addresses not read: {error}.', flush=True)
        return False


def resume(client, keys, to):
    """Let Brevo write to this address again, when its owner asks for an email. Returns whether it was stopped until now."""
    if not is_stopped(client, keys, to):
        return False
    try:
        answer = client.request('DELETE', f'{STOPPED}/{quote(to, safe="")}', timeout=20, headers={'api-key': keys['BREVO_API_KEY']})
        problem = None if answer.status_code == 204 else f'error {answer.status_code}'
    except httpx2.HTTPError as error:
        problem = type(error).__name__
    if problem:
        print(f'An address stays stopped at Brevo ({problem}).', flush=True)
    return problem is None


def send(session_scope, client, keys, to, subject, lines, link=None, uses=(), origin='', tone='wait'):
    """Send one email about the account. `lines` are plain sentences; `link` is (words, address) and becomes a button under them."""
    parts, small = [f'<p style="margin:0 0 12px">{escape(words)}</p>' for words in lines], ''
    if link:
        parts.append(button(*link))
        small = f'Button not working? Copy this address into your browser:<br><span style="word-break:break-all">{escape(link[1])}</span>'
    post(session_scope, client, keys, to, subject, card(tone, subject.replace(' BuyYet', ''), '', parts, small), uses, origin, first=lines[0])
