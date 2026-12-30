"""Whole days of the tracker on a clock of its own. See pretend.py.

The site lives as it does online: it looks for due products a minute after its start and then every hour, GitHub asks as well,
and it rests from 3 to 6 on two nights a week, or longer when the first calls in the morning are lost. Prices move, people come
and go, services fail. In the end every message is compared with the prices of the pretend shops: none may be missing, wrong, late
or twice.
"""
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import os
import re
import secrets
from uuid import uuid4

from fastapi.testclient import TestClient
import httpx2
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.app.auth.models import AuthSession, PasswordCredential
from backend.app.auth.security import hash_password, token_digest
from backend.app.browser.config import BrowserSettings
from backend.app.database.models import User
from backend.app.hosted import awake_at
from backend.app.main import create_app
from backend.app.tracker import limits, shops, showcase
from backend.app.tracker.checker import Checker
from backend.app.tracker.models import TrackerAlert, TrackerEmail, TrackerFact, TrackerItem, TrackerPrice, TrackerTelegram
from backend.tests.integration.pretend import BREVO, BRIGHT, FLIPKART, HOUR, INDIA, QUICK, TELEGRAM, Clock, Line, Services, Thing, dice, moving
from backend.tests.integration.test_tracker_postgresql import wipe

pytestmark = pytest.mark.db_integration
PASSWORD = hash_password('Fictional tracker password 42!')  # Slow on purpose, so only once.
KEYS = {name: 'x' for name in ('BRIGHTDATA_API_KEY', 'SCRAPEDO_API_KEY', 'SERPAPI_API_KEY', 'CLAIR_API_KEY', 'ASA_API_KEY', 'TELEGRAM_BOT_TOKEN',
                               'BREVO_API_KEY')} | {'MAIL_FROM': 'site@example.com'}
SITE = BrowserSettings('https://localhost:5173', b'k' * 40)
PLACE = '700001'
MONDAY = datetime(2027, 1, 25, 6, 1, tzinfo=INDIA)
ON_TARGET, RESTOCKED, DROPPED = 'At or below your target price', 'Back in stock', 'Price dropped'
SEEDS = range(1, 1 + int(os.environ.get('WHOLE_DAYS', 2)))  # WHOLE_DAYS=100 looks at a hundred different weeks.


