"""A pretend world for the tracker: a clock of its own, shops whose prices move by the hour, and the services that read them.

With it whole days and weeks pass in seconds, and what people got can be compared with what they should have got.
"""
from bisect import bisect_right
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
import json
import random
from threading import Lock, local
import time
from urllib.parse import parse_qs

import httpx2

from backend.app import hosted
from backend.app.browser import routes as browser_routes
from backend.app.database import base
from backend.app.tracker import bot, cutout_routes, providers, showcase

INDIA = timezone(timedelta(hours=5, minutes=30))
HOUR = timedelta(hours=1)
BRIGHT, QUICK, FLIPKART, CLAIR, ASA, TELEGRAM, BREVO = ('api.brightdata.com', 'api.scrape.do', 'serpapi.com', 'api.clair.im',
                                                        'api.amazonscraperapi.com', 'api.telegram.org', 'api.brevo.com')


class Clock:
    """Everything the site reads the time from. It only moves when it is told to."""
    def __init__(self, monkeypatch, start):
        self.now, self.lock = start, Lock()
        real, clock = datetime, self

        class Kind(type):
            def __instancecheck__(cls, value):
                return isinstance(value, real)

        class Pretend(real, metaclass=Kind):
            @classmethod
            def now(cls, tz=None):
                return clock.now.astimezone(tz)

        for part in (base, providers, browser_routes, hosted):
            monkeypatch.setattr(part, 'datetime', Pretend)
        monkeypatch.setattr(time, 'time', lambda: clock.now.timestamp())
        for part in (hosted, bot, cutout_routes, showcase):
            monkeypatch.setattr(part, 'monotonic', lambda: clock.now.timestamp())

    def move(self, **by):
        with self.lock:
            self.now += timedelta(**by)
            return self.now

    def until(self, moment):
        with self.lock:
            self.now = max(self.now, moment)

    @property
    def here(self):
        return self.now.astimezone(INDIA)


@dataclass
class Line:
    """What something costs from each moment on. None: it cannot be bought."""
    moments: list = field(default_factory=list)
    prices: list = field(default_factory=list)

    def at(self, moment):
        return self.prices[max(0, bisect_right(self.moments, moment) - 1)]

    def then(self, moment, price):
        self.moments.append(moment)
        self.prices.append(price)
        return self


@dataclass
class Thing:
    code: str
    name: str
    prices: Line
    there: dict = field(default_factory=dict)  # {PIN code: Line}, where it costs something else
    sellers: Line = field(default_factory=lambda: Line([datetime(2020, 1, 1, tzinfo=UTC)], ['First shop']))
    everyday: bool = True   # Whether Bright Data's everyday reply has its price
    list_price: int = 99999

    def price(self, moment, pin=None):
        return self.there.get(pin, self.prices).at(moment)


