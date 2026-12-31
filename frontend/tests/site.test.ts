import { afterEach, describe, expect, it, vi } from 'vitest';
import { answer, atPin, byCloseness, day, inr, lift, moment, readAmount, ruler, shortName, tidy, summary, when } from '../src/site/answer';
import { boughtOn } from '../src/site/bought-words';
import { demoDate, demoHistory, demoProducts, enoughForDemo, exampleHistory, homeProducts, liveDemo, onSale, sampleTarget } from '../src/site/demo-data';
import { readDemo } from '../src/site/source';
import { distance, movement, sorted } from '../src/site/list';
import { sparkLine } from '../src/site/Spark';
import { needsAccount, siteRoute } from '../src/site/route';
import shortNames from './short-names.json';

afterEach(() => { vi.useRealTimers(); });
const seen = { price: 4599, target: 4099, available: true, checked_at: new Date().toISOString() };
describe('the answer', () => {
  it('lifts the photo as the target comes closer', () => {
    const at = (target: number | null, more = {}) => lift({ price: 1000, target, available: true, checked_at: seen.checked_at, ...more });
    expect([at(700), at(400)]).toEqual(Array(2).fill('translateY(12.0px) scale(0.920)'));
    expect(at(850)).toBe('translateY(6.0px) scale(0.960)');
    // Only what can be bought now stands forward.
    expect([at(1000), at(1200)]).toEqual(Array(2).fill('scale(1.08)'));
    expect([at(1200, { available: false }), at(900, { price: null }), at(null)]).toEqual([undefined, undefined, undefined]);
  });
  it('follows price, target and stock', () => {
    expect(answer(seen)).toMatchObject({ tone: 'wait', words: 'Not yet.', detail: 'It is ₹500 above your target.' });
    expect(answer({ ...seen, target: 4399 }).tone).toBe('near');
    expect(answer({ ...seen, target: 4599 })).toMatchObject({ tone: 'buy', words: 'Buy it.' });
    expect(answer({ ...seen, target: 4599, available: false }).words).toBe('Sold out.');
    const hours = (n: number) => new Date(Date.now() - n * 3_600_000).toISOString();
    expect(answer({ ...seen, target: 4599, stopped: true, checked_at: hours(1) }).words).toBe('Buy it.'); // Just looked at by hand.
    expect(answer({ ...seen, target: 4599, stopped: true, checked_at: hours(50) })).toMatchObject({ tone: 'none', words: 'Old price.' });
    // Its checks fail, so nobody knows whether it still costs that.
    expect(answer({ ...seen, target: 4599, stopped: false, failed_checks: 9, checked_at: hours(12 * 24) })).toMatchObject({ tone: 'none', words: 'Old price.' });
    expect(answer({ ...seen, stopped: false, checked_at: hours(50) }).words).toBe('Old price.');
    expect(answer({ ...seen, target: 4599, stopped: false, failed_checks: 3, checked_at: hours(35) }).words).toBe('Buy it.'); // A few missed checks
    expect(when({ available: true, checked_at: hours(50) })).toMatch(/^on /);
    expect(answer({ ...seen, target: 4599, sample: true, checked_at: hours(500) }).words).toBe('Buy it.'); // The demo's examples have a date of their own.
    expect(summary([{ ...seen, target: 4599, checked_at: hours(50) }])).toMatchObject({ tone: 'none' });
    expect(answer({ ...seen, price: null, available: false, target: 4599, stopped: true, checked_at: hours(50) }).detail).toMatch(/^It was sold out on /);
    expect(summary([{ ...seen, target: 4599, stopped: true, checked_at: hours(50) }]).words).toBe('Checks have stopped.');
    expect([when({ ...seen, available: true }), when({ ...seen, available: false })]).toEqual(['today', 'last price']);
    expect(answer({ ...seen, target: null }).words).toBe('Your call.');
    expect(answer({ ...seen, price: null, available: null, checked_at: null }).words).toBe('Checking.');
    expect(answer({ ...seen, price: null, available: null, checked_at: null, failed_checks: 1 })).toMatchObject({ tone: 'none', words: 'No price.' });
  });
  it('says what the message said about the PIN code', () => {
    const there = { price: 3990, asin: 'B0TESTAAA1', at: '2026-12-27T06:00:00Z' }, mine = { ...seen, pin: '700001', pin_price: there, pin_refused: false, shops: [] };
    expect(answer(mine)).toEqual({ tone: 'buy', words: 'Buy it.', detail: '₹3,990 at PIN 700001 on 27 Dec, ₹109 below your target.' });
    expect(distance({ ...mine, highest: 4999 })).toBe('₹3,990 at PIN 700001 on 27 Dec, ₹109 below your target.');
    expect([lift(mine), summary([mine]).words]).toEqual(['scale(1.08)', 'One to buy today.']);
    expect(answer({ ...mine, available: false }).words).toBe('Sold out.');
    expect(answer({ ...mine, checked_at: new Date(Date.now() - 50 * 3_600_000).toISOString() }).words).toBe('Old price.');
    // Above the target there too: the answer stays, and the page says the price beside it.
    expect(answer({ ...mine, target: 3900 }).words).toBe('Not yet.');
    expect(atPin({ ...mine, target: 3900 })).toBe('₹3,990 at PIN 700001 on 27 Dec, ₹90 above your target.');
    expect(atPin({ ...mine, target: null })).toBe('₹3,990 at PIN 700001 on 27 Dec.');
    expect(atPin(seen)).toBe('');
    // At the target for everybody, but not for this PIN code. No message comes, so it is no reason to buy.
    const refused = { ...seen, target: 5000, pin: '700001', pin_price: null, pin_refused: true, shops: [] };
    expect(answer(refused)).toEqual({ tone: 'wait', words: 'Not yet.', detail: 'It has reached your target, but not at PIN 700001.' });
    expect(distance({ ...refused, highest: 5999 })).toBe('It has reached your target, but not at PIN 700001.');
    expect([seen, refused, mine].sort(byCloseness)).toEqual([mine, refused, seen]);
  });
  it('sorts and sums up a list', () => {
    const far = { ...seen, target: 3000 }, hit = { ...seen, target: 5000 }, open = { ...seen, target: null }, gone = { ...seen, available: false };
    expect([gone, open, far, hit, seen].sort(byCloseness)).toEqual([hit, seen, far, open, gone]);
    expect(summary([far, hit]).words).toBe('One to buy today.');
    expect(summary([far]).words).toBe('Nothing to buy today.');
    expect(summary([gone]).words).toBe('Waiting for prices.');
  });
});
describe('the list', () => {
  const item = { ...seen, lowest: 4099, highest: 4999 };
  it('says how far a price is from its target', () => {
    expect(distance(item)).toBe('₹500 above your target. It has to drop 11%.');
    expect(distance({ ...item, price: 100000, target: 99999 })).toBe('₹1 above your target. It has to drop less than 1%.');
    expect(distance({ ...item, price: 100000, target: 1 })).toBe('₹99,999 above your target. It has to drop 99%.');
    expect(distance({ ...item, target: 4599 })).toBe('It is exactly at your target.');
    expect(distance({ ...item, price: null, available: false })).toBe('You get a message when it is back in stock.');
  });
  it('says where the price stands among the saved ones', () => {
    expect(movement(item)).toBe('8% below its highest');
    expect(movement({ ...item, highest: 4600 })).toBe('Just below its highest');
    expect(movement({ ...item, price: 4999 })).toBe('At its highest');
    expect(movement({ ...item, lowest: 4599, highest: 4599 })).toBe('No change yet');
    expect(movement({ ...item, price: null, available: false })).toBe('Sold out now');
  });
  it('sorts, with sold out products last', () => {
    const gone = { ...item, price: null, available: false }, cheap = { ...item, price: 99, target: 50, highest: 99 }, fallen = { ...item, price: 9000, target: 1000, highest: 20000 }, all = [gone, item, cheap, fallen];
    expect(sorted(all, 'cheapest')).toEqual([cheap, item, fallen, gone]);
    expect(sorted(all, 'drop')).toEqual([fallen, item, cheap, gone]);
    expect(sorted(all, 'newest')).toEqual([fallen, cheap, item, gone]);
    expect(sorted(all, 'closest')).toEqual([item, cheap, fallen, gone]);
  });
  it('draws a gap while sold out and leaves out a target that would flatten the line', () => {
    const at = (hour: number, price: number | null) => ({ checked_at: `2026-12-23T${String(hour).padStart(2, '0')}:00:00Z`, price, available: price !== null });
    expect(sparkLine([], 100)).toBeNull();
    expect(sparkLine([at(1, null)], 100)).toBeNull();
    expect(sparkLine([at(1, 500)], 400)).toMatchObject({ path: 'M100.00 7.0', goal: 57, now: 7 });
    expect(sparkLine([at(0, 500), at(5, null), at(8, 400), at(10, 400)], 450)).toMatchObject({ path: 'M0.00 7.0H50.00M80.00 57.0H100.00V57.0', goal: 32, now: 57 });
    expect(sparkLine([at(1, 100000)], 99999)).toMatchObject({ now: expect.closeTo(32, 0), goal: expect.closeTo(32, 0) });
    expect(sparkLine([at(0, 500), at(1, 499)], 100)!.goal).toBeNull();
    expect(sparkLine([at(0, 500), at(1, null)], null)).toMatchObject({ now: null, stopped: [100, 32] });
    expect(sparkLine([at(0, 500), at(5, null), at(10, null)], null)).toMatchObject({ now: null, stopped: [50, 32] });
    expect(sparkLine([at(0, 500), at(5, null), at(10, 500)], null)!.stopped).toBeNull();
  });
});
describe('the ruler', () => {
  it.each([[4599, 4099], [1599, 1399], [51599, 46999], [99, 80], [7, null], [1234567, 1000000]])('reaches %s from target %s', (price, target) => {
    const scale = ruler(price, [target]);
    const values = Array.from({ length: scale.high - scale.low + 1 }, (_, n) => scale.value(scale.low + n));
    expect(values).toContain(price);
    expect(values.every(value => value > 0)).toBe(true);
    expect(values).toEqual([...values].sort((a, b) => a - b));
    expect(values.length).toBeLessThan(120);
    expect(scale.percent(price)).toBeGreaterThan(20);
  });
});
describe('words and amounts', () => {
  it('reads typed amounts', () => {
    expect(['4,099', '₹4099', ' 4099.50 ', 'Rs. 4099'].map(readAmount)).toEqual([4099, 4099, 4099.5, 4099]);
    expect(['', '0', 'abc', '-5', '4099.999'].map(readAmount)).toEqual([null, null, null, null, null]);
    expect(inr(51599)).toBe('₹51,599'); expect(inr(4599.5)).toBe('₹4,599.50');
  });
  it('shortens names, as the messages do (test_telegram_cards.py)', () => {
    expect(shortNames.map(([name]) => shortName({ asin: 'B0D4NLSP87', name }))).toEqual(shortNames.map(([, short]) => short));
    expect(shortName({ asin: 'B0D4NLSP87', name: null })).toBe('Amazon product B0D4NLSP87');
  });
});
describe('demo and addresses', () => {
  it('ends every sample history at the real price', () => {
    for (const product of demoProducts) {
      const points = demoHistory(product.id), prices = points.map(point => point.price!);
      expect(points).toHaveLength(240); expect(prices.at(-1)).toBe(product.price); expect(prices).not.toContain(null);
      expect([Math.min(...prices), Math.max(...prices)]).toEqual([product.lowest, product.highest]);
    }
  });
  it('shows real demo prices only after three days of them', async () => {
    const at = (hours: number) => new Date(Date.parse('2026-12-25T00:00:00Z') + hours * 3_600_000).toISOString();
    const entry = (hours: number) => ({ product: { ...demoProducts[1], id: 'x', name: 'LEGO Speed Champions Ferrari SF-24 F1 Race Car 77242', price: 2000, target: null }, points: [0, hours].map(hour => ({ checked_at: at(hour), price: 2000, available: true })), details: {} }) as never;
    expect([[], [entry(8)], [entry(72), entry(8)], [entry(72)]].map(enoughForDemo)).toEqual([false, false, false, true]);
    const sold = entry(72) as { product: object };
    const live = (price: number | null, n: number) => ({ ...sold, product: { ...sold.product, asin: demoProducts[n].asin, price, available: price !== null } }) as never;
    const tones = (prices: (number | null)[]) => new Set(liveDemo(prices.map(live)).map(({ product }) => answer(product).tone));
    // All three colours show at any price, also when the green ones are sold out.
    for (const price of [61, 95, 199, 1000, 1999, 9999, 10_250, 60_123]) expect(tones(Array(5).fill(price)), String(price)).toEqual(new Set(['buy', 'near', 'wait']));
    expect(tones([23499, null, 1894, null, 1599])).toEqual(new Set(['buy', 'near', 'wait', 'none']));
    expect(tones([null, 1924, null, 3299, 1599])).toEqual(new Set(['buy', 'near', 'wait', 'none']));
    expect(new Set(demoProducts.map(item => answer(item).tone))).toEqual(new Set(['buy', 'near', 'wait']));
    expect(sampleTarget(1924, 'buy')).toBe(1949);
    expect(liveDemo([entry(72)])[0].product).toMatchObject({ id: 'lego', name: 'LEGO Ferrari SF-24', price: 2000 });
    const answers = [async () => new Response('[]'), async () => new Response('no', { status: 503 }), async () => { throw new Error('asleep'); }, async () => new Response('[{"odd":1}]')];
    for (const answer of answers) expect(await readDemo(new AbortController().signal, answer as typeof fetch)).toEqual([]);
  });
  it('has one price and one target for a product, on the home page and in the demo', () => {
    expect(homeProducts().map(({ id, price, target }) => [id, price, target])).toEqual(demoProducts.map(({ id, price, target }) => [id, price, target]));
    expect(homeProducts()[0]).toMatchObject({ id: 'headphones', price: 23499, target: 20999 }); expect(answer(homeProducts()[0]).words).toBe('Not yet.');
    const now = new Date().toISOString(), real = demoProducts.map(item => ({ ...item, sample: undefined, price: item.price! - 100, checked_at: now }));
    expect(homeProducts(real).map(({ id, price, target, checked_at }) => [id, price, target, checked_at])).toEqual(real.map(({ id, price, target }) => [id, price, target, now]));
  });
  it('opens the home page with real prices of these days, or with the built-in ones and their date', () => {
    const now = new Date().toISOString(), real = demoProducts.map(item => ({ ...item, sample: undefined, checked_at: now }));
    expect(homeProducts([{ ...real[0], price: null }, { ...real[1], available: false }, real[2], { ...real[3], checked_at: new Date(Date.now() - 40 * 3_600_000).toISOString() }, { ...real[4], id: 'b0unknown1' }]).map(item => item.id)).toEqual(['lego', 'watch']);
    expect(homeProducts([{ ...real[0], price: null }])).toEqual(homeProducts()); expect(homeProducts()[0].checked_at).toBe('2026-12-24T16:45:00Z'); expect(demoDate).toBe('24 December 2026');
  });
  it('opens with a yellow answer, whatever the prices are and whatever is sold out', () => {
    const now = new Date().toISOString(), points = [{ checked_at: now, price: 1, available: true }];
    const found = (prices: number[], gone: number) => liveDemo(demoProducts.map((item, index) => ({ product: { ...item, sample: undefined, checked_at: now, price: prices[index], available: !(gone & 1 << index) }, points, lines: [], details: {} as never })));
    for (const prices of [[23499, 1924, 1894, 3299, 1599], [22490, 1924, 1894, 3499, 1599], [9999, 499, 61, 10_250, 60_123]]) for (let gone = 0; gone < 31; gone++) {
      const home = homeProducts(found(prices, gone).map(entry => entry.product)), first = home.find(onSale)!;
      expect(home.map(item => item.id)).toEqual(demoProducts.map(item => item.id));
      expect(answer(first).words, `${prices} ${gone}`).toBe('Not yet.');
      expect(home.filter(item => answer(item).words === 'Sold out.')).toHaveLength([0, 1, 2, 3, 4].filter(index => gone & 1 << index).length);
    }
    expect(homeProducts(found([1, 2, 3, 4, 5], 31).map(entry => entry.product))).toEqual(homeProducts());
    const gone = exampleHistory({ ...demoProducts[1], available: false, checked_at: now });
    expect(gone.at(-1)).toEqual({ checked_at: now, price: null, available: false }); expect(gone.filter(point => point.price === null)).toHaveLength(20);
  });
  it('ends an example history with the price and at the time of the product', () => {
    const at = new Date(Date.now() - 3_600_000).toISOString();
    for (const product of demoProducts) for (const price of [product.price!, product.price! + 200, 61]) {
      const points = exampleHistory({ ...product, price, checked_at: at }), old = demoHistory(product.id);
      expect([points.length, points.at(-1)!.price, points.at(-1)!.checked_at]).toEqual([old.length, price, at]); expect(points[0].price).toBe(old[0].price);
      expect(points.filter((point, index) => point.price !== old[index].price && old[index].price !== product.price)).toEqual([]);
    }
  });
  it('gives a date its year before the same day comes round again', () => {
    const at = '2026-12-31T20:00:00Z', here = new Date(at).getDate() === 1 ? '1 Jan' : '31 Dec', year = here === '1 Jan' ? 2027 : 2026;
    vi.useFakeTimers({ toFake: ['Date'], now: Date.parse('2027-01-03T06:00:00Z') });
    expect([day(at), boughtOn(at)]).toEqual([here, 'Bought on 1 January']); expect(moment(at)).not.toContain(String(year));
    vi.setSystemTime(Date.parse('2027-12-31T20:00:00Z'));
    expect([day(at), boughtOn(at)]).toEqual([`${here} ${year}`, 'Bought on 1 January 2027']); expect(moment(at)).toContain(`${here} ${year}, `);
  });
  it('says today only about prices of today', () => {
    vi.useFakeTimers({ toFake: ['Date'], now: Date.parse('2026-12-30T06:00:00Z') });
    const now = new Date().toISOString(), real = demoProducts.map(item => ({ ...item, sample: undefined, checked_at: now }));
    expect(summary(demoProducts).words).toBe('Two to buy.'); expect(summary(real).words).toBe('Two to buy today.');
    expect(summary(demoProducts.filter(item => item.id === 'keyboard')).words).toBe('Nothing to buy.'); expect(when(demoProducts[0])).toBe('on 24 Dec'); expect(when(real[0])).toBe('today');
  });
  it('knows its pages', () => {
    expect(siteRoute('')).toEqual({ page: 'home' }); expect(siteRoute('#/demo/lego')).toEqual({ page: 'demo-product', id: 'lego' });
    expect(siteRoute('#/products/../x').page).toBe('missing'); expect(siteRoute('#/live').page).toBe('products');
    expect(siteRoute('#/forgot').page).toBe('forgot'); expect(siteRoute('#/reset/Ab_-9')).toEqual({ page: 'reset', code: 'Ab_-9' }); expect(siteRoute('#/reset/').page).toBe('missing');
    expect(siteRoute('#/privacy').page).toBe('privacy'); expect(needsAccount(siteRoute('#/products/abc'))).toBe(true); expect(needsAccount(siteRoute('#/demo'))).toBe(false);
  });
});
it('does not end a name in the middle, where the shop cut it', () => {
  expect(tidy('OnePlus Nord Buds 4 Pro E518A Radiant Gray in')).toBe('OnePlus Nord Buds 4 Pro E518A Radiant Gray');
  expect(tidy('Case for the')).toBe('Case');
  expect(tidy('Logitech Pebble 2')).toBe('Logitech Pebble 2');
});
