"""Alerts that have to wait: for Telegram, for the morning, or for a second look at a PIN code."""
from datetime import datetime, timedelta
import json

import httpx2
import pytest
from sqlalchemy import func, insert, select, text, update
from sqlalchemy.orm import Session

from backend.app.database.base import utc_now
from backend.app.tracker import cards, checker, choices, insight, limits, shops
from backend.app.tracker.checker import SEND_ATTEMPTS
from backend.app.tracker.models import TrackerAlert, TrackerItem, TrackerPrice, TrackerUsage, TrackerWatch
from backend.tests.integration.test_alert_emails_postgresql import SITE, WITH_MAIL, box  # noqa: F401
from backend.tests.integration.test_compare_postgresql import AT_FLIPKART, PINK, start
from backend.tests.integration.test_tracker_postgresql import ASIN, KEYS, OTHER, PIN, Internet, older, world  # noqa: F401

pytestmark = pytest.mark.db_integration


def later(world, hours):  # noqa: F811
    """As if everything so far happened that much earlier."""
    with world.databases.application.begin() as c:
        for table, column in (('alerts', 'created_at'), ('prices', 'checked_at'), ('items', 'checked_at'), ('watches', 'created_at'), ('emails', 'since')):
            c.execute(text(f"UPDATE stocktracker.tracker_{table} SET {column} = {column} - interval '{hours} hours'"))


@pytest.fixture
def on_day(monkeypatch):
    """on_day(2): the checker thinks that it is the day after tomorrow."""
    return lambda days: monkeypatch.setattr(checker, 'utc_now', lambda: utc_now() + timedelta(days=days))


def send_now(world, on_day):  # noqa: F811
    """Alerts are saved with the real time, so they are sent on the real day."""
    on_day(0)
    world.checker().deliver()


def waiting(world):  # noqa: F811
    return world.scalar(select(func.count()).select_from(TrackerAlert).where(TrackerAlert.sent_at.is_(None)))


def texts(world):  # noqa: F811
    return [words for _, words in world.internet.messages]


# A price for one PIN code

def test_a_price_that_falls_only_at_the_pin_is_found_the_next_day(world, monkeypatch, on_day):  # noqa: F811
    world.add(target='1000', pin=PIN); world.link()
    world.internet.pin_price = 1050
    world.run()
    monkeypatch.setitem(KEYS, 'SCRAPEDO_API_KEY', 's')
    world.run()
    assert texts(world) == [] and world.internet.count('api.scrape.do') == 0  # Today's look is used.
    on_day(1)
    world.run(); world.run()
    assert texts(world) == [] and world.internet.count('api.scrape.do') == 1  # Still 1,050 there. Once a day.
    world.internet.pin_price = 990  # The general price stays 1,000.
    on_day(2)
    world.run(); send_now(world, on_day)
    (told,) = texts(world)
    assert 'Price: ₹990.00' in told and f'Confirmed for PIN {PIN}' in told
    assert (world.internet.count('api.scrape.do'), world.internet.count('api.clair.im')) == (2, 1)


def test_looking_again_never_spends_one_time_credit_and_no_answer_is_no_alert(world, on_day):  # noqa: F811
    world.add(target='1000', pin=PIN); world.link()
    world.internet.pin_price = 1050
    world.run()
    on_day(1)
    world.internet.pin_price = 990
    world.run()  # Without Scrape.do nobody may look.
    assert texts(world) == [] and world.internet.count('api.clair.im') == 1
    assert world.scalar(select(TrackerWatch.pin_rejected_price)) == 1000


def test_looking_again_has_a_limit_for_everybody_and_every_product_gets_its_turn(world, monkeypatch, on_day):  # noqa: F811
    monkeypatch.setattr(limits, 'SCRAPEDO_AGAIN_PER_DAY', (3, 2))
    codes = [f'B0TESTPPP{n}' for n in range(4)]
    for code in codes:
        world.add(product=code, target='1000', pin=PIN)
    world.add(1, product='B0TESTPPP9', target='1000', pin='110001')
    world.link(0); world.link(1)
    world.internet.pin_price = 1050
    world.run()
    monkeypatch.setitem(KEYS, 'SCRAPEDO_API_KEY', 's')
    asked = []
    for day in range(1, 7):
        on_day(day)
        world.internet.requests.clear()
        world.run(); world.run()
        asked.append([r.url.params['asin'] for r in world.internet.requests if r.url.host == 'api.scrape.do'])
    assert all(len(one) <= 3 and len(set(one) & set(codes)) <= 2 for one in asked)
    assert {code for one in asked for code in one} == {*codes, 'B0TESTPPP9'}
    assert texts(world) == []


def test_two_people_at_one_pin_need_one_look(world, monkeypatch, on_day):  # noqa: F811
    for who in (0, 1):
        world.add(who, target='1000', pin=PIN); world.link(who)
    world.internet.pin_price = 1050
    world.run()
    monkeypatch.setitem(KEYS, 'SCRAPEDO_API_KEY', 's')
    on_day(1)
    world.internet.pin_price = 980
    world.run(); send_now(world, on_day)
    assert len(texts(world)) == 2 and world.internet.count('api.scrape.do') == 1


def test_two_people_at_one_pin_share_the_look_of_the_day(nearly, on_day):
    nearly.add(1, target='1000', pin=PIN); nearly.link(1)
    for day in (0, 1, 2):
        on_day(day); before = looks(nearly)
        for _ in range(4):
            nearly.run()
        assert looks(nearly) == before + 1


