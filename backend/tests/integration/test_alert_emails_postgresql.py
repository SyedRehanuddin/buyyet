"""Price alerts by email on the separate test database, with a made-up Brevo."""
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import re
from socket import SHUT_RDWR
from threading import Thread
from uuid import uuid4

import httpx2
import pytest
from sqlalchemy import delete, select, update

from backend.app import mail
from backend.app.auth.models import AuthRateLimit
from backend.app.browser.config import BrowserSettings
from backend.app.database.base import utc_now
from backend.app.database.models import AccountStatus, User
from backend.app.tracker import emails, limits
from backend.app.tracker.checker import Checker
from backend.app.tracker.models import TrackerAlert, TrackerEmail, TrackerItem
from backend.tests.integration.test_tracker_postgresql import ASIN, KEYS, Internet, world  # noqa: F401

pytestmark = pytest.mark.db_integration
SITE = BrowserSettings('https://localhost:5173', b'k' * 40)
WITH_MAIL = KEYS | {'BREVO_API_KEY': 'b', 'MAIL_FROM': 'site@example.com'}


class Post(Internet):
    def __init__(self):
        super().__init__()
        self.mails, self.mail_works, self.recent, self.stopped = [], True, set(), []

    def __call__(self, request):
        if request.url.host != 'api.brevo.com':
            return super().__call__(request)
        if not self.mail_works:
            return httpx2.Response(500, json={})
        if request.url.path.endswith('/blockedContacts'):
            start = int(request.url.params['offset'])
            return httpx2.Response(200, json={'contacts': self.stopped[start:start + 100], 'count': len(self.stopped)})
        if request.method == 'DELETE':
            left = [row for row in self.stopped if row['email'] != request.url.path.rpartition('/')[2]]
            found, self.stopped = len(left) < len(self.stopped), left
            return httpx2.Response(204 if found else 404)
        if request.method == 'GET':  # What it has taken, by the tags of those emails.
            return httpx2.Response(200, json={'events': [{'event': 'requests', 'tag': tag} for sent in self.mails for tag in sent.get('tags', ())]})
        sent = json.loads(request.content)
        key = sent.get('headers', {}).get('idempotencyKey')
        if key and key in self.recent:
            return httpx2.Response(400, json={'code': 'duplicate_parameter', 'message': 'used in the last 30 minutes'})
        self.recent.add(key)
        self.mails.append(sent)
        return httpx2.Response(201, json={'messageId': '<1>'})


class Box:
    def __init__(self, world):
        self.world, self.post = world, world.internet

    def address(self, who=0):
        return f'fictional-tracker-{self.world.users[who].hex}@example.com'

    def follow(self, action, code=None):
        """Press the button on the page that a link in the newest email opens. Nobody is signed in."""
        client = self.world.client
        code = code or re.search(rf'{SITE.origin}/#/email/{action}/([A-Za-z0-9_-]+)"', self.post.mails[-1]['htmlContent'])[1]
        proof = client.get(SITE.origin + '/api/browser/auth/csrf', headers={'Origin': SITE.origin, 'X-StockTracker-CSRF': 'bootstrap'})
        assert proof.status_code == 200
        return client.post(f'{SITE.origin}/api/browser/auth/email/{action}', json={'code': code},
                           headers={'Origin': SITE.origin, 'X-CSRF-Token': proof.json()['csrf_token']}).status_code

    def turn_on(self, who=0):
        answer = self.world.call('POST', '/email', who)
        assert answer.status_code == 200, answer.text
        if answer.json()['asked']:
            assert self.follow('confirm') == 204
        self.post.mails.clear()

    def is_on(self, who=0):
        return self.world.call('GET', '/products', who).json()['email_alerts']

    def run(self):
        with self.world.databases.application.begin() as c:
            c.execute(update(TrackerItem).values(next_check_at=utc_now() - timedelta(minutes=1)))
        return Checker(self.world.databases.application, self.world.http, WITH_MAIL, site=SITE, out=self.world.lines.append).run()

    def change(self, statement):
        with self.world.databases.application.begin() as c:
            c.execute(statement)


@pytest.fixture
def box(world):  # noqa: F811
    post = Post()
    client = httpx2.Client(transport=httpx2.MockTransport(post))
    state = world.client.app.state
    state.tracker_client, state.tracker_keys, state.browser_settings = client, WITH_MAIL, SITE
    world.internet, world.http = post, client
    with world.databases.application.begin() as c:
        before = set(c.scalars(select(AuthRateLimit.key_digest)))
    try:
        yield Box(world)
    finally:
        client.close()
        with world.databases.application.begin() as c:
            c.execute(delete(TrackerEmail))
            c.execute(delete(AuthRateLimit).where(AuthRateLimit.key_digest.not_in(before)))


