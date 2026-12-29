import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { useAuth } from '../app/auth';
import { AuthError } from '../lib/browser-auth';
import { whileOpen } from '../lib/in-use';
import { codesOf, shared, type Details, type Line, type Match, type Point, type Product, type ProductList, type Purchase, type Shared, type Update, type WatchSettings } from '../lib/tracker';
import { demoHistory, demoLines, demoProducts, enoughForDemo, liveDemo } from './demo-data';
import { demoDetails, demoUpdates } from './demo-details';
import { savedOrder, saveOrder, type Order } from './list';

/** The same pages run on the signed-in account and on the demo. Only this object differs. */
export interface Store {
  demo: boolean;
  /** The built-in prices of one day with an example history, not what the tracker has read. */
  sample: boolean;
  base: string;
  list: ProductList | null;
  error: string;
  reload: () => void;
  history: (id: string, signal: AbortSignal) => Promise<Point[]>;
  details: (id: string, signal: AbortSignal) => Promise<Details>;
  /** The prices at each of its two shops. */
  lines: (id: string, signal: AbortSignal) => Promise<Line[]>;
  updates: (signal: AbortSignal) => Promise<Update[]>;
  add: (link: string, settings: WatchSettings) => Promise<Product>;
  change: (id: string, settings: WatchSettings) => Promise<Product>;
  remove: (id: string) => Promise<void>;
  check: (id: string) => Promise<Product>;
  /** Make or stop the public page of a product. */
  share: (id: string, on: boolean) => Promise<Product>;
  /** Compare it with another shop: look at the link, join it after a yes, or stop. */
  match: (id: string, link: string) => Promise<Match>;
  join: (id: string, asin: string) => Promise<Product>;
  leave: (id: string, asin: string) => Promise<Product>;
  /** Moves a product from the list to the bought ones. */
  buy: (id: string, paid: string, asin?: string) => Promise<Purchase>;
  bought: (signal: AbortSignal) => Promise<Purchase[]>;
  correct: (id: string, paid: string) => Promise<Purchase>;
  forget: (id: string) => Promise<void>;
  setTelegram: (linked: boolean) => void;
  setEmail: (on: boolean) => void;
  /** How the list is sorted. An account keeps it in this browser; the demo only until it is reset. */
  order: () => Order;
  keepOrder: (order: Order) => void;
}
const StoreContext = createContext<Store | null>(null);
export function useStore(): Store {
  const store = useContext(StoreContext);
  if (!store) throw new Error('Product store is missing.');
  return store;
}
export const message = (error: unknown) => error instanceof AuthError ? error.message : 'Something went wrong. Try again.';
/** Once a message can reach them, the next round checks everything again. */
const going = (items: Product[]) => items.map(item => item.stopped ? { ...item, stopped: false } : item);
const swap = (list: ProductList | null, next: Product) => list && { ...list, items: list.items.map(item => item.id === next.id ? next : item) };

export function AccountStore({ children }: { children: ReactNode }) {
  const { tracker, account, rejectRead } = useAuth();
  const owner = account!.id;
  const [list, setList] = useState<ProductList | null>(null), [error, setError] = useState(''), [round, setRound] = useState(0);
  const guard = useCallback(async <T,>(work: Promise<T>): Promise<T> => {
    try { return await work; }
    catch (failure) {
      if (failure instanceof AuthError && failure.kind === 'session-expired') rejectRead(owner, failure);
      throw failure;
    }
  }, [owner, rejectRead]);
  const reload = useCallback(() => setRound(n => n + 1), []);
  // A list that was on its way while something was saved can still say the old thing, so it is asked again.
  const saves = useRef(0);
  const save = useCallback(async <T,>(work: Promise<T>): Promise<T> => {
    saves.current++;
    try { return await guard(work); } finally { saves.current++; }
  }, [guard]);
  useEffect(() => {
    const controller = new AbortController(), before = saves.current;
    guard(tracker.list(controller.signal)).then(next => { if (before !== saves.current) reload(); else { setList(next); setError(''); } }).catch((failure: unknown) => { if (!controller.signal.aborted) setError(message(failure)); });
    return () => controller.abort();
  }, [tracker, guard, reload, round]);
  useEffect(() => whileOpen(reload), [reload]);
  const history = useCallback((id: string, signal: AbortSignal) => guard(tracker.history(id, signal)), [guard, tracker]);
  const details = useCallback((id: string, signal: AbortSignal) => guard(tracker.details(id, signal)), [guard, tracker]);
  const lines = useCallback((id: string, signal: AbortSignal) => guard(tracker.lines(id, signal)), [guard, tracker]);
  const updates = useCallback((signal: AbortSignal) => guard(tracker.updates(signal)), [guard, tracker]);
  const bought = useCallback((signal: AbortSignal) => guard(tracker.bought(signal)), [guard, tracker]);
  const store = useMemo<Store>(() => ({
    demo: false, sample: false, base: '#/products', list, error, reload,
    history, details, lines, updates,
    add: async (link, settings) => {
      const next = await save(tracker.add(link, settings));
      setList(old => old && { ...old, items: [...old.items, next] });
      // Nobody followed it for a while, so its price is old, and the server reads a new one now.
      if (next.checked_at !== null && Date.now() - Date.parse(next.checked_at) > 5 * 3_600_000) for (const seconds of [10, 25, 50, 100, 200]) window.setTimeout(reload, seconds * 1000);
      return next;
    },
    change: async (id, settings) => { const next = await save(tracker.change(id, settings)); setList(old => swap(old, next)); return next; },
    remove: async id => { await save(tracker.remove(id)); setList(old => old && { ...old, items: old.items.filter(item => item.id !== id) }); },
    check: async id => {
      try { const next = await save(tracker.check(id)); setList(old => swap(old, next)); return next; }
      // Without this a product that has no price yet would go on saying "Checking." That is still right when only the connection broke.
      catch (failure) {
        const kind = failure instanceof AuthError ? failure.kind : null;
        if (kind !== 'uncertain') setList(old => old && { ...old, items: old.items.map(item => item.id === id && item.checked_at === null ? { ...item, failed_checks: item.failed_checks + 1, wrong_link: kind === 'validation' } : item) });
        throw failure;
      }
    },
    share: async (id, on) => { const next = await save(on ? tracker.share(id) : tracker.unshare(id)); setList(old => swap(old, next)); return next; },
    match: (id, link) => guard(tracker.match(id, link)),
    // If the other one was on the list by itself, the two rows become one.
    join: async (id, asin) => { const next = await save(tracker.join(id, asin)); setList(old => old && { ...old, items: old.items.filter(item => item.id === id || !codesOf(item).includes(asin)).map(item => item.id === id ? next : item) }); return next; },
    leave: async (id, asin) => { const next = await save(tracker.leave(id, asin)); setList(old => swap(old, next)); return next; },
    bought, correct: (id, paid) => guard(tracker.correct(id, paid)), forget: id => guard(tracker.forget(id)),
    buy: async (id, paid, asin) => { const next = await save(tracker.buy(id, paid, asin)); setList(old => old && { ...old, items: old.items.filter(item => item.id !== id) }); return next; },
    setTelegram: linked => { setList(old => old && { ...old, telegram_linked: linked, items: linked ? going(old.items) : old.items }); if (!linked) reload(); },
    setEmail: on => { setList(old => old && { ...old, email_alerts: on, items: on ? going(old.items) : old.items }); if (!on) reload(); },
    order: savedOrder, keepOrder: saveOrder,
  }), [list, error, reload, history, details, lines, updates, bought, guard, save, tracker]);
  return <StoreContext value={store}>{children}</StoreContext>;
}