def test_the_second_shop_is_asked_again_at_the_pin_too(world, on_day):  # noqa: F811
    world.link()
    start(world, target='950', pin=PIN, amazon=1000, flipkart=1000)
    world.internet.prices[AT_FLIPKART], world.internet.delivered = 920, False
    world.run()
    before = world.internet.count('serpapi.com')
    on_day(1); world.run(); world.run()
    assert texts(world) == [] and world.internet.count('serpapi.com') == before + 1
    world.internet.delivered = True  # Now it delivers there, for the same price.
    on_day(2); world.run(); send_now(world, on_day)
    (told,) = texts(world)
    assert 'Price: ₹920.00' in told and shops.url(PINK) in told and 'On Amazon: ₹1,000.00' in told and f'Confirmed for PIN {PIN}' in told


def test_a_chosen_message_about_two_shops_still_comes_while_the_pin_refuses(world, monkeypatch, on_day):  # noqa: F811
    world.link()
    world.internet.more = {'buybox_seller': 'Shop A'}
    start(world, target='950', pin=PIN, amazon=1000, flipkart=1000)
    world.call('PATCH', '/alerts', json={'new_seller': True})
    world.internet.prices[ASIN], world.internet.pin_price = 940, 990
    world.run()
    assert texts(world) == [] and world.scalar(select(func.count()).select_from(TrackerWatch).where(TrackerWatch.pin_rejected_price == 940)) == 1
    world.internet.more = {'buybox_seller': 'Shop B'}
    monkeypatch.setitem(KEYS, 'SCRAPEDO_API_KEY', 's')
    on_day(1)
    world.run(); send_now(world, on_day)
    assert [told.split('\n')[0] for told in texts(world)] == ['New seller'] and world.internet.count('api.scrape.do') == 1


# A price that reaches the target at one PIN code only

@pytest.fixture
def nearly(world, monkeypatch):  # noqa: F811
    """1,050 for everybody and a target of 1,000."""
    monkeypatch.setitem(KEYS, 'SCRAPEDO_API_KEY', 's')
    monkeypatch.setitem(KEYS, 'TELEGRAM_BOT_TOKEN', 't')
    world.add(target='1000', pin=PIN); world.link()
    world.internet.price = world.internet.pin_price = 1050
    return world


def looks(world):  # noqa: F811
    return world.internet.count('api.scrape.do')


def test_a_target_reached_only_at_the_pin_is_found_and_told_once(nearly, on_day):
    nearly.run(); nearly.run()
    assert texts(nearly) == [] and looks(nearly) == 1  # Still 1,050 there. Once a day.
    nearly.internet.pin_price = 990
    on_day(1); nearly.run(); send_now(nearly, on_day)
    (told,) = texts(nearly)
    assert told.startswith('At or below your target price\n') and 'Price: ₹990.00' in told and f'Confirmed for PIN {PIN}' in told
    assert 'Without your PIN code: ₹1,050.00' in told
    for day in (2, 3):
        on_day(day); nearly.run(); send_now(nearly, on_day)
    assert len(texts(nearly)) == 1 and looks(nearly) == 4
    nearly.internet.pin_price = 1050  # Over there, and then back again: that is news.
    on_day(4); nearly.run()
    nearly.internet.pin_price = 990
    on_day(5); nearly.run(); send_now(nearly, on_day)
    assert len(texts(nearly)) == 2
    nearly.internet.pin_price = 980  # Lower than they were told.
    on_day(6); nearly.run(); send_now(nearly, on_day)
    assert len(texts(nearly)) == 3 and 'Price: ₹980.00' in texts(nearly)[2]
    assert nearly.internet.count('api.clair.im') == nearly.internet.count('api.amazonscraperapi.com') == 0


def test_far_from_the_target_the_pin_is_asked_once_a_week(nearly, on_day):
    nearly.internet.price = nearly.internet.pin_price = 1500
    nearly.run(); nearly.run()
    first = looks(nearly)
    for day in range(1, 15):
        on_day(day); nearly.run(); nearly.run()
    assert first == 1 and looks(nearly) in (3, 4)  # Two weeks, and what is left of the first one.
    nearly.internet.pin_price = 990
    for day in range(15, 22):
        on_day(day); nearly.run()
    send_now(nearly, on_day)
    (told,) = texts(nearly)
    assert 'Price: ₹990.00' in told and 'Without your PIN code: ₹1,500.00' in told
    before = looks(nearly)  # Told once, so now it is looked at every day, to notice when it ends.
    for day in (22, 23, 24):
        on_day(day); nearly.run(); nearly.run()
    assert looks(nearly) == before + 3 and len(texts(nearly)) == 1


def test_a_message_about_a_far_price_does_not_cost_a_second_look_that_day(nearly):
    nearly.internet.price, nearly.internet.pin_price = 1500, 990
    nearly.run(); nearly.run()
    assert len(texts(nearly)) == 1 and looks(nearly) == 1


def test_one_person_with_a_full_list_gets_every_pin_looked_at_each_day(nearly, on_day):
    codes = [f'B0TESTPPP{n}' for n in range(limits.PRODUCTS_PER_USER - 1)]
    for code in codes:
        nearly.add(product=code, target='1000', pin=PIN)
    for day in (0, 1, 2):
        on_day(day); nearly.internet.requests.clear(); nearly.run(); nearly.run()
        assert sorted(r.url.params['asin'] for r in nearly.internet.requests if r.url.host == 'api.scrape.do') == sorted([ASIN, *codes])


def test_the_busiest_month_leaves_free_checks_for_the_alerts_themselves():
    for month, first, backup, again, left in (
            (limits.SCRAPEDO_PER_MONTH, limits.SCRAPEDO_FIRST_PER_MONTH, limits.SCRAPEDO_BACKUP_PER_MONTH, limits.SCRAPEDO_AGAIN_PER_DAY, 140),
            (limits.SERPAPI_PER_MONTH, limits.SERPAPI_FIRST_PER_MONTH, limits.SERPAPI_BACKUP_PER_MONTH, limits.SERPAPI_AGAIN_PER_DAY, 58)):
        assert month - first - backup - 31 * again[0] == left