class Town:
    """The site, its visitors and everything around them."""
    def __init__(self, databases, clock, services, client, http, people):
        self.databases, self.clock, self.services, self.client, self.http = databases, clock, services, client, http
        self.users, self.tokens = people
        self.lines, self.watches, self.runs, self.pages = [], {}, [], []
        self.next_run, self.started, self.awake = None, None, False
        self.plans, self.made, self.crashes, self.crashed = [], {}, 0, []  # crashes: how often the server stops in the middle of a run

    # What people do

    def call(self, method, path, who, **options):
        return self.client.request(method, '/api/tracker' + path, headers={'Authorization': 'Bearer ' + self.tokens[who]}, **options)

    def add(self, who, thing, **settings):
        """As the page does: the product is saved, and then the page asks for its first price."""
        answer = self.call('POST', '/products', who, json={'product': shops.url(thing.code)} | {name: str(value) for name, value in settings.items() if value is not None})
        if answer.status_code != 201:
            return answer
        found = answer.json()
        self.watches[found['id']] = {'who': who, 'code': thing.code, 'pin': settings.get('pin'), 'events': [(self.clock.now, 'target', settings.get('target'))]}
        if found['checked_at'] is None:
            self.call('POST', f"/products/{found['id']}/check", who)
        return answer

    def join(self, watch_id, other):
        """Follow it at the second shop as well, as the page does."""
        mine = self.watches[watch_id]
        found = self.call('POST', f'/products/{watch_id}/shops/find', mine['who'], json={'product': shops.url(other.code)})
        assert found.status_code == 200, found.text
        self.clock.move(seconds=2)
        mine['other'] = other.code
        mine['events'].append((self.clock.now, 'joined', other.code))
        answer = self.call('POST', f'/products/{watch_id}/shops', mine['who'], json={'asin': found.json()['asin']})
        assert answer.status_code == 200, answer.text

    def change(self, watch_id, **settings):
        """The clock moves a little, so that what happened before and after can be told apart."""
        mine = self.watches[watch_id]
        self.clock.move(seconds=1)
        answer = self.call('PATCH', f'/products/{watch_id}', mine['who'], json={name: value if value is None or type(value) is bool else str(value) for name, value in settings.items()})
        assert answer.status_code == 200, answer.text
        mine['events'] += [(self.clock.now, name, value) for name, value in settings.items()]
        self.clock.move(seconds=1)

    def remove(self, watch_id):
        mine = self.watches[watch_id]
        assert self.call('DELETE', f'/products/{watch_id}', mine['who']).status_code == 204
        mine['events'].append((self.clock.now, 'removed', True))

    # The server

    def checker(self):
        return Checker(self.databases.application, self.http, KEYS, site=SITE, out=lambda line: self.lines.append((self.clock.now, line)))

    def start(self):
        """What hosted.Runs.start does."""
        if self.started is not None and (self.clock.now - self.started).total_seconds() < 600:
            return
        self.started = self.clock.now
        if self.crashes and self.chance.random() < self.crashes:
            self.services.crash_at = self.clock.now + timedelta(seconds=self.chance.uniform(1, 60))
        try:
            self.runs.append((self.clock.now, self.checker().run()))
        except SystemExit:
            self.crashed.append(self.clock.now)
            self.wake()
        self.services.crash_at = None
        for id, *alert in self.rows(select(TrackerAlert.id, TrackerAlert.created_at, TrackerAlert.user_id, TrackerAlert.message)):
            self.made.setdefault(id, alert)  # As it was written. One that waits is brought up to date later.

    def wake(self):
        self.awake, self.started, self.next_run = True, None, self.clock.now + timedelta(seconds=110)

    def live(self, *, days=0, hours=0):
        """Let time pass until then. Everything that is due happens in its order."""
        end = self.clock.now + timedelta(days=days, hours=hours)
        while True:
            here = self.clock.here
            night = here.replace(hour=3, minute=10, second=0, microsecond=0)
            soon = []
            if self.awake:
                soon += [(self.next_run, 'run'), (night if night > here else night + timedelta(days=1), 'sleep')]
            else:
                soon.append((self.morning, 'wake'))
            soon.append((self.next_timer(), 'timer'))
            if self.plans:
                soon.append((min(at for at, _ in self.plans), 'plan'))
            at, what = min(soon, key=lambda one: one[0])
            if at > end:
                return self.clock.until(end)
            self.clock.until(at)
            if what == 'run':
                self.next_run += HOUR
                self.start()
            elif what == 'sleep':
                if not awake_at(at):  # Only on some nights
                    self.awake = False
                    self.morning = at.replace(hour=6, minute=0, second=20) + timedelta(minutes=self.chance.choice([0, 2, 5, 15, 60]))
            elif what == 'wake':
                self.wake()
            elif what == 'timer':  # GitHub. It never asks while the site rests, see price-checks.yml.
                self.timer = at
                if self.awake:
                    self.start()
            else:
                plan = min(self.plans, key=lambda one: one[0])
                self.plans.remove(plan)
                if self.awake:
                    plan[1]()

    timer = None

    def next_timer(self):
        after = max(self.clock.now, self.timer or self.clock.now) + timedelta(seconds=1)
        at = after.astimezone(UTC).replace(minute=37, second=0, microsecond=0)
        while at < after or at.hour not in range(0, 19, 3):
            at += HOUR
        return at

    # What was saved

    def rows(self, statement):
        with Session(self.databases.application) as session:
            return session.execute(statement).all()

    def prices(self):
        found = {}
        for code, at, price in self.rows(select(TrackerItem.asin, TrackerPrice.checked_at, TrackerPrice.price).join(
                TrackerPrice, TrackerPrice.item_id == TrackerItem.id).order_by(TrackerPrice.checked_at)):
            found.setdefault(code, []).append((at, price))
        return found

    def by_bright_data(self, code, before, at):
        """Whether the price saved at this moment came from Bright Data. before: when the one before it was saved."""
        return any(host == BRIGHT and name == code and (before is None or before < moment) and moment <= at for moment, host, name, *_ in self.services.seen)


@pytest.fixture
def town(databases, monkeypatch):
    """town(seed, products): the site just woke up on a Monday."""
    monkeypatch.setattr(showcase, 'PRODUCTS', ())
    opened, users = [], []

    def build(seed, things, people=4, start=MONDAY, *, mail=()):
        chance, clock = dice(seed), Clock(monkeypatch, start.astimezone(UTC))
        services = Services(clock, things(chance) if callable(things) else things, chance)
        users.extend(uuid4() for _ in range(people))
        tokens = [secrets.token_urlsafe(32) for _ in range(people)]
        wipe(databases, users)
        now = clock.now
        with databases.application.begin() as c:
            for who, (user, token) in enumerate(zip(users, tokens)):
                c.execute(User.__table__.insert().values(id=user, email=f'fictional-town-{user.hex}@example.com', created_at=now, updated_at=now))
                c.execute(PasswordCredential.__table__.insert().values(user_id=user, password_hash=PASSWORD))
                c.execute(AuthSession.__table__.insert().values(id=uuid4(), user_id=user, token_digest=token_digest(token), created_at=now, expires_at=now + timedelta(days=99)))
                c.execute(TrackerTelegram.__table__.insert().values(user_id=user, chat_id=100 + who))
                if who in mail:
                    c.execute(TrackerEmail.__table__.insert().values(user_id=user, confirmed_at=now, since=now))
        app = create_app(database_settings=databases.app_target.settings, browser_settings=SITE)
        http = httpx2.Client(transport=httpx2.MockTransport(services))
        client = TestClient(app)
        app.state.tracker_client, app.state.tracker_keys = http, KEYS
        opened.extend([client, http])
        client.__enter__()
        found = Town(databases, clock, services, client, http, (users, tokens))
        found.chance = chance
        found.wake()
        return found

    try:
        yield build
    finally:
        for one in opened:
            one.__exit__(None, None, None) if isinstance(one, TestClient) else one.close()
        wipe(databases, users)


