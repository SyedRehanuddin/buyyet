import { shopOf, type GoodPrice, type More, type Product } from '../lib/tracker';
import { answer, day, inr, onlyAtPin, outdated } from './answer';

const share = (part: number, whole: number) => Math.max(1, Math.round(Math.abs(1 - part / whole) * 100)) + '%';
/** Our own saved prices, put into words. The server decides which case it is. The history of a sample is made up, so it says that and speaks of no checks. */
export function goodPrice(product: Pick<Product, 'asin' | 'price' | 'list_price' | 'checked_at' | 'sample'>, { kind, days, days_needed, usual, list_price_seen }: GoodPrice) {
  const { asin, price, list_price, sample } = product, old = sample || outdated(product), usually = sample ? 'In this example it usually costs' : 'It usually costs', now = old ? `On ${day(product.checked_at!)} it was` : 'Today is';
  // A gap of a few rupees is not worth a doubt.
  const crossed = list_price !== null && list_price_seen === false && (price === null || list_price >= price * 1.05) ? `${shopOf(asin)} crosses out ${inr(list_price)}. ${sample ? 'None of these example prices is that high.' : `It never cost that much in our ${days} days of checks.`}` : null;
  if (kind === 'early') return { words: 'Too early to say.', detail: `There ${days === 1 ? 'is 1 day' : `are ${days} days`} of prices so far. From day ${days_needed}, this compares today with the usual price.`, crossed };
  if (kind === 'none' || price === null || usual === null) return { words: 'No price right now.', detail: usual === null ? 'The answer comes once it has been on sale for a while.' : `${usually} ${inr(usual)}.`, crossed };
  if (kind === 'usual') return { words: 'The usual price.', detail: price === usual ? `${sample ? 'In this example it costs' : 'It costs'} ${inr(usual)} most of the time.` : `${usually} ${inr(usual)}, so ${old ? 'the last price' : 'today'} is about the same.`, crossed };
  if (kind === 'high') return { words: 'More than usual.', detail: `${usually} ${inr(usual)}. ${now} ${share(price, usual)} more.`, crossed };
  return { words: kind === 'lowest' ? 'The lowest yet.' : 'Less than usual.', detail: `${usually} ${inr(usual)}. ${now} ${share(price, usual)} less${kind !== 'lowest' ? '' : sample ? ', the lowest of the example prices' : `, and nothing in the last ${days} days was lower`}.`, crossed };
}

const DEARER = 1.03; // As far above the usual price as the server calls more than usual (insight.py).
/** Said beside "Buy it" when the target is reached and it usually costs less all the same. Without two weeks of prices there is no usual price, and nothing is said. */
export function usuallyLess(product: Parameters<typeof answer>[0], { usual }: Pick<GoodPrice, 'usual'>): string {
  if (usual === null || answer(product).tone !== 'buy') return '';
  const paid = onlyAtPin(product) ? product.pin_price!.price : product.price!;
  return paid > usual * DEARER ? `But ${product.sample ? 'in this example ' : ''}it usually costs less, about ${inr(usual)}.` : '';
}
/** A lower price that it really had, or null when there is none or it is the target already. Next to "Buy it" nobody is told to wait. */
export function waitFor(product: Parameters<typeof answer>[0], { target: fair, target_days, days }: GoodPrice) {
  if (fair === null || target_days === null || product.target === fair) return null;
  return { price: fair, words: `${product.sample ? 'In this example it' : 'It'} cost ${inr(fair)} or less on ${target_days} of ${days} days${answer(product).tone === 'buy' ? '' : ', so that is worth waiting for'}.` };
}

/** Amazon counts what buyers write about. Two thirds one way is an opinion, anything between is a disagreement. */
export function sides(topics: More['topics']) {
  const part = ({ liked, disliked }: More['topics'][number]) => liked / (liked + disliked);
  return [
    { title: 'They like', topics: topics.filter(topic => part(topic) >= 2 / 3) },
    { title: 'They disagree on', topics: topics.filter(topic => part(topic) < 2 / 3 && part(topic) > 1 / 3) },
    { title: 'They don’t like', topics: topics.filter(topic => part(topic) <= 1 / 3) },
  ].filter(side => side.topics.length > 0);
}
