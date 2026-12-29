"""Alert rules and price service answers for the tracker. Nothing leaves this PC."""
from decimal import Decimal as D
import json
import logging

import httpx2
import pytest

from backend.app.auth.service import AuthFailure
from backend.app.tracker import details, providers, routes
from backend.app.tracker.checker import Checker, alert_text, decide
from backend.app.tracker.providers import CheckFailed, NoPrice, Reading, WrongLink

ASIN, PIN = 'B0GQTSHLLR', '700001'
BRIGHT = {'title': 'Earbuds', 'asin': ASIN, 'final_price': 4599, 'initial_price': 5999, 'currency': 'INR',
          'availability': 'In stock', 'rating': 4.2, 'reviews_count': 2313,
          'image_url': 'https://m.media-amazon.com/images/I/a.jpg'}
CLAIR = {'product': {'asin': ASIN, 'title': 'Earbuds', 'price': 4014, 'currency': 'INR', 'original_price': None,
                     'availability': 'In stock', 'delivery_location': f'Kolkata {PIN}'}}
ASA = {'asin': ASIN, 'title': 'Earbuds', 'price': 4013, 'price_buybox': 4013, 'currency': 'INR',
       'stock': 'Only 2 left in stock.', 'delivery_location': {'zip_code': PIN}}


def client(*answers):
    answers, requests = list(answers), []

    def reply(request):
        requests.append(request)
        status, body = answers.pop(0)
        return httpx2.Response(status, json=body)
    made = httpx2.Client(transport=httpx2.MockTransport(reply))
    made.requests = requests
    return made


def seen(price, available=True):
    return Reading('Earbuds', available, None if price is None else D(price))


def rule(price, *, was=True, old='100', alerted=None, target=None, available=True):
    return decide(was_available=was, old_price=old and D(old), alerted_price=alerted and D(alerted),
                  target=target and D(target), seen=seen(price, available))


def test_target_is_announced_once_then_only_for_a_lower_price():
    assert rule('90', target='90').reason == 'At or below your target price'
    assert rule('90', target='90', alerted='90').reason is None
    assert rule('89', target='90', alerted='90').reason == 'At or below your target price'
    assert rule('91', target='90', alerted='90').alerted_price is None  # Reaching it again is news.


def test_stock_changes_and_drops():
    assert rule('100', was=False).reason == 'Back in stock'
    assert rule('80', target='90', alerted='80', was=False).reason == 'At or below your target price'
    assert rule(None, target='90', alerted='80', available=False).alerted_price == D('80')
    assert rule('99').reason == 'Price dropped' and rule('101').reason is None
    assert rule('99', target='50').reason is None
    first = rule('100', was=None, old=None)
    assert first.reason is None


def test_brightdata_answer_and_request():
    http = client((200, [BRIGHT]))
    assert providers.brightdata(http, 'secret', ASIN) == Reading('Earbuds', True, D('4599.00'), D('5999.00'),
        BRIGHT['image_url'], D('4.2'), 2313)
    assert json.loads(http.requests[0].content) == [{'url': f'https://www.amazon.in/dp/{ASIN}'}]
    assert 'secret' not in str(http.requests[0].url)


FLIP = 'itmfb2d6b6ac46c9'
FLIPKART = {'sku': 'FB2D6B6AC46C9', 'name': 'OnePlus Nord Buds 4 Pro', 'brand': 'OnePlus', 'currency': 'INR', 'price': 4599, 'list_price': 4999,
            'average_customer_review': 4.4, 'number_of_customer_reviews': 1147, 'number_of_customer_ratings': 10186, 'availability': 1,
            'image_urls': ['https://rukminim1.flixcart.com/image/1000/1000/a.png?q=90', 'https://rukmini1.flixcart.com/b.jpeg?q=70', 'https://rukmini1.flixcart.com.evil.example/a.png'],
            'features': 'Fast Charging Support, With Deep Bass', 'attributes': [{'key': 'Brand', 'value': 'Model Name'}],
            'breadcrumbs': [{'category': 'Home'}, {'category': 'Audio & Video'}, 'odd']}