@pytest.mark.parametrize('price, target, pin', [(1050, None, PIN), (1050, '1000', None)])
def test_no_look_is_spent_without_a_target_or_without_a_pin(world, monkeypatch, price, target, pin):  # noqa: F811
    monkeypatch.setitem(KEYS, 'SCRAPEDO_API_KEY', 's')
    world.add(target=target, pin=pin); world.link()
    world.internet.price, world.internet.pin_price = price, 990
    world.run(); world.run()
    assert looks(world) == 0 and texts(world) == []


def test_only_the_runs_look_near_the_target_and_never_with_one_time_credit(nearly, monkeypatch, on_day):
    nearly.run()
    watch = nearly.call('GET', '/products').json()['items'][0]['id']
    nearly.internet.pin_price = 990
    on_day(1); nearly.call('POST', f'/products/{watch}/check')
    assert looks(nearly) == 1
    nearly.internet.scrapedo_works = False
    nearly.run()
    assert looks(nearly) == 2 and texts(nearly) == []
    assert nearly.internet.count('api.clair.im') == nearly.internet.count('api.amazonscraperapi.com') == 0
    on_day(2); monkeypatch.setattr(limits, 'SCRAPEDO_AGAIN_PER_DAY', (0.5, 0.5))
    nearly.run()
    assert looks(nearly) == 2


def test_refused_and_near_ones_share_one_small_part(world, monkeypatch, on_day):  # noqa: F811
    codes = [f'B0TESTPPP{n}' for n in range(4)]
    for code in codes:
        world.add(product=code, target='1000', pin=PIN)
    world.link()
    world.internet.pin_price = 1050
    world.internet.prices.update({code: 1050 for code in codes[:2]})
    world.run()
    monkeypatch.setitem(KEYS, 'SCRAPEDO_API_KEY', 's')
    asked = []
    for day in range(1, 5):
        on_day(day); world.internet.requests.clear()
        world.run(); world.run()
        asked.append([r.url.params['asin'] for r in world.internet.requests if r.url.host == 'api.scrape.do'])
    assert all(len(one) <= limits.SCRAPEDO_AGAIN_PER_DAY[1] for one in asked) and {code for one in asked for code in one} == set(codes)


def test_the_price_for_everybody_after_a_message_about_the_pin(nearly, on_day):
    nearly.internet.pin_price = 990
    nearly.run()
    assert len(texts(nearly)) == 1
    nearly.internet.price = 995  # Now everybody pays about that. They know a better one.
    nearly.run()
    assert len(texts(nearly)) == 1
    nearly.internet.price = nearly.internet.pin_price = 950
    nearly.run()
    assert len(texts(nearly)) == 2 and 'Price: ₹950.00' in texts(nearly)[1]


def test_a_waiting_message_about_the_pin_is_looked_at_with_its_own_price(nearly, on_day):
    nearly.internet.telegram_works, nearly.internet.pin_price = False, 990
    nearly.run(); later(nearly, 2)
    nearly.internet.price = 1040  # That says nothing about the PIN code.
    nearly.run()
    nearly.internet.telegram_works = True
    nearly.run()
    (told,) = texts(nearly)
    assert 'Price: ₹990.00' in told and f'Confirmed for PIN {PIN}' in told and 'This was the price on ' in told
    nearly.run()
    assert len(texts(nearly)) == 1


@pytest.mark.parametrize('change', ['pin price', 'price', 'sold out'])
def test_a_waiting_message_about_the_pin_goes_when_it_no_longer_holds(nearly, on_day, change):
    nearly.internet.telegram_works, nearly.internet.pin_price = False, 990
    nearly.run(); later(nearly, 2)
    if change == 'pin price':
        nearly.internet.pin_price = 1050
    elif change == 'price':
        nearly.internet.price = nearly.internet.pin_price = 1500
    else:
        nearly.internet.stock = 'Currently unavailable'
    with nearly.databases.application.begin() as c:  # As if it was asked yesterday.
        c.execute(text("DELETE FROM stocktracker.tracker_usage WHERE name LIKE 'pin-again:%'"))
    nearly.run()
    nearly.internet.telegram_works = True
    nearly.checker().deliver()
    assert texts(nearly) == [] and waiting(nearly) == 0


def test_back_in_stock_at_the_pins_price_is_one_message(nearly, on_day):
    nearly.internet.stock = 'Currently unavailable'
    nearly.run()
    nearly.internet.stock, nearly.internet.pin_price = 'In stock', 990
    nearly.run()
    (told,) = texts(nearly)
    assert told.startswith('Back in stock\n') and 'Price: ₹990.00' in told
    on_day(1); nearly.run(); send_now(nearly, on_day)
    assert len(texts(nearly)) == 1


def test_two_shops_near_the_target_are_told_apart(world, monkeypatch, on_day):  # noqa: F811
    monkeypatch.setitem(KEYS, 'SCRAPEDO_API_KEY', 's')
    world.link()
    start(world, target='950', pin=PIN, amazon=1000, flipkart=1000)
    world.internet.pin_price = 940  # At Amazon. Flipkart asks 1,000 there too.
    on_day(1); world.run(); send_now(world, on_day)
    (told,) = texts(world)
    assert 'Price: ₹940.00' in told and shops.url(ASIN) in told and 'On Flipkart: ₹1,000.00' in told and 'Without your PIN code: ₹1,000.00' in told
    for day in (2, 3):
        on_day(day); world.run(); send_now(world, on_day)
    assert len(texts(world)) == 1  # What Flipkart asks says nothing about Amazon.
    world.internet.pin_price = None
    on_day(4); world.run()
    world.internet.pin_price = 940
    on_day(5); world.run(); send_now(world, on_day)
    assert len(texts(world)) == 2