def things(count, days, *, pins=False, start=MONDAY, odd=True):
    """So many products of both shops."""
    def make(chance):
        found = []
        for n in range(count):
            usual = chance.choice([249, 799, 1599, 4999, 18990, 74999]) * chance.uniform(.8, 1.2)
            code = f'itm{n:013x}-SIMULATED{n:07d}' if n % 4 == 3 else f'B0SIM{n:05d}'
            one = Thing(code, f'Pretend product {n}', moving(chance, start, days, usual))
            if pins and chance.random() < .7:
                one.there[PLACE] = moving(chance, start, days, usual)
            one.everyday = not (odd and n % 5 == 2)  # As the two phones whose everyday reply has no price.
            one.usual = usual
            found.append(one)
        return found
    return make


def words_of(town, watch, at):
    return next(words for moment, chat, words in town.services.told if moment == at and chat == 100 + watch['who'])


def codes(watch):
    return [watch['code'], *([watch['other']] if watch.get('other') else [])]


def story(town, watch):
    """Everything that happened to one product of one person, in its order, for a look at what went wrong."""
    rows = []
    for code in codes(watch):
        shop = f'[{shops.shop(code)}] ' if watch.get('other') else ''
        rows += [(at, f'{shop}{host.split(".")[1]:12} says {price}' + (f' at {pin}' if pin else '')) for at, host, name, price, pin in town.services.seen if name == code]
        rows += [(at, f'{shop}SAVED {price}') for at, price in town.prices().get(code, [])]
        rows += [(at, 'log: ' + line) for at, line in town.lines if line.startswith(code)]
        rows += [(at, f'{shop}TOLD ' + ' | '.join(words.split('\n')[:1] + words.split('\n')[2:-1])) for at, chat, words in town.services.told
                 if chat == 100 + watch['who'] and shops.code_in(words) == code]
    rows += [(at, f'MAILED {subject}') for at, subject, _, code, _ in by_mail(town, watch['who']) if code in codes(watch)]
    rows += [(at, f'{what} = {value}') for at, what, value in watch['events']]
    rows += [(start, f'{host} away until {end.astimezone(INDIA):%d %H:%M}: {kind}') for host, start, end, kind in town.services.outages]
    return '\n'.join(['', str({name: watch[name] for name in ('who', 'code', 'pin')})] + [f'{at.astimezone(INDIA):%d %H:%M:%S}  {words}' for at, words in sorted(rows, key=lambda row: row[0])])


def told(town, who, code):
    """(moment, reason, price) of every message in Telegram about one product."""
    found = []
    for at, chat, words in town.services.told:
        if chat == 100 + who and shops.code_in(words) == code:
            price = re.search(r'^Price: ₹([\d,.]+)$', words, re.M)
            found.append((at, words.split('\n')[0], Decimal(price[1].replace(',', ''))))
    return found


def due(town, watch, heard=()):
    """What this person should have been told, worked out once more from the saved prices and what they set.
    Only for a product at one shop and without a PIN code. heard: the moment and the price of each message about their target,
    for somebody who is not always reached: a message that waited tells the price of the moment it arrives."""
    events, found, heard = list(watch['events']), [], list(heard)
    target, paused, alerted, was, start, last = None, False, None, None, events[0][0], None
    for at, price in town.prices().get(watch['code'], []):
        while events and events[0][0] <= at:
            _, what, value = events.pop(0)
            if what == 'removed':
                return found
            target, paused = (value and Decimal(str(value)) if what == 'target' else target), (value if what == 'paused' else paused)
            alerted = None  # Every change starts anew.
        main, last = town.by_bright_data(watch['code'], last, at), at
        before, now = was, (price is not None, price if price is not None else was and was[1])
        while heard and heard[0][0] < at:
            alerted = heard.pop(0)[1] if alerted is not None else heard.pop(0) and None
        if main:
            was = now
        if at < start or paused:
            continue
        if not main:  # Only a target that was reached, and only when another service agrees. Flipkart has no other one.
            if before is not None and target and price is not None and price <= target and (alerted is None or price < alerted or not before[0]) and not watch['code'].startswith('itm'):
                found.append((at, ON_TARGET, price)); alerted = price
            continue
        if target and price is not None and price <= target:
            if alerted is None or price < alerted or (before and not before[0]):
                found.append((at, ON_TARGET, price)); alerted = price
        elif price is not None:
            alerted = None
            if before and not before[0]:
                found.append((at, RESTOCKED, price))
            elif target is None and before and before[1] is not None and price < before[1]:
                found.append((at, DROPPED, price))
    return found


def compare(town):
    """Every message of everybody without a PIN code against due(). Returns how many were compared."""
    count = 0
    for watch in town.watches.values():
        if watch['pin']:
            continue
        others = [one for one in town.watches.values() if one is not watch and (one['who'], one['code']) == (watch['who'], watch['code'])]
        assert not others, 'Added twice, so told() cannot tell them apart.'
        should, got = due(town, watch), told(town, watch['who'], watch['code'])
        assert [row[1:] for row in got] == [row[1:] for row in should], story(town, watch)
        for (at, *_), (sent, *_) in zip(should, got):
            assert timedelta(0) <= sent - at < timedelta(minutes=20), story(town, watch)
        count += len(got)
    return count