const refuse = () => Promise.reject(new AuthError('blocked', 'The demo products are fixed. Create a free account to track your own.'));
/** The demo products the tracker really follows. Empty when it has none, or does not answer in time. */
export async function readDemo(signal: AbortSignal, transport: typeof fetch = (...request) => fetch(...request)): Promise<Shared[]> {
  try {
    const response = await transport('/api/tracker/demo', { headers: { Accept: 'application/json' }, credentials: 'omit', cache: 'no-store', redirect: 'error', referrerPolicy: 'same-origin', signal: AbortSignal.any([signal, AbortSignal.timeout(4000)]) });
    const found: unknown = response.ok ? await response.json() : [];
    return Array.isArray(found) ? liveDemo(found.map(shared)) : [];
  } catch { return []; }
}
let asked: Promise<Shared[]> | null = null;
/** Asked once. The home page asks too, so the demo opens without a wait. */
export const askDemo = () => asked ??= readDemo(new AbortController().signal);
/** `open` says that a demo page is shown, so the other pages ask the server for nothing. */
export function DemoStore({ children, open }: { children: ReactNode; open: boolean }) {
  // null while it is not known yet whether there are real prices; an empty list means the sample is shown.
  const [live, setLive] = useState<Shared[] | null>(null), [items, setItems] = useState<Product[] | null>(null), waiting = open && live === null, order = useRef<Order>('closest');
  useEffect(() => {
    if (!waiting) return;
    let left = false;
    // The examples are as good to try as the real prices, so nobody waits long for those.
    void Promise.race([askDemo(), new Promise<Shared[]>(done => window.setTimeout(() => done([]), 2500))]).then(found => {
      if (left) return;
      const use = enoughForDemo(found) ? found : [];
      setLive(use); setItems(use.length ? use.map(entry => entry.product) : demoProducts);
    });
    return () => { left = true; };
  }, [waiting]);
  // These stay the same while a target moves, so the graphs are not read again.
  const { sample, start, pointsOf, history, details, lines } = useMemo(() => {
    const real = new Map((live ?? []).map(entry => [entry.product.id, entry])), pointsOf = (id: string) => real.get(id)?.points ?? demoHistory(id);
    return { sample: !real.size, start: real.size ? live!.map(entry => entry.product) : demoProducts, pointsOf, history: async (id: string) => pointsOf(id), details: async (id: string) => real.get(id)?.details ?? demoDetails(id), lines: async (id: string) => real.get(id)?.lines ?? demoLines(id) };
  }, [live]);
  const store = useMemo<Store>(() => ({
    demo: true, sample, base: '#/demo', list: items && { items, capacity: start.length, telegram_linked: true, email_alerts: false, email_ready: false }, error: '', reload: () => { order.current = 'closest'; setItems(start); },
    history, details, lines, updates: async () => demoUpdates(items ?? [], pointsOf, sample),
    add: refuse, check: refuse, share: refuse, match: refuse, join: refuse, leave: refuse, buy: refuse, correct: refuse, forget: refuse, bought: async () => [],
    change: async (id, settings) => {
      const current = items?.find(item => item.id === id);
      if (!current) throw new AuthError('not-found', 'This product isn’t in the demo.');
      const next = { ...current, ...('pin' in settings ? { pin: settings.pin ?? null } : {}), ...('target' in settings ? { target: settings.target ? Number(settings.target) : null } : {}), ...('paused' in settings ? { paused: settings.paused === true } : {}) };
      setItems(old => old && old.map(item => item.id === id ? next : item));
      return next;
    },
    remove: async id => { setItems(old => old && old.filter(item => item.id !== id)); },
    setTelegram: () => {}, setEmail: () => {}, order: () => order.current, keepOrder: next => { order.current = next; },
  }), [items, sample, start, pointsOf, history, details, lines]);
  return <StoreContext value={store}>{children}</StoreContext>;
}