# Telegram is away

def test_an_alert_outlives_a_long_telegram_outage_and_comes_once(world):  # noqa: F811
    world.add(target='1000'); world.link()
    world.internet.telegram_works = False
    for _ in range(12):
        world.run(); later(world, 1)
    assert waiting(world) == 1 and world.scalar(select(TrackerAlert.attempts)) == 0
    world.internet.telegram_works = True
    world.run(); world.run()
    (told,) = texts(world)
    assert '₹1,000.00' in told and 'This was the price on ' in told


def test_nobodys_check_now_uses_up_the_tries_of_others(world):  # noqa: F811
    world.add(target='1000'); world.link()
    theirs = world.add(1, product=OTHER).json()['id']

    def lost(request):  # The message may have arrived, but the answer did not. That does count as a try.
        if request.url.path.endswith('sendMessage'):
            raise httpx2.ReadTimeout('private')
        return world.internet(request)
    normal, world.http._transport = world.http._transport, httpx2.MockTransport(lost)
    world.run()
    for _ in range(limits.CHECK_NOW_PER_DAY):
        world.call('POST', f'/products/{theirs}/check', 1)
    assert world.scalar(select(TrackerAlert.attempts)) == 1
    world.http._transport = normal
    assert world.run()['alerts_sent'] == 1 and len(texts(world)) == 1


def refused(world, words):  # noqa: F811
    """Telegram says no to every message for the first person's chat."""
    tries = []

    def telegram(request):
        if request.url.path.endswith('sendMessage') and json.loads(request.content)['chat_id'] == 100:
            tries.append(1)
            return httpx2.Response(403, json={'ok': False, 'description': words})
        return world.internet(request)
    normal, world.http._transport = world.http._transport, httpx2.MockTransport(telegram)
    return tries, normal


@pytest.mark.parametrize('words', ['Forbidden: bot was blocked by the user', 'Forbidden: user is deactivated'])
def test_somebody_who_stopped_the_bot_is_no_longer_connected(world, words):  # noqa: F811
    for code in (ASIN, OTHER):
        world.add(product=code, target='1000'); world.add(1, product=code, target='1000')
    world.link(0); world.link(1)
    tries, normal = refused(world, words)
    result = world.run()
    assert len(tries) == 1 and result['alerts_sent'] == 2  # The other person's chat has nothing to do with it.
    assert [world.call('GET', '/products', who).json()['telegram_linked'] for who in (0, 1)] == [False, True]
    world.http._transport = normal
    world.link(0)  # They come back, and get what was still waiting.
    later(world, 1)
    assert world.run()['alerts_sent'] == 2 and world.internet.messages[-1][0] == 100


def test_a_chat_that_telegram_refuses_for_no_clear_reason_is_given_up(world):  # noqa: F811
    world.add(target='1000'); world.link()
    tries, _ = refused(world, 'Forbidden')
    world.run()
    for _ in range(40):
        later(world, 1); world.checker().deliver()
    assert len(tries) == SEND_ATTEMPTS
    world.run()
    assert len(tries) == SEND_ATTEMPTS and world.scalar(select(func.count()).select_from(TrackerAlert)) == 1  # Not started again.


def test_a_run_stops_asking_when_telegram_is_away(world, monkeypatch):  # noqa: F811
    codes = [f'B0TESTQQQ{n}' for n in range(5)]
    for code in codes:
        world.add(product=code, target='1000')
    world.link()
    world.internet.telegram_works = False
    result = world.run()
    assert (result['alerts_sent'], result['alerts_waiting']) == (0, 5)
    assert sum(r.url.path.endswith('sendMessage') for r in world.internet.requests) == 3
    world.internet.telegram_works = True
    assert world.checker().deliver() == (5, 0) and len(texts(world)) == 5


def test_after_an_outage_only_the_newest_price_is_told(world):  # noqa: F811
    world.add(); world.add(1, target='950'); world.link(0); world.link(1); world.run()
    world.internet.telegram_works = False
    for price in (900, 850, 800):
        world.internet.price = price
        world.run(); later(world, 2)
    assert waiting(world) == 2  # Older ones are taken away.
    assert texts(world) == []
    world.internet.telegram_works = True
    world.checker().deliver()
    assert sorted(world.internet.messages)[0][0] == 100 and [told.split('\n')[2] for told in texts(world)] == ['Price: ₹800.00'] * 2
    assert waiting(world) == 0


@pytest.mark.parametrize('price, words', [(980, 'Price: ₹980.00'), (1200, None), (None, None)])
def test_a_price_that_changed_while_the_alert_waited_is_not_told_as_it_was(world, price, words):  # noqa: F811
    world.add(target='1000'); world.link()
    world.internet.price, world.internet.telegram_works = 950, False
    world.run(); later(world, 3)
    world.internet.price = price or 950
    world.internet.stock = 'In stock' if price else 'Currently unavailable'
    world.run()
    world.internet.telegram_works = True
    world.run()
    assert [words in told and '950' not in told for told in texts(world)] == ([True] if words else [])
    world.internet.messages.clear()
    world.internet.price, world.internet.stock = 950, 'In stock'  # It is there again, and nobody was told the first time.
    world.run(); world.run()
    assert len(texts(world)) == 1


@pytest.mark.parametrize('between, touched, told', [
    (900, False, None),      # They were told 950 before, so 960 is no news.
    (900, True, 960),        # After a change by the person, every price is news again.
    (1100, False, 960)])     # It was above the target since that message.