def test_nothing_is_emailed_before_the_address_is_confirmed(box):
    box.world.add(target='1000')
    assert box.world.call('POST', '/email').json() == {'on': False, 'asked': True}
    assert [m['to'] for m in box.post.mails] == [[{'email': box.address()}]] and not box.is_on()
    assert box.run()['emails_sent'] == 0 and len(box.post.mails) == 1
    assert box.follow('confirm') == 204 and box.is_on()


def test_an_email_alone_is_enough_and_says_what_telegram_says(box):
    box.world.add(target='1000'); box.turn_on()
    result = box.run()
    assert (result['alerts_sent'], result['emails_sent'], result['emails_waiting']) == (0, 1, 0)
    sent = box.post.mails[0]
    assert sent['subject'] == 'Buy it: Test product, ₹1,000' and sent['to'] == [{'email': box.address()}]
    for words in ('Price: <b>₹1,000</b>', 'Exactly at your target of ₹1,000', f'href="https://www.amazon.in/dp/{ASIN}"', '/#/products/'):
        assert words in sent['htmlContent']
    assert sent['textContent'].startswith(f'Buy it.\nTest product\nPrice: ₹1,000\nExactly at your target of ₹1,000\n')
    assert f'Open on Amazon (https://www.amazon.in/dp/{ASIN})' in sent['textContent'] and '<' not in sent['textContent']
    saved = next(u for u in box.world.call('GET', '/updates').json() if u['kind'] == 'alert')
    assert (saved['text'], saved['status'], saved['by']) == ('At or below your target price', 'sent', ['email']) and saved['product_id']
    assert box.run()['emails_sent'] == 0


def test_telegram_and_email_do_not_wait_for_each_other(box):
    box.world.add(target='1000'); box.world.link(); box.turn_on()
    box.post.telegram_works = False
    result = box.run()
    assert (result['alerts_waiting'], result['emails_sent']) == (1, 1)
    box.post.telegram_works = True
    result = box.run()
    assert (result['alerts_sent'], result['emails_sent']) == (1, 0) and len(box.post.mails) == 1
    box.post.mail_works, box.post.price = False, 900
    result = box.run()
    assert (result['alerts_sent'], result['emails_waiting']) == (1, 1)
    box.post.mail_works = True
    result = box.run()
    assert (result['alerts_sent'], result['emails_sent']) == (0, 1)
    assert next(u for u in box.world.call('GET', '/updates').json() if u['kind'] == 'alert')['by'] == ['telegram', 'email']


def test_connecting_telegram_does_not_repeat_what_came_by_email(box):
    world = box.world
    world.add(target='1000'); box.turn_on()
    assert box.run()['emails_sent'] == 1
    world.link()
    assert box.run()['alerts_sent'] == 0 and world.internet.messages == []
    (row,) = [u for u in world.call('GET', '/updates').json() if u['kind'] == 'alert']
    assert (row['status'], row['by']) == ('sent', ['email'])
    world.internet.price = 900  # Something new goes both ways.
    result = box.run()
    assert (result['alerts_sent'], result['emails_sent']) == (1, 1)


def test_connecting_telegram_brings_what_email_could_not_deliver(box):
    world = box.world
    world.add(target='1000'); box.turn_on()
    box.post.mail_works = False
    box.run(); world.link()
    assert box.run()['alerts_sent'] == 1 and len(world.internet.messages) == 1


def test_check_now_emails_too(box):
    watch = box.world.add(target='1000').json()['id']; box.turn_on()
    assert box.world.call('POST', f'/products/{watch}/check').status_code == 200 and len(box.post.mails) == 1


def test_the_stop_link_works_without_signing_in_and_only_stops(box):
    box.world.add(target='1000'); box.turn_on(); box.run()
    code = re.search(r'/#/email/stop/([A-Za-z0-9_-]+)"', box.post.mails[0]['htmlContent'])[1]
    assert box.follow('confirm', code) == 400
    assert box.follow('stop', code) == 204 and not box.is_on()
    box.post.price = 900
    assert box.run()['emails_sent'] == 0
    assert box.world.call('POST', '/email').json() == {'on': True, 'asked': False}  # Confirmed before, so no new link.
    assert box.world.call('DELETE', '/email').status_code == 204 and not box.is_on()


