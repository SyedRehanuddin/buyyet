import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const minute = 60_000;
let page: EventTarget & { visibilityState: string }, frame: EventTarget;
async function open() {
  vi.resetModules();
  const { whileOpen } = await import('../src/lib/in-use'), ask = vi.fn();
  return { ask, stop: whileOpen(ask), touch: (kind = 'pointermove') => frame.dispatchEvent(new Event(kind)), show: (state: string) => { page.visibilityState = state; page.dispatchEvent(new Event('visibilitychange')); } };
}
describe('a page that is open', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    page = Object.assign(new EventTarget(), { visibilityState: 'visible' });
    frame = Object.assign(new EventTarget(), { setInterval: (...of: Parameters<typeof setInterval>) => setInterval(...of), clearInterval: (timer: number) => clearInterval(timer) });
    vi.stubGlobal('document', page); vi.stubGlobal('window', frame);
  });
  afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals(); });
  it('asks every five minutes while somebody uses it', async () => {
    const { ask, touch } = await open();
    for (let n = 1; n <= 12; n++) { vi.advanceTimersByTime(4 * minute); touch(); vi.advanceTimersByTime(minute); expect(ask).toHaveBeenCalledTimes(n); }
  });
  it('asks about once an hour when nobody touches it, so the database can sleep', async () => {
    const { ask } = await open();
    vi.advanceTimersByTime(9 * minute);
    const used = ask.mock.calls.length;
    vi.advanceTimersByTime(24 * 60 * minute);
    expect(used).toBe(1);
    expect(ask.mock.calls.length - used).toBeGreaterThanOrEqual(23); expect(ask.mock.calls.length - used).toBeLessThanOrEqual(26);
  });
  it.each(['pointerdown', 'pointermove', 'keydown', 'scroll'])('asks at once at the first %s after a pause, and only once', async kind => {
    const { ask, touch } = await open();
    vi.advanceTimersByTime(30 * minute);
    const before = ask.mock.calls.length;
    touch(kind); touch(kind); touch(kind);
    expect(ask).toHaveBeenCalledTimes(before + 1);
  });
  it('asks nothing while it is hidden, and at once when it is seen again', async () => {
    const { ask, show } = await open();
    show('hidden');
    vi.advanceTimersByTime(6 * 60 * minute);
    expect(ask).not.toHaveBeenCalled();
    show('visible');
    expect(ask).toHaveBeenCalledTimes(1);
    vi.advanceTimersByTime(5 * minute);
    expect(ask).toHaveBeenCalledTimes(2);
  });
  it('stops when the page part is gone', async () => {
    const { ask, stop, touch, show } = await open();
    stop();
    vi.advanceTimersByTime(90 * minute); touch(); show('visible');
    expect(ask).not.toHaveBeenCalled();
  });
});
