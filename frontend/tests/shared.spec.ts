import { expect, test, type Page } from '@playwright/test';

const recent = new Date().toISOString(); // A price of a few days ago would be too old for an answer.
const secure = 'https://localhost:5999', id = '11111111-2222-4333-8444-555555555551', code = 'aB3dE5fG7hJ9kL1mN3pQ5r';
const shown = { asin: 'B0GQTSHLLR', name: 'OnePlus Nord Buds 4 Pro E518A', image_url: null, price: '4599.00', list_price: '4999.00', available: true, rating: '4.2', ratings_count: 3227, checked_at: recent, lowest: '4299.00', highest: '4999.00' };
const good = { kind: 'low', days: 40, days_needed: 14, usual: '4799.00', lowest: '4299.00', highest: '4999.00', list_price_seen: true };
const details = { checked_at: shown.checked_at, photos: [], features: ['Loud'], specs: [['Colour', 'Black']], stars: null, bought: null, rank: null, seller: 'Cocoblu Retail', sellers: 1, delivery: [], options: [], brand: null, path: [], good_price: good };
const points = [{ checked_at: '2026-12-22T10:00:00Z', price: '4999.00', available: true }, { checked_at: '2026-12-23T10:00:00Z', price: '4599.00', available: true }];

async function site(page: Page, baseURL: string, { member = false, answer = 200 } = {}) {
  const state = { share: null as string | null, answer, asked: [] as string[] };
  await page.route(secure + '/**', async route => {
    const request = route.request(), url = new URL(request.url()), path = url.pathname, reply = (json: unknown, status = 200) => route.fulfill({ status, json: json as object });
    if (!path.startsWith('/api/')) { const file = await fetch(baseURL + path + url.search); return route.fulfill({ status: file.status, contentType: file.headers.get('content-type') ?? undefined, body: Buffer.from(await file.arrayBuffer()) }); }
    state.asked.push(`${request.method()} ${path}`);
    if (path === '/api/tracker/shared/' + code) return reply(state.answer === 200 ? { product: shown, points, details } : {}, state.answer);
    if (path.endsWith('/csrf')) return reply({ csrf_token: 'proof' });
    if (path === '/api/auth/me') return member ? reply({ id, email: 'someone@example.com', role: 'MEMBER', status: 'ACTIVE', created_at: '2026-10-19T10:00:00Z' }) : reply({ detail: 'no' }, 401);
    if (path.endsWith('/history')) return reply(points);
    if (path.endsWith('/details')) return reply(details);
    const mine = () => ({ ...shown, id, url: '', failed_checks: 0, pin: '110001', target: '4099.00', paused: false, share: state.share });
    if (path.endsWith('/share')) { state.share = request.method() === 'POST' ? code : null; return reply(mine()); }
    return reply({ items: [mine()], capacity: 5, telegram_linked: true });
  });
  return state;
}
test('a stranger sees the price and can only leave for Amazon, the site or its maker', async ({ page, baseURL }) => {
  const state = await site(page, baseURL!);
  await page.goto(`${secure}/p/${code}`);
  await expect(page.locator('h1')).toHaveText('OnePlus Nord Buds 4 Pro E518A');
  await expect(page.locator('.one-answer')).toHaveText('₹4,599');
  await expect(page.locator('.one-detail')).toHaveText('Less than it usually costs.');
  await expect(page.locator('.one')).toHaveAttribute('data-tone', 'buy');
  expect(await page.locator('.one-photo .photo-holder').evaluate(photo => getComputedStyle(photo.closest('.photo-paper') ?? photo).animationName)).toBe('forward');
  await expect(page).toHaveTitle('OnePlus Nord Buds 4 Pro E518A: ₹4,599 | BuyYet');
  await expect(page.getByRole('slider')).toHaveCount(0);
  await expect(page.getByText(/target|PIN code|Check now/i)).toHaveCount(0);
  expect(state.asked.filter(call => !/^GET \/api\/(auth\/me|browser\/auth\/csrf|tracker\/shared\/)/.test(call))).toEqual([]);
  const links = await page.locator('a').evaluateAll(all => all.map(link => link.getAttribute('href')!));
  expect(links.filter(href => !href.startsWith('/#/') && href !== '#main' && !/^https:\/\/(github\.com\/SyedRehanuddin|www\.linkedin\.com\/in\/syedrehanuddin1|buymeacoffee\.com\/syedrehan)\b/.test(href) && href !== 'https://www.amazon.in/dp/B0GQTSHLLR')).toEqual([]);
  await page.getByRole('link', { name: 'Create a free account' }).click();
  await expect(page).toHaveURL(secure + '/#/register');
  await expect(page.locator('.door-form')).toBeVisible();
});
test('a stopped link says so, and a sleeping site can be asked again', async ({ page, baseURL }) => {
  const state = await site(page, baseURL!, { answer: 503 });
  await page.goto(`${secure}/p/${code}`);
  await expect(page.getByRole('alert')).toContainText('didn’t answer');
  state.answer = 200;
  await page.getByRole('button', { name: 'Try again' }).click();
  await expect(page.locator('.one-answer')).toHaveText('₹4,599');
  state.answer = 404;
  await page.reload();
  await expect(page.locator('h1')).toHaveText('This link no longer works.');
  await page.goto(`${secure}/p/short`);
  await expect(page.locator('h1')).toHaveText('This link no longer works.');
});
test('the account menu under a public link leads to Settings, which its header does not show', async ({ page, baseURL }) => {
  await site(page, baseURL!, { member: true });
  await page.goto(`${secure}/p/${code}`);
  await page.getByRole('button', { name: 'Your account' }).click();
  await expect(page.getByLabel('Main').getByRole('link', { name: 'Settings' })).toHaveCount(1);
  await expect(page.locator('.account-settings')).toBeVisible();
});
test('the owner makes a link, copies it and stops it', async ({ page, baseURL, context }) => {
  await context.grantPermissions(['clipboard-read', 'clipboard-write']);
  const state = await site(page, baseURL!, { member: true });
  await page.goto(`${secure}/#/products/${id}`);
  await page.getByRole('button', { name: 'Make a public link' }).click();
  await expect(page.getByLabel('Link to the public page')).toHaveValue(`${secure}/p/${code}`);
  await page.getByRole('button', { name: 'Copy' }).click();
  await expect(page.getByText('Copied.')).toBeVisible();
  expect(await page.evaluate(() => navigator.clipboard.readText())).toBe(`${secure}/p/${code}`);
  await expect(page.getByRole('link', { name: 'See the page' })).toHaveAttribute('href', `${secure}/p/${code}`);
  await page.getByRole('button', { name: 'Stop sharing' }).click();
  await expect(page.getByText('The old link no longer works.')).toBeVisible();
  await expect(page.getByRole('button', { name: 'Make a public link' })).toBeVisible();
  expect(state.asked.filter(call => call.endsWith('/share'))).toEqual([`POST /api/tracker/products/${id}/share`, `DELETE /api/tracker/products/${id}/share`]);
});
test('the demo offers no public link', async ({ page, baseURL }) => {
  await site(page, baseURL!);
  await page.goto(secure + '/#/demo/headphones');
  await expect(page.getByRole('heading', { name: 'Your settings' })).toBeVisible();
  await expect(page.getByText('Public page')).toHaveCount(0);
});
test('home: a sold-out product stays in the row and says so, and the page opens with one on sale', async ({ page, baseURL }) => {
  await site(page, baseURL!);
  const now = Date.now(), entry = (asin: string, price: string, available: boolean) => ({ product: { asin, name: asin, image_url: null, cutout: null, price, list_price: null, available, rating: null, ratings_count: null, checked_at: new Date(now).toISOString(), lowest: price, highest: price, shops: [] },
    points: [4, 0].map(days => ({ checked_at: new Date(now - days * 86_400_000).toISOString(), price: available || days ? price : null, available: available || days > 0 })), details });
  await page.route(secure + '/api/tracker/demo', route => route.fulfill({ json: [entry('B09XS7JWHH', '22490.00', false), entry('B0DHSBBV6R', '1924.00', true), entry('B000GAYQJ0', '1894.00', false), entry('B0CX5B4N1N', '3499.00', true), entry('B0G2GMN6Y6', '1599.00', true)] }));
  for (const width of [1440, 360]) {
    await page.setViewportSize({ width, height: 800 }); await page.goto('about:blank'); await page.goto(secure + '/');
    const picks = page.locator('.hero-pick button'), words = page.locator('.hero-answer .answer');
    await expect(picks.getByText('Sold out')).toHaveCount(2); await expect(picks).toHaveCount(5);
    await expect(picks.nth(1)).toHaveAttribute('aria-pressed', 'true'); await expect(words).toHaveText('Not yet.');
    await page.getByRole('button', { name: 'Sony WH-1000XM5, sold out' }).click();
    await expect(words).toHaveText('Sold out.'); await expect(page.getByRole('slider')).toHaveCount(0);
    await expect(page.locator('.hero-hint')).toHaveText('It last cost ₹22,490. We message you when it is back in stock.');
    await expect(page.locator('.hero-pick > span')).toContainText('It was sold out when we looked on');
    expect(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)).toBeLessThanOrEqual(0);
    await picks.nth(3).click(); await expect(page.getByRole('slider')).toBeVisible();
  }
});
test('the demo with real prices: another version leads to an account and shows no error', async ({ page, baseURL }) => {
  await site(page, baseURL!);
  const days = [5, 0].map(ago => ({ ...points[1], checked_at: new Date(Date.now() - ago * 86_400_000).toISOString() }));
  await page.route(secure + '/api/tracker/demo', route => route.fulfill({ json: [{ product: shown, points: days, details: { ...details, options: [{ asin: shown.asin, name: 'Black', price: null }, { asin: 'B0G2GMN6Y6', name: 'Red', price: null }] } }] }));
  await page.goto(`${secure}/#/demo/${shown.asin.toLowerCase()}`);
  await expect(page.locator('.demo-tag')).toHaveText('Demo');
  await page.getByText('Watch this too').click();
  await expect(page.locator('.notice').getByRole('link', { name: 'Create a free account' })).toHaveAttribute('href', '#/register');
  await expect(page.getByRole('alert')).toHaveCount(0);
});