def test_flipkart_answer_and_request():
    http = client((200, [FLIPKART]))
    seen = providers.brightdata(http, 'k', FLIP)
    assert seen == Reading('OnePlus Nord Buds 4 Pro', True, D('4599.00'), D('4999.00'), FLIPKART['image_urls'][0], D('4.4'), 10186)
    assert seen.details == {'photos': FLIPKART['image_urls'][:2], 'features': ['Fast Charging Support', 'With Deep Bass'],
                            'brand': 'OnePlus', 'path': ['Audio & Video']}  # Its specifications come mixed up.
    assert http.requests[0].url.params['dataset_id'] == providers.BRIGHTDATA_FLIPKART
    assert json.loads(http.requests[0].content) == [{'url': f'https://www.flipkart.com/product/p/{FLIP}'}]
    # Colours and sizes share an address. The one that was asked for must be the one that comes back.
    blue = client(*[(200, [FLIPKART | {'variant_id': v}]) for v in ('ACCHH98VEHBAHRYH', 'ACCGREYGREYGREYG', None)])
    assert providers.brightdata(blue, 'k', FLIP + '-ACCHH98VEHBAHRYH').code == FLIP + '-ACCHH98VEHBAHRYH'
    assert json.loads(blue.requests[0].content) == [{'url': f'https://www.flipkart.com/product/p/{FLIP}?pid=ACCHH98VEHBAHRYH'}]
    for _ in range(2):
        with pytest.raises(CheckFailed):
            providers.brightdata(blue, 'k', FLIP + '-ACCHH98VEHBAHRYH')
    gone = providers.brightdata(client((200, [FLIPKART | {'availability': 2, 'price': None}])), 'k', FLIP)
    assert gone.available is False and gone.price is None


@pytest.mark.parametrize('change', [{'sku': 'OTHER'}, {'currency': 'USD'}, {'price': None}, {'name': None}, {'availability': 0}, {'availability': None}])
def test_flipkart_answers_that_are_not_clear_are_refused(change):
    with pytest.raises(CheckFailed):
        providers.brightdata(client((200, [FLIPKART | change])), 'k', FLIP)


@pytest.mark.parametrize('odd', [None, -5, 'text', {}, [None], [[]], [{}], 10**30])
def test_odd_flipkart_extras_never_spoil_the_price(odd):
    extras = dict.fromkeys(('image_urls', 'features', 'breadcrumbs', 'brand', 'seller_name', 'number_of_customer_ratings',
                            'average_customer_review'), odd)
    assert providers.brightdata(client((200, [FLIPKART | extras])), 'k', FLIP).price == D('4599.00')


def test_brightdata_waits_for_a_slow_result_without_asking_twice():
    http, waits = client((202, {'snapshot_id': 's_1'}), (202, {'status': 'running'}), (200, [BRIGHT])), []
    assert providers.brightdata(http, 'k', ASIN, wait=waits.append).price == D('4599.00')
    assert [r.method for r in http.requests] == ['POST', 'GET', 'GET'] and len(waits) == 2


def test_an_answer_after_more_than_four_minutes_still_counts():
    http, waits = client((202, {'snapshot_id': 's_1'}), *[(202, {'status': 'running'})] * 20, (200, [BRIGHT])), []
    assert providers.brightdata(http, 'k', ASIN, wait=waits.append).price == D('4599.00')
    assert 60 + sum(waits) == 270
    never = client((202, {'snapshot_id': 's_1'}), *[(202, {'status': 'running'})] * providers.SNAPSHOT_TRIES)
    with pytest.raises(CheckFailed, match='too long'):
        providers.brightdata(never, 'k', ASIN, wait=lambda seconds: None)


def slow(*answers, again=lambda: True):
    http = client((202, {'snapshot_id': 's_1'}), *answers)
    price = providers.brightdata(http, 'k', ASIN, wait=lambda seconds: None, again=again).price
    return price, [r.url.path.rsplit('/', 1)[1] for r in http.requests]