def report(town):
    """For a look at what happened: pytest -s with REPORT=1."""
    if not os.environ.get('REPORT'):
        return
    print()
    for host in sorted({host for _, host, _ in town.services.asked}):
        print(f'{host:28}', used_a_day(town, host))
    for code, rows in sorted(town.prices().items()):
        print(f'{code:36}', len(rows), 'checks, hours apart:', ' '.join(f'{gap:.1f}' for gap in gaps(town, code)))
    print(len(town.runs), 'runs;', len(town.services.told), 'messages;', len(town.services.mails), 'emails;', len(town.lines), 'lines in the log')
    kinds = {}
    for *_, words in town.services.told:
        kinds[words.split('\n')[0]] = kinds.get(words.split('\n')[0], 0) + 1
    print(kinds)
    failed = {}
    for _, line in town.lines:
        if not re.search(r': (in stock|out of stock)', line):
            failed[re.sub(r'^\S+: ', '', line)] = failed.get(re.sub(r'^\S+: ', '', line), 0) + 1
    print(failed)


def used_a_day(town, host):
    found = {}
    for at, name, _ in town.services.asked:
        if name == host:
            found[f'{at:%Y-%m-%d}'] = found.get(f'{at:%Y-%m-%d}', 0) + 1
    return found


def gaps(town, code):
    """Hours between two saved prices of one product."""
    moments = [at for at, _ in town.prices()[code]]
    return [(later - before) / HOUR for before, later in zip(moments, moments[1:])]


@pytest.mark.parametrize('seed', SEEDS)
def test_three_days_bring_every_message_once_and_no_wrong_one(town, seed):
    town = town(seed, things(14, 4))
    chance, all_things = town.chance, list(town.services.things.values())
    for who in range(4):
        for thing in chance.sample(all_things, 5):
            target = chance.choice([None, round(thing.usual * chance.uniform(.75, 1))])
            assert town.add(who, thing, target=target).status_code == 201
            town.clock.move(minutes=chance.uniform(1, 9))
    for hour in range(4, 70, 3):  # People change things during the days.
        def something():
            watch_id = chance.choice(list(town.watches))
            mine = town.watches[watch_id]
            if mine['events'][-1][1] == 'removed':
                return
            thing = town.services.things[mine['code']]
            chance.choice([lambda: town.change(watch_id, target=round(thing.usual * chance.uniform(.75, 1))),
                           lambda: town.change(watch_id, target=None),
                           lambda: town.change(watch_id, paused=chance.random() < .5),
                           lambda: town.call('POST', f'/products/{watch_id}/check', mine['who']),
                           lambda: town.call('POST', f'/products/{watch_id}/check', mine['who']),
                           lambda: chance.random() < .2 and town.remove(watch_id)])()
        town.plans.append((town.clock.now + HOUR * hour, something))
    town.live(days=3)
    report(town)
    assert compare(town) > 5
    for thing in all_things:
        if any(watch['code'] == thing.code and watch['events'][-1][1] != 'removed' for watch in town.watches.values()):
            assert max(gaps(town, thing.code)) < 9.2, (thing.code, gaps(town, thing.code))  # Six hours, and the rest at night.
    assert max(used_a_day(town, BRIGHT).values()) <= limits.BRIGHTDATA_PER_DAY
    assert all(awake_at(at) or at.astimezone(INDIA).hour == 3 for at, _ in town.runs)


def settle_in(town, *, each=5, target=(.75, 1), pin=None):
    """Everybody follows some products from the first morning on."""
    chance = town.chance
    for who in range(len(town.users)):
        for thing in chance.sample(list(town.services.things.values()), each):
            goal = None if target is None or chance.random() < .2 else round(thing.usual * chance.uniform(*target))
            assert town.add(who, thing, target=goal, pin=pin).status_code == 201
            town.clock.move(minutes=chance.uniform(1, 5))


@pytest.mark.parametrize('seed', SEEDS)
def test_when_a_price_service_fails_for_hours_nothing_is_missed_or_told_twice(town, seed):
    town = town(seed, things(10, 5, odd=seed % 2))
    settle_in(town)
    chance, begin = town.chance, town.clock.now
    for host, hours in ((BRIGHT, 14), (BRIGHT, 3), (BRIGHT, 26), (QUICK, 9), (FLIPKART, 9)):
        start = begin + HOUR * chance.uniform(2, 60)
        town.services.outages.append((host, start, start + HOUR * hours, chance.choice([500, 429, 402, 'closed', 'lost'])))
    town.live(days=4)
    report(town)
    assert compare(town) > 3
    assert max(used_a_day(town, BRIGHT).values()) <= limits.BRIGHTDATA_PER_DAY


def no_repeats(town, watch):
    """A target is told again only for a lower price, or after the price was above it, sold out, or the person changed something."""
    last = None
    for at, reason, price in told(town, watch['who'], watch['code']):
        if reason != ON_TARGET:
            continue
        if last is not None:
            before, was = last
            rows = [seen for seen in town.services.seen if seen[2] == watch['code'] and before - timedelta(minutes=9) < seen[0] <= at]
            goal = next(value for moment, what, value in reversed(watch['events']) if what == 'target' and moment <= at)
            changed = any(before - timedelta(minutes=9) < moment <= at for moment, *_ in watch['events'])
            assert price < was or changed or any(seen[3] is None or seen[3] > goal for seen in rows), story(town, watch)
        last = at, price


