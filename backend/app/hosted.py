"""The public site on Render:  uvicorn --factory backend.app.hosted:create --no-proxy-headers

Serves the built pages and only the API calls those pages use. Everything private comes from
environment variables. Anything not listed in ALLOWED answers 404, including the sample and
local-only pages, the API that hands out tokens, and the generated API documentation.
"""
import asyncio
import base64
from datetime import datetime, timedelta, timezone
import hashlib
from ipaddress import ip_address, ip_network
import mimetypes
import os
from pathlib import Path
import re
import secrets
from threading import Event, Lock, Thread
from time import monotonic, sleep

from fastapi import APIRouter, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from .auth.config import AuthSettings
from .browser.config import BrowserSettings
from .database.config import DatabaseSettings
from .database.safety import Target, assert_permissions, hosted_database
from .database.session import build_engine, build_session_factory, session_scope
from .main import create_app
from .tracker import audience, sharing, showcase, telegram
from .tracker.checker import Checker
from .tracker.providers import http_client, load_keys

PAGES = Path(__file__).resolve().parents[2] / 'frontend' / 'dist'
ID = '[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}'
ALLOWED = [(set(methods.split()), re.compile(path)) for methods, path in (
    ('GET HEAD', r'/(?:health|favicon\.svg|manifest\.webmanifest|touch-icon\.png|cover\.png|icon-[a-z0-9-]{1,20}\.png|assets/[A-Za-z0-9._-]+)?'),
    ('GET HEAD', r'/(?:robots\.txt|sitemap\.xml)'),
    ('GET', r'/api/browser/auth/csrf'),
    ('POST', r'/api/browser/auth/(?:register|login|logout)'),
    ('POST', r'/api/browser/auth/password/(?:forgot|reset)'),
    ('POST', r'/api/browser/auth/email/(?:confirm|stop)'),
    ('GET HEAD', r'/p/[A-Za-z0-9._-]{1,80}'),  # Anything in that shape gets a page, so a link cut short is explained.
    ('GET', r'/api/auth/(?:me|sessions)'),
    ('DELETE', rf'/api/auth/sessions/{ID}'),
    ('POST', r'/api/auth/(?:logout-all|change-password|delete-account)'),
    ('GET POST', r'/api/tracker/products'),
    ('PATCH DELETE', rf'/api/tracker/products/{ID}'),
    ('GET', rf'/api/tracker/products/{ID}/(?:history|details)'),
    ('POST DELETE', rf'/api/tracker/products/{ID}/share'),
    ('POST', rf'/api/tracker/products/{ID}/bought'),
    ('GET POST', rf'/api/tracker/products/{ID}/shops'),
    ('POST', rf'/api/tracker/products/{ID}/shops/find'),
    ('DELETE', rf'/api/tracker/products/{ID}/shops/[A-Za-z0-9-]{{10,33}}'),
    ('GET', r'/api/tracker/bought'),
    ('PATCH DELETE', rf'/api/tracker/bought/{ID}'),
    ('GET', r'/api/tracker/shared/[A-Za-z0-9]{22}'),
    ('GET', r'/api/tracker/(?:updates|demo)'),
    ('POST', rf'/api/tracker/products/{ID}/check'),
    ('POST', r'/api/tracker/telegram/(?:link|confirm)'),
    ('DELETE', r'/api/tracker/telegram'),
    ('POST', r'/api/tracker/telegram/webhook'),
    ('POST DELETE', r'/api/tracker/email'),
    ('GET PATCH', r'/api/tracker/alerts'),
    ('POST', r'/api/tracker/visit'),
    ('GET POST', r'/api/tracker/run'),
    ('GET', r'/api/tracker/cutouts/[0-9a-f]{22}\.webp'),
    ('POST', rf'/api/tracker/cutouts/(?:next|{ID})'),
)]
# The pages of the site have a # in their address, which people leave out when they type one. Every page of route.ts is here,
# except the links in emails, which nobody types.
TYPED = re.compile(r'(/(?:home|products|updates|bought|settings|login|register|forgot|demo|privacy|live|account|dashboard|watchlist|account/watchlist'
                   r'|demo/updates|(?:products|demo)/[A-Za-z0-9-]{1,40}))/?')