def test_somebody_who_waits_gets_whichever_of_two_requests_is_first():
    first, busy = D('4599.00'), (202, {'status': 'running'})
    assert slow((200, [BRIGHT])) == (first, ['scrape', 'scrape'])
    assert slow((202, {'snapshot_id': 's_2'}), busy, (200, [BRIGHT])) == (first, ['scrape', 'scrape', 's_1', 's_2'])
    assert slow((202, {'snapshot_id': 's_2'}), (200, [BRIGHT])) == (first, ['scrape', 'scrape', 's_1'])
    assert slow((500, {}), (200, [BRIGHT])) == (first, ['scrape', 'scrape', 's_1'])  # The first is still on its way.
    assert slow((200, [BRIGHT]), again=lambda: False) == (first, ['scrape', 's_1'])
    quick = client((200, [BRIGHT]))
    providers.brightdata(quick, 'k', ASIN, again=lambda: pytest.fail('A quick answer needs no second request'))


def test_a_link_that_can_never_work_says_so():
    for answer, words in (({'asin': 'B004YAVF8I', 'title': 'Mouse', 'is_available': False}, 'Amazon opens a different product'),
                          ({'error': 'dead page', 'error_code': 'dead_page'}, 'no page for this link')):
        with pytest.raises(WrongLink, match=words) as error:
            providers.brightdata(client((200, [answer])), 'k', ASIN)

        class Checker:
            def check(self, item_id, limit):
                return [error.value]
        told, = routes.look(Checker(), None)
        assert told.status == 422 and words in told.detail and told.detail.endswith('.')


@pytest.mark.parametrize('change', [{'asin': 'B000000000'}, {'currency': 'USD'}, {'final_price': None}, {'title': ''},
                                    {'availability': 'See options'}, {'error': 'blocked'}, {'final_price': 'soon'}])
def test_unclear_answers_are_failures_and_never_out_of_stock(change):
    with pytest.raises(CheckFailed):
        providers.brightdata(client((200, [BRIGHT | change])), 'k', ASIN)


def fetch(monkeypatch, *answers, allowed=lambda names: True, code=ASIN, **options):
    """One reading from Bright Data without a database: what it was asked for, what was counted, and the price or error."""
    http, counted = client(*answers), []
    checker = Checker(None, http, {'BRIGHTDATA_API_KEY': 'k'})
    monkeypatch.setattr(providers, 'brightdata_credits_left', lambda *_: None)
    monkeypatch.setattr(checker, '_take', lambda *uses: allowed([name for name, _ in uses]) and not counted.append(len(uses)))
    try:
        found = checker.fetch(code, **options).price
    except CheckFailed as error:
        found = type(error), str(error)
    kinds = {providers.BRIGHTDATA_DATASET: 'everyday', providers.BRIGHTDATA_FULLER: 'fuller', providers.BRIGHTDATA_FLIPKART: 'flipkart'}
    return [kinds[r.url.params['dataset_id']] for r in http.requests], len(counted), found


def test_an_unclear_everyday_reply_is_asked_again_in_full_once(monkeypatch):
    clear, unclear, down = (200, [BRIGHT]), (200, [BRIGHT | {'final_price': None}]), (500, {})
    price, words = D('4599.00'), (NoPrice, 'Bright Data did not clearly show price and stock')
    assert fetch(monkeypatch, clear) == (['everyday'], 1, price)
    assert fetch(monkeypatch, unclear, clear) == (['everyday', 'fuller'], 2, price)
    assert fetch(monkeypatch, unclear, unclear) == (['everyday', 'fuller'], 2, words)
    asked, counted, (_, said) = fetch(monkeypatch, unclear, down)
    assert (asked, counted) == (['everyday', 'fuller'], 2) and '500' in said
    assert fetch(monkeypatch, down)[0] == ['everyday']  # An outage is no reason to ask twice.
    assert fetch(monkeypatch, down, unclear, fuller=True) == (['fuller', 'everyday'], 2, words)  # It was asked already.
    assert fetch(monkeypatch, unclear, allowed=lambda names: len(names) == 2) == (['everyday'], 1, words)  # No fuller one is left today.
    assert fetch(monkeypatch, (200, [FLIPKART | {'price': None}]), code=FLIP) == (['flipkart'], 1, words)


def test_out_of_stock_has_no_price():
    item = BRIGHT | {'availability': 'Currently unavailable.', 'final_price': None, 'currency': None}
    result = providers.brightdata(client((200, [item])), 'k', ASIN)
    assert result.available is False and result.price is None