@pytest.mark.parametrize('seed', SEEDS)
def test_prices_at_a_pin_code_are_told_as_they_are_there(town, seed):
    town = town(seed, things(8, 7, pins=True))
    settle_in(town, each=4, pin=PLACE)
    town.live(days=6)
    report(town)
    count = 0
    for watch in town.watches.values():
        goal, thing = watch['events'][0][2], town.services.things[watch['code']]
        got = told(town, watch['who'], watch['code'])
        for at, chat, words in town.services.told:
            if chat != 100 + watch['who'] or shops.code_in(words) != watch['code']:
                continue
            reason, price = words.split('\n')[0], Decimal(re.search(r'^Price: ₹([\d,.]+)$', words, re.M)[1].replace(',', ''))
            count += 1
            around = {thing.price(at - timedelta(minutes=back), PLACE) for back in range(20)}
            if f'Confirmed for PIN {PLACE}' in words:
                assert price in around, (at, price, around, words)
            if reason == ON_TARGET:
                assert price <= goal, words
                assert f'onfirmed for PIN {PLACE}' in words
                assert 'Not confirmed' not in words, words  # Every service worked.
        no_repeats(town, watch)
        # Whenever it was cheap enough for everybody and there for more than 30 hours, they know.
        for start, end, low in cheap(thing, goal, town.clock.now) if goal else ():
            hears = [at for at, reason, price in got if reason == ON_TARGET and at <= end]
            assert hears, (start, end, low, story(town, watch))
    assert count
    for host, limit in ((QUICK, limits.SCRAPEDO_PER_MONTH), (FLIPKART, limits.SERPAPI_PER_MONTH)):
        assert all(used <= limit for (name, _), used in town.services.used.items() if name == host)


def cheap(thing, goal, now, *, hours=30):
    """(start, end, price) of every time in which it cost at most `goal` for everybody and at the PIN code, for so many hours."""
    start = moment = thing.prices.moments[0]
    start = None
    while moment < now:
        prices = thing.price(moment), thing.price(moment, PLACE)
        if None not in prices and max(prices) <= goal:
            start = start or moment
            if moment - start >= HOUR * hours and moment > MONDAY + HOUR * hours:
                yield start, moment, max(prices)
                start = None
                while moment < now and None not in (prices := (thing.price(moment), thing.price(moment, PLACE))) and max(prices) <= goal:
                    moment += HOUR / 4
        else:
            start = None
        moment += HOUR / 4


@pytest.mark.parametrize('seed', SEEDS)
def test_a_full_house_stays_within_the_free_checks(town, seed):
    start = datetime(2027, 1, 30, 6, 1, tzinfo=INDIA)  # Over the end of a month.
    town = town(seed, things(60, 4, start=start, pins=True), people=12, start=start)
    every, chance = list(town.services.things.values()), town.chance
    for n, thing in enumerate(every):
        if n and n % 20 == 0:
            town.live(hours=24 - (town.clock.now - start).total_seconds() / 3600 % 24)  # 25 new ones a day for everybody
        assert (answer := town.add(n % 12, thing, target=round(thing.usual * .85), pin=chance.choice([None, PLACE]))).status_code == 201, answer.text
    extra = town.add(0, Thing('B0SIMEXTRA', 'One too many', Line([start], [100])))
    assert extra.status_code == 409
    town.live(days=2)
    report(town)
    assert max(used_a_day(town, BRIGHT).values()) <= limits.BRIGHTDATA_PER_DAY
    for thing in every:  # Twice a day each.
        assert max(gaps(town, thing.code)[-3:]) < 16, (thing.code, gaps(town, thing.code))
    compare(town)


def rounds(town, watch, *, apart=timedelta(minutes=10)):
    """The prices of both shops as [(start, {code: price} before, [(at, code, price) of this round])]. Both are read in the same run,
    so what counts for the person is what they cost before it and after it."""
    since = next(at for at, what, _ in watch['events'] if what == 'joined')
    saved = sorted((at, code, price) for code in codes(watch) for at, price in town.prices().get(code, []))
    known, found = {code: None for code in codes(watch)}, []
    for at, code, price in saved:
        if at < since:
            known[code] = price
        elif found and at - found[-1][2][-1][0] < apart:
            found[-1][2].append((at, code, price))
        else:
            for _, name, was in found[-1][2] if found else ():
                known[name] = was
            found.append((at, dict(known), [(at, code, price)]))
    return found


def best(prices):
    return min((price for price in prices.values() if price is not None), default=None)


