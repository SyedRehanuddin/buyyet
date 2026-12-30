"""The public front door, tested without a database or the internet."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import hashlib, base64, re
from datetime import datetime, timedelta, timezone
from time import sleep
from types import SimpleNamespace
import pytest
from starlette.testclient import TestClient

from backend.app import hosted
from backend.app.database.config import DatabaseSettings
from backend.app.database.safety import DatabaseSafetyError, hosted_database
from backend.app.tracker import audience

SITE = 'https://example.onrender.com'
DATABASE = 'postgresql+psycopg://stocktracker_app:not-real@ep-example.ap-southeast-1.aws.neon.tech/stocktracker_v2?sslmode=verify-full'
VISIT = {'x-forwarded-proto': 'https', 'cf-connecting-ip': '203.0.113.7'}
SCRIPT = "\n  document.title = 'x';\n"


@pytest.fixture(autouse=True)
def no_database(monkeypatch):
    """The address above is made up, and nobody on the internet is asked for it: opening it fails at once."""
    monkeypatch.setattr(hosted, 'build_engine', lambda settings: 1 / 0)


@pytest.fixture
def pages(tmp_path):
    (tmp_path / 'assets').mkdir()
    (tmp_path / 'assets' / 'app-1.js').write_text('1')
    (tmp_path / 'secret.txt').write_text('no')
    (tmp_path / 'index.html').write_bytes(f'<script>{SCRIPT}</script>'.replace('\n', '\r\n').encode())
    return tmp_path


def client(pages, **environ):
    app = hosted.create({'DATABASE_URL': DATABASE, 'RENDER_EXTERNAL_URL': SITE, 'BROWSER_CSRF_KEY': 'k' * 40, **environ}, pages)
    return app, TestClient(app, base_url=SITE.replace('https', 'http'), headers=VISIT)


def test_pages_have_safe_headers_and_only_the_known_inline_script(pages):
    _, web = client(pages)
    page = web.get('/')
    assert page.status_code == 200 and page.headers['cache-control'] == 'no-cache'
    digest = base64.b64encode(hashlib.sha256(re.search('<script>(.*?)</script>', page.text, re.S)[1].encode()).digest()).decode()
    assert f"'sha256-{digest}'" in page.headers['content-security-policy']
    assert 'unsafe' not in page.headers['content-security-policy'] and page.headers['x-frame-options'] == 'DENY'
    assert 'immutable' in web.get('/assets/app-1.js').headers['cache-control']
    assert 'immutable' not in web.get('/assets/missing.js').headers['cache-control']


def test_a_product_picture_is_sent_as_a_picture(pages, monkeypatch):
    monkeypatch.setattr(hosted.mimetypes, '_db', hosted.mimetypes.MimeTypes(filenames=()))  # As on the server, without the list of this computer.
    (pages / 'assets' / 'lego-1.webp').write_bytes(b'x')
    _, web = client(pages)
    assert web.get('/assets/lego-1.webp').headers['content-type'] == 'image/webp'


def test_a_shared_link_to_the_site_has_a_picture_and_the_icons_are_served(pages):
    (pages / 'index.html').write_text('<head><title>x</title></head>')
    for name in ('cover.png', 'touch-icon.png', 'icon-192.png', 'favicon.svg'):
        (pages / name).write_text('1')
    _, web = client(pages)
    page = web.get('/').text
    assert f'<meta property="og:image" content="{SITE}/cover.png">' in page and page.count('</head>') == 1
    assert [web.get('/' + name).status_code for name in ('cover.png', 'touch-icon.png', 'icon-192.png', 'favicon.svg')] == [200] * 4


def test_search_engines_are_told_about_the_home_page_only(pages):
    (pages / 'index.html').write_text('<head><title>x</title></head>')
    _, web = client(pages)
    robots, sitemap = web.get('/robots.txt'), web.get('/sitemap.xml')
    assert robots.headers['content-type'].startswith('text/plain') and robots.text.splitlines() == ['User-agent: *', 'Allow: /', '', f'Sitemap: {SITE}/sitemap.xml']
    assert re.findall('<loc>(.*?)</loc>', sitemap.text) == [SITE + '/'] and sitemap.headers['content-type'].startswith('application/xml')
    home = web.get('/')
    assert f'<link rel="canonical" href="{SITE}/">' in home.text and 'x-robots-tag' not in home.headers and web.head('/robots.txt').status_code == 200
    for path in ('/api/auth/me', '/api/unknown', '/p/' + 'a' * 22):  # Accounts and shared products never come up in a search.
        assert web.get(path).headers['x-robots-tag'] == 'noindex'


def test_a_typed_address_opens_its_page(pages):
    _, web = client(pages)
    known = re.findall(r"'(/[a-z/]*)': '", (hosted.PAGES.parent / 'src' / 'site' / 'route.ts').read_text(encoding='utf-8'))
    assert {'/demo', '/account/watchlist', '/register'} < set(known)  # The list was found.
    for path in [path for path in known if path != '/'] + ['/demo/speaker', '/products/00000000-0000-4000-8000-000000000000']:
        for typed in (path, path + '/', '/' + path[1:].capitalize()):
            answer = web.get(typed, follow_redirects=False)
            assert (answer.status_code, answer.headers['location'], answer.headers['cache-control']) == (302, '/#' + path, 'no-cache'), typed
        assert web.head(path, follow_redirects=False).status_code == 302 and web.post(path).status_code == 404


def test_an_unknown_address_gets_a_page_and_never_another_site(pages):
    _, web = client(pages)
    for path in ('/dmeo', '/products/a/b', '/admin', '/demo_', '/email/confirm/abc'):
        answer = web.get(path, follow_redirects=False)
        assert answer.status_code == 404 and SCRIPT.strip() in answer.text and answer.headers['x-frame-options'] == 'DENY', path
        assert answer.headers['content-type'].startswith('text/html') and 'content-security-policy' in answer.headers
    odd = ('/api', '/api/', '/api/unknown', '/api/tracker/unknown', '/assets', '/p', '/p/a/b', '/.env', '/wp-login.php', '/demo.html', '/demo/%0d%0aSet-Cookie:a=b',
           '//evil.example', '//evil.example/demo', '/%2f/evil.example', '/%5cevil.example', '/demo//evil.example', '/https:/evil.example', '/demo%0a', '/' + 'a' * 81)
    for path in odd:
        answer = web.get(SITE.replace('https', 'http') + path, follow_redirects=False)
        assert answer.status_code == 404 and answer.json() == {'detail': 'Not found.'} and 'location' not in answer.headers, path
    # What follows a ? is not taken along, so nothing a link brings can change where it leads.
    assert web.get('/demo?next=//evil.example', follow_redirects=False).headers['location'] == '/#/demo'


@pytest.mark.parametrize('path', ['/docs', '/openapi.json', '/redoc', '/secret.txt', '/assets/../secret.txt', '/api/live-prices',
    '/api/live-prices/remove', '/api/auth/login', '/api/auth/register', '/api/watchlist', '/api/settings', '/api/telegram/link',
    '/api/browser/auth/recovery/request', '/api/tracker/products/1'])
@pytest.mark.parametrize('method', ['GET', 'POST'])
def test_everything_else_is_not_there(pages, path, method):
    assert client(pages)[1].request(method, path, json={}).status_code == 404


def test_prices_need_sign_in(pages):
    _, web = client(pages)
    for method, path in [('GET', '/api/tracker/products'), ('POST', '/api/tracker/products'), ('POST', '/api/tracker/telegram/link'),
                         ('GET', '/api/tracker/products/00000000-0000-4000-8000-000000000000/history'), ('GET', '/api/auth/me')]:
        assert web.request(method, path, json={'product': 'B0GFPV9DPN'}).status_code == 401


def test_large_bodies_are_refused(pages):
    _, web = client(pages)
    assert web.post('/api/tracker/products', content=b'x' * 20000).status_code == 413
    assert web.post('/api/tracker/products', content=iter([b'x' * 9000] * 3)).status_code == 413


def seen_by_app(headers):
    import asyncio
    seen = {}

    async def app(scope, receive, send):
        seen.update(scope)

    async def receive():
        return {'type': 'http.request', 'body': b''}
    scope = {'type': 'http', 'method': 'GET', 'path': '/', 'scheme': 'http', 'client': ('10.0.0.1', 9),
             'headers': [(k.encode(), v.encode()) for k, v in headers]}
    asyncio.run(hosted.FrontDoor(app, [])(scope, receive, None))
    return seen['client'] and seen['client'][0], seen['scheme']


class Changes:
    """An app behind the front door that counts what it does. It answers when `finish` is set."""
    def __init__(self):
        import asyncio
        self.done, self.breaks, self.finish = 0, 0, asyncio.Event()
        self.door = hosted.FrontDoor(self, [(b'x-page', b'1')])

    async def __call__(self, scope, receive, send):
        self.done += 1
        number, body = self.done, (await receive())['body']
        await self.finish.wait()
        if number <= self.breaks:
            raise RuntimeError
        await send({'type': 'http.response.start', 'status': 201, 'headers': [(b'set-cookie', b'n=%d' % number)]})
        await send({'type': 'http.response.body', 'body': b'%d:' % number, 'more_body': True})
        await send({'type': 'http.response.body', 'body': body})

    async def ask(self, proof='one', body=b'{}', cookie='a=b', method='POST', path='/api/tracker/products'):
        said = []

        async def receive():
            return {'type': 'http.request', 'body': body}

        async def send(message):
            said.append(message)
        await self.door({'type': 'http', 'method': method, 'path': path, 'scheme': 'http', 'client': None,
                         'headers': [(b'cookie', cookie.encode()), *([(b'x-csrf-token', proof.encode())] if proof else [])]}, receive, send)
        assert said[0]['status'] == 201 and (b'x-page', b'1') in said[0]['headers']
        return dict(said[0]['headers'])[b'set-cookie'], b''.join(part['body'] for part in said[1:])


def test_a_request_that_the_browser_sends_again_is_done_once(monkeypatch):
    import asyncio

    async def scenario():
        app = Changes()
        both = asyncio.gather(app.ask(), app.ask())
        await asyncio.sleep(.01)
        assert app.done == 1  # The second waits for the first.
        app.finish.set()
        assert await both == [(b'n=1', b'1:{}')] * 2 and await app.ask() == (b'n=1', b'1:{}') and app.done == 1
        # Anything else is another change, even with the same words.
        others = [{'proof': 'two'}, {'body': b'[]'}, {'cookie': 'a=c'}, {'method': 'DELETE', 'path': '/api/tracker/email'}, {'path': '/api/tracker/telegram/link'}]
        assert [(await app.ask(**other))[0] for other in others] == [b'n=%d' % number for number in range(2, 7)]
        assert [(await app.ask(proof=None))[0] for _ in range(2)] == [b'n=7', b'n=8']  # Telegram, for example.
        monkeypatch.setattr(hosted, 'SAME_AT_MOST', len(app.door.answers))
        assert [(await app.ask(proof='full'))[0] for _ in range(2)] == [b'n=9', b'n=10'] and await app.ask() == (b'n=1', b'1:{}')
    asyncio.run(scenario())


def test_a_change_that_broke_is_done_again_and_answers_are_forgotten(monkeypatch):
    import asyncio
    monkeypatch.setattr(hosted, 'SAME_FOR', .05)

    async def scenario():
        app = Changes()
        app.breaks = 1
        three = asyncio.gather(app.ask(), app.ask(), app.ask(), return_exceptions=True)
        await asyncio.sleep(.01)
        app.finish.set()
        first, second, third = await three
        assert isinstance(first, RuntimeError) and second == third == (b'n=2', b'2:{}') and app.done == 2
        await asyncio.sleep(.1)
        assert app.door.answers == {} and (await app.ask())[0] == b'n=3'
    asyncio.run(scenario())


def test_visitor_address_cannot_be_chosen_with_forwarded_for():
    assert seen_by_app([('x-forwarded-for', '1.2.3.4')]) == (None, 'http')  # Not Render's own address, which everybody shares.
    assert seen_by_app([('x-forwarded-for', '1.2.3.4'), ('cf-connecting-ip', '203.0.113.7'), ('x-forwarded-proto', 'https')]) == ('203.0.113.7', 'https')
    assert seen_by_app([('cf-connecting-ip', 'nonsense')])[0] is None
    # One home line has a whole IPv6 block, so changing the last half must not give a fresh limit.
    assert seen_by_app([('cf-connecting-ip', '2001:db8:1:2::5')])[0] == seen_by_app([('cf-connecting-ip', '2001:db8:1:2:9:9:9:9')])[0]


@pytest.mark.parametrize('wrong', [DATABASE.replace('ep-example', 'ep-example-pooler'), DATABASE.replace('verify-full', 'require'),
    DATABASE.replace('stocktracker_app', 'neondb_owner'), DATABASE.replace('ep-example.ap-southeast-1.aws.neon.tech', 'localhost')])
def test_only_the_expected_database_is_accepted(wrong):
    hosted_database(DatabaseSettings.from_url(DATABASE), 'stocktracker_app')
    with pytest.raises(DatabaseSafetyError):
        hosted_database(DatabaseSettings.from_url(wrong), 'stocktracker_app')


def test_runs_are_off_until_switched_on_and_never_overlap(pages, monkeypatch):
    app, web = client(pages)
    assert web.post('/api/tracker/run').json() == {'status': 'off'}
    ran = []

    class FakeChecker:
        def __init__(self, *args, **options): pass
        def run(self):
            ran.append(1)
            return {'due': 1, 'checked': 1}
    monkeypatch.setattr(hosted, 'Checker', FakeChecker)
    runs = hosted.Runs(lambda: None, True)
    runs.start()
    for _ in range(200):
        if runs.last['status'] == 'done': break
        import time; time.sleep(.01)
    assert runs.last == {'status': 'done', 'due': 1, 'checked': 1}
    assert runs.start()['status'] == 'done' and len(ran) == 1  # Asked again too soon.


def test_a_run_counts_as_done_when_only_the_work_after_it_fails(monkeypatch, capsys):
    monkeypatch.setattr(hosted, 'Checker', lambda *_, **__: type('Fake', (), {'run': lambda self: {'due': 1, 'checked': 1}})())
    def broken():
        raise RuntimeError('a secret detail')
    runs = hosted.Runs(lambda: None, True, also=broken)
    runs.start()
    assert wait_for(lambda: runs.last['status'] == 'done') and runs.last['checked'] == 1
    said = capsys.readouterr().out
    assert 'The work after the run failed (RuntimeError).' in said and 'secret' not in said


def test_without_keys_the_pages_open_and_accounts_do_not(pages):
    site = {'RENDER_EXTERNAL_URL': SITE}
    web = TestClient(hosted.create(site, pages), base_url=SITE.replace('https', 'http'), headers=VISIT)
    assert web.get('/').status_code == 200
    assert web.get('/api/auth/me', headers={'authorization': 'Bearer ' + 'a' * 43}).status_code == 503
    for half in ({'DATABASE_URL': DATABASE}, {'BROWSER_CSRF_KEY': 'k' * 40}):  # A forgotten key must stop the start.
        with pytest.raises(ValueError):
            hosted.create({**site, **half}, pages)


@pytest.mark.parametrize('utc, awake', [
    ('2026-12-26T21:29', True), ('2026-12-26T21:30', False), ('2026-12-27T00:29', False), ('2026-12-27T00:30', True),  # Sunday in India
    ('2026-12-27T22:00', False), ('2026-12-28T22:00', True), ('2026-12-25T22:00', True), ('2026-12-27T12:00', True)])
def test_it_only_sleeps_from_three_to_six_on_sunday_and_monday_in_india(utc, awake):
    assert hosted.awake_at(datetime.fromisoformat(utc + ':00+00:00')) is awake


def test_every_month_leaves_free_hours_for_the_other_services():
    """Render gives 750 a month to all of them together. The site falls asleep 15 minutes after its last visit."""
    quarter, at, used = timedelta(minutes=15), datetime(2027, 1, 1, tzinfo=timezone.utc), Counter()
    while at.year < 2031:
        used[at.year, at.month] += (hosted.awake_at(at) or hosted.awake_at(at - quarter)) / 4
        at += quarter
    assert max(used.values()) <= 722


def test_a_visit_goes_to_the_public_address_and_survives_a_failure(capsys):
    seen, noon = [], lambda: datetime(2026, 12, 24, 12, tzinfo=timezone.utc)

    class Client:
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def get(self, address):
            seen.append(address)
            if len(seen) == 2:
                raise OSError
            return type('Answer', (), {'status_code': 502 if len(seen) == 3 else 200})

    keeper = hosted.StayAwake(SITE + '/', Client, noon)
    assert [keeper.visit() for _ in range(4)] == [True, False, False, True]
    assert set(seen) == {SITE + '/health'} and re.findall(r'failed \((\w+)\)', capsys.readouterr().out) == ['OSError', '502']
    asleep = hosted.StayAwake(SITE, Client, lambda: datetime(2026, 12, 26, 22, tzinfo=timezone.utc))
    assert asleep.visit() is False and len(seen) == 4


def test_a_failed_visit_is_repeated_before_the_site_falls_asleep(monkeypatch):
    waits, results, often, soon = [], iter([True, False, False, True]), hosted.VISIT_EVERY, hosted.VISIT_AGAIN
    keeper = hosted.StayAwake(SITE)
    monkeypatch.setattr(keeper, 'visit', lambda: next(results))
    monkeypatch.setattr(keeper.stop, 'wait', lambda seconds: waits.append(seconds) or len(waits) > 4)
    keeper._loop()
    assert waits == [often, often, soon, soon, often] and often + 4 * soon < 15 * 60


def test_visits_repeat_only_when_switched_on(pages, monkeypatch):
    visits = []
    monkeypatch.setattr(hosted, 'VISIT_EVERY', .01)
    monkeypatch.setattr(hosted, 'VISIT_AGAIN', .01)
    monkeypatch.setattr(hosted.StayAwake, 'visit', lambda self: visits.append(self.stop) or len(visits) > 2 and self.stop.set())
    client(pages)
    sleep(.2)
    assert not visits
    client(pages, STAY_AWAKE='on')
    assert wait_for(lambda: len(visits) == 3)


def test_it_starts_the_price_checks_itself_only_when_switched_on(pages, monkeypatch):
    threads, starts, waits = [], [], []
    monkeypatch.setattr(hosted, 'Thread', lambda target, args, daemon: SimpleNamespace(start=lambda: threads.append((target, args))))
    client(pages)
    assert not threads
    app, _ = client(pages, TRACKER_RUNS='on')
    assert threads == [(hosted.run_by_itself, (app.app.state.runs, app.app.state.stop_runs))]

    def wait(pause):  # The server stops after the third run.
        waits.append(pause)
        return len(waits) > 3
    # Not in a thread: one that outlives this test would start a real run in the next ones.
    hosted.run_by_itself(SimpleNamespace(start=lambda: starts.append(1)), SimpleNamespace(wait=wait))
    assert len(starts) == 3 and waits == [60, 3600, 3600, 3600]


def test_its_own_start_and_one_from_github_together_are_one_run(monkeypatch):
    from threading import Event
    ran, finish = [], Event()

    class SlowChecker:
        def __init__(self, *args, **options): pass
        def run(self):
            ran.append(1)
            finish.wait(5)
            return {'due': 1, 'checked': 1}
    monkeypatch.setattr(hosted, 'Checker', SlowChecker)
    runs = hosted.Runs(lambda: None, True)
    with ThreadPoolExecutor(8) as pool:
        assert {a['status'] for a in pool.map(lambda _: runs.start(), range(8))} == {'running'}
    finish.set()
    assert wait_for(lambda: runs.last['status'] == 'done') and len(ran) == 1


def wait_for(done):
    for _ in range(200):
        if done():
            return True
        sleep(.02)
    return False

def test_the_password_calls_are_there_and_need_the_browser_proof(pages):
    _, web = client(pages)
    for path in ('forgot', 'reset'):
        assert web.post('/api/browser/auth/password/' + path, json={'email': 'a@example.com'}).status_code == 403


def test_the_bots_messages_get_in_only_with_the_secret_and_may_be_long(pages, monkeypatch):
    monkeypatch.setattr('backend.app.tracker.routes.load_keys', lambda: {'TELEGRAM_BOT': 'on', 'TELEGRAM_BOT_TOKEN': 't'})
    _, web = client(pages)
    path = '/api/tracker/telegram/webhook'
    assert web.post(path, json={'update_id': 1}).status_code == 404
    assert web.post(path, json={'x': 'x' * 100_000}).status_code == 404
    assert web.post(path, json={'x': 'x' * 300_000}).status_code == 413
    assert web.get(path).status_code == 404


class FakeTelegram:
    def __init__(self, fail=0):
        self.asked, self.fail = [], fail

    def __call__(self):
        import httpx2
        return httpx2.Client(transport=httpx2.MockTransport(self.answer))

    def answer(self, request):
        import httpx2, json
        self.asked.append((str(request.url), json.loads(request.content)))
        return httpx2.Response(500 if len(self.asked) <= self.fail else 200, json={'ok': True, 'result': True})


def test_the_bot_is_switched_on_and_off(capsys):
    from backend.app.tracker.telegram import webhook_secret
    environ, waits = {'TELEGRAM_BOT_TOKEN': 'private-token', 'TELEGRAM_BOT': 'on'}, []
    web = FakeTelegram(fail=1)
    assert hosted.switch_bot(environ, SITE, b'k' * 40, web, waits.append)
    address, body = next(one for one in reversed(web.asked) if one[0].endswith('/setWebhook'))
    assert address.endswith('/setWebhook') and body['url'] == SITE + '/api/tracker/telegram/webhook'
    assert body['secret_token'] == webhook_secret(b'k' * 40, 'private-token') and 'private-token' not in body['secret_token']
    assert body['allowed_updates'] == ['message', 'callback_query'] and waits == [0, 20]
    off = FakeTelegram()
    assert hosted.switch_bot(environ | {'TELEGRAM_BOT': 'off'}, SITE, b'k' * 40, off, waits.append)
    assert [a.rsplit('/', 1)[1] for a, _ in off.asked] == ['deleteWebhook', 'deleteMyCommands']
    assert 'private-token' not in capsys.readouterr().out


def test_the_bot_introduces_itself_once():
    import httpx2
    import json
    from backend.app.tracker import telegram
    about, asked = {'short_description': 'Something old'}, []

    def answer(request):
        method = request.url.path.rsplit('/', 1)[1]
        asked.append((method, request.content))
        if method == 'setMyShortDescription':
            about.update(json.loads(request.content))
        return httpx2.Response(200, json={'ok': True, 'result': dict(about) if method == 'getMyShortDescription' else True})
    with httpx2.Client(transport=httpx2.MockTransport(answer)) as web:
        assert telegram.introduce(web, 't', lambda: [7]) and not telegram.introduce(web, 't', lambda: 1 / 0)
    cleared = [json.loads(content) for name, content in asked if name == 'deleteMyCommands']
    assert {'scope': {'type': 'chat', 'chat_id': 7}, 'language_code': ''} in cleared and len(cleared) == 6
    asked = [one for one in asked if one[0] != 'deleteMyCommands']
    names = [name for name, _ in asked]
    assert names == ['getMyShortDescription', 'setMyName', 'setMyDescription', 'setMyProfilePhoto', 'setMyShortDescription', 'getMyShortDescription']
    assert json.loads(asked[1][1]) == {'name': 'BuyYet'}
    assert b'\xff\xd8\xff' in asked[3][1] and b'attach://picture' in asked[3][1] and b'image/jpeg' in asked[3][1]
    assert len(telegram.DESCRIPTION) <= 512 and len(telegram.ABOUT) <= 120
    assert all(len(name) <= 32 and 3 <= len(words) <= 256 for name, words in telegram.COMMANDS)


def test_the_old_address_only_sends_people_to_the_new_one(pages, monkeypatch):
    for name in ('Runs', 'StayAwake', 'switch_bot', 'SharedEngine'):
        monkeypatch.setattr(hosted, name, None)
    app = hosted.create({'DATABASE_URL': DATABASE, 'BROWSER_CSRF_KEY': 'k' * 40, 'TRACKER_RUNS': 'on', 'STAY_AWAKE': 'on',
                         'TELEGRAM_BOT': 'on', 'TELEGRAM_BOT_TOKEN': 't', 'MOVED_TO': 'https://new.example.com/'}, pages)
    with TestClient(app, base_url=SITE, follow_redirects=False) as web:
        assert web.get('/health').json() == {'status': 'moved'}
        for path in ('/', '/p/abc', '/?a=1&b=%20x', '//evil.example', '/%0d%0aSet-Cookie:%20a=b'):
            answer = web.get(SITE + path)
            assert answer.status_code == 308 and answer.headers['cache-control'] == 'no-store'
            assert answer.headers['location'].lower() == 'https://new.example.com' + path.lower() and 'set-cookie' not in answer.headers
    with pytest.raises(ValueError):
        hosted.create({'MOVED_TO': 'http://new.example.com'}, pages)


def test_a_copy_without_the_setting_leaves_the_bot_alone(pages, monkeypatch):
    switched = []
    monkeypatch.setattr(hosted, 'switch_bot', lambda *a, chats: switched.append(a[0]['TELEGRAM_BOT']))
    client(pages, TELEGRAM_BOT_TOKEN='t')
    client(pages, TELEGRAM_BOT='on')
    sleep(.1)
    assert not switched
    client(pages, TELEGRAM_BOT_TOKEN='t', TELEGRAM_BOT='on')
    assert wait_for(lambda: switched == ['on'])


PERSON = {'user-agent': 'Mozilla/5.0 (Windows NT 10.0) Chrome/143.0'}


def test_visits_are_added_up_without_the_address(pages):
    app, web = client(pages)
    counting = app.app.state.audience
    def open_page(page, address='203.0.113.7', **headers):
        return web.post('/api/tracker/visit', json={'page': page}, headers=PERSON | {'cf-connecting-ip': address} | headers).status_code
    assert [open_page('home'), open_page('home'), open_page('demo'), open_page('home', '203.0.113.8')] == [204] * 4
    day = counting.day
    wanted = {f'visits:{day}:people': 2, f'visits:{day}:home': 3, f'visits:{day}:demo': 1}
    assert counting.waiting == wanted and '203.0.113' not in repr(vars(counting))
    # Search engines, other websites and unknown pages add nothing.
    assert open_page('home', **{'user-agent': 'Googlebot/2.1'}) == open_page('home', **{'sec-fetch-site': 'cross-site'}) == 204
    assert open_page('secret') == 422 and web.get('/api/tracker/visit').status_code == 404
    for _ in range(100):
        open_page('home', '203.0.113.9')
    assert counting.waiting[f'visits:{day}:home'] == 3 + audience.PAGES_PER_PERSON and counting.waiting[f'visits:{day}:people'] == 3


def test_a_new_day_forgets_who_came_and_a_failed_save_loses_nothing(monkeypatch):
    counting, asked = audience.Audience(), []
    counting.save(lambda: asked.append(1))
    assert not asked  # Nobody came, so the database can sleep.
    counting.note('home', '203.0.113.7')
    key, waiting = counting.key, dict(counting.waiting)
    counting.save(lambda: 1 / 0)
    assert counting.waiting == waiting
    monkeypatch.setattr(audience, 'today', lambda: counting.day + timedelta(days=1))
    counting.note('home', '203.0.113.7')
    assert counting.key != key and len(counting.people) == 1 and len(counting.waiting) == 4


def test_nobody_can_fill_the_memory(monkeypatch):
    monkeypatch.setattr(audience, 'PEOPLE_PER_DAY', 3)
    monkeypatch.setattr(audience, 'PAGES_PER_DAY', 6)
    counting = audience.Audience()
    for n in range(20):
        counting.note('home', f'203.0.113.{n}')
    assert len(counting.people) == 3 and sorted(counting.waiting.values()) == [3, 6]


def test_visits_are_saved_when_the_server_stops_and_after_a_price_check(pages, monkeypatch):
    saved = []
    app, _ = client(pages)
    monkeypatch.setattr(app.app.state.audience, 'save', lambda engine: saved.append(1))
    with TestClient(app):
        assert not saved
    assert saved == [1]
    app.app.state.runs._run()  # Without a database the check itself fails.
    assert saved == [1, 1]