def test_credits_left():
    assert providers.brightdata_credits_left(client((200, {'is_enabled': True, 'left_credits': 12})), 'k') == 12
    assert providers.brightdata_credits_left(client((200, {'is_enabled': False, 'left_credits': 0})), 'k') == 0
    assert providers.brightdata_credits_left(client((403, {})), 'k') is None


def test_pin_services_must_answer_for_the_requested_pin():
    assert providers.clair(client((200, CLAIR)), 'k', ASIN, PIN).price == D('4014.00')
    assert providers.asa(client((200, ASA)), 'k', ASIN, PIN).price == D('4013.00')
    with pytest.raises(CheckFailed):
        providers.clair(client((200, CLAIR)), 'k', ASIN, '110001')
    with pytest.raises(CheckFailed):
        providers.asa(client((200, ASA | {'delivery_location': None})), 'k', ASIN, PIN)


SCRAPEDO = {'asin': ASIN, 'name': 'Earbuds', 'price': 4014, 'list_price': 5999, 'currency': 'INR', 'in_stock': True, 'rating': 4.2,
            'total_ratings': 2313, 'buybox_condition': 'NEW', 'shipping_info': ['FREE delivery Sunday, 27 December. Details', f'Deliver to Kolkata {PIN}\u200c']}


def test_scrapedo_answer_and_request():
    http = client((200, SCRAPEDO))
    assert providers.scrapedo(http, 'k', ASIN, PIN) == Reading('Earbuds', True, D('4014.00'), D('5999.00'), None, D('4.2'), 2313)
    assert dict(http.requests[0].url.params) == {'token': 'k', 'asin': ASIN, 'geocode': 'in', 'zipcode': PIN}
    gone = providers.scrapedo(client((200, SCRAPEDO | {'in_stock': False})), 'k', ASIN, PIN)
    assert gone.available is False and gone.price is None  # It still sends a price for something sold out.


@pytest.mark.parametrize('change', [{'shipping_info': None}, {'shipping_info': []}, {'shipping_info': ['Deliver to Kolkata 1700001', 'Model 700001']}, {'asin': 'B000000000'},
                                    {'in_stock': None}, {'price': None}, {'currency': 'USD'}, {'buybox_condition': 'USED'}])
def test_unclear_scrapedo_answers_are_refused(change):
    with pytest.raises(CheckFailed):
        providers.scrapedo(client((200, SCRAPEDO | change)), 'k', ASIN, PIN)


PID = 'ACCHH98VEHBAHRYH'
SERPAPI = {'product_id': PID, 'title': 'Buds', 'price': '₹4,599', 'extracted_price': 4599, 'extracted_old_price': 4999, 'rating': 4.4,
           'ratings_count': 10186, 'stock': 'In stock', 'deliverable': True}


def serp(change=(), pin=PIN):
    return client((200, {'search_information': {'delivery_zip': pin}, 'product_results': SERPAPI | dict(change)}))


def test_serpapi_answer_and_request():
    http, code = serp(), f'{FLIP}-{PID}'
    assert providers.serpapi(http, 'k', code, PIN) == Reading('Buds', True, D('4599.00'), D('4999.00'), None, D('4.4'), 10186)
    assert dict(http.requests[0].url.params) == {'engine': 'flipkart_product', 'product_id': PID, 'delivery_zip': PIN, 'api_key': 'k'}
    for change in ({'deliverable': False}, {'stock': 'Out of stock'}):
        assert providers.serpapi(serp(change), 'k', code, PIN).available is False
    for wrong in (serp(pin='110001'), serp({'product_id': 'OTHER'}), serp({'deliverable': None}), serp({'stock': None}), serp({'price': '$4'})):
        with pytest.raises(CheckFailed):
            providers.serpapi(wrong, 'k', code, PIN)
    with pytest.raises(CheckFailed):
        providers.serpapi(client(), 'k', FLIP, PIN)  # Without a colour or size nothing is asked.