@pytest.mark.parametrize('seed', SEEDS)
def test_two_shops_are_told_as_one_product_by_the_better_price(town, seed):
    town = town(seed, pairs(8, 6))
    chance, every = town.chance, list(town.services.things.values())
    for who in range(4):
        for thing in chance.sample(every[::2], 3):
            goal = None if chance.random() < .4 else round(thing.usual * chance.uniform(.8, 1))
            answer = town.add(who, thing, target=goal)
            assert answer.status_code == 201, answer.text
            town.clock.move(minutes=chance.uniform(1, 4))
            town.join(answer.json()['id'], every[every.index(thing) + 1])
            town.clock.move(minutes=chance.uniform(1, 4))
    town.live(days=5)
    report(town)
    count = 0
    for watch in town.watches.values():
        goal = watch['events'][0][2] and Decimal(watch['events'][0][2])
        got = sorted((at, reason, price, code) for code in codes(watch) for at, reason, price in told(town, watch['who'], code))
        since = next(at for at, what, _ in watch['events'] if what == 'joined')
        told_price = next((price for at, _, price, _ in got if goal and at < since), None)  # Joining alone is no news.
        got = [row for row in got if row[0] > since]
        for start, before, saves in rounds(town, watch):
            after = before | {code: price for _, code, price in saves}
            was, now = best(before), best(after)
            heard = [row for row in got if start <= row[0] < saves[-1][0] + timedelta(minutes=9)]
            got = [row for row in got if row not in heard]
            tale = lambda: f'{was} -> {now}, target {goal}, known {told_price}, heard {[row[1:] for row in heard]}, round of {start.astimezone(INDIA):%d %H:%M}' + story(town, watch)  # noqa: E731
            reached = goal is not None and now is not None and now <= goal
            should = (ON_TARGET if reached and (told_price is None or now < told_price or was is None) else
                      RESTOCKED if was is None and now is not None and not reached else
                      DROPPED if goal is None and None not in (was, now) and now < was else None)
            assert [row[1:3] for row in heard] == ([(should, now)] if should else []), tale()
            for at, _, price, code in heard:
                assert after[code] == price, tale()
                other, = (one for one in codes(watch) if one != code)
                assert f'On {shops.shop(other)}: ' + (f'₹{after[other]:,.2f}' if after[other] else 'sold out') in words_of(town, watch, at), tale()
            told_price = (min(now, told_price) if told_price is not None and was is not None else now) if reached else None if now is not None else told_price
            count += len(heard)
        assert not got, (got, story(town, watch))
    assert count > 5


@pytest.mark.parametrize('seed', SEEDS)
def test_two_shops_with_a_pin_code_tell_only_what_is_so_there(town, seed):
    town = town(seed, pairs(6, 7, pins=True))
    chance, every, services = town.chance, list(town.services.things.values()), town.services
    for who in range(4):
        for thing in chance.sample(every[::2], 2):
            answer = town.add(who, thing, target=round(thing.usual * chance.uniform(.85, 1.05)), pin=PLACE)
            town.clock.move(minutes=chance.uniform(1, 4))
            town.join(answer.json()['id'], every[every.index(thing) + 1])
            town.clock.move(minutes=chance.uniform(1, 4))
    town.live(days=6)
    report(town)
    count = 0
    for watch in town.watches.values():
        goal, since = watch['events'][0][2], next(at for at, what, _ in watch['events'] if what == 'joined')
        shown = {code: services.things[code] for code in codes(watch)}
        got = sorted((at, reason, price, code) for code in shown for at, reason, price in told(town, watch['who'], code))
        targets = [row for row in got if row[1] == ON_TARGET]
        for at, _, price, code in targets:
            words, around = words_of(town, watch, at), [at - timedelta(minutes=back) for back in range(20)]
            assert price <= goal and price in {shown[code].price(moment, PLACE) for moment in around}, (at, price, code, story(town, watch))
            assert f'\nConfirmed for PIN {PLACE}' in words, words
            count += 1
        for (one, _, old, _), (two, _, new, _) in zip(targets, targets[1:]):
            # The same or a worse price is only news when the one before was gone: too dear or sold out at both shops, as far as anybody could see.
            seen = {code: [row[3] for row in services.seen if row[2] == code and one - timedelta(minutes=9) < row[0] <= two] for code in shown}
            assert new < old or one < since < two or any(None in prices or max(prices) > goal for prices in seen.values()), (one, two, story(town, watch))
        for code, thing in shown.items():
            for start, end, low in cheap(thing, goal, town.clock.now):
                assert [at for at, _, price, _ in targets if at <= end], (code, start, end, low, story(town, watch))
    assert count
    assert all(used <= {QUICK: limits.SCRAPEDO_PER_MONTH, FLIPKART: limits.SERPAPI_PER_MONTH}.get(name, 9999) for (name, _), used in services.used.items())


def pairs(count, days, *, pins=False, start=MONDAY):
    """The same product at both shops, one after the other. Their prices move by themselves, around the same amount."""
    def make(chance):
        found = []
        for n in range(count):
            usual = chance.choice([249, 799, 4999, 74999]) * chance.uniform(.8, 1.2)
            for code in (f'B0PAIR{n:04d}', f'itm{n:013x}-PAIRED{n:010d}'):
                one = Thing(code, f'Pretend product {n}', moving(chance, start, days, usual, sold_out=.2, every=(4, 60)))
                if pins and chance.random() < .7:
                    one.there[PLACE] = moving(chance, start, days, usual, sold_out=.2, every=(4, 60))
                one.usual = usual
                found.append(one)
        return found
    return make


