"""Check products that are due, decide who gets an alert, and deliver it.

No database transaction stays open while a price service is answering.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import re

from sqlalchemy import and_, case, func, or_, select, text, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import aliased

from .. import mail
from ..database.base import utc_now
from ..database.models import AccountStatus, User
from ..database.session import build_session_factory, session_scope
from . import at_pin, cards, choices, compare, cutouts, details, emails, insight, limits, providers, shops, showcase, telegram
from .models import (
    TrackerAlert, TrackerChoices, TrackerDetail, TrackerEmail, TrackerFact, TrackerItem, TrackerPrice, TrackerPurchase, TrackerTelegram,
    TrackerWatch,
)
from .providers import Away, CheckFailed, WrongLink

RUN_LOCK = 8382745127
TRIES, SEND_ATTEMPTS = limits.TRIES, limits.SEND_ATTEMPTS
AWAY_IN_A_ROW = 3  # So many messages that did not even reach Telegram, or Brevo: the rest waits for the next run.
AT_ONCE = 5
KEEP_TRYING = timedelta(days=3)  # For a long outage. Each alert is looked at once more before it goes out, see _settle(). An older one starts again.
ASK_BREVO = timedelta(minutes=5)  # A new alert is emailed at once. One this old may have been tried before.
OLD_NEWS = timedelta(hours=24)  # An alert that waited longer goes out only while its product has a price from this long.
LATE = timedelta(hours=1)
CATCHING_UP = timedelta(minutes=15)  # Longer than the slowest answer.
HURRY = timedelta(minutes=30)  # The runs come every hour, so this is the next one. See _after_failure().
EARLY = timedelta(minutes=30)  # Scheduled runs never start at exactly the same minute.
TOGETHER = timedelta(hours=3)  # See _due().
NEVER = datetime(9999, 1, 1, tzinfo=UTC)  # The next check of a product whose link does not work. "Check now" still tries.


def reached():
    """Whether any message can get to a person. Needs outer joins to TrackerTelegram and TrackerEmail."""
    return or_(TrackerTelegram.chat_id.is_not(None), TrackerEmail.since.is_not(None))


def is_reached(session, user_id):
    return session.scalar(select(reached()).select_from(User).outerjoin(TrackerTelegram, TrackerTelegram.user_id == User.id)
                          .outerjoin(TrackerEmail, TrackerEmail.user_id == User.id).where(User.id == user_id))


def followed():
    """Products somebody with an open account watches or just bought, and the ones the demo shows. Places are few, so
    a product is only checked for a week for somebody no message can reach. It goes on once one can."""
    watched = select(TrackerWatch.id).join(User, User.id == TrackerWatch.user_id).outerjoin(
        TrackerTelegram, TrackerTelegram.user_id == User.id).outerjoin(TrackerEmail, TrackerEmail.user_id == User.id).where(
        or_(TrackerWatch.item_id == TrackerItem.id, TrackerWatch.other_id == TrackerItem.id), User.status == AccountStatus.ACTIVE,
        or_(reached(), TrackerWatch.created_at > utc_now() - timedelta(days=limits.UNREACHED_DAYS))).exists()
    bought = select(TrackerPurchase.id).join(User, User.id == TrackerPurchase.user_id).where(
        TrackerPurchase.item_id == TrackerItem.id, TrackerPurchase.follow_until > utc_now(), User.status == AccountStatus.ACTIVE).exists()
    return or_(watched, bought, TrackerItem.asin.in_(showcase.codes()))


class LimitReached(CheckFailed):
    """A free allowance is used up. Nothing was requested."""


class Answered(Exception):
    """The backup had a price while Bright Data was still busy."""
    def __init__(self, seen):
        self.seen = seen


ON_TARGET, RESTOCKED, DROPPED = 'At or below your target price', 'Back in stock', 'Price dropped'


@dataclass(frozen=True)
class Decision:
    reason: str | None       # Why to alert, or None
    alerted_price: object    # Value to remember on the watch


def decide(*, was_available, old_price, alerted_price, target, seen):
    """Pure rule: compare the last check with this one for a single watcher."""
    price = seen.price if seen.available else None
    if target is not None and price is not None and price <= target:
        if alerted_price is None or price < alerted_price or was_available is False:
            return Decision(ON_TARGET, price)
        return Decision(None, alerted_price)
    # Above the target again: the next time it is reached is news. Out of stock: keep what we knew.
    remembered = None if price is not None else alerted_price
    if seen.available and was_available is False:
        return Decision(RESTOCKED, remembered)
    if target is None and price is not None and old_price is not None and price < old_price:
        return Decision(DROPPED, remembered)
    return Decision(None, remembered)


def decide_between(*, was_available, old_price, here, there, was_there, alerted_price, target, second=False):
    """The same for a product at two shops. here: this shop's price now, there: the other's, was_there: what that was before this
    check. None: it cannot be bought there. What counts is the best price of the two, and only a better one here is news.
    second: both were read together, and the other one was decided first."""
    before = compare.offer(old_price if was_available else None, was_there)
    known = was_available is not None or was_there is not None
    decision = decide(was_available=before.available if known else None, old_price=before.price, alerted_price=alerted_price,
                      target=target, seen=compare.offer(here, there))
    if decision.reason and (here is None or there is not None and (there < here or second and there == here)):
        return Decision(None, alerted_price)  # The other shop's own check tells about that one.
    return decision


@dataclass(frozen=True)
class Shown:
    """The part of a TrackerItem that compare.py looks at."""
    asin: str
    available: bool | None
    price: object
    checked_at: object


@dataclass(frozen=True)
class Look:
    """What a product costs now. main: whether Bright Data said so."""
    seen: object
    main: bool


@dataclass(frozen=True)
class Person:
    """Somebody to decide about, as they were when this check began."""
    watch_id: object
    user_id: object
    pin: str | None
    target: object
    rejected: object
    alerted: object
    decision: Decision
    again: Decision             # The same if their PIN code had not refused this price. Then it is worth another look.
    price: object = None        # What everybody pays now, or None when it is sold out
    above: bool = False         # The price for everybody is above their target, so only their PIN code can have reached it.
    known: object = None        # The price in the last message, while the target is reached ever since. None: any is news.
    told_here: bool = True      # For two shops: whether that message was about this one.
    there: object = None        # The other shop's price, if it can be bought there
    there_at: object = None     # When that one was saved
    elsewhere: tuple = ()       # The line about the other shop
    rows: list | None = None    # The best prices of both until now

    def is_news(self, price):
        return self.known is None or price < self.known


def is_above(target, price):
    """Whether a price for everybody is above the target, so that only a PIN code can have reached it."""
    return target is not None and price is not None and price > target


def rupees(value):
    return f'₹{value:,.2f}'


def alert_text(reason, asin, name, price, target, pin, confirmed, more=()):
    lines = [reason, name, f'Price: {rupees(price)}', *more]
    if target is not None:
        lines.append(f'Your target: {rupees(target)}')
    if pin is not None:
        lines.append(f'Confirmed for PIN {pin}' if confirmed else f'Not confirmed for PIN {pin}. Look at the price in the shop first.')
    return '\n'.join([*lines, shops.url(asin)])


def told(message):
    """What alert_text() wrote: the price, the target and the PIN code (each may be None), whether that was confirmed, and `more`."""
    amounts, pin, confirmed, more = {'Price': None, 'Your target': None}, None, False, []
    for line in message.split('\n')[2:-1]:
        words, _, value = line.partition(': ')
        if words in amounts:
            amounts[words] = Decimal(value.replace('₹', '').replace(',', ''))
        elif found := re.match(r'(Not c|C)onfirmed for PIN (\d{6})', line):
            pin, confirmed = found[2], found[1] == 'C'
        else:
            more.append(line)
    return *amounts.values(), pin, confirmed, more


class Checker:
    def __init__(self, engine, client, keys, *, site=None, out=lambda line: None):
        """site: BrowserSettings with the public address. Without it no alerts are emailed."""
        self.engine, self.client, self.keys, self.site, self.out = engine, client, keys, site, out
        self.mails = site is not None and mail.ready(keys)

    def _scope(self):
        return session_scope(build_session_factory(self.engine))

    def _take(self, *uses):
        """Count one use of every named allowance, or of none of them."""
        with self._scope() as session:
            if all(limits.take(session, name, limit) for name, limit in uses):
                return True
            session.rollback()
            return False

    def quick(self, asin, *, first=False, specs=False):
        """The price from Scrape.do or SerpApi, or None. Both answer in seconds, but have few free checks.
        "Sold out" does not count: it can mean only that place, or a page that did not load well.
        specs: only what the page says about a Flipkart product is wanted, so sold out is fine too."""
        month, today = providers.month(), f'{utc_now():%Y-%m-%d}'
        if shops.is_flipkart(asin):
            name, key, ask, everyone = 'serpapi', self.keys.get('SERPAPI_API_KEY'), providers.serpapi, limits.SERPAPI_PER_MONTH
            own = limits.SERPAPI_FIRST_PER_MONTH, limits.SERPAPI_BACKUP_PER_MONTH, limits.SERPAPI_BACKUP_PER_DAY
            if '-' not in asin:
                return None  # It needs the colour or size.
        else:
            name, key, ask, everyone = 'scrapedo', self.keys.get('SCRAPEDO_API_KEY'), providers.scrapedo, limits.SCRAPEDO_PER_MONTH
            own = limits.SCRAPEDO_FIRST_PER_MONTH, limits.SCRAPEDO_BACKUP_PER_MONTH, limits.SCRAPEDO_BACKUP_PER_DAY
        uses = [(f'{name}:first:{month}', own[0])] if first else [(f'{name}:backup:{month}', own[1]), (f'{name}:backup:{today}', own[2])]
        if specs:
            uses.append((f'{name}:specs:{asin}:{month}', limits.SPECS_ASKS_PER_MONTH))
        if key is None or not self._take((f'{name}:{month}', everyone), *uses):
            return None
        try:
            seen = ask(self.client, key, asin)
        except CheckFailed as error:
            self.out(f'{asin}: no {"first look" if first else "specifications" if specs else "backup price"}, {error}.')
            return None
        return seen if seen.available or specs else None

    def with_specs(self, item_id, asin, seen):
        """Bright Data mixes up Flipkart's specifications and leaves out what buyers think, and SerpApi has both. They hardly
        change, so it is asked only while a product has none: when its first look failed, or was before they were kept."""
        with self._scope() as session:
            saved = session.get(TrackerDetail, item_id)
            if saved is not None and saved.data.get('specs') and 'aspects' in saved.data:
                return seen
        more = self.quick(seen.code or asin, specs=True)
        found = {name: more.details[name] for name in ('about', 'specs', 'stars', 'aspects') if name in more.details} if more else {}
        return replace(seen, details=found | seen.details)

    def read(self, asin, *, limit, fuller, waiting, first, last, unclear=None):
        """One reading, and whether it is Bright Data's. The order is at the top of providers.py.
        last: when this product last had a price. unclear: see fetch()."""
        if first and waiting and (seen := self.quick(asin, first=True)):
            return seen, False
        try:
            return self.fetch(asin, limit=limit, fuller=fuller, waiting=waiting, unclear=unclear), True
        except Answered as other:
            return other.seen, False
        except WrongLink:
            raise
        except CheckFailed as error:
            if waiting or last is None or last < utc_now() - timedelta(hours=limits.BACKUP_AFTER_HOURS):
                if seen := self.quick(asin):
                    self.out(f'{asin}: {error}. The backup has a price.')
                    return seen, False
            raise

    def fetch(self, asin, *, limit=limits.BRIGHTDATA_PER_MONTH, fuller=False, waiting=False, unclear=None):
        """From Bright Data. fuller: ask for the fuller reply, because it is its turn. unclear: the day on which the everyday one
        had no price for this product. For a few days only the fuller one is asked then, which costs the same as the everyday one."""
        key = self.keys.get('BRIGHTDATA_API_KEY')
        if key is None:
            raise LimitReached('Prices can’t be read right now. Try again later')
        left = providers.brightdata_credits_left(self.client, key)
        if left is not None and left <= limits.BRIGHTDATA_KEEP_FREE:
            raise LimitReached('The free price checks for this month are used up. They start again next month')
        today = f'{utc_now():%Y-%m-%d}'
        uses = (f'brightdata:{providers.month()}', limit), (f'brightdata:{today}', limits.BRIGHTDATA_PER_DAY)
        more = *uses, (f'fuller:{today}', limits.FULLER_PER_DAY)
        if fuller and not unclear and self._take(*more):
            try:
                return providers.brightdata(self.client, key, asin, fuller=True)
            except CheckFailed as error:
                self.out(f'{asin}: fuller reply failed, {error}. Asking for the everyday one.')
        if not self._take(*uses):
            raise LimitReached('The free price checks for now are used up. The next automatic check tries again')

        def again():
            """Somebody waits, and this one is slow. The backup is quicker than a second request."""
            if seen := self.quick(asin):
                raise Answered(seen)
            return self._take(*uses, (f'second:{today}', limits.SECOND_ASKS_PER_DAY))
        try:
            seen = providers.brightdata(self.client, key, asin, fuller=bool(unclear), again=again if waiting else None)
        except providers.NoPrice:  # Some phones, at every check. The fuller reply does have their price.
            if fuller or unclear or shops.is_flipkart(asin) or not self._take(*more):
                raise
            seen, unclear = providers.brightdata(self.client, key, asin, fuller=True), today
        return replace(seen, details=seen.details | {'unclear': unclear}) if unclear else seen

    def _again(self, asin, person):
        """What a look at a PIN code counts against when no message is due: after it refused a price, or while the price for
        everybody is above the target. The first is this product's own turn: once a day, or once a week while the target is
        far away and nobody was told about their PIN code."""
        today, flipkart = utc_now().date(), shops.is_flipkart(asin)
        service, allowed = ('serpapi', limits.SERPAPI_AGAIN_PER_DAY) if flipkart else ('scrapedo', limits.SCRAPEDO_AGAIN_PER_DAY)
        here, target = TrackerItem.asin.startswith('itm'), TrackerWatch.target_price
        refused = TrackerWatch.flipkart_rejected_price if flipkart else TrackerWatch.pin_rejected_price
        often = or_(refused.is_not(None), TrackerItem.price <= target * limits.NEAR_TARGET, TrackerWatch.alerted_price.is_not(None))
        asking = select(func.sum(case((often, 1.0), else_=1 / limits.FAR_EVERY_DAYS))).select_from(TrackerWatch).join(
            TrackerItem, or_(TrackerItem.id == TrackerWatch.item_id, TrackerItem.id == TrackerWatch.other_id)).where(
            TrackerWatch.paused.is_(False), here if flipkart else ~here,
            or_(refused.is_not(None), and_(TrackerWatch.pin.is_not(None), TrackerItem.available, TrackerItem.price > target)))
        with self._scope() as session:
            everybody, mine = (session.scalar(each) or 0 for each in (asking, asking.where(TrackerWatch.user_id == person.user_id)))
        far = person.above and person.rejected is None and person.alerted is None and person.price > person.target * limits.NEAR_TARGET
        until = limits.again_until(today, everybody, mine, allowed, far and person.watch_id)
        turns = [(f'pin-again:{service}:{person.watch_id}:{today if far else until}', 1)]  # Once a day, also on the day when it stops being far.
        if far:
            turns.append((f'pin-far:{service}:{person.watch_id}:{until}', 1))
        return (*turns, (f'pin-again:{service}:{person.user_id}:{today}', allowed[1]), (f'pin-again:{service}:{today}', allowed[0]))

    def _asked(self, asin, person):
        """This person's PIN code was just asked about, for a message or for somebody else at the same one. So it has had its turn."""
        self._take(*self._again(asin, person)[:-2])

    def confirm(self, asin, pin, user_id, *, other=False, uses=(), monthly=False):
        """Look again at one PIN code. The service whose free checks come back every month is first, then the two with
        one-time credit. Flipkart has only one service. None when nobody could answer.
        other: leave out the one that gives backup prices, because it would only agree with itself.
        uses: more allowances that it counts against. monthly: never spend one-time credit on it."""
        month = providers.month()
        if shops.is_flipkart(asin):
            services = (('SERPAPI_API_KEY', providers.serpapi, (f'serpapi:{month}', limits.SERPAPI_PER_MONTH),
                         (f'serpapi:user:{user_id}:{month}', limits.SERPAPI_PER_USER)),) if '-' in asin else ()  # It needs the colour or size.
        else:
            services = (
                ('SCRAPEDO_API_KEY', providers.scrapedo, (f'scrapedo:{month}', limits.SCRAPEDO_PER_MONTH),
                 (f'scrapedo:user:{user_id}:{month}', limits.SCRAPEDO_PER_USER)),
                ('CLAIR_API_KEY', providers.clair, ('clair:all', limits.CLAIR_IN_TOTAL), (f'clair:user:{user_id}', limits.CLAIR_PER_USER)),
                ('ASA_API_KEY', providers.asa, ('asa:all', limits.ASA_IN_TOTAL), (f'asa:user:{user_id}', limits.ASA_PER_USER)))
        for key_name, ask, everyone, own in services[:1] if monthly else services[other:]:
            key = self.keys.get(key_name)
            if key is None or not self._take(everyone, own, *uses):
                continue
            uses = ()  # The next service only stands in for this one.
            try:
                return ask(self.client, key, asin, pin)
            except CheckFailed as error:
                self.out(f'{asin}: PIN check failed, {error}.')
        return None

    def _reachable(self):
        """Needs outer joins to TrackerTelegram and TrackerEmail."""
        return or_(TrackerTelegram.chat_id.is_not(None), *([TrackerEmail.since.is_not(None)] if self.mails else []))

    def _tell_buyers(self, session, item, now):
        """Someone who bought this a few days ago may still be able to return it and pay less."""
        rows = session.scalars(select(TrackerPurchase).join(User, User.id == TrackerPurchase.user_id)
            .outerjoin(TrackerTelegram, TrackerTelegram.user_id == TrackerPurchase.user_id)
            .outerjoin(TrackerEmail, TrackerEmail.user_id == TrackerPurchase.user_id)
            .where(TrackerPurchase.item_id == item.id, TrackerPurchase.follow_until > now, User.status == AccountStatus.ACTIVE,
                   self._reachable()).with_for_update(of=TrackerPurchase)).all()
        for bought in rows:
            if item.price > (bought.told_price or bought.paid) * (1 - insight.CLOSE):
                continue  # A few rupees less are not worth a message.
            bought.told_price = item.price
            session.add(TrackerAlert(user_id=bought.user_id, message=alert_text('Cheaper than you paid', item.asin, item.name,
                item.price, None, None, False, [f'You paid: {rupees(bought.paid)}', 'If you can still return it, you could buy it again for less.'])))

    def _watchers(self, session, item_id):
        return session.scalars(select(TrackerWatch).join(User, User.id == TrackerWatch.user_id)
            .outerjoin(TrackerTelegram, TrackerTelegram.user_id == TrackerWatch.user_id)
            .outerjoin(TrackerEmail, TrackerEmail.user_id == TrackerWatch.user_id)
            .where(or_(TrackerWatch.item_id == item_id, TrackerWatch.other_id == item_id), User.status == AccountStatus.ACTIVE, TrackerWatch.paused.is_(False),
                   self._reachable())
            .order_by(TrackerWatch.created_at, TrackerWatch.id)).all()

    def _person(self, session, item, watch, seen, looks, saved):
        """Compare what was seen with what this person knew. looks, saved: see check()."""
        available, price = self._before(session, item, seen)
        old = {'was_available': available, 'old_price': price, 'alerted_price': watch.alerted_price, 'target': watch.target_price}
        known = watch.id, watch.user_id, watch.pin, watch.target_price, watch.rejected(item.asin), watch.alerted_price
        other = watch.other_id and session.get(TrackerItem, watch.item_id if watch.other_id == item.id else watch.other_id)
        here = seen.price if seen.available else None
        last = watch.alerted_price is not None and self.last_told(session, watch, item, *([other] if other else []))
        if not other:
            decision = self._still_told(watch, decide(**old, seen=seen), price, here)
            return Person(*known, decision, decision, here, watch.pin is not None and is_above(watch.target_price, here), self._known(watch, last, available))
        read, second = looks.get(other.id), other.id in saved  # The other shop was read as well, and it was decided first.
        there, words = self._elsewhere(watch, Shown(other.asin, read.seen.available, read.seen.price, utc_now()) if read and not second else other)
        old['was_there'], _ = self._elsewhere(watch, saved.get(other.id, other))
        # A price that does not count for this person's PIN code is no price for them.
        refused = watch.rejected(item.asin)
        counts = here if here is None or refused is None or here < refused else None
        before = compare.offer(price if available else None, old['was_there'])
        decision = self._still_told(watch, decide_between(**old, here=counts, there=there, second=second), before.price or price, compare.offer(counts, there).price)
        above = watch.pin is not None and is_above(watch.target_price, here) and (there is None or there > watch.target_price)
        return Person(*known, decision, decide_between(**old, here=here, there=there, second=second), here, above, self._known(watch, last, before.available),
            decision.alerted_price is None or bool(last) and insight.alert_product(last) == item.asin, there, other.checked_at, (words,),
            compare.together(*(session.execute(select(TrackerPrice.checked_at, TrackerPrice.price).where(TrackerPrice.item_id == one.id)
                .order_by(TrackerPrice.checked_at)).all() for one in (item, other))))

    @staticmethod
    def _still_told(watch, decision, before, now):
        """decide() forgets the last alert while the price is above the target. One that was only about their PIN code came
        while it was already above, and still holds until a look there says otherwise."""
        still = watch.pin is not None and decision.alerted_price is None and is_above(watch.target_price, now) and is_above(watch.target_price, before)
        return replace(decision, alerted_price=watch.alerted_price) if still else decision

    @staticmethod
    def last_told(session, watch, *items):
        """The last message about a reached target for one of these products."""
        messages = session.scalars(select(TrackerAlert.message).where(TrackerAlert.user_id == watch.user_id,
            TrackerAlert.message.startswith(ON_TARGET + '\n')).order_by(TrackerAlert.created_at.desc()))
        return next((message for message in messages if insight.alert_product(message) in [item.asin for item in items]), None)

    @staticmethod
    def _known(watch, last, available):
        """The price they were told, see Person. alerted_price is the one for everybody, and it can fall while the one at their
        PIN code stays the same. available: whether it could be bought until now."""
        if watch.alerted_price is None or not available:
            return None
        price, _, pin, confirmed, _ = told(last) if last else (None,) * 5
        return price if confirmed and pin == watch.pin else watch.alerted_price

    @staticmethod
    def _elsewhere(watch, other):
        """The price at the other shop, or None when it does not count for this person, and the line about it."""
        there, place = other.price if compare.on_sale(other) else None, f'{cards.ELSEWHERE}{shops.shop(other.asin)}'
        if there is None:
            return None, f'{place}: sold out'
        if not compare.is_fresh(other, utc_now()):
            return None, f'{place}: no new price since {cards.date(other.checked_at)}'
        refused = watch.rejected(other.asin)
        if refused is not None and there >= refused:
            return None, f'{place}: {rupees(there)}, but not for your PIN code'
        return there, f'{place}: {rupees(there)}'

    @staticmethod
    def _before(session, item, seen):
        """What Bright Data said last. After a backup price that is not what the product shows now, and comparing two
        services with each other could make a change out of nothing. Its first price is a start and no change either."""
        saved = session.get(TrackerDetail, item.id)
        kept = saved and saved.data.get('before')
        if kept is None:
            return item.available, item.price
        return (seen.available, seen.price) if kept['available'] is None else (kept['available'], kept['price'] and Decimal(kept['price']))

    @staticmethod
    def _told_there(session, watch, item, person):
        """The other shop was checked by somebody else at the same moment and is at least as cheap now, so its own message said it."""
        other = session.get(TrackerItem, watch.item_id if watch.other_id == item.id else watch.other_id)
        if other.checked_at == person.there_at or not compare.on_sale(other) or other.price > item.price:
            return False
        refused = watch.rejected(other.asin)
        return compare.is_fresh(other, utc_now()) and (refused is None or other.price < refused)

    def check(self, *item_ids, limit=limits.BRIGHTDATA_PER_MONTH, scheduled=False):
        """Check these products for everyone watching them. Returns a Reading or a CheckFailed for each.

        Two shops of one product are both read before anything is decided, and the lower price goes first. So one message
        tells the best price of now, and when that one does not count at somebody's PIN code, the other shop still does."""
        with ThreadPoolExecutor(len(item_ids)) as pool:  # One answer can take a minute.
            found = dict(zip(item_ids, pool.map(lambda item_id: self._safely(self._look, item_id, limit, scheduled), item_ids)))
        looks, saved = {item_id: one for item_id, one in found.items() if isinstance(one, Look)}, {}
        for item_id in sorted(looks, key=lambda item_id: (not looks[item_id].seen.available, looks[item_id].seen.price or 0)):
            found[item_id] = self._safely(self._decide, item_id, looks, saved, scheduled)
        for item_id, error in found.items():
            if isinstance(error, CheckFailed) and not isinstance(error, LimitReached):
                self._note_failure(item_id, error, scheduled)
        return [found[item_id] for item_id in item_ids]

    @staticmethod
    def _safely(step, *args):
        """One product with an answer that nobody thought of must not stop the checks and the messages of all others."""
        try:
            return step(*args)
        except CheckFailed as error:
            return error
        except Exception as error:  # Its text can hold anything, so only its kind is told.
            return CheckFailed(f'Something unexpected happened ({type(error).__name__})')

    def _note_failure(self, item_id, error, scheduled):
        with self._scope() as session:
            item = session.scalar(select(TrackerItem).where(TrackerItem.id == item_id).with_for_update())
            if item is None:
                return
            if not scheduled:  # A scheduled run says it itself.
                self.out(f'{item.asin}: FAILED while somebody waited, {error}.')
            item.next_check_at = self._after_failure(session, item, isinstance(error, WrongLink))
            item.failures += 1

    def _look(self, item_id, limit, scheduled):
        """Read the product. Nothing is saved yet."""
        with self._scope() as session:
            item = session.get(TrackerItem, item_id)
            if item is None:
                raise CheckFailed('The product is no longer tracked')
            asin, last, first = item.asin, item.checked_at, item.checked_at is None
            amazon = not shops.is_flipkart(asin)  # Only Amazon has a fuller reply.
            fuller = amazon and scheduled and not first and self._fuller_due(session, item_id)
            unclear = self._unclear(session, item_id)
        seen, main = self.read(asin, limit=limit, fuller=fuller, waiting=not scheduled, first=first, last=last, unclear=unclear)
        return Look(self.with_specs(item_id, asin, seen) if scheduled and main and not amazon else seen, main)

    def _decide(self, item_id, looks, saved, scheduled):
        """Work out who gets a message, and save it together with the new price. saved: what was known before about the products
        that this was done for already."""
        seen, main = looks[item_id].seen, looks[item_id].main
        # Ask about PIN codes before saving, using the same people and prices the decision is based on.
        with self._scope() as session:
            item = session.get(TrackerItem, item_id)
            if item is None:
                raise CheckFailed('The product is no longer tracked')
            asin, before = self._pin_down(session, item, seen), item.checked_at
            old, amazon, first = Shown(asin, item.available, item.price, before), not shops.is_flipkart(asin), before is None
            # At the first look the person has the price in front of them. Bright Data's own check follows within the hour.
            people = [self._person(session, item, watch, seen, looks, saved) for watch in self._watchers(session, item_id)] if main or not first else []
            extras = self._extras(session, item_id, people, seen) if main else {}
        results, answers, at_pins = [], {}, {}
        for person in people:
            pin, target, rejected, two = person.pin, person.target, person.rejected, bool(person.elsewhere)
            more = ()
            price, confirmed, new_rejected = seen.price, False, None
            alert, remember = person.decision.reason, person.decision.alerted_price
            if not main:
                # Only a reached target is worth a message now, and only when a second service agrees. The rest waits for Bright Data.
                local, place = None, pin or providers.ANY_PIN
                if alert == ON_TARGET and (rejected is None or seen.price < rejected):
                    # The second service has one-time credit, so a product at two shops asks it once a day.
                    uses = ((f'two-shops:{person.watch_id}:{utc_now():%Y-%m-%d}', 1),) if two else ()
                    if answers.get(place) is None and (two or place not in answers):
                        found = self.confirm(asin, place, person.user_id, other=True, uses=uses)
                        if found is not None or not two:  # Asked already today says nothing about the others.
                            answers[place] = found
                    local = answers.get(place)
                if local is None or not local.available or local.price > target or (person.there is not None and person.there < local.price):
                    results.append((person, None, person.alerted, rejected))
                elif not person.is_news(local.price):
                    results.append((person, None, person.alerted if pin is None else remember, None))
                else:
                    results.append((person, alert_text(alert, asin, seen.name, local.price, target, pin, pin is not None, person.elsewhere),
                                    local.price if pin is None else remember, None))
                continue
            refused = rejected is not None and seen.available and seen.price >= rejected
            again = refused and pin is not None and person.again.reason == ON_TARGET
            if again:  # The price there can fall while the general one stays.
                alert, remember = person.again.reason, person.again.alerted_price
            if two and rejected is not None and not (seen.available and seen.price < rejected):
                new_rejected = rejected  # Still true, whatever the other shop asks.
            local = None
            if scheduled and person.above and alert != RESTOCKED:  # A message is not due, so this has a small part of the monthly checks.
                if answers.get(pin) is not None:
                    self._asked(asin, person)
                elif found := self.confirm(asin, pin, person.user_id, uses=self._again(asin, person), monthly=True):
                    answers[pin] = found
                local = answers.get(pin)
            reached = local is not None and local.available and local.price <= target
            if reached:
                at_pins[person.watch_id] = local.price
            if reached and person.is_news(local.price):
                alert, remember, price, confirmed, new_rejected = ON_TARGET, local.price, local.price, True, None
                more = (f'{cards.EVERYBODY}: {rupees(seen.price)}',)
            elif local is not None and (reached or person.told_here):
                remember = person.alerted if reached else None  # Told before, or no longer true.
            if reached and alert == ON_TARGET:
                pass
            elif alert in (None, DROPPED) and person.user_id in extras:
                alert, more = extras[person.user_id].reason, extras[person.user_id].lines  # Says more than "Price dropped".
            elif alert == DROPPED and pin is not None:
                pass  # Small drops are common, so they do not spend PIN credit.
            elif alert and pin is not None:
                kept = person.alerted if two and person.there is not None and target is not None and person.there <= target else None
                if refused and not again:
                    alert, remember, new_rejected = None, kept, rejected
                else:
                    if answers.get(pin) is None and (again or pin not in answers):
                        found = self.confirm(asin, pin, person.user_id, **({'uses': self._again(asin, person), 'monthly': True} if again else {}))
                        if found is not None or not again:  # No turn left for this person says nothing about the others.
                            answers[pin] = found
                    local = answers.get(pin)
                    cheaper_there = local is not None and person.there is not None and local.available and person.there < local.price
                    if local is None and not again:
                        if alert == ON_TARGET and not person.is_news(price):
                            alert, remember = None, person.alerted  # The next check looks again.
                        # Otherwise the message says that nobody could look.
                    elif local is not None and local.available and not cheaper_there and (target is None or local.price <= target or alert == RESTOCKED):
                        price, confirmed, new_rejected = local.price, True, None
                        if person.above and local.price <= target:  # The same message says this too.
                            remember = at_pins[person.watch_id] = local.price
                        if alert == ON_TARGET and not person.is_news(price):
                            alert = None  # Only the price for everybody fell.
                    elif again:
                        alert, remember, new_rejected = None, person.decision.alerted_price if two else kept, rejected
                        if two and person.user_id in extras:  # As without this look.
                            alert, more = extras[person.user_id].reason, extras[person.user_id].lines
                    else:
                        if alert == ON_TARGET:
                            self._asked(asin, person)
                        alert, remember, new_rejected = None, kept, seen.price
            message = alert and alert_text(alert, asin, seen.name, price, target, pin, confirmed, (*person.elsewhere, *more))
            results.append((person, message, remember, new_rejected))
        with self._scope() as session:
            # People first, as everywhere: someone who is closing their account must not stop this check for the others.
            session.execute(select(User.id).where(User.id.in_(select(TrackerWatch.user_id).where(or_(TrackerWatch.item_id == item_id, TrackerWatch.other_id == item_id))
                .union(select(TrackerPurchase.user_id).where(TrackerPurchase.item_id == item_id)))).order_by(User.id)
                .with_for_update(read=True, key_share=True))
            item = session.scalar(select(TrackerItem).where(TrackerItem.id == item_id).with_for_update())
            if item is None:
                raise CheckFailed('The product is no longer tracked')
            if item.checked_at != before:
                return seen  # Another check finished first and already handled the alerts.
            now = utc_now()
            self._keep_before(session, item, now, main)
            item.name, item.available, item.checked_at = seen.name, seen.available, now
            # A new product is due again at once, for what only the fuller reply or Bright Data has. See catch_up().
            item.next_check_at, item.failures = now if first and (amazon or not main) else self._next(session, now), 0
            if seen.available:  # Keep the last known price while out of stock.
                item.price, item.list_price = seen.price, seen.list_price
            item.image_url = seen.image_url or item.image_url
            item.rating = seen.rating if seen.rating is not None else item.rating
            item.ratings_count = seen.ratings_count if seen.ratings_count is not None else item.ratings_count
            session.add(TrackerPrice(item_id=item_id, checked_at=now, price=seen.price, available=seen.available))
            if seen.details and (main or first):
                self._keep_details(session, item_id, now, seen.details, main)
            for person, message, remember, new_rejected in results:
                watch = session.scalar(select(TrackerWatch).where(TrackerWatch.id == person.watch_id).with_for_update())
                if (watch is None or watch.target_price != person.target or watch.pin != person.pin
                        or item_id not in (watch.item_id, watch.other_id) or bool(watch.other_id) != bool(person.elsewhere)):
                    continue  # Removed or changed meanwhile: the next check decides again.
                if person.elsewhere and watch.alerted_price != person.alerted and watch.alerted_price is not None:
                    # The other shop was checked at the same moment and has told them already. Only a lower price is still news.
                    if remember is None or remember >= watch.alerted_price:
                        message, remember = None, watch.alerted_price
                elif person.elsewhere and not message and remember == person.alerted:
                    remember = watch.alerted_price  # Nothing new here, but the other shop's check may just have forgotten it.
                if message and person.elsewhere and not (person.above and message.startswith(ON_TARGET + '\n')) and self._told_there(session, watch, item, person):
                    message = None
                watch.alerted_price = remember
                watch.reject(asin, new_rejected)
                if watch.id in at_pins:
                    at_pin.note(session, watch, asin, at_pins[watch.id], now)
                if message:
                    session.add(TrackerAlert(user_id=watch.user_id, message=message))
            if seen.available and main:
                self._tell_buyers(session, item, now)
        saved[item_id] = old
        return seen

    @staticmethod
    def _pin_down(session, item, seen):
        """A Flipkart address without a colour or size could show another one next time. The first one seen stays."""
        if seen.code and seen.code != item.asin and session.scalar(select(TrackerItem.id).where(TrackerItem.asin == seen.code)) is None:
            try:
                with session.begin_nested():
                    session.execute(update(TrackerItem).where(TrackerItem.id == item.id).values(asin=seen.code))
            except IntegrityError:
                return item.asin  # Someone added that one just now.
            return seen.code
        return item.asin

    @staticmethod
    def _extras(session, item_id, people, seen):
        """What people turned on themselves, as {user: Extra}. Reads only what earlier checks saved."""
        wanted = session.scalars(select(TrackerChoices).where(TrackerChoices.user_id.in_([person.user_id for person in people]),
            or_(TrackerChoices.lowest, TrackerChoices.big_drop, TrackerChoices.new_seller))).all() if seen.available else []
        if not wanted:
            return {}
        rows = session.execute(select(TrackerPrice.checked_at, TrackerPrice.price).where(TrackerPrice.item_id == item_id)
                               .order_by(TrackerPrice.checked_at)).all()
        sellers = session.scalars(select(TrackerFact.seller).where(TrackerFact.item_id == item_id,
            TrackerFact.seller.is_not(None)).order_by(TrackerFact.checked_at)).all()
        found = {}
        for w in wanted:
            person = next(person for person in people if person.user_id == w.user_id)
            best = person.there is None or seen.price <= person.there  # A low price is no news while the other shop asks less.
            found[w.user_id] = choices.extra(w, price=seen.price if best else None, seller=(seen.details or {}).get('seller'),
                                             rows=person.rows or rows, sellers=sellers, now=utc_now())
        return {user_id: extra for user_id, extra in found.items() if extra}

    @staticmethod
    def _fuller_due(session, item_id):
        saved = session.get(TrackerDetail, item_id)
        last = saved and saved.data.get('more')
        # The first look brings only the comments, and the shops and versions are still to come.
        return not last or 'shops' not in last or datetime.fromisoformat(last['at']) < utc_now() - timedelta(days=limits.FULLER_EVERY_DAYS)

    @staticmethod
    def _unclear(session, item_id):
        """The day on which Bright Data's everyday reply had no price, unless it is time to try that one again."""
        saved = session.get(TrackerDetail, item_id)
        day = saved and saved.data.get('unclear')
        return day if day and day > f'{utc_now() - timedelta(days=limits.FULLER_EVERY_DAYS):%Y-%m-%d}' else None

    @staticmethod
    def _keep_before(session, item, now, main):
        """Before a backup price is saved, remember what Bright Data said last. See _before()."""
        saved = session.get(TrackerDetail, item.id)
        known = saved is not None and 'before' in saved.data
        if main and known:
            saved.data = {name: value for name, value in saved.data.items() if name != 'before'}
        elif not main and not known:
            before = {'before': {'available': item.available, 'price': None if item.price is None else str(item.price)}}
            if saved is None:
                session.add(TrackerDetail(item_id=item.id, data=before, checked_at=now))
                session.flush()
            else:
                saved.data = saved.data | before

    @staticmethod
    def _keep_details(session, item_id, now, found, main):
        if 'more' in found:
            found = found | {'more': found['more'] | {'at': now.isoformat()}}
        saved = session.get(TrackerDetail, item_id)
        if saved is None:
            session.add(TrackerDetail(item_id=item_id, data=found, checked_at=now))
        else:
            kept = {} if main else {'before': saved.data['before']}
            saved.data, saved.checked_at = details.merge(saved.data, found) | kept, now
        if not main:
            return  # What changes over time is only compared within one service.
        rank = found.get('rank', {})
        session.add(TrackerFact(item_id=item_id, checked_at=now, rank=rank.get('place'), rank_in=rank.get('name'),
                                seller=found.get('seller'), sellers=found.get('sellers'), bought=found.get('bought')))

    @staticmethod
    def _next(session, now=None):
        products = session.scalar(select(func.count()).select_from(TrackerItem).where(followed()))
        return (now or utc_now()) + timedelta(hours=limits.check_every(products)) - EARLY

    def _after_failure(self, session, item, wrong_link):
        """When to try again. Most failures are chance, so the first one after a price from Bright Data is made up for by the
        next run. While that service is down for longer, this costs one request more for each product, and not one each time."""
        if wrong_link:  # One that had a price before may come back, so only a product that never had one is given up.
            return NEVER if item.checked_at is None else self._next(session)
        saved = session.get(TrackerDetail, item.id)
        hurry = item.failures == 0 and not (saved and 'before' in saved.data)
        return utc_now() + HURRY if hurry else self._next(session)

    @staticmethod
    def _about(session, alert):
        """The product an alert is about, with its lowest price and newest seller. `watch` is None when this person
        bought it or removed it. With two shops the product keeps the name and photo of the first one."""
        item = session.scalar(select(TrackerItem).where(TrackerItem.asin == insight.alert_product(alert.message)))
        if item is None:
            return None, None, None, None
        watch = session.scalar(select(TrackerWatch).where(TrackerWatch.user_id == alert.user_id,
            or_(TrackerWatch.item_id == item.id, TrackerWatch.other_id == item.id)))
        detail = session.get(TrackerDetail, item.id)
        ids = [watch.item_id, watch.other_id] if watch is not None and watch.other_id else [item.id]
        lowest, highest = session.execute(select(func.min(TrackerPrice.price), func.max(TrackerPrice.price)).where(TrackerPrice.item_id.in_(ids))).one()
        lowest = None if lowest == highest else lowest  # A price that never moved is no low one.
        item = session.get(TrackerItem, ids[0]) or item
        return watch, item, lowest, detail and detail.data.get('seller')

    @staticmethod
    def _late(alert, at):
        """Said when a message waited, for quiet hours or a failed send, because the price can be another one by now.
        at: when its price was read, see _settle()."""
        waited = utc_now() - at >= LATE and not alert.message.startswith(cards.WEEK + '\n')
        return f'This was the price on {cards.moment(at)}.' if waited else None

    @staticmethod
    def _of(session, alert):
        """The product an alert names, and this person's watch of it. The watch is None when it began after the alert."""
        item = session.scalar(select(TrackerItem).where(TrackerItem.asin == insight.alert_product(alert.message)))
        return item, item and session.scalar(select(TrackerWatch).where(TrackerWatch.user_id == alert.user_id, TrackerWatch.created_at <= alert.created_at,
            or_(TrackerWatch.item_id == item.id, TrackerWatch.other_id == item.id)))

    @staticmethod
    def _set(session, row, **values):
        """Skipped while something else holds this row. Then its own check or change decides."""
        kind = type(row)
        if session.scalar(select(kind.id).where(kind.id == row.id).with_for_update(skip_locked=True)):
            session.execute(update(kind).where(kind.id == row.id).values(**values))

    @staticmethod
    def _replaced(session, alert, item, watch):
        """Whether a newer message about the same product says this one better."""
        reason = alert.message.partition('\n')[0]
        ids = {item.id} if watch is None or reason == cards.CHEAPER else {watch.item_id, watch.other_id or watch.item_id}
        codes = session.scalars(select(TrackerItem.asin).where(TrackerItem.id.in_(ids))).all()
        for message in session.scalars(select(TrackerAlert.message).where(TrackerAlert.user_id == alert.user_id, TrackerAlert.created_at > alert.created_at)):
            newer = message.partition('\n')[0]
            if insight.alert_product(message) in codes and (newer == reason or newer != cards.CHEAPER and (
                    reason not in (ON_TARGET, RESTOCKED, cards.CHEAPER) or (reason, newer) == (RESTOCKED, ON_TARGET))):
                return True
        return False

    @staticmethod
    def _told_before(session, alert, item):
        """The price in the message before this one, if nothing changed since but the price, and that stayed at the target."""
        for message, at in session.execute(select(TrackerAlert.message, TrackerAlert.created_at).where(TrackerAlert.user_id == alert.user_id,
                TrackerAlert.created_at < alert.created_at, TrackerAlert.message.startswith(ON_TARGET + '\n'),
                or_(TrackerAlert.sent_at.is_not(None), TrackerAlert.mailed_at.is_not(None))).order_by(TrackerAlert.created_at.desc())):
            if insight.alert_product(message) == item.asin:
                price, *same = told(message)[:3]
                left = session.scalar(select(TrackerPrice.id).where(TrackerPrice.item_id == item.id, TrackerPrice.checked_at.between(at, alert.created_at),
                    or_(TrackerPrice.available.is_(False), TrackerPrice.price > same[0])).limit(1))
                return price if left is None and same == list(told(alert.message)[1:3]) else None
        return None

    @staticmethod
    def _drop(session, alert):
        """Ends an alert that has nothing left to tell. One that was told already, in the other way, stays on the Updates page."""
        if alert.sent_at or alert.mailed_at:
            alert.attempts = alert.mail_attempts = SEND_ATTEMPTS
        else:
            session.delete(alert)

    def _settle(self, session, alert):
        """Look at an alert once more before it is sent, because the person or the price can have changed while it waited.
        Returns when its price was read, with the message brought up to date, or None when there is nothing to tell now."""
        item, watch = self._of(session, alert)
        if item is None:
            if not alert.message.startswith(cards.WEEK + '\n') or utc_now() - alert.created_at < LATE:
                return alert.created_at
            now = choices.week_message(session, alert.user_id, utc_now())
            alert.message = now or alert.message  # With the prices of now.
            return alert.created_at if now else self._drop(session, alert)
        reason, name, *_ = alert.message.split('\n')
        price, target, pin, confirmed, more = told(alert.message)
        then = session.execute(select(TrackerPrice.available, TrackerPrice.price).where(TrackerPrice.item_id == item.id,
            TrackerPrice.checked_at <= alert.created_at).order_by(TrackerPrice.checked_at.desc()).limit(1)).one_or_none()
        # A price that was read for their PIN code while everybody else paid more than the target. Then the other one says nothing about it.
        pin_only = confirmed and target is not None and then is not None and then.price is not None and price <= target < then.price
        moved = not pin_only and then is not None and tuple(then) != (item.available, item.price if item.available else None)
        now, waited = item.price if moved else price, utc_now() - alert.created_at >= LATE
        gone = replaced = self._replaced(session, alert, item, watch)
        source, aim = None, None
        if reason == cards.CHEAPER:
            paid = next((Decimal(re.sub('[₹,]', '', line.partition(': ')[2])) for line in more if line.startswith('You paid: ')), None)
            source = session.scalar(select(TrackerPurchase).where(TrackerPurchase.user_id == alert.user_id, TrackerPurchase.item_id == item.id,
                TrackerPurchase.paid == paid, TrackerPurchase.follow_until > utc_now()).limit(1))
            gone = gone or source is None or item.available is False or (moved and now > paid * (1 - insight.CLOSE))
        else:
            source, aim = watch, watch and watch.target_price
            gone = (gone or watch is None or watch.paused or watch.pin != pin or item.available is False
                    or reason == ON_TARGET and (aim is None or now is not None and now > aim or pin_only and watch.alerted_price is None)
                    or reason == DROPPED and aim is not None and now is not None and now > aim
                    or reason.startswith(('Price d', 'Lowest price')) and moved and then.price is not None and now > then.price)
        known = self._told_before(session, alert, item) if reason == ON_TARGET and moved and not (gone or watch.other_id or watch.alerted_price is None) else None
        if gone or known is not None and now is not None and now >= known:
            self.out(f'{item.asin}: an alert that no longer holds was not sent.')
            if not replaced and source is not None and not (alert.sent_at or alert.mailed_at):  # Nobody was told, so the next check may.
                self._set(session, source, **({'told_price': None} if reason == cards.CHEAPER else {'alerted_price': known}))
            return self._drop(session, alert)
        if utc_now() - alert.created_at >= OLD_NEWS and (item.checked_at is None or item.checked_at < utc_now() - OLD_NEWS):
            return None  # Nobody knows whether this still holds. It waits for the product's next check.
        # They changed something meanwhile, or the price did, and this message answers that. So the next check does not say it again.
        if reason == ON_TARGET and (watch.alerted_price is None or moved and not (alert.sent_at or alert.mailed_at or watch.other_id)):
            with self._scope() as own:  # Saved at once, so nobody waits for this row while the message is sent.
                self._set(own, watch, alerted_price=item.price)
        if watch is not None and watch.other_id and (moved or waited):
            other = session.get(TrackerItem, watch.item_id if watch.other_id == item.id else watch.other_id)
            line = self._elsewhere(watch, other)[1]
            more = [line if old.startswith((cards.ELSEWHERE + 'Amazon: ', cards.ELSEWHERE + 'Flipkart: ')) else old for old in more]
        if price is not None:
            alert.message = alert_text(reason, item.asin, name, now, aim, pin, confirmed and not moved, more)
        return item.checked_at if moved else alert.created_at

    def _forget_untold(self):
        """An alert that waited for KEEP_TRYING is too old to send. If nobody was told, the next check may tell them again."""
        now, by_telegram, by_mail = utc_now(), TrackerTelegram.chat_id.is_not(None), TrackerEmail.since.is_not(None)
        # Their other way does not count: a chat that was given up must not end what still waits for email, nor the other way round.
        still_open = or_(and_(or_(by_telegram, ~by_mail), TrackerAlert.attempts < SEND_ATTEMPTS),
                         and_(or_(by_mail, ~by_telegram), TrackerAlert.mail_attempts < SEND_ATTEMPTS))
        with self._scope() as session:
            for alert in session.scalars(select(TrackerAlert).outerjoin(TrackerTelegram, TrackerTelegram.user_id == TrackerAlert.user_id)
                    .outerjoin(TrackerEmail, TrackerEmail.user_id == TrackerAlert.user_id).where(
                    TrackerAlert.sent_at.is_(None), TrackerAlert.mailed_at.is_(None), still_open, TrackerAlert.created_at <= now - KEEP_TRYING,
                    TrackerAlert.created_at > now - 2 * KEEP_TRYING).with_for_update(skip_locked=True, of=TrackerAlert)).all():
                item, watch = self._of(session, alert)
                alert.attempts = alert.mail_attempts = SEND_ATTEMPTS
                if watch is not None and alert.message.startswith(ON_TARGET + '\n') and not self._replaced(session, alert, item, watch):
                    self._set(session, watch, alerted_price=None)

    def summaries(self):
        """Write the weekly summaries that are due. The time is saved together with the message, so none comes twice."""
        now = utc_now()
        slot = choices.last_summary_time(now)
        due = (TrackerChoices.weekly_since < slot, User.status == AccountStatus.ACTIVE)
        people = select(TrackerChoices).join(User, User.id == TrackerChoices.user_id).where(*due)
        with self._scope() as session:
            for row in session.scalars(people.with_for_update(skip_locked=True, key_share=True, of=(TrackerChoices, User))).all():
                row.weekly_since = now
                message = choices.week_message(session, row.user_id, now) if now - slot < choices.SUMMARY_LATE else None
                if message:
                    session.add(TrackerAlert(user_id=row.user_id, message=message))

    @staticmethod
    def _its_turn(tries, again):
        """Whether an alert may be tried now. again: also those that failed before."""
        return or_(*(and_(tries == n, TrackerAlert.created_at <= utc_now() - age) if age else tries == n for n, age in enumerate(TRIES if again else TRIES[:1])))

    def deliver(self, *, again=True):
        """Send waiting alerts. One is marked as sent only after Telegram accepted it, so none get lost.
        again: also try those that failed before. Only the runs do, so nobody's "Check now" uses up the tries of others."""
        token, sent, failed, away = self.keys.get('TELEGRAM_BOT_TOKEN'), 0, 0, 0
        if token is None:
            return 0, 0
        with self._scope() as session:
            waiting = session.execute(select(TrackerAlert.id, TrackerTelegram.chat_id)
                .join(TrackerTelegram, TrackerTelegram.user_id == TrackerAlert.user_id)
                .join(User, User.id == TrackerAlert.user_id)
                .where(TrackerAlert.sent_at.is_(None), self._its_turn(TrackerAlert.attempts, again),
                       TrackerAlert.created_at > utc_now() - KEEP_TRYING,
                       TrackerTelegram.chat_id.is_not(None), User.status == AccountStatus.ACTIVE,
                       TrackerAlert.user_id.not_in(choices.quiet_people(session, utc_now())))
                .order_by(TrackerAlert.created_at)).all()
        buttons = self.keys.get('TELEGRAM_BOT') == 'on'  # Without the bot nobody would answer them.
        closed = set()
        for done, (alert_id, chat_id) in enumerate(waiting):
            if chat_id in closed:
                continue
            if away == AWAY_IN_A_ROW:
                failed += len(waiting) - done
                break
            with self._scope() as session:  # The row stays locked while sending, so two runs cannot both send it.
                alert = session.scalar(select(TrackerAlert).where(TrackerAlert.id == alert_id, TrackerAlert.attempts < SEND_ATTEMPTS,
                    TrackerAlert.sent_at.is_(None)).with_for_update(skip_locked=True))
                at = alert and self._settle(session, alert)
                if at is None:
                    continue
                watch, item, lowest, seller = self._about(session, alert)
                late = self._late(alert, at)
                try:
                    if buttons:
                        telegram.show(self.client, token, chat_id, cards.alert(
                            alert.message, watch, item, lowest, seller, late=late, site=self.site and self.site.origin))
                    else:
                        telegram.send(self.client, token, chat_id, alert.message + (f'\n{late}' if late else ''))
                    alert.sent_at, away = utc_now(), 0
                    sent += 1
                except Away as error:  # Not this message's fault, so it is no failed try.
                    failed, away = failed + 1, away + 1
                    self.out(f'Alert not delivered: {error}.')
                    continue
                except CheckFailed as error:
                    failed, away = failed + 1, 0
                    self.out(f'Alert not delivered: {error}.')
                    if telegram.is_closed(error):
                        closed.add(chat_id)
                alert.attempts += 1
        if closed:  # The website asks them where messages should go, instead of showing Telegram as connected.
            with self._scope() as session:
                session.execute(update(TrackerTelegram).where(TrackerTelegram.chat_id.in_(closed)).values(chat_id=None))
        return sent, failed

    def _turn_off_stopped(self):
        """Somebody who pressed Unsubscribe in their mail app told only Brevo. Their alerts by email end here too then, so that
        Settings shows it and they can turn them on again."""
        asked = utc_now()
        try:
            stopped = mail.stopped(self.client, self.keys)
        except CheckFailed as error:  # The emails are sent anyway. Nearly all of them are for others.
            self.out(f'Stopped addresses not read: {error}.')
            return
        if stopped:
            with self._scope() as session:
                for row in session.scalars(select(TrackerEmail).join(User, User.id == TrackerEmail.user_id).where(
                        User.email.in_(stopped), TrackerEmail.since < asked).with_for_update(of=TrackerEmail)):
                    row.since = None

    def deliver_mail(self, *, again=True):
        """Email waiting alerts to people who asked for it. It never waits for Telegram, nor Telegram for it. again: see deliver()."""
        sent, failed, away = 0, 0, 0
        if not self.mails:
            return 0, 0
        with self._scope() as session:
            quiet = choices.quiet_people(session, utc_now())
        wanted = (TrackerAlert.mailed_at.is_(None), self._its_turn(TrackerAlert.mail_attempts, again),
                  TrackerAlert.created_at > utc_now() - KEEP_TRYING, TrackerAlert.created_at >= TrackerEmail.since,
                  User.status == AccountStatus.ACTIVE,
                  TrackerAlert.user_id.not_in(quiet))
        rows = (select(TrackerAlert, User.email).join(User, User.id == TrackerAlert.user_id)
                .join(TrackerEmail, TrackerEmail.user_id == TrackerAlert.user_id).where(*wanted))
        with self._scope() as session:
            waiting = session.scalars(rows.with_only_columns(TrackerAlert.id).order_by(TrackerAlert.created_at)).all()
        if waiting:
            self._turn_off_stopped()
        for done, alert_id in enumerate(waiting):
            if away == AWAY_IN_A_ROW:
                failed += len(waiting) - done
                break
            with self._scope() as session:  # Locked while sending, as above. Asked again: they may have stopped emails.
                row = session.execute(rows.where(TrackerAlert.id == alert_id)
                                      .with_for_update(skip_locked=True, of=TrackerAlert)).one_or_none()
                if row is None:
                    continue
                alert, email = row
                at = self._settle(session, alert)
                if at is None:
                    continue
                watch, item, lowest, seller = self._about(session, alert)
                subject, content, first = emails.alert(alert.message, watch, item, lowest, seller, self.site,
                    emails.make_code(self.site.csrf_key, 'stop', alert.user_id, email), late=self._late(alert, at))
                try:
                    # An earlier try may have got there, with only the answer to it lost.
                    if utc_now() - alert.created_at < ASK_BREVO or not mail.arrived(self.client, self.keys, email, alert.id):
                        mail.post(self._scope, self.client, self.keys, email, subject, content, emails.uses(alert.user_id), self.site.origin,
                                  first=first, once=alert.id)
                    alert.mailed_at, away = utc_now(), 0
                    sent += 1
                except mail.NoneLeft:
                    failed += 1  # Not a failed try: it goes out if the next day starts before the alert is too old.
                    continue
                except Away as error:  # As in deliver().
                    failed, away = failed + 1, away + 1
                    self.out(f'Alert not emailed: {error}.')
                    continue
                except CheckFailed as error:
                    failed, away = failed + 1, 0
                    self.out(f'Alert not emailed: {error}.')
                alert.mail_attempts += 1
        return sent, failed

    def run(self):
        """One scheduled run. Returns counts, or None when another run is still busy."""
        with self.engine.connect() as lock:
            if not lock.scalar(select(func.pg_try_advisory_lock(RUN_LOCK))):
                return None
            lock.commit()
            try:
                return self._run()
            finally:
                # The database goes to sleep when a shop takes minutes to answer. This connection ends then, and the lock with it.
                with suppress(OperationalError):
                    lock.execute(text('SELECT pg_advisory_unlock(:key)'), {'key': RUN_LOCK})
                    lock.commit()

    def _run(self):
        with self._scope() as session:
            showcase.keep(session)
            limits.forget(session)
        self._forget_untold()
        with self._scope() as session:
            due = self._due(session)
            groups = self._groups(session, due)
        # One answer can take over a minute, so a few products are checked at the same time.
        with ThreadPoolExecutor(AT_ONCE) as pool:
            checked = sum(pool.map(self._try, groups))
        self.summaries()
        sent, unsent = self.deliver()
        mailed, unmailed = self.deliver_mail()
        cutouts.start(self._scope, self.client, self.keys, self.out)
        return {'due': len(due), 'checked': checked, 'failed': len(due) - checked, 'stuck': self._stuck(),
                'alerts_sent': sent, 'alerts_waiting': unsent, 'emails_sent': mailed, 'emails_waiting': unmailed}

    def catch_up(self, *item_ids):
        """Check those of these products that are due now, for somebody who has just seen the first price. The next run can be
        hours away. Each is put off first, so that nobody else checks it at the same time. If this stops, that run does it."""
        now = utc_now()
        with self._scope() as session:
            due = session.execute(select(TrackerItem.id, TrackerItem.asin).where(TrackerItem.id.in_(item_ids), TrackerItem.checked_at.is_not(None),
                TrackerItem.next_check_at <= now, followed()).with_for_update(skip_locked=True, of=TrackerItem)).all()
            session.execute(update(TrackerItem).where(TrackerItem.id.in_([row.id for row in due])).values(next_check_at=now + CATCHING_UP))
            groups = self._groups(session, due)
        if due:
            with ThreadPoolExecutor(len(groups)) as pool:
                list(pool.map(self._try, groups))
            self.deliver(again=False)
            self.deliver_mail(again=False)

    def _stuck(self):
        """How many products had no price from Bright Data for a day, whichever run checked them. A backup price does not
        count, because it starts fewer alerts. After three days it was said often enough. The result is public, so only the
        log names them."""
        read = select(func.max(TrackerFact.checked_at)).where(TrackerFact.item_id == TrackerItem.id).scalar_subquery()
        last, now = func.coalesce(read, TrackerItem.created_at), utc_now()
        with self._scope() as session:
            stuck = session.scalars(select(TrackerItem.asin).where(followed(), TrackerItem.next_check_at < NEVER,
                last < now - timedelta(hours=limits.STUCK_AFTER_HOURS), last > now - timedelta(days=limits.STUCK_UNTIL_DAYS))).all()
        for asin in stuck:
            self.out(f'{asin}: no price from Bright Data for over a day.')
        return len(stuck)

    @staticmethod
    def _due(session):
        """The products to check now. One that somebody follows at two shops comes along with the other shop when its own turn
        is near, because only prices of the same moment can be compared."""
        now, other = utc_now(), aliased(TrackerItem)
        pair = or_(and_(TrackerWatch.item_id == TrackerItem.id, TrackerWatch.other_id == other.id),
                   and_(TrackerWatch.other_id == TrackerItem.id, TrackerWatch.item_id == other.id))
        along = and_(TrackerItem.next_check_at <= now + TOGETHER, select(TrackerWatch.id).join(other, pair).where(other.next_check_at <= now).exists())
        return session.execute(select(TrackerItem.id, TrackerItem.asin).where(or_(TrackerItem.next_check_at <= now, along), followed())
            .order_by(TrackerItem.next_check_at).limit(limits.PRODUCTS_IN_TOTAL)).all()

    @staticmethod
    def _groups(session, due):
        """The products to check, with those together that somebody follows as one at two shops."""
        groups, ids = {row.id: [row] for row in due}, [row.id for row in due]
        for one, other in session.execute(select(TrackerWatch.item_id, TrackerWatch.other_id).where(
                TrackerWatch.item_id.in_(ids), TrackerWatch.other_id.in_(ids))):
            if groups[one] is not groups[other]:
                groups[one] += groups[other]
                groups.update({row.id: groups[one] for row in groups[other]})
        return list({id(group): group for group in groups.values()}.values())

    def _try(self, rows):
        """Check these together. Returns how many of them worked."""
        found = self.check(*(row.id for row in rows), scheduled=True)
        failed = [isinstance(one, CheckFailed) for one in found]
        for row, one, no in zip(rows, found, failed):
            self.out(f'{row.asin}: ' + (f'FAILED, {one}.' if no else f'in stock, {rupees(one.price)}.' if one.available else 'out of stock.'))
        return failed.count(False)
