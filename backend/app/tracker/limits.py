"""Hard limits. A use is counted before the request is sent, so a crash can never overspend."""
from datetime import timedelta
from decimal import Decimal
from hashlib import sha256
from math import ceil

from sqlalchemy import delete, func, update
from sqlalchemy.dialects.postgresql import insert

from ..auth.models import UNKNOWN_PEER, AuthRateLimit, AuthSession
from ..database.base import utc_now
from .models import TrackerUsage

PRODUCTS_PER_USER = 5
PRODUCTS_IN_TOTAL = 60
BOUGHT_PER_USER = 100
FOLLOW_BOUGHT_DAYS = 10    # Many products can be returned for about that long.
CHECK_EVERY_HOURS = 6      # At the soonest. With more products each one waits longer, see check_every().
CHECKS_PER_DAY = 120
CHECK_NOW_PER_DAY = 5
GIVEN_BACK_PER_DAY = 3  # So many lookups that brought no price are not counted. More are, so that nobody can go on for ever.
COMPARE_PER_DAY = 10       # Products to look up as the second shop of one that is followed
FULLER_EVERY_DAYS = 3      # One scheduled check in three days asks for the fuller reply instead. Same price, one credit.
FULLER_PER_DAY = 25        # Enough for every product, and for a few whose everyday reply turns out to have no price. This is all both can waste.

# Bright Data gives 5,000 free credits a month and does NOT stop at zero, so we stop early.
BRIGHTDATA_PER_MONTH = 4500
# Anyone can open several accounts, so these count the whole site. The scheduled checks need up to 120.
BRIGHTDATA_PER_DAY = 145
CHECK_NOW_PER_DAY_ALL = 25
SECOND_ASKS_PER_DAY = 10    # When somebody is waiting and the first request is slow
NEW_PRODUCTS_PER_DAY_ALL = 25
NEW_PRODUCTS_PER_DAY = 6           # For one person
NEW_PRODUCTS_UNREACHED = 15        # For everybody together who gets no messages yet. The rest is kept for the others.
UNREACHED_DAYS = 7                 # A product is checked this long for somebody no message can reach.
BRIGHTDATA_CHECK_NOW_UNTIL = 4200  # The rest is kept for the scheduled checks.
BRIGHTDATA_KEEP_FREE = 500         # Also stop when their own counter shows this few left.
# Scrape.do gives 1,000 free checks a month. It refuses at zero, so this only keeps one person from using them all.
SCRAPEDO_PER_MONTH, SCRAPEDO_PER_USER = 950, 200
# SerpApi, for Flipkart, gives 250 a month and also refuses at zero.
SERPAPI_PER_MONTH, SERPAPI_PER_USER = 240, 80
# Of those, what the first look at a new product may use, and what may stand in while Bright Data has no answer.
# At least 450 and 120 are always left for the PIN codes.
SCRAPEDO_FIRST_PER_MONTH, SCRAPEDO_BACKUP_PER_MONTH, SCRAPEDO_BACKUP_PER_DAY = 300, 200, 25
SERPAPI_FIRST_PER_MONTH, SERPAPI_BACKUP_PER_MONTH, SERPAPI_BACKUP_PER_DAY = 70, 50, 6
# When no message is due, a PIN code is asked again after it refused a price, and while the price for everybody is above the target:
# once a day up to NEAR_TARGET above it, and once in FAR_EVERY_DAYS further away, where a PIN code alone hardly ever reaches it.
# They share these, as (everybody, one person) a day. That is at most 310 and 62 a month, so in the busiest month 140 and 58 are
# left for the alerts themselves. More for Flipkart would leave those too few, and nobody stands in for SerpApi.
# With more products than this each one waits longer, see again_until().
NEAR_TARGET, FAR_EVERY_DAYS = Decimal('1.25'), 7
SCRAPEDO_AGAIN_PER_DAY, SERPAPI_AGAIN_PER_DAY = (10, 5), (2, 2)
SPECS_ASKS_PER_MONTH = 3  # SerpApi, for one product whose specifications Bright Data mixed up. They count as backup checks.
STUCK_AFTER_HOURS, STUCK_UNTIL_DAYS = 24, 4  # How long a product without a price from Bright Data is counted in the run's result.
BACKUP_AFTER_HOURS = 10  # One missed check is no reason to use it. Two in a row are, or somebody who is waiting.
# One-time credit, shared by everyone: Clair about 380 PIN checks, ASA about 995.
CLAIR_IN_TOTAL, CLAIR_PER_USER = 350, 30
ASA_IN_TOTAL, ASA_PER_USER = 900, 90