EVERYTHING = {'lowest': True, 'big_drop': True, 'new_seller': True, 'weekly': True}


def extra_for(town, watch, at, price, wanted):
    """What the choices of a person add at this check, worked out once more."""
    days = [(moment, was) for moment, was in town.prices()[watch['code']] if moment < at and was is not None]
    reasons, week = [], [was for moment, was in days if moment > at - timedelta(days=7)]
    if wanted.get('lowest') and len({moment.astimezone(INDIA).date() for moment, _ in days}) >= 7 and price < min(was for _, was in days):
        reasons.append('Lowest price so far')
    if wanted.get('big_drop') and week:
        top = max(week)
        after = min(week[max(n for n, was in enumerate(week) if was == top):])
        if int((top - price) * 10 / top) > int((top - after) * 10 / top):
            reasons.append(f'Price down {int((top - price) * 100 / top)}% this week')
    if wanted.get('new_seller'):
        sellers = [name for moment, name in town.rows(select(TrackerFact.checked_at, TrackerFact.seller).join(TrackerItem, TrackerItem.id == TrackerFact.item_id)
                                                      .where(TrackerItem.asin == watch['code']).order_by(TrackerFact.checked_at)) if moment <= at]
        if len(sellers) > 1 and sellers[-1] not in sellers[:-1]:
            reasons.append('New seller')
    return reasons[0] if reasons else None


def due_with(town, watch, wanted, heard):
    """due(), with the messages somebody turned on besides."""
    plain, found, last = {at: (reason, price) for at, reason, price in due(town, watch, heard)}, [], None
    for at, price in town.prices()[watch['code']]:
        main, last = town.by_bright_data(watch['code'], last, at), at
        reason = plain.get(at, (None,))[0]
        if at > watch['events'][0][0] and main and price is not None and reason in (None, DROPPED):
            reason = extra_for(town, watch, at, price, wanted) or reason
        if reason:
            found.append((at, reason, price))
    return found


def by_mail(town, who):
    """(moment, subject, price, product, content) of every email to one person."""
    address, found = f'fictional-town-{town.users[who].hex}@example.com', []
    for at, sent in town.services.mails:
        if sent['to'] == [{'email': address}]:
            price = re.search(r'Price: <b>₹([\d,.]+)</b>', sent['htmlContent'])
            code = next((shops.code_in(link.replace('&amp;', '&')) for link in re.findall('href="([^"]+)"', sent['htmlContent']) if 'amazon.in' in link or 'flipkart.com' in link), None)
            found.append((at, sent['subject'], price and Decimal(price[1].replace(',', '')), code, sent['htmlContent']))
    return found


def by_telegram(town, who):
    found = []
    for at, chat, words in town.services.told:
        if chat == 100 + who:
            price = re.search(r'^Price: ₹([\d,.]+)$', words, re.M)
            found.append((at, words.split('\n')[0], price and Decimal(price[1].replace(',', '')), shops.code_in(words), words))
    return found