def test_a_waiting_alert_says_nothing_worse_than_the_one_before(world, between, touched, told):  # noqa: F811
    watch = world.add(target='1000').json()['id']; world.link()
    world.internet.price = 950
    world.run()
    assert len(texts(world)) == 1
    world.internet.messages.clear()
    for price in (between, 900):
        world.internet.telegram_works, world.internet.price = False, price
        later(world, 6); world.run()
    if touched:
        world.call('PATCH', f'/products/{watch}', json={'target': '1000'})
    world.internet.telegram_works, world.internet.price = True, 960
    later(world, 6); world.run()
    assert [f'Price: ₹{told}.00' in text for text in texts(world)] == ([True] if told else [])
    world.internet.messages.clear()
    world.internet.price = 940
    world.run(); world.run()
    assert len(texts(world)) == 1  # Better than all they know.


@pytest.mark.parametrize('target', ['1000', None])
def test_an_alert_outlives_an_outage_of_two_days(world, target):  # noqa: F811
    """Without a target it is about a price that dropped, and nothing would ever tell that again."""
    world.internet.price = 1100
    world.add(target=target); world.link(); world.run()
    world.internet.telegram_works, world.internet.price = False, 1000
    for _ in range(9):
        world.run(); later(world, 6)
    world.internet.telegram_works = True
    world.run(); world.run()
    (told,) = texts(world)
    assert 'Price: ₹1,000.00' in told and 'This was the price on ' in told


def test_old_news_waits_until_the_price_is_known_again(world):  # noqa: F811
    world.add(target='1000'); world.link()
    world.internet.telegram_works = False
    world.run(); later(world, 30)
    world.internet.telegram_works = True
    world.checker().deliver()
    assert texts(world) == [] and waiting(world) == 1  # Its product was not checked since then either.
    world.internet.price = 950
    world.run()
    (told,) = texts(world)
    assert 'Price: ₹950.00' in told and waiting(world) == 0


def test_a_weekly_summary_that_waited_has_the_prices_of_now(world, monkeypatch):  # noqa: F811
    world.add(); world.link(); world.run()
    world.internet.messages.clear(); world.internet.telegram_works = False
    with world.databases.application.begin() as c:
        c.execute(insert(TrackerAlert).values(user_id=world.users[0], message=f'{cards.WEEK}\n1 product\n\nTest product\n₹1,000.'))
    later(world, 48)
    world.internet.price = 900
    world.run()
    world.internet.telegram_works = True
    world.run()
    (week,) = [told for told in texts(world) if told.startswith(cards.WEEK)]
    assert '₹900' in week


def test_a_weekly_summary_about_nothing_any_more_is_not_sent(world):  # noqa: F811
    world.add(); world.link(); world.run()
    with world.databases.application.begin() as c:
        c.execute(insert(TrackerAlert).values(user_id=world.users[0], message=f'{cards.WEEK}\n1 product\n\nTest product\n₹1,000.'))
    later(world, 2)
    world.call('DELETE', '/products/' + world.call('GET', '/products').json()['items'][0]['id'])
    world.run()
    assert texts(world) == [] and waiting(world) == 0


def test_an_alert_nobody_got_for_three_days_starts_again_with_the_price_of_then(world):  # noqa: F811
    world.add(target='1000'); world.link()
    world.internet.telegram_works = False
    world.run(); later(world, 80); world.run(); later(world, 1)
    world.internet.telegram_works = True
    world.run(); world.run()
    assert len(texts(world)) == 1


# The person changed something

@pytest.mark.parametrize('change', ['remove', 'bought', 'pause', 'higher', 'lower', 'none', 'pin'])
def test_a_waiting_alert_follows_what_the_person_did(world, change):  # noqa: F811
    watch = world.add(target='1000').json()['id']; world.link()
    world.internet.telegram_works = False
    world.run(); later(world, 2)
    path = f'/products/{watch}'
    answer = (world.call('DELETE', path) if change == 'remove' else world.call('POST', path + '/bought', json={'paid': '1000'}) if change == 'bought'
              else world.call('PATCH', path, json={'pause': {'paused': True}, 'higher': {'target': '1100'}, 'lower': {'target': '900'},
                                                   'none': {'target': None}, 'pin': {'pin': PIN}}[change]))
    assert answer.status_code in (200, 201, 204)
    world.internet.telegram_works = True
    assert world.checker().deliver()[0] == (change == 'higher') and waiting(world) == 0
    if change == 'higher':
        assert 'Your target: ₹1,100.00' in texts(world)[0]
        world.run()
        assert len(texts(world)) == 1  # That message has answered the new target.
    if change == 'pin':
        world.run()
        assert f'Confirmed for PIN {PIN}' in texts(world)[0]


def test_a_product_added_again_does_not_bring_the_old_alert_back(world):  # noqa: F811
    watch = world.add(target='1000').json()['id']; world.link()
    world.internet.telegram_works = False
    world.run()
    world.call('DELETE', f'/products/{watch}'); world.add(target='500')
    world.internet.telegram_works = True
    world.run()
    assert texts(world) == []


def test_a_purchase_is_told_only_while_it_is_on_the_list(world):  # noqa: F811
    world.link()
    for product in (ASIN, OTHER):
        world.add(product=product)
    world.run()
    bought = [world.call('POST', f"/products/{p['id']}/bought", json={'paid': '1000'}).json() for p in world.call('GET', '/products').json()['items']]
    world.internet.telegram_works, world.internet.price = False, 900
    world.run()
    assert waiting(world) == 2
    world.call('DELETE', '/bought/' + bought[0]['id'])
    world.internet.telegram_works = True
    world.run()
    (told,) = texts(world)
    assert told.startswith('Cheaper than you paid') and shops.url(bought[1]['asin']) in told and 'You paid: ₹1,000.00' in told