# Any other address that looks like a page gets one that says there is nothing. Files, the server's own addresses and odd ones get a short answer.
LIKE_A_PAGE = re.compile(r'/(?!(?:api|assets|p)(?:/|$))[A-Za-z0-9_-]{1,80}(?:/[A-Za-z0-9_-]{1,80}){0,3}/?')
LARGEST_BODY = 16 * 1024
LARGEST_UPDATE = 256 * 1024  # Telegram repeats a refused message for hours, so even its longest must fit.
LARGEST_CUTOUT = 360 * 1024  # A picture of 260 KB, written as text
RUN_AT_MOST_EVERY = 600  # Seconds
SAME_FOR = 120  # Seconds. How long an answer is kept for the same request.
SAME_AT_MOST = 1000  # Answers, so that nobody can fill the memory with them.
VISIT_EVERY = 600  # Seconds. Render puts a free site to sleep after 15 minutes without a visit.
VISIT_AGAIN = 60  # After a failed one
INDIA = timezone(timedelta(hours=5, minutes=30))
ASLEEP = range(3, 6)  # From 3 to 6 in the morning in India
REST_DAYS = 6, 0  # Only on Sunday and Monday. That is the weekend in America, where it is afternoon then.
FIRST_RUN_AFTER = 60  # Seconds. After an update the old server is gone by then.
RUN_EVERY = 3600  # Seconds. Asking more often would keep the free database awake for nothing.