def test_links_that_ended_or_belong_to_nobody_are_refused(box):
    user, address, key = box.world.users[0], box.address(), SITE.csrf_key
    day_ago = utc_now().timestamp() - 24 * 3600 - 1
    for code in ('x', 'A' * 75, emails.make_code(key, 'confirm', user, address, now=day_ago),
                 emails.make_code(key, 'confirm', user, 'other@example.com'), emails.make_code(b'z' * 40, 'confirm', user, address),
                 emails.make_code(key, 'stop', user, address), emails.make_code(key, 'confirm', uuid4(), address)):
        assert box.follow('confirm', code) == 400
    box.change(update(User).where(User.id == user).values(status=AccountStatus.DISABLED))
    assert box.follow('confirm', emails.make_code(key, 'confirm', user, address)) == 400
    assert box.world.scalar(select(TrackerEmail.user_id)) is None


def test_old_alerts_paused_products_and_closed_accounts_send_no_email(box):
    watch = box.world.add(target='1000').json()['id']; box.world.link()
    box.run()  # Alerted by Telegram before emails were turned on.
    box.turn_on()
    assert box.run()['emails_sent'] == 0
    box.world.call('PATCH', f'/products/{watch}', json={'paused': True})
    box.change(TrackerAlert.__table__.insert().values(id=uuid4(), user_id=box.world.users[0],
        message=f'Price dropped\nTest product\nPrice: ₹900.00\nhttps://www.amazon.in/dp/{ASIN}'))
    assert box.run()['emails_sent'] == 0
    box.world.call('PATCH', f'/products/{watch}', json={'paused': False})
    box.change(update(User).where(User.id == box.world.users[0]).values(status=AccountStatus.DISABLED))
    assert box.run()['emails_sent'] == 0 and box.post.mails == []


def test_alerts_leave_emails_for_forgotten_passwords(box, monkeypatch):
    box.world.add(target='1000'); box.turn_on()
    monkeypatch.setattr(limits, 'ALERT_MAILS_PER_DAY_ALL', 0)  # The address check did not come out of this part.
    monkeypatch.setattr(limits, 'ADDRESS_CHECKS_PER_DAY_ALL', 1)
    result = box.run()
    assert (result['emails_sent'], result['emails_waiting']) == (0, 1)
    assert box.world.scalar(select(TrackerAlert.mail_attempts)) == 0  # Not a failed try.
    assert box.world.call('POST', '/email', 1).status_code == 503
    checker = Checker(box.world.databases.application, box.world.http, WITH_MAIL, site=SITE)
    mail.send(checker._scope, box.world.http, WITH_MAIL, 'a@example.com', 'Password', ['Words'])
    assert [m['subject'] for m in box.post.mails] == ['Password']
    assert limits.ALERT_MAILS_PER_DAY_ALL < limits.MAILS_PER_DAY_ALL
    monkeypatch.setattr(limits, 'ALERT_MAILS_PER_DAY_ALL', 100)
    monkeypatch.setattr(limits, 'ALERT_MAILS_PER_DAY', 0)
    assert box.run()['emails_waiting'] == 1
    monkeypatch.setattr(limits, 'ALERT_MAILS_PER_DAY', 10)
    assert box.run()['emails_sent'] == 1


def test_the_link_can_be_asked_for_a_few_times_a_day(box):
    answers = [box.world.call('POST', '/email').status_code for _ in range(limits.ADDRESS_CHECKS_PER_DAY + 1)]
    assert answers == [200] * limits.ADDRESS_CHECKS_PER_DAY + [429]


def test_a_site_without_email_says_so(box):
    box.world.client.app.state.tracker_keys = KEYS
    assert box.world.call('GET', '/products').json()['email_ready'] is False
    assert box.world.call('POST', '/email').status_code == 503


def test_words_from_amazon_cannot_become_part_of_the_page(box):
    box.world.add(target='1000'); box.turn_on()
    box.world.run()
    item = TrackerItem(asin=ASIN, name='<img src=x onerror=1>\r\nBcc: a@b.c', image_url='https://evil.example/a.jpg')
    subject, content, _ = emails.alert(f'Back in stock\nx\nPrice: ₹150,000.00\nhttps://www.amazon.in/dp/{ASIN}', None, item, None, '<b>Shop</b>', SITE, 'code')
    assert '\n' not in subject and '\r' not in subject and '₹1,50,000' in subject
    assert '<img' not in content and '<b>Shop' not in content and 'evil.example' not in content


def stop(box, who=0, sender='site@12770295.brevosend.com'):
    """They press Unsubscribe in their mail app. Only Brevo hears about it, and it goes on taking emails for them."""
    box.post.stopped.append({'email': box.address(who), 'senderEmail': sender, 'reason': {'code': 'unsubscribedViaEmail'}})