def test_emails_follow_the_same_rules(box):  # noqa: F811
    watch = box.world.add(target='1000').json()['id']; box.turn_on()
    box.post.mail_works = False
    box.run()
    for _ in range(3):
        box.world.call('POST', f'/products/{watch}/check')
    assert box.world.scalar(select(TrackerAlert.mail_attempts)) == 0  # The service was away, so nothing was tried.
    box.world.call('DELETE', f'/products/{watch}')
    box.post.mail_works = True
    assert box.run()['emails_sent'] == 0 and box.post.mails == [] and waiting(box.world) == 0


def test_an_alert_sent_one_way_is_not_taken_back_when_the_other_way_drops_it(box):  # noqa: F811
    watch = box.world.add(target='1000').json()['id']; box.world.link(); box.turn_on()
    box.post.telegram_works = False
    assert box.run()['emails_sent'] == 1
    box.world.call('DELETE', f'/products/{watch}')
    box.post.telegram_works = True
    assert box.run()['alerts_sent'] == 0 and box.world.internet.messages == []
    (row,) = [u for u in box.world.call('GET', '/updates').json() if u['kind'] == 'alert']
    assert (row['status'], row['by']) == ('sent', ['email'])


# The email service is away

@pytest.fixture
def mailbox(box):  # noqa: F811
    """Counts every request to the email service, and answers with `box.answer` while it is set."""
    box.answer, box.tries = None, []

    def brevo(request):
        if request.url.host == 'api.brevo.com':
            box.tries.append(request)
            if isinstance(box.answer, Exception):
                raise box.answer
            if box.answer:
                return httpx2.Response(box.answer, json={})
        return box.post(request)
    box.world.http._transport = httpx2.MockTransport(brevo)
    return box


def used(box, name):  # noqa: F811
    return box.world.scalar(select(func.coalesce(func.sum(TrackerUsage.used), 0)).where(TrackerUsage.name.startswith(name)))


@pytest.mark.parametrize('answer', [503, 429, 402, httpx2.ConnectError('private')])
def test_an_alert_outlives_a_long_email_outage_and_comes_once(mailbox, answer):
    mailbox.world.add(target='1000'); mailbox.turn_on()
    before = used(mailbox, 'mail:')
    mailbox.answer = answer
    for _ in range(12):  # More than the emails that one person may get in a day.
        mailbox.run(); later(mailbox.world, 1)
    assert mailbox.world.scalar(select(TrackerAlert.mail_attempts)) == 0
    assert (used(mailbox, 'mail:'), used(mailbox, 'alert-mail:')) == (before, 0)
    mailbox.answer = None
    assert mailbox.run()['emails_sent'] == 1 and mailbox.run()['emails_sent'] == 0
    (sent,) = mailbox.post.mails
    assert '₹1,000' in sent['subject'] and 'This was the price on ' in sent['htmlContent']
    assert (used(mailbox, 'mail:'), used(mailbox, 'alert-mail:all')) == (before + 1, 1)


def test_an_address_that_is_refused_is_given_up(mailbox):
    mailbox.world.add(target='1000'); mailbox.turn_on()
    mailbox.answer = 400
    mailbox.tries.clear(); mailbox.run()
    for _ in range(40):
        later(mailbox.world, 1)
        checker.Checker(mailbox.world.databases.application, mailbox.world.http, WITH_MAIL, site=SITE).deliver_mail()
    assert sum(b'idempotencyKey' in r.content for r in mailbox.tries) == SEND_ATTEMPTS
    mailbox.run()
    assert sum(b'idempotencyKey' in r.content for r in mailbox.tries) == SEND_ATTEMPTS and mailbox.world.scalar(select(func.count()).select_from(TrackerAlert)) == 1


def test_a_run_stops_asking_when_the_email_service_is_away(mailbox):
    for n in range(5):
        mailbox.world.add(product=f'B0TESTQQQ{n}', target='1000')
    mailbox.world.link(); mailbox.turn_on()
    mailbox.answer = 500
    mailbox.tries.clear()
    result = mailbox.run()
    assert [r.method for r in mailbox.tries] == ['GET', 'POST', 'POST', 'POST'] and (result['emails_sent'], result['emails_waiting']) == (0, 5)
    assert result['alerts_sent'] == 5  # Telegram does not wait for email.
    mailbox.answer = None
    result = mailbox.run()
    assert (result['alerts_sent'], result['emails_sent'], result['emails_waiting']) == (0, 5, 0)


def test_after_an_email_outage_only_what_still_holds_is_mailed(mailbox):
    mailbox.world.add(target='1000'); mailbox.world.add(product=OTHER, target='1000'); mailbox.turn_on()
    mailbox.answer = 500
    for price in (950, 900, 850):
        mailbox.post.price = price
        mailbox.run(); later(mailbox.world, 2)
    assert waiting(mailbox.world) == 2  # One for each product.
    mailbox.post.prices[OTHER] = 1200
    mailbox.answer = None
    assert mailbox.run()['emails_sent'] == 1
    assert '₹850' in mailbox.post.mails[0]['subject'] and shops.url(ASIN) in mailbox.post.mails[0]['htmlContent']


@pytest.mark.parametrize('blocked', ['telegram', 'email'])
def test_one_way_that_is_given_up_does_not_end_what_waits_for_the_other(mailbox, blocked):
    mailbox.world.add(target='1000'); mailbox.world.link(); mailbox.turn_on()
    mailbox.post.telegram_works, mailbox.answer = False, 500
    mailbox.run()
    column = TrackerAlert.attempts if blocked == 'telegram' else TrackerAlert.mail_attempts
    mailbox.change(update(TrackerAlert).values({column: SEND_ATTEMPTS}))
    later(mailbox.world, 80)
    mailbox.post.telegram_works, mailbox.answer = blocked != 'telegram', None if blocked == 'telegram' else 500
    result = mailbox.run()  # Too old to send, so it starts again with the price of now.
    assert result['emails_sent' if blocked == 'telegram' else 'alerts_sent'] == 1