def test_a_price_for_everybody_needs_proof_of_the_product():
    """Asked for a link that Amazon forwards, Scrape.do repeats the old code. Only the page's own details tell."""
    sent = SCRAPEDO | {'shipping_info': [f'Deliver to New Delhi {providers.ANY_PIN}'], 'technical_details': {'ASIN': ASIN, 'Colour': 'Black'},
                       'images': [{'url': 'https://m.media-amazon.com/images/I/51LRQwB1VhL._SL1500_.jpg'}, 'odd'], 'about_item': ['Loud'],
                       'category_path': [{'name': 'Electronics'}], 'sold_by': 'A shop'}
    http = client((200, sent))
    seen = providers.scrapedo(http, 'k', ASIN)
    assert seen.price == D('4014.00') and seen.image_url.endswith('51LRQwB1VhL._SL1500_.jpg') and http.requests[0].url.params['zipcode'] == providers.ANY_PIN
    assert seen.details == {'photos': [seen.image_url], 'features': ['Loud'], 'specs': [['Colour', 'Black']], 'seller': 'A shop', 'path': ['Electronics']}
    for wrong in ({'ASIN': 'B004YAVF8I'}, {}, None, 'odd'):
        with pytest.raises(CheckFailed):
            providers.scrapedo(client((200, sent | {'technical_details': wrong})), 'k', ASIN)
    with pytest.raises(CheckFailed):  # Also for one PIN code, when it names another one.
        providers.scrapedo(client((200, SCRAPEDO | {'technical_details': {'ASIN': 'B004YAVF8I'}})), 'k', ASIN, PIN)
    # Watches, clothes and more have a page with another table.
    watch = {'technical_details': None, 'product_details': {'ASIN': ASIN, 'Colour': 'Silver', 'Packer': 'A shop, 1st Floor, Mumbai'}}
    seen = providers.scrapedo(client((200, sent | watch)), 'k', ASIN)
    assert seen.price == D('4014.00') and seen.details['specs'] == [['Colour', 'Silver']]
    with pytest.raises(CheckFailed):
        providers.scrapedo(client((200, sent | watch | {'product_details': {'ASIN': 'B004YAVF8I'}})), 'k', ASIN)
    book = {'asin': '1847941834', 'brand': 'James Clear     \n   \t(Author) \n  Format: Paperback', 'technical_details': None,
            'product_details': {'ISBN-10': '1847941834', 'Print length': '320 pages'}}
    seen = providers.scrapedo(client((200, sent | book)), 'k', '1847941834')
    assert seen.price == D('4014.00') and seen.details['brand'] == 'James Clear' and ['Print length', '320 pages'] in seen.details['specs']
    with pytest.raises(CheckFailed):
        providers.scrapedo(client((200, sent | book | {'asin': '1847943918'})), 'k', '1847943918')


def test_a_specification_is_in_words():
    given = {'Noise Control': 'active_noise_cancellation', 'Hardware': 'windows_8', 'System Requirements': 'system_requirements', 'Updates': 'unknown',
             'Model': 'WH_1000', 'Name': 'name', 'Importer': 'A shop, 1st Floor, Mumbai'}
    assert details.specs([{'type': name, 'value': value} for name, value in given.items()]) == [
        ['Noise Control', 'Active noise cancellation'], ['Hardware', 'Windows 8'], ['Model', 'WH_1000']]


def test_flipkart_for_everybody_is_not_about_one_place():
    small = 'https://rukminim2.flixcart.com/image/312/312/xif0q/headphone/f/q/n/x.jpeg?q=70'
    http = client((200, {'product_results': SERPAPI | {'deliverable': None, 'thumbnails': [small], 'seller': {'name': 'S'}, 'variants': [
        {'title': 'Color', 'items': [{'name': 'Red'}, {'name': 'Blue', 'selected': True}]}, {'title': 'Size', 'items': [{'name': 'M', 'selected': True}]}, 'odd']}}))
    seen = providers.serpapi(http, 'k', f'{FLIP}-{PID}')
    assert seen.available and 'delivery_zip' not in http.requests[0].url.params
    assert seen.image_url == 'https://rukminim2.flixcart.com/image/1000/1000/xif0q/headphone/f/q/n/x.jpeg?q=90' and seen.details['seller'] == 'S'
    assert seen.details['chosen'] == [['Colour', 'Blue'], ['Size', 'M']]