class Services:
    """Every service on the internet that the site talks to."""
    def __init__(self, clock, things, chance):
        self.clock, self.chance = clock, chance
        self.things = {thing.code: thing for thing in things}
        self.asked, self.told, self.mails, self.outages, self.crash_at = [], [], [], [], None
        self.used, self.seen, self.last = {}, [], local()

    def away(self, host, moment):
        return next((kind for name, start, end, kind in self.outages if name == host and start <= moment < end), None)

    def find(self, code):
        return next(thing for known, thing in self.things.items() if known == code or known.endswith('-' + code) or known.startswith(code + '-'))

    def __call__(self, request):
        host, path = request.url.host, request.url.path
        if path == '/trials/free_tier':
            return httpx2.Response(200, json={'is_enabled': True, 'left_credits': 5000 - self.used.get((BRIGHT, f'{self.clock.now:%Y-%m}'), 0)})
        now = self.clock.move(seconds=self.chance.uniform(.3, 4))
        if self.crash_at is not None and now >= self.crash_at:
            raise SystemExit('The server was switched off.')
        kind = self.away(host, now)
        if kind == 'closed':
            raise httpx2.ConnectError('no answer', request=request)
        if kind == 'lost':  # It did what it was asked, and only the answer got lost.
            seen = len(self.seen)
            self.answer(host, path, request, now)
            del self.seen[seen:]
            raise httpx2.ReadTimeout('no answer', request=request)
        if kind:
            self.asked.append((now, host, 'failed'))
            return httpx2.Response(kind, json={})
        return self.answer(host, path, request, now)

    def count(self, now, host, code):
        self.asked.append((now, host, code))
        month = host, f'{now:%Y-%m}'
        self.used[month] = self.used.get(month, 0) + 1

    def answer(self, host, path, request, now):
        ok = lambda body: httpx2.Response(200, json=body)  # noqa: E731
        query = request.url.params
        if host == BRIGHT:
            code = json.loads(request.content)[0]['url'].rsplit('/', 1)[1].replace('?pid=', '-')
            thing, fuller = self.find(code), query['dataset_id'] == providers.BRIGHTDATA_FULLER
            self.count(now, host, thing.code)
            price = thing.price(now)
            if thing.code.startswith('itm'):
                address, _, chosen = thing.code.partition('-')
                self.read(now, host, thing, price)
                return ok([{'sku': address[3:].upper(), 'variant_id': chosen, 'name': thing.name, 'price': price, 'list_price': thing.list_price, 'currency': 'INR',
                            'availability': 1 if price else 2, 'seller_name': thing.sellers.at(now), 'average_customer_review': 4.2, 'number_of_customer_ratings': 321,
                            'image_urls': [f'https://rukminim2.flixcart.com/image/832/832/{chosen.lower()}.jpeg'], 'brand': 'Maker'}])
            if not thing.everyday and not fuller:
                return ok([{'asin': code, 'title': thing.name, 'final_price': None, 'currency': 'INR', 'availability': 'In stock'}])
            self.read(now, host, thing, price)
            more = {'customers_say_topics': [{'topic': 'Quality', 'positive_mentions_count': 40, 'negative_mentions_count': 3, 'topic_description': 'Good.'}],
                    'other_sellers_prices': [], 'is_frequently_returned_item_badge': False} if fuller else {
                    'product_rating_object': {'one_star': 1, 'two_star': 2, 'three_star': 3, 'four_star': 4, 'five_star': 5}}
            return ok([{'asin': code, 'title': thing.name, 'final_price': price, 'initial_price': thing.list_price, 'currency': 'INR', 'rating': 4.1, 'reviews_count': 1234,
                        'availability': 'In stock' if price else 'Currently unavailable.', 'image_url': f'https://m.media-amazon.com/images/I/{code}.jpg',
                        'images': [f'https://m.media-amazon.com/images/I/{code}.jpg'], 'features': ['It is light'], 'buybox_seller': thing.sellers.at(now),
                        'product_details': [{'type': 'Weight', 'value': '200 g'}, {'type': 'Colour', 'value': 'Black'}], 'brand': 'Maker'} | more])
        if host in (QUICK, FLIPKART, CLAIR, ASA):
            thing = self.find(query.get('product_id') or query.get('asin') or query.get('query'))
            pin = query.get('zipcode') or query.get('delivery_zip') or query.get('zip_code')
            self.count(now, host, thing.code)
            price = thing.price(now, pin)
            self.read(now, host, thing, price, pin)
            same = {'asin': thing.code, 'title': thing.name, 'currency': 'INR'}
            if host == QUICK:
                return ok(same | {'name': thing.name, 'price': price or thing.list_price, 'list_price': thing.list_price, 'in_stock': price is not None, 'technical_details': {'ASIN': thing.code, 'Weight': '200 g'},
                                  'images': [{'url': f'https://m.media-amazon.com/images/I/{thing.code}.jpg'}], 'sold_by': thing.sellers.at(now),
                                  'reviews_summary': {'insights': [{'title': 'quality', 'mentions': {'positive': 40, 'negative': 3}, 'summary': 'Good.'}]},
                                  'shipping_info': [f'Deliver to Town {pin}']})
            if host == FLIPKART:
                return ok({'search_information': {'delivery_zip': pin}, 'product_results': {'product_id': query['product_id'], 'title': thing.name,
                    'price': f'₹{price or 1}', 'extracted_price': price or 1, 'extracted_old_price': thing.list_price, 'stock': 'In stock' if price else 'Out of stock', 'deliverable': price is not None,
                    'specifications': [{'items': [{'name': 'Weight', 'value': '200 g'}]}], 'feature_ratings': [{'name': 'Design', 'rating': 4.3}],
                    'ratings': [{'stars': star, 'count': star} for star in range(1, 6)], 'seller': {'name': thing.sellers.at(now)}}})
            if host == CLAIR:
                return ok({'product': same | {'price': price, 'availability': 'In stock' if price else 'Currently unavailable', 'delivery_location': f'Town {pin}'}})
            return ok(same | {'price': price, 'stock': 'In stock' if price else 'Currently unavailable', 'delivery_location': {'zip_code': pin}})
        if host == BREVO:
            if request.method == 'GET':
                return ok({'events': [{'event': 'requests', 'tag': tag} for _, sent in self.mails for tag in sent.get('tags', ())]})
            sent = json.loads(request.content)
            key = sent.get('headers', {}).get('idempotencyKey')
            if key and any(old.get('headers', {}).get('idempotencyKey') == key and now - at < HOUR / 2 for at, old in self.mails):
                return httpx2.Response(400, json={'code': 'duplicate_parameter', 'message': 'Email already sent'})
            self.mails.append((now, sent))
            return httpx2.Response(201, json={'messageId': '<1>'})
        if host == 'api.github.com':
            return httpx2.Response(204)
        assert host == TELEGRAM, host
        body = json.loads(request.content) if request.headers.get('content-type', '').startswith('application/json') else {
            name: values[0] for name, values in parse_qs(request.content.decode('latin-1')).items()}
        if path.endswith('getMe'):
            return ok({'ok': True, 'result': {'username': 'test_bot'}})
        if path.endswith(('sendMessage', 'sendPhoto')):
            self.told.append((now, body['chat_id'], body.get('text') or body.get('caption')))
        return ok({'ok': True, 'result': {'message_id': len(self.told)}})

    def read(self, now, host, thing, price, pin=None):
        """A price that went out to the site."""
        self.seen.append((now, host, thing.code, price, pin))


def moving(chance, start, days, usual, *, sold_out=.08, every=(3, 40), spread=(.7, 1.12)):
    """A price that changes every few hours and is sold out now and then."""
    line, moment = Line(), start - timedelta(days=1)
    while moment < start + timedelta(days=days):
        line.then(moment, None if line.prices and line.prices[-1] and chance.random() < sold_out else max(10, round(usual * chance.uniform(*spread))))
        moment += HOUR * chance.uniform(*every)
    return line


def dice(seed):
    return random.Random(seed)