class FrontDoor:
    """The first thing a request meets. Render ends HTTPS and forwards plain HTTP with extra headers.

    Cloudflare, in front of every Render site, sets CF-Connecting-IP itself, so a visitor cannot
    choose it. X-Forwarded-For can be started by the visitor, so it is never used. Cloudflare documents
    this and Render does not promise it, so without the header a visitor has no address, instead of the
    one of Render's own server that everybody would share. The log says once which of the two is true.
    """
    def __init__(self, app, page_headers, at_the_end=lambda: None, nothing=None):
        self.app, self.page_headers, self.first, self.told, self.at_the_end, self.nothing = app, page_headers, None, set(), at_the_end, nothing
        self.answers = {}  # See once()

    def note(self, visitor):
        """Says it without any address. Two different visitors prove that they are told apart."""
        self.first = self.first or visitor
        words = ('Visitors cannot be told apart: their addresses do not arrive.' if visitor is None
                 else 'Visitors can be told apart by their addresses.' if visitor != self.first else None)
        if words and words not in self.told:
            self.told.add(words)
            print(words, flush=True)

    async def __call__(self, scope, receive, send):
        if scope['type'] == 'lifespan':
            async def receive_end():
                message = await receive()
                if message['type'] == 'lifespan.shutdown':
                    await run_in_threadpool(self.at_the_end)
                return message
            return await self.app(scope, receive_end, send)
        if scope['type'] != 'http':
            return  # No websockets here.
        headers = {}
        for name, value in scope['headers']:
            headers.setdefault(name, value)
        scope = dict(scope)
        if headers.get(b'x-forwarded-proto', b'').split(b',')[0].strip() == b'https':
            scope['scheme'] = 'https'
        visitor = visitor_address(headers.get(b'cf-connecting-ip', b''))
        scope['client'] = (visitor, 0) if visitor is not None else None
        if scope['path'].startswith('/api/'):  # Render's own health checks may come from inside, without an address.
            self.note(visitor)

        async def send_safely(message):
            if message['type'] == 'http.response.start':
                present = {name.lower() for name, _ in message.get('headers', [])}
                extra = [(name, value) for name, value in self.page_headers if name not in present]
                if scope['path'].startswith(('/api/', '/p/')):  # Search engines may read these to show the home page, but never list them.
                    extra.append((b'x-robots-tag', b'noindex'))
                if b'cache-control' not in present:
                    kept = scope['path'].startswith('/assets/') and message['status'] == 200
                    extra.append((b'cache-control', b'public, max-age=31536000, immutable' if kept else b'no-cache'))
                message = {**message, 'headers': [*message.get('headers', []), *extra]}
            await send(message)

        async def refuse(status, detail):
            await JSONResponse({'detail': detail}, status)(scope, receive, send_safely)

        if not any(scope['method'] in methods and path.fullmatch(scope['path']) for methods, path in ALLOWED):
            if scope['method'] in {'GET', 'HEAD'}:
                if page := TYPED.fullmatch(scope['path'].lower()):  # Phones start with a capital. Only a page of this list, so the answer never leads to another site.
                    return await Response(status_code=302, headers={'location': '/#' + page[1]})(scope, receive, send_safely)
                if self.nothing is not None and LIKE_A_PAGE.fullmatch(scope['path']):
                    return await Response(self.nothing, 404, media_type='text/html')(scope, receive, send_safely)
            return await refuse(404, 'Not found.')
        if scope['method'] in {'GET', 'HEAD'}:
            return await self.app(scope, receive, send_safely)
        body, more = b'', True
        largest = (LARGEST_UPDATE if scope['path'] == '/api/tracker/telegram/webhook'
                   else LARGEST_CUTOUT if scope['path'].startswith('/api/tracker/cutouts/') else LARGEST_BODY)
        while more:  # Read it here, so an endless upload cannot fill the small server's memory.
            message = await receive()
            if message['type'] == 'http.disconnect':
                return
            body += message.get('body', b'')
            more = message.get('more_body', False)
            if len(body) > largest:
                return await refuse(413, 'Too large.')
        given = False

        async def receive_body():
            nonlocal given
            if given:
                return await receive()
            given = True
            return {'type': 'http.request', 'body': body, 'more_body': False}

        proof = headers.get(b'x-csrf-token')
        if not proof:  # Telegram and GitHub have none. They say themselves when something comes again.
            return await self.app(scope, receive_body, send_safely)
        same = hashlib.sha256(repr((scope['method'], scope['path'], proof, headers.get(b'cookie'), body)).encode()).digest()
        await self.once(same, scope, receive_body, send_safely)

    async def once(self, same, scope, receive, send):
        """When a connection breaks before the answer, browsers such as Chrome send the request again by themselves. The page has
        a new proof for every change, so the same request with the same proof is that same change. It is not done twice: it waits
        for the first answer and gets it too."""
        while (earlier := self.answers.get(same)) is not None:
            if messages := await asyncio.shield(earlier):
                for message in messages:
                    await send(message)
                return
        if len(self.answers) >= SAME_AT_MOST:
            return await self.app(scope, receive, send)
        loop, messages = asyncio.get_running_loop(), []
        answer = self.answers[same] = loop.create_future()

        async def send_and_keep(message):
            messages.append(message)
            if message['type'] == 'http.response.body' and not message.get('more_body', False):
                answer.set_result(messages)
                loop.call_later(SAME_FOR, self.answers.pop, same, None)
            await send(message)
        try:
            await self.app(scope, receive, send_and_keep)
        finally:
            if not answer.done():  # It ended without an answer, so the next one is done anew.
                del self.answers[same]
                answer.set_result(None)


def visitor_address(value):
    """One name per visitor for the login limits. A home IPv6 line has a whole /64, so it counts as one."""
    try:
        address = ip_address(value.decode('ascii').strip())
    except ValueError:
        return None
    if address.version == 6:
        if address.ipv4_mapped:
            return str(address.ipv4_mapped)
        return str(ip_network((address, 64), strict=False).network_address)
    return str(address)