def test_an_email_whose_answer_was_lost_counts_as_a_try(mailbox):
    watch = mailbox.world.add(target='1000').json()['id']; mailbox.turn_on()
    mailbox.answer = httpx2.ReadTimeout('private')
    mailbox.run()
    mailbox.world.call('POST', f'/products/{watch}/check')  # Only the runs try again.
    assert mailbox.world.scalar(select(TrackerAlert.mail_attempts)) == 1 and used(mailbox, 'alert-mail:all') == 1


def lost(mailbox):
    """Brevo takes the email, and only its answer gets lost."""
    def brevo(request):
        answer = mailbox.post(request)
        if request.url.host == 'api.brevo.com' and request.method == 'POST':
            raise httpx2.ReadTimeout('private')
        return answer
    normal, mailbox.world.http._transport = mailbox.world.http._transport, httpx2.MockTransport(brevo)
    return normal


def test_an_email_that_arrived_without_an_answer_is_not_sent_twice(mailbox):
    mailbox.world.add(target='1000'); mailbox.turn_on()
    normal = lost(mailbox)
    mailbox.run()
    mailbox.world.http._transport = normal
    later(mailbox.world, 2); mailbox.post.recent.clear()  # Brevo remembers the id of an email for only half an hour.
    mailbox.run()
    assert len(mailbox.post.mails) == 1 and waiting(mailbox.world) == 1
    assert mailbox.world.scalar(select(TrackerAlert.mailed_at)) is not None
    assert mailbox.run()['emails_waiting'] == 0


def test_an_email_waits_while_brevo_cannot_be_asked_whether_it_has_it(mailbox):
    mailbox.world.add(target='1000'); mailbox.turn_on()
    normal = lost(mailbox)
    mailbox.run()

    def brevo(request):
        if request.url.host == 'api.brevo.com':
            raise httpx2.ReadTimeout('private')
        return mailbox.post(request)
    mailbox.world.http._transport = httpx2.MockTransport(brevo)
    for _ in range(3):
        later(mailbox.world, 2); mailbox.post.recent.clear()
        assert mailbox.run()['emails_sent'] == 0
    assert mailbox.world.scalar(select(TrackerAlert.mail_attempts)) == 1  # Nothing was tried again.
    mailbox.world.http._transport = normal
    mailbox.run()
    assert len(mailbox.post.mails) == 1 and mailbox.world.scalar(select(TrackerAlert.mailed_at)) is not None


def test_brevo_itself_refuses_a_second_one_soon_after(mailbox, monkeypatch):
    mailbox.world.add(target='1000'); mailbox.turn_on()
    normal = lost(mailbox)
    mailbox.run()
    mailbox.world.http._transport = normal
    mailbox.run()
    assert len(mailbox.post.mails) == 1 and mailbox.world.scalar(select(TrackerAlert.mailed_at)) is not None


def test_an_email_goes_out_even_if_brevo_does_not_like_its_id(mailbox):
    mailbox.world.add(target='1000'); mailbox.turn_on()

    def brevo(request):
        if request.url.host == 'api.brevo.com' and b'idempotencyKey' in request.content:
            return httpx2.Response(400, json={'code': 'invalid_parameter', 'message': 'headers'})
        return mailbox.post(request)
    mailbox.world.http._transport = httpx2.MockTransport(brevo)
    assert mailbox.run()['emails_sent'] == 1 and len(mailbox.post.mails) == 1


def test_an_email_that_never_arrived_is_sent_when_brevo_does_not_say(mailbox):
    mailbox.world.add(target='1000'); mailbox.turn_on()
    mailbox.answer = httpx2.ReadTimeout('private')
    mailbox.run(); later(mailbox.world, 2)
    mailbox.answer = None

    def brevo(request):
        if request.url.host == 'api.brevo.com' and request.method == 'GET':
            return httpx2.Response(403, json={})
        return mailbox.post(request)
    mailbox.world.http._transport = httpx2.MockTransport(brevo)
    assert mailbox.run()['emails_sent'] == 1


# Two shops, and Bright Data has no answer

def outage(world, monkeypatch, amazon, second, flipkart=1000):  # noqa: F811
    """Amazon's price comes from the backup, and `second` is what the other service says."""
    monkeypatch.setitem(KEYS, 'SCRAPEDO_API_KEY', 's')
    start(world, target='950', amazon=1000, flipkart=flipkart); world.link(); world.run()
    world.internet.bright_works, world.internet.quick_price, world.internet.pin_price = False, amazon, second
    older(world, 11)
    world.internet.messages.clear()


def test_a_backup_price_for_two_shops_is_told_when_a_second_service_agrees(world, monkeypatch):  # noqa: F811
    outage(world, monkeypatch, 940, 940)
    monkeypatch.delitem(KEYS, 'SERPAPI_API_KEY')
    world.run(); older(world, 11); world.run()
    (told,) = texts(world)
    assert 'Price: ₹940.00' in told and 'On Flipkart: ₹1,000.00' in told and shops.url(ASIN) in told and world.internet.count('api.clair.im') == 1


def test_the_next_service_stands_in_for_the_second_one(world, monkeypatch):  # noqa: F811
    outage(world, monkeypatch, 940, 940)
    monkeypatch.delitem(KEYS, 'SERPAPI_API_KEY')
    world.internet.clair_works = False
    world.run()
    assert len(texts(world)) == 1 and world.internet.count('api.amazonscraperapi.com') == 1


def test_a_backup_price_for_two_shops_alone_is_never_told(world, monkeypatch, on_day):  # noqa: F811
    outage(world, monkeypatch, 940, 1000)
    monkeypatch.delitem(KEYS, 'SERPAPI_API_KEY')
    for _ in range(3):
        world.run(); older(world, 11)
    assert texts(world) == [] and world.internet.count('api.clair.im') == 1  # One-time credit: asked once a day.
    world.internet.clair_works = world.internet.asa_works = False
    on_day(1); world.run()
    assert texts(world) == []


