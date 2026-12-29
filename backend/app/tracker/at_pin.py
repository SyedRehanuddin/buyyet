"""What a product costs at one person's own PIN code, for the pages that show the price for everybody.

Nothing is looked up for it. The checks ask about PIN codes for the messages, and this is what they were told.
"""
from dataclasses import dataclass
from datetime import datetime, time
from decimal import Decimal
import re

from sqlalchemy import or_, select

from ..database.base import utc_now
from . import compare, insight, limits
from .models import TrackerAlert, TrackerPrice, TrackerUsage

REACHED, BACK = 'At or below your target price', 'Back in stock'  # As in checker.py
CONFIRMED = re.compile(r'^Price: ₹([\d,]+\.\d\d)$(?:.|\n)*^Confirmed for PIN (\d{6})$', re.M)


@dataclass(frozen=True)
class AtPin:
    price: Decimal
    asin: str      # Where, for a product at two shops
    at: datetime   # The day it was read


def note(session, watch, asin, price, now):
    """While everybody pays more than the target and this PIN code does not. It is asked again about once a day, and a price
    that was not seen again for three days is forgotten."""
    if price < 20_000_000:  # The most that the column can hold in paise.
        limits.note(session, f'pin-seen:{watch.id}:{asin}:{now.astimezone(insight.INDIA):%Y-%m-%d}', int(price * 100))


def price(session, watch, items):
    """The price at the person's PIN code, or None when it is the one for everybody or is not known. items: its one or two shops."""
    if watch.pin is None or watch.paused:
        return None
    here = {item.asin: item for item in items if compare.on_sale(item) and compare.is_fresh(item, utc_now())}
    return only_there(session, watch, here) or in_message(session, watch, here)


def only_there(session, watch, here):
    if watch.target_price is None or watch.alerted_price is None:
        return None  # Not reached there any more, or the person changed something.
    seen = session.execute(select(TrackerUsage.name, TrackerUsage.used).where(TrackerUsage.name.startswith(f'pin-seen:{watch.id}:'))).all()
    for day, asin, paise in sorted(((*name.split(':')[:1:-1], used) for name, used in seen), reverse=True):
        told, item = Decimal(paise) / 100, here.get(asin)
        if item is not None and told <= watch.target_price < item.price:
            return AtPin(told.quantize(Decimal('.01')), asin, datetime.combine(datetime.fromisoformat(day), time(12), insight.INDIA))
    return None


def in_message(session, watch, here):
    """The last message can also name another price than the one for everybody when both count. Its PIN code was asked about for one
    price, so it says nothing after the next change."""
    aim = watch.target_price
    for message, at in session.execute(select(TrackerAlert.message, TrackerAlert.created_at).where(TrackerAlert.user_id == watch.user_id,
            TrackerAlert.created_at >= watch.created_at, or_(TrackerAlert.message.startswith(REACHED + '\n'), TrackerAlert.message.startswith(BACK + '\n')))
            .order_by(TrackerAlert.created_at.desc())):
        item, found = here.get(insight.alert_product(message)), CONFIRMED.search(message)
        if item is None:
            continue
        told = Decimal(found[1].replace(',', '')) if found and found[2] == watch.pin else item.price
        if told == item.price or aim is not None and told <= aim < item.price or not same_since(session, item, at):
            return None
        return AtPin(told, item.asin, at)
    return None


def same_since(session, item, at):
    """Whether the price for everybody has been the same at every check since then."""
    then = select(TrackerPrice.checked_at).where(TrackerPrice.item_id == item.id, TrackerPrice.checked_at <= at).order_by(
        TrackerPrice.checked_at.desc()).limit(1).scalar_subquery()
    return set(session.scalars(select(TrackerPrice.price).where(TrackerPrice.item_id == item.id, TrackerPrice.checked_at >= then))) == {item.price}


def refused(watch, items):
    """Whether the price for everybody has reached the target, but the shop asks more at this person's PIN code or does not deliver
    there. Then no message comes."""
    if watch.pin is None or watch.target_price is None:
        return False
    reached = [item for item in items if compare.on_sale(item) and compare.is_fresh(item, utc_now()) and item.price <= watch.target_price]
    return bool(reached) and all((no := watch.rejected(item.asin)) is not None and item.price >= no for item in reached)