def page_headers(index):
    """Only our own files may run. The one small script inside the page is allowed by its exact content."""
    scripts = re.findall(r'<script>(.*?)</script>', index, re.DOTALL)
    hashes = ''.join(f" 'sha256-{base64.b64encode(hashlib.sha256(s.encode()).digest()).decode()}'" for s in scripts)
    return [(name.encode(), value.encode()) for name, value in (
        ('content-security-policy', '; '.join((
            "default-src 'self'", f"script-src 'self'{hashes}", "style-src 'self'",
            "img-src 'self' data: https://m.media-amazon.com https://images-eu.ssl-images-amazon.com https://rukmini1.flixcart.com https://rukmini2.flixcart.com https://rukminim1.flixcart.com https://rukminim2.flixcart.com",
            "object-src 'none'", "base-uri 'none'", "frame-ancestors 'none'", "form-action 'self'"))),
        ('strict-transport-security', 'max-age=31536000'),
        ('referrer-policy', 'same-origin'),
        ('x-content-type-options', 'nosniff'),
        ('x-frame-options', 'DENY'),
    )]


class SharedEngine:
    """One connection pool for the whole server, opened and checked at the first request that needs it."""
    def __init__(self, settings):
        self.settings, self.lock, self.engine = settings, Lock(), None

    def __call__(self):
        if self.settings is None:
            raise RuntimeError('The database is not set up yet.')
        with self.lock:
            if self.engine is None:
                engine = build_engine(self.settings)
                try:
                    with engine.connect() as connection:
                        assert_permissions(connection, Target(self.settings, self.settings.url.database,
                                                              'stocktracker_app', 'hosted', 'application'))
                except Exception:
                    engine.dispose()
                    raise
                self.engine = engine
            return self.engine


class Runs:
    """Starts the price checks, every hour by itself and when GitHub Actions asks.

    The address needs no key: it only checks products that are due, so asking more often changes
    nothing and spends nothing. TRACKER_RUNS=on turns it on. Keep it off while another copy sends alerts.
    """
    def __init__(self, engine, on, site=None, also=lambda: None):
        self.engine, self.on, self.site, self.also = engine, on, site, also
        self.lock, self.started, self.last = Lock(), None, {'status': 'off'}
        if on:
            self.last = {'status': 'waiting'}

    def start(self):
        with self.lock:
            now = monotonic()
            if (self.on and self.last['status'] != 'running'
                    and (self.started is None or now - self.started >= RUN_AT_MOST_EVERY)):
                self.started, self.last = now, {'status': 'running'}
                Thread(target=self._run, daemon=True).start()
            return self.last

    def _run(self):
        try:
            with http_client() as client:
                result = Checker(self.engine(), client, load_keys(), site=self.site,
                                 out=lambda line: print(line, flush=True)).run()
            last = {'status': 'busy'} if result is None else {
                'status': 'failed' if result['due'] and not result['checked'] else 'done', **result}
        except Exception as error:
            print(f'The run stopped early ({type(error).__name__}).', flush=True)
            last = {'status': 'failed'}
        try:
            self.also()
        except Exception as error:  # The prices are saved already.
            print(f'The work after the run failed ({type(error).__name__}).', flush=True)
        with self.lock:
            self.last = last


def run_by_itself(runs, stop):
    """Look for due products soon after the start and then every hour, so prices do not wait for GitHub.

    It is safe next to GitHub or a second server: only one run at a time gets the lock in the database,
    and a product that was just checked is not due again for hours.
    """
    pause = FIRST_RUN_AFTER
    while not stop.wait(pause):
        runs.start()
        pause = RUN_EVERY


def awake_at(now):
    here = now.astimezone(INDIA)
    return here.hour not in ASLEEP or here.weekday() not in REST_DAYS