@pytest.mark.parametrize('sender', ['site@12770295.brevosend.com', 'site@example.com', None])
def test_unsubscribe_in_a_mail_app_turns_the_emails_off_here_too(box, sender):
    box.world.add(target='1000'); box.world.link(); box.turn_on()
    box.world.add(1, target='1000'); box.turn_on(1)
    stop(box, sender=sender)
    result = box.run()
    assert (result['alerts_sent'], result['emails_sent'], result['emails_waiting']) == (1, 1, 0)
    assert box.post.mails[0]['to'] == [{'email': box.address(1)}] and not box.is_on() and box.is_on(1)
    # They want them again. The address was confirmed before, so no link is needed.
    assert box.world.call('POST', '/email').json() == {'on': True, 'asked': False} and box.post.stopped == [] and box.is_on()
    box.post.price = 900
    assert box.run()['emails_sent'] == 2


def test_what_was_stopped_for_another_project_or_long_ago(box):
    box.world.add(target='1000'); box.turn_on()
    stop(box, sender='desk@example.com')
    assert box.run()['emails_sent'] == 1 and box.is_on()
    box.post.stopped = [{'email': f'{n}@example.com', 'senderEmail': None} for n in range(250)] + box.post.stopped
    stop(box)
    box.post.price = 900
    assert box.run()['emails_sent'] == 0 and not box.is_on()


def test_emails_go_out_although_the_stopped_addresses_cannot_be_read(box):
    box.world.add(target='1000'); box.turn_on()
    normal = box.world.http._transport

    def brevo(request):
        return httpx2.Response(403, json={}) if 'blockedContacts' in request.url.path else box.post(request)
    box.world.http._transport = httpx2.MockTransport(brevo)
    assert box.run()['emails_sent'] == 1 and any(line == 'Stopped addresses not read: Brevo refused access.' for line in box.world.lines)
    box.world.call('DELETE', '/email')
    assert box.world.call('POST', '/email').json()['on']
    box.world.http._transport = normal


def test_an_address_that_nobody_confirmed_stays_stopped(box):
    stop(box)
    answer = box.world.call('POST', '/email')
    assert answer.status_code == 409 and 'Connect Telegram instead' in answer.json()['detail']
    assert box.post.mails == [] and len(box.post.stopped) == 1


class OwnBrevo(BaseHTTPRequestHandler):
    """Brevo on this computer, reached through a real connection that can really break."""
    def log_message(self, *_):
        pass

    def answer(self, status, body):
        body = json.dumps(body).encode()
        self.send_response(status); self.send_header('Content-Length', str(len(body))); self.end_headers(); self.wfile.write(body)

    def do_GET(self):
        self.answer(200, {'events': [{'event': 'requests', 'tag': tag} for sent in self.server.mails for tag in sent['tags']]})

    def do_POST(self):
        self.server.mails.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
        if self.server.hang_up:  # It has the email, and nobody hears about it.
            self.connection.shutdown(SHUT_RDWR)
        else:
            self.answer(201, {'messageId': '<1>'})


@pytest.mark.parametrize('hang_up', [False, True])
def test_an_email_arrives_once_after_a_real_outage(box, monkeypatch, hang_up):
    box.world.add(target='1000'); box.turn_on()
    made_up, own = box.world.internet, HTTPServer(('127.0.0.1', 0), OwnBrevo)
    own.mails, own.hang_up, here = [], hang_up, f'http://127.0.0.1:{own.server_port}'
    own.server_close()  # Nobody listens there now.
    monkeypatch.setattr(mail, 'BREVO', here + '/v3/smtp/email'); monkeypatch.setattr(mail, 'ARRIVED', here + '/v3/smtp/statistics/events')
    with httpx2.Client() as real:
        def split(request):
            return real.request(request.method, request.url, headers=request.headers, content=request.content) if request.url.host == '127.0.0.1' else made_up(request)
        box.world.http = httpx2.Client(transport=httpx2.MockTransport(split))
        for _ in range(4):
            result = box.run()
            assert (result['emails_sent'], result['emails_waiting']) == (0, 1)
        assert any('Brevo could not be reached' in line for line in box.world.lines)
        back = HTTPServer(('127.0.0.1', own.server_port), OwnBrevo)
        back.mails, back.hang_up = own.mails, hang_up
        thread = Thread(target=back.serve_forever); thread.start()
        try:
            result = box.run()
            assert result['emails_sent'] == (0 if hang_up else 1) and len(back.mails) == 1
            back.hang_up = False
            box.change(update(TrackerAlert).values(created_at=utc_now() - timedelta(minutes=10)))
            for _ in range(3):
                assert box.run()['emails_waiting'] == 0
            assert [sent['subject'] for sent in back.mails] == ['Buy it: Test product, ₹1,000']
        finally:
            back.shutdown(); back.server_close(); thread.join()
    box.world.http.close()