def test_a_backup_price_is_not_told_when_the_other_shop_is_cheaper(world, monkeypatch):  # noqa: F811
    outage(world, monkeypatch, 930, 945, flipkart=940)
    monkeypatch.delitem(KEYS, 'SERPAPI_API_KEY')
    with world.databases.application.begin() as c:
        c.execute(update(TrackerItem).where(TrackerItem.asin == ASIN).values(checked_at=utc_now() - timedelta(hours=11)))
        c.execute(update(TrackerItem).where(TrackerItem.asin == PINK).values(checked_at=utc_now()))
    world.run()
    assert texts(world) == []


# What is no product costs nothing

def test_a_word_is_refused_before_anything_is_spent(world):  # noqa: F811
    refused = world.add(product='headphones')
    assert refused.status_code == 422 and 'copy its address' in refused.json()['detail']
    assert world.internet.requests == [] and world.scalar(select(func.count()).select_from(TrackerItem)) == 0
    assert world.scalar(select(func.count()).select_from(TrackerUsage)) == 0


# The site and the chat say what the message said

def on_the_list(world):  # noqa: F811
    (item,) = world.call('GET', '/products').json()['items']
    return item


def test_the_site_shows_the_price_that_a_message_named_for_the_pin(nearly, on_day):
    nearly.run()
    assert on_the_list(nearly)['pin_price'] is None
    nearly.internet.pin_price = 990
    on_day(1); nearly.run(); send_now(nearly, on_day)
    item = on_the_list(nearly)
    assert (item['price'], item['pin_price']['price'], item['pin_price']['asin'], item['pin_refused']) == ('1050.00', '990.00', ASIN, False)
    assert datetime.fromisoformat(item['pin_price']['at']).date() == (utc_now() + timedelta(days=1)).astimezone(insight.INDIA).date()  # When it was read
    nearly.internet.pin_price = 995  # Still at the target, so no message. The site knows the newer price.
    on_day(2); nearly.run(); on_day(0)
    assert len(texts(nearly)) == 1 and on_the_list(nearly)['pin_price']['price'] == '995.00'
    code = nearly.call('POST', f"/products/{item['id']}/share").json()['share']
    public = nearly.client.get('/api/tracker/shared/' + code)
    assert public.status_code == 200 and 'pin' not in public.text and '990' not in public.text
    nearly.internet.pin_price = 1050  # Over there too.
    on_day(3); nearly.run(); on_day(0)
    assert on_the_list(nearly)['pin_price'] is None


@pytest.mark.parametrize('change', [{'pin': '110001'}, {'target': '995'}, {'paused': True}])
def test_a_change_by_the_person_ends_the_price_at_the_pin(nearly, change):
    nearly.internet.pin_price = 990
    nearly.run()
    item = on_the_list(nearly)
    assert item['pin_price']['price'] == '990.00'
    nearly.call('PATCH', f"/products/{item['id']}", json=change)
    assert on_the_list(nearly)['pin_price'] is None


def test_a_price_at_the_pin_that_nobody_saw_again_is_forgotten(nearly, monkeypatch, on_day):
    nearly.internet.pin_price = 990
    nearly.run()
    assert on_the_list(nearly)['pin_price']['price'] == '990.00'
    monkeypatch.setattr(limits, 'SCRAPEDO_PER_USER', 0)  # Nobody can look any more, not in a new month either.
    monkeypatch.setattr(limits, 'utc_now', lambda: utc_now() + timedelta(days=4))
    nearly.run()
    assert on_the_list(nearly)['pin_price'] is None and len(texts(nearly)) == 1


def test_the_site_says_when_the_target_is_not_reached_at_the_pin(world, monkeypatch):  # noqa: F811
    world.add(target='1000', pin=PIN); world.link()
    world.internet.pin_price = 1050
    world.run()
    item = on_the_list(world)
    assert texts(world) == [] and item['price'] == '1000.00' and item['pin_refused'] is True and item['pin_price'] is None
    world.internet.price = world.internet.pin_price = 980
    world.run()
    assert on_the_list(world)['pin_refused'] is False


def test_a_confirmed_price_that_differs_is_shown_only_while_everybodys_stays(world):  # noqa: F811
    world.add(target='1000', pin=PIN); world.link()
    world.internet.price, world.internet.pin_price = 980, 950
    world.run()
    assert 'Price: ₹950.00' in texts(world)[0] and on_the_list(world)['pin_price']['price'] == '950.00'
    world.internet.price = 985  # The PIN code was not asked about this one.
    world.run()
    assert on_the_list(world)['pin_price'] is None


def test_the_price_at_the_pin_names_its_shop(world, monkeypatch, on_day):  # noqa: F811
    monkeypatch.setitem(KEYS, 'SCRAPEDO_API_KEY', 's')
    world.link()
    start(world, target='950', pin=PIN, amazon=1000, flipkart=990)
    world.internet.pin_price = 940
    on_day(1); world.run(); on_day(0)
    item = on_the_list(world)
    assert (item['asin'], item['pin_price']['asin'], item['pin_price']['price']) == (PINK, ASIN, '940.00')


def test_the_weekly_summary_names_the_price_at_the_pin(nearly):
    nearly.internet.pin_price = 990
    nearly.run()
    with nearly.databases.application.connect() as c, Session(c) as session:
        words = choices.week_message(session, nearly.users[0], utc_now())
    assert '₹50 above your target. ₹990 at PIN 700001 on ' in words and words.rstrip().endswith('₹10 below your target.')
    assert cards.week_title(words) == 'Your week: one to buy'