class StayAwake:
    """Visits the site's own public address, so people do not wait a minute for it to wake up.

    Render gives 750 free hours a month to all services of one account together, and stops every one of
    them when they run out. A long month has 744. Sleeping 3 hours on two nights a week uses about 722 of them.
    The other 28 are for the old address, which every new version and every old link starts for a quarter of an hour.
    A sleeping site cannot visit itself, so in the morning a person, GitHub or another service has to wake it.
    One call is rarely enough: Render answers most calls to a sleeping site with a page of its own (502) and
    starts nothing, whoever calls. So whatever wakes it has to ask again and again until it is there.
    The visit does not use the database.
    """
    def __init__(self, origin, client=http_client, now=lambda: datetime.now(timezone.utc)):
        self.address, self.client, self.now, self.stop = origin.rstrip('/') + '/health', client, now, Event()

    def visit(self):
        if not awake_at(self.now()):
            return False
        try:
            with self.client() as client:
                answer = client.get(self.address).status_code
        except Exception as error:  # One failed visit must not end the loop.
            answer = type(error).__name__
        if answer != 200:
            print(f'The visit that keeps the site awake failed ({answer}).', flush=True)
        return answer == 200

    def start(self):
        Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        pause = VISIT_EVERY
        while not self.stop.wait(pause):
            pause = VISIT_EVERY if self.visit() else VISIT_AGAIN


def switch_bot(environ, origin, key, client=http_client, wait=sleep, chats=tuple):
    """TELEGRAM_BOT=on makes Telegram bring messages to this site, and off stops that. Without the setting
    nothing is changed, so a copy started for a test never takes the bot away from the real site."""
    token, wanted = environ.get('TELEGRAM_BOT_TOKEN', '').strip(), environ.get('TELEGRAM_BOT')
    for pause in (0, 20, 120):
        wait(pause)
        try:
            with client() as http:
                if wanted == 'on':
                    telegram.switch_on(http, token, origin, key)
                else:
                    telegram.switch_off(http, token)
            print(f'The Telegram bot is {wanted}.', flush=True)
            break
        except Exception as error:  # Only the kind: the address holds the key.
            print(f'The Telegram bot could not be switched {wanted} ({type(error).__name__}).', flush=True)
    else:
        return False
    if wanted == 'on':
        try:
            with client() as http:
                telegram.introduce(http, token, chats)
        except Exception as error:  # Only its looks: the bot itself works.
            print(f'The bot kept its old picture and description ({type(error).__name__}).', flush=True)
    return True


def with_preview(index, origin):
    """The start page with what LinkedIn, WhatsApp and others show for it. They need full addresses."""
    title, words = 'BuyYet: price alerts for Amazon.in and Flipkart', 'Paste a link and name your price. A message on Telegram or by email comes when it gets there. Free for five products.'
    pairs = (('og:type', 'website'), ('og:site_name', 'BuyYet'), ('og:title', title), ('og:description', words),
             ('og:url', f'{origin}/'), ('og:image', f'{origin}/cover.png'), ('og:image:width', '1200'), ('og:image:height', '630'),
             ('og:image:alt', 'Name your price. A price line falls to its target.'))
    tags = ''.join(f'<meta property="{key}" content="{value}">' for key, value in pairs)
    return index.replace('</head>', tags + f'<meta name="twitter:card" content="summary_large_image"><link rel="canonical" href="{origin}/"></head>', 1)


def for_search_engines(origin):
    """robots.txt and sitemap.xml. What comes after a # is no page of its own to them, so the home page is the only one to list.
    Nothing is closed in robots.txt: they have to read the public product pages and the server's answers to see that those are not to be listed."""
    routes = APIRouter()
    robots = f'User-agent: *\nAllow: /\n\nSitemap: {origin}/sitemap.xml\n'
    sitemap = f'<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url><loc>{origin}/</loc></url></urlset>\n'
    routes.add_api_route('/robots.txt', lambda: Response(robots, media_type='text/plain'), methods=['GET', 'HEAD'], include_in_schema=False)
    routes.add_api_route('/sitemap.xml', lambda: Response(sitemap, media_type='application/xml'), methods=['GET', 'HEAD'], include_in_schema=False)
    return routes