def test_what_flipkart_says_about_a_product_is_kept():
    text = 'Functioning silently, this mouse helps you to work without disturbing anyone.'
    assert details.read_flipkart({'attributes': [{'key': text, 'value': 'Brand'}, {'key': 'Model Name', 'value': 'Type'}]}) == {'about': text}
    for wrong in (None, 'odd', [], ['odd'], [{'key': 'Brand'}], [{'key': None}], [{'key': 'Warranty of the product is limited to manufacturing defects only, for one year'}]):
        assert details.read_flipkart({'attributes': wrong}) == {}
    groups = [{'title': 'General', 'items': [{'name': 'Brand', 'value': 'Logitech'}, {'name': 'Color', 'value': 'Black'}, 'odd', {'name': None}]}, 'odd', {'items': None}]
    assert details.read_serpapi({'description': text, 'specifications': groups}) == {'about': text, 'specs': [['Brand', 'Logitech'], ['Color', 'Black']], 'aspects': []}
    long = details.about('A sentence that is not short at all. ' * 100)
    assert len(long) <= details.ABOUT and long.endswith('at all.')
    assert details.about('word ' * 1000).endswith('word…') and len(details.about('word ' * 1000)) <= details.ABOUT + 1
    # Bright Data has no specifications for Flipkart, so the ones that are known stay.
    assert details.merge({'specs': [['Brand', 'Logitech']], 'about': text}, {'seller': 'S'}) == {'specs': [['Brand', 'Logitech']], 'about': text, 'seller': 'S'}
    # Nor does it name the size of clothes. The code of a product always means the same one.
    known = {'chosen': [['Colour', 'Blue'], ['Size', 'M']]}
    assert details.merge(known, {'chosen': [['Colour', 'Blue']]}) == known and details.merge({'chosen': [['Colour', 'Blue']]}, known) == known


def test_odd_extras_never_stop_a_quick_answer():
    for odd in (None, 5, 'x', [None], [5], {'a': None}):
        assert details.read_scrapedo({name: odd for name in ('images', 'about_item', 'technical_details', 'sold_by', 'brand', 'category_path', 'reviews_summary',
            'customer_reviews', 'total_ratings', 'sales_volume', 'best_seller_rankings')}) in ({}, {'seller': 'x', 'brand': 'x'})
        assert details.read_scrapedo({'reviews_summary': {'insights': odd}, 'best_seller_rankings': [odd]}) == {}
        assert details.read_scrapedo({'reviews_summary': {'insights': [{'title': 'fit', 'mentions': odd}, {'title': odd, 'mentions': {'positive': 9, 'negative': odd}}]}}) == {}
        assert details.read_serpapi({name: odd for name in ('thumbnails', 'highlights', 'description', 'specifications', 'seller', 'brand', 'categories', 'variants',
            'ratings', 'feature_ratings')}) in ({'aspects': []}, {'brand': 'x', 'about': 'x', 'aspects': []})


def test_the_first_answer_already_says_what_buyers_think():
    """Shaped like the real answers of December 2026."""
    summary = {'text': 'Customers love it.', 'insights': [
        {'title': 'value for money', 'sentiment': 'positive', 'mentions': {'total': 88, 'positive': 62, 'negative': 26}, 'summary': 'Great value.', 'examples': []},
        {'title': 'rare', 'mentions': {'positive': 1, 'negative': 2}, 'summary': 'Hardly anybody.'}]}
    answer = {'reviews_summary': summary, 'customer_reviews': {'1 star': 5, '2 star': 2, '3 star': 5, '4 star': 17, '5 star': 71}, 'total_ratings': 23320,
              'sales_volume': '7K+ bought in past month', 'best_seller_rankings': [{'category': 'Electronics', 'rank': 900}, {'category': 'Bluetooth Speakers', 'rank': 17}]}
    assert details.read_scrapedo(answer) == {'more': {'topics': [{'name': 'Value for money', 'liked': 62, 'disliked': 26, 'about': 'Great value.'}]},
        'stars': [1166, 466, 1166, 3964, 16557], 'bought': 7000, 'rank': {'place': 17, 'name': 'Bluetooth Speakers'}}
    assert details.read_scrapedo({'sales_volume': '300+ bought in past month'}) == {'bought': 300}
    for wrong in ({'1 star': 5}, {f'{star} star': 1 for star in range(1, 6)}, {f'{star} star': 90 for star in range(1, 6)}):
        assert details.read_scrapedo({'customer_reviews': wrong, 'total_ratings': 100}) == {}  # Parts that make no whole
    fuller = details.read_fuller({'other_sellers_prices': [{'seller_name': 'A', 'price': 5, 'condition': 'New'}]})
    after = details.merge(details.read_scrapedo(answer), fuller)['more']
    assert [topic['name'] for topic in after['topics']] == ['Value for money'] and len(after['shops']) == 1  # A reply without comments takes none away.


