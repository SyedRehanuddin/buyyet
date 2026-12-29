/** Every question to the server keeps the free database awake, and its hours are limited. If they run out, the site stops until the next month. */
const EVERY = 5 * 60_000, QUIET = 10 * 60_000, SELDOM = 55 * 60_000;
let touched = Date.now();
const returns = new Set<() => void>(), here = () => document.visibilityState === 'visible';
function touch() {
  const quiet = Date.now() - touched >= QUIET;
  touched = Date.now();
  if (quiet) returns.forEach(run => run());
}
if (typeof window !== 'undefined') for (const kind of ['pointerdown', 'pointermove', 'keydown', 'scroll']) window.addEventListener(kind, touch, { capture: true, passive: true });

/** Asks every few minutes while somebody uses the page, about once an hour while it is only open, and at once when they come back to it. */
export function whileOpen(ask: () => void): () => void {
  let asked = Date.now();
  const go = () => { asked = Date.now(); ask(); }, seen = () => { if (here()) { touched = Date.now(); go(); } };
  const timer = window.setInterval(() => { if (here() && (Date.now() - touched < QUIET || Date.now() - asked >= SELDOM)) go(); }, EVERY);
  document.addEventListener('visibilitychange', seen); returns.add(go);
  return () => { window.clearInterval(timer); document.removeEventListener('visibilitychange', seen); returns.delete(go); };
}