@pytest.mark.parametrize('seed', SEEDS)
def test_two_weeks_with_every_kind_of_message(town, seed):
    """0: Telegram, all kinds. 1: Telegram with quiet nights. 2: only email. 3: both, with long quiet hours. 4: both."""
    town = town(seed, things(8, 14), people=5, mail=(2, 3, 4))
    chance, begin, services = town.chance, town.clock.now, town.services
    ways = {0: [by_telegram], 1: [by_telegram], 2: [by_mail], 3: [by_telegram, by_mail], 4: [by_telegram, by_mail]}
    wanted = {0: EVERYTHING, 1: EVERYTHING | {'quiet_from': 22, 'quiet_until': 8}, 2: EVERYTHING, 3: {'quiet_from': 20, 'quiet_until': 11, 'weekly': True}, 4: {'big_drop': True}}
    assert town.call('DELETE', '/telegram', 2).status_code == 204
    for who, choices in wanted.items():
        assert town.call('PATCH', '/alerts', who, json=choices).status_code == 200
    for thing in services.things.values():
        for name in ('Second shop', 'First shop', 'Third shop'):
            thing.sellers.then(max(thing.sellers.moments[-1], begin) + HOUR * chance.uniform(10, 120), name)
    settle_in(town, each=4)
    troubles = {TELEGRAM: (500, 429, 'closed'), BREVO: (500, 429, 'closed', 'lost')}
    for host, hours in ((TELEGRAM, 6), (TELEGRAM, 15), (BREVO, 6), (BREVO, 15), (BREVO, 3)):
        start = begin + HOUR * chance.uniform(20, 290)
        services.outages.append((host, start, start + HOUR * hours, chance.choice(troubles[host])))
    town.crashes = .05
    town.live(days=13, hours=12)
    report(town)
    prices, now = town.prices(), town.clock.now
    away = lambda host, at: services.away(host, at) is not None  # noqa: E731
    crashed = lambda at: any(timedelta(0) <= at - crash < 2 * HOUR for crash in town.crashed)  # noqa: E731
    free = lambda who, host, at: not (is_quiet(wanted[who], at) or away(host, at) or crashed(at) or at.astimezone(INDIA).hour in (3, 4, 5, 6))  # noqa: E731
    count = {}
    for watch in town.watches.values():
        who, code, goal = watch['who'], watch['code'], watch['events'][0][2]
        made = sorted((at, words.split('\n')[0], Decimal(re.search(r'^Price: ₹([\d,.]+)$', words, re.M)[1].replace(',', '')))
                      for at, user, words in town.made.values() if user == town.users[who] and shops.code_in(words) == code)
        arrived = sorted((at, paid) for way in ways[who] for at, words, paid, about, _ in way(town, who) if about == code and words.startswith((ON_TARGET, 'Buy it')))
        targets = [at for at, reason, _ in made if reason == ON_TARGET]
        heard = [next((row for row in arrived if start < row[0] < end), None) for start, end in zip(targets, [*targets[1:], now + HOUR])]
        should = due_with(town, watch, wanted[who], list(filter(None, heard)))
        tale = lambda *facts: '\n'.join(['', *(f'{name}: ' + ' | '.join(f'{row[0].astimezone(INDIA):%d %H:%M:%S} {row[1]} {row[2]}' for row in rows) for name, rows in  # noqa: E731
                                         (('should', should), ('made', made), *facts)), story(town, watch)])
        waited = any(not any(start <= row[0] < start + HOUR / 2 for row in way(town, who) if row[3] == code) for start, *_ in made for way in ways[who])
        assert waited or [row[1:] for row in made] == [row[1:] for row in should], tale()
        for way in ways[who]:
            host, got = TELEGRAM if way is by_telegram else BREVO, [row for row in way(town, who) if row[3] == code]
            quiet = 'quiet_from' in wanted[who]
            at_once = [row for row in should if not any(host == name and start - HOUR < row[0] < end + HOUR for name, start, end, _ in services.outages)
                       and not any(timedelta(0) <= crash - row[0] + HOUR < 2 * HOUR for crash in town.crashed)]
            for at, words, price, *_ in got:
                saved = [(moment, was) for moment, was in prices[code] if moment <= at]
                assert saved[-1][1] == price, tale((way.__name__, got))  # What it says is so at that moment.
                assert not quiet or not is_quiet(wanted[who], at), tale((way.__name__, got))
                if 'target' in words or words.startswith('Buy it'):
                    assert price <= goal, tale((way.__name__, got))
            if not quiet:
                for at, reason, price in at_once:
                    assert any(timedelta(0) <= sent - at < timedelta(minutes=30) and paid == price for sent, _, paid, *_ in got), tale((way.__name__, got), ('missed', [(at, reason, price)]))
            assert len(got) <= len(made), tale((way.__name__, got))
            targets = [row for row in got if row[1].startswith((ON_TARGET, 'Buy it'))]
            for (one, _, old, *_), (two, _, new, *_) in zip(targets, targets[1:]):  # None twice.
                assert new < old or any(price is None or price > goal for at, price in prices[code] if one < at < two), tale((way.__name__, got))
            # Whoever can be reached knows of every price at the target within about an hour, by one of their ways.
            known, streak = None, []
            for (at, price), (after, _) in zip(prices[code], [*prices[code][1:], (now, None)]):
                streak = [*streak, at] if goal and price is not None and price <= goal else []
                moments = [moment for moment in (at + HOUR / 4 * n for n in range(1, int((after - at) / HOUR * 4))) if free(who, host, moment)]
                if streak and at > watch['events'][0][0] and len(moments) > 12 and town.by_bright_data(code, None, at):
                    heard = [paid for sent, paid in arrived if streak[0] <= sent <= moments[-1]]
                    assert heard and min(heard) <= price, tale((way.__name__, got), ('not known', [(at, reason, price)]))
        count[who] = count.get(who, 0) + len(made)
    # One summary for each of the two Sundays from 10 AM on, as soon as they can be reached, with the prices of that moment, and by every way.
    sundays = [day for day in ((begin.astimezone(INDIA) + timedelta(days=n)).replace(hour=10, minute=0) for n in range(14)) if f'{day:%a}' == 'Sun' and begin < day < now]
    for who in (0, 1, 2, 3):
        for way in ways[who]:
            weeks = [row for row in way(town, who) if row[1].startswith('Your week')]
            assert len(weeks) == len(sundays) == 2, [(row[0], row[1]) for row in weeks]
            for (at, *_), sunday in zip(weeks, sundays):
                first = next(moment for moment in (sunday + HOUR / 4 * n for n in range(200)) if free(who, TELEGRAM if way is by_telegram else BREVO, moment))
                assert sunday < at < first + HOUR * 1.3, (way.__name__, at, first)
            for at, *_, words in weeks:
                for watch in town.watches.values():
                    if watch['who'] == who:
                        last = [was for moment, was in prices[watch['code']] if moment <= at][-1]
                        assert (f'₹{last:,.0f}' if last else 'Sold out.') in words, (at, last, words)
    assert min(count.values()) > 2, count


def is_quiet(wanted, at):
    start, end, hour = wanted.get('quiet_from'), wanted.get('quiet_until'), at.astimezone(INDIA).hour
    return start is not None and (hour >= start or hour < end)