def test_flipkart_buyers_rate_the_parts():
    item = {'ratings': [{'stars': star, 'count': count} for star, count in ((1, 39), (2, 12), (3, 30), (4, 150), (5, 427))],
            'feature_ratings': [{'name': 'Key Quality', 'rating': 4.4}, {'name': 'Size', 'rating': 0}, {'name': 'Camera'}, 'odd']}
    seen = details.read_serpapi(item)
    assert seen == {'stars': [39, 12, 30, 150, 427], 'aspects': [['Key Quality', 4.4]]}
    assert details.read_serpapi({'ratings': item['ratings'][:4]}) == {'aspects': []}
    assert details.merge(seen, {'seller': 'S'}) == seen | {'seller': 'S'}  # Bright Data does not have them.


def test_errors_and_logs_never_show_the_key(caplog):
    caplog.set_level(logging.DEBUG)
    providers.http_client().close()  # Turns off address logging.

    def broken(request):
        raise httpx2.ConnectError(f'failed: {request.url}')
    said = ''
    for ask, code in ((providers.asa, ASIN), (providers.scrapedo, ASIN), (providers.serpapi, f'{FLIP}-{PID}')):
        with httpx2.Client(transport=httpx2.MockTransport(broken)) as http, pytest.raises(CheckFailed) as error:
            ask(http, 'very-secret', code, PIN)
        said += str(error.value)
    providers.asa(client((200, ASA)), 'very-secret', ASIN, PIN)
    assert 'very-secret' not in said + caplog.text


def test_keys_prefer_the_environment_and_skip_blanks(tmp_path):
    file = tmp_path / 'settings.env'
    file.write_text('CLAIR_API_KEY=from-file\nASA_API_KEY=\nBRIGHTDATA_API_KEY=old\n', encoding='utf-8')
    assert providers.load_keys({'BRIGHTDATA_API_KEY': 'new'}, file) == {'CLAIR_API_KEY': 'from-file', 'BRIGHTDATA_API_KEY': 'new'}


def test_message_says_whether_the_pin_was_confirmed():
    text = alert_text('Back in stock', ASIN, 'Earbuds', D('151599'), D('160000'), PIN, False)
    assert 'Not confirmed for PIN 700001.' in text and '₹151,599.00' in text
    assert 'Confirmed for PIN 700001' in alert_text('x', ASIN, 'n', D('1'), None, PIN, True)


@pytest.mark.parametrize('typed, price', [(None, None), ('  ', None), ('4,000', D('4000.00')), ('₹4,000.5', D('4000.50'))])
def test_a_target_can_be_typed_the_way_prices_are_written(typed, price):
    assert routes.target_price(typed) == price


@pytest.mark.parametrize('typed', ['abc', '₹', '0', '-1', '1.234', '1e9', 'NaN', 'Infinity'])
def test_a_target_that_is_no_price_is_explained(typed):
    with pytest.raises(AuthFailure, match='target price must be') as refused:
        routes.target_price(typed)
    assert refused.value.status == 422


def test_short_links_are_opened_only_on_amzn_in():
    asked = []

    def answer(request):
        asked.append(str(request.url))
        return httpx2.Response(301, headers={'Location': f'https://www.amazon.in/dp/{ASIN}?ref=x'})

    def http():
        return httpx2.Client(transport=httpx2.MockTransport(answer))
    assert ASIN in routes.expand_short_link('https://amzn.in/d/0dEckGUs', http())
    assert asked == ['https://amzn.in/d/0dEckGUs']
    foreign = 'https://amzn.in.evil.example/d/0dEckGUs'
    assert routes.expand_short_link(foreign, http()) == foreign and len(asked) == 1