# Brevo gives 300 free emails a day for the whole account, which other projects may share.
MAILS_PER_DAY_ALL = 200
# Each kind has its own part of those, so that none can use up the emails of another.
ALERT_MAILS_PER_DAY_ALL, ALERT_MAILS_PER_DAY = 100, 10
ADDRESS_CHECKS_PER_DAY_ALL, ADDRESS_CHECKS_PER_DAY = 40, 3
PASSWORD_LINKS_PER_DAY_ALL, PASSWORD_LINKS_PER_DAY = 50, 6
PASSWORD_NOTICES_PER_DAY_ALL = 10
# Anybody can type in an address that is not theirs. Until its owner has confirmed it, it gets less.
UNPROVEN_LINKS_PER_DAY_ALL, UNPROVEN_LINKS_PER_DAY = 30, 3
# From one internet connection. A home, a school or a phone company can share one, so these only stop what could
# be somebody else's address, and never signing in or a confirmed address.
MAILS_ASKED_PER_VISITOR = 10
ACCOUNTS_PER_VISITOR = 20

CUTOUTS_PER_DAY = 12  # GitHub gives 2,000 free minutes a month, and one takes about two.
CUTOUT_STARTS_PER_DAY = 15

# How old an alert has to be for each try to send it. The last ones wait for a long outage to end.
TRIES = tuple(timedelta(hours=hours) for hours in (0, 0, 3, 8, 16))
SEND_ATTEMPTS = len(TRIES)

BOT_MESSAGES_PER_MINUTE = 30  # From one chat. More are ignored.


def check_every(products):
    """Hours between two checks of one product, so that all of them together stay within CHECKS_PER_DAY."""
    return max(CHECK_EVERY_HOURS, ceil(products * 24 / CHECKS_PER_DAY))


def again_until(today, everybody, mine, allowed, far=None):
    """The last day of a period in which each product gets one more look at its PIN code. Usually that is today.
    everybody, mine: how many products want one a day. allowed: how many looks there are for them a day.
    far: the id of a product that is far from its target. Each of those has its own day of the week."""
    days = max(1, ceil(everybody / allowed[0]), ceil(mine / allowed[1]))
    if far:
        days = max(days, FAR_EVERY_DAYS)
    return today + timedelta(days=days - 1 - (today.toordinal() + (far.int if far else 0)) % days)


def address(email):
    """Names an address in a counter without showing it. A new account for the same address does not start again at 0."""
    return sha256(('counter\0' + email).encode()).hexdigest()[:32]


def take_visitor(session, name, peer, limit):
    """Count one use today for whoever has this internet address. The address itself is not saved."""
    if peer == UNKNOWN_PEER:
        return True  # Everyone would share one counter. The limits for the whole site still hold.
    return take(session, f'{name}:{sha256(("visitor\0" + peer).encode()).hexdigest()[:32]}:{utc_now():%Y-%m-%d}', limit)


def forget(session):
    """Counters of days and months, sign-in limits and sign-ins that ended long ago. They can still point at a person who has left."""
    before = utc_now() - timedelta(days=2)
    for shape, first in ((r':\d{4}-\d\d-\d\d$', f'{before:%Y-%m-%d}'), (r':\d{4}-\d\d$', f'{before:%Y-%m}')):
        session.execute(delete(TrackerUsage).where(TrackerUsage.name.regexp_match(shape), func.right(TrackerUsage.name, len(first)) < first))
    session.execute(delete(AuthRateLimit).where(AuthRateLimit.window_started_at < before))
    session.execute(delete(AuthSession).where(func.least(AuthSession.expires_at, AuthSession.revoked_at) < before))


def give_back(session, name):
    """For a use that take() counted, when the service took no request at all."""
    session.execute(update(TrackerUsage).where(TrackerUsage.name == name, TrackerUsage.used > 0).values(used=TrackerUsage.used - 1))


def give_back_failed(session, name):
    """The same for a person's own use of today that brought no price. name ends with the day. The limits of the whole site still
    count it, because the price services were asked."""
    if take(session, 'back-' + name, GIVEN_BACK_PER_DAY):
        give_back(session, name)


def note(session, name, value):
    """Keeps a small number under a name that ends with a day, so that forget() takes it away again."""
    session.execute(insert(TrackerUsage).values(name=name, used=value).on_conflict_do_update(index_elements=[TrackerUsage.name], set_={'used': value}))


def take(session, name, limit):
    """Count one use unless the limit is reached. Safe when several checks run at once."""
    if limit < 1:
        return False
    statement = insert(TrackerUsage).values(name=name, used=1)
    return session.scalar(statement.on_conflict_do_update(index_elements=[TrackerUsage.name],
        set_={'used': TrackerUsage.used + 1}, where=TrackerUsage.used < limit).returning(TrackerUsage.used)) is not None