class Moved:
    """The old address. MOVED_TO=https://... sends every visitor to the same page there, so links in old messages
    keep working. This copy then does nothing else: no database, no price checks, no bot. Without it all is as before."""
    def __init__(self, new):
        if not re.fullmatch(r'https://[a-z0-9.-]+', new):
            raise ValueError('MOVED_TO must look like https://example.com')
        self.new = new.encode()

    async def __call__(self, scope, receive, send):
        if scope['type'] == 'lifespan':
            while True:
                kind = (await receive())['type']
                await send({'type': kind + '.complete'})
                if kind == 'lifespan.shutdown':
                    return
        if scope['type'] != 'http':
            return
        if scope['path'] == '/health':  # Render asks this before it trusts a new version.
            return await JSONResponse({'status': 'moved'})(scope, receive, send)
        query = scope.get('query_string', b'')
        to = self.new + (scope.get('raw_path') or b'/') + (b'?' + query if query else b'')
        # no-store: a browser that remembers the move would still follow it after going back.
        headers = [(b'location', to), (b'cache-control', b'no-store'), (b'content-length', b'0')]
        await send({'type': 'http.response.start', 'status': 308, 'headers': headers})
        await send({'type': 'http.response.body', 'body': b''})


def create(environ=None, pages=PAGES):
    environ = os.environ if environ is None else environ
    if environ.get('MOVED_TO'):
        return Moved(environ['MOVED_TO'].rstrip('/'))
    key = environ.get('BROWSER_CSRF_KEY', '').encode()
    if environ.get('DATABASE_URL') or key:
        settings = hosted_database(DatabaseSettings.from_url(environ.get('DATABASE_URL')), 'stocktracker_app')
    else:  # Before any key is set, the pages and the demo work and signing in answers 503.
        print('No keys are set yet: only the pages work.', flush=True)
        settings, key = None, secrets.token_bytes(32)
    origin = environ.get('BROWSER_ORIGIN') or environ.get('RENDER_EXTERNAL_URL') or ''
    engine = SharedEngine(settings)
    application = create_app(database_settings=settings, auth_settings=AuthSettings.from_environment(environ),
        browser_settings=BrowserSettings(origin, key))
    application.state.engine_source = engine
    counting = application.state.audience = audience.Audience()
    def save_visits():
        counting.save(engine)
    def after_a_run():  # The database is awake now. Later it would have to wake up for these.
        save_visits()
        with session_scope(build_session_factory(engine())) as session:
            showcase.remember(application.state, sharing.showcased(session))
    runs = application.state.runs = Runs(engine, environ.get('TRACKER_RUNS') == 'on',
                                         application.state.browser_settings, after_a_run)
    if environ.get('STAY_AWAKE') == 'on' and origin.startswith('https://'):
        StayAwake(origin).start()
    if environ.get('TELEGRAM_BOT') in ('on', 'off') and environ.get('TELEGRAM_BOT_TOKEN') and origin.startswith('https://'):
        Thread(target=switch_bot, args=(environ, origin, key), kwargs={'chats': lambda: telegram.connected(engine())}, daemon=True).start()
    router = APIRouter()
    router.add_api_route('/api/tracker/run', runs.start, methods=['POST'], status_code=202)
    router.add_api_route('/api/tracker/run', lambda: runs.last, methods=['GET'])
    index = (pages / 'index.html').read_text(encoding='utf-8')  # Also turns Windows line ends into plain ones.
    home = with_preview(index, origin.rstrip('/')) if origin else index
    router.add_api_route('/', lambda: Response(home, media_type='text/html'), methods=['GET', 'HEAD'])
    application.include_router(router)
    application.include_router(for_search_engines(origin.rstrip('/')))
    application.include_router(audience.router)
    application.include_router(sharing.pages(index, engine, origin.rstrip('/')))
    mimetypes.add_type('image/webp', '.webp')  # Python 3.12 does not know it, and browsers refuse a picture sent as text.
    application.mount('/', StaticFiles(directory=pages))
    application.state.stop_runs = Event()
    if runs.on:
        Thread(target=run_by_itself, args=(runs, application.state.stop_runs), daemon=True).start()
    return FrontDoor(application, page_headers(index), save_visits, index)
