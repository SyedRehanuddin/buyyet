import { readFileSync } from 'node:fs';
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import { Home } from '../src/site/Home';

// A visitor who is not signed in.
vi.mock('../src/app/auth', () => ({ useAuth: () => ({ status: 'anonymous', account: null }) }));
const file = readFileSync(new URL('../index.html', import.meta.url), 'utf8');
const plain = (html: string) => html.replace(/<[^>]+>/g, ' ').replace(/&#x27;/g, "'").replace(/\s+/g, ' ').trim();
describe('the words that search engines get', () => {
  it('are the ones on the home page', () => {
    const page = plain(renderToStaticMarkup(createElement(Home)));
    const words = [.../<noscript>(.*?)<\/noscript>/s.exec(file)![1].matchAll(/<(h1|h2|p)>(.*?)<\/\1>/gs)].map(match => match[2]);
    expect(words.length).toBeGreaterThan(8);
    // The last line is for a browser without scripts and stands on no page.
    for (const line of words.slice(0, -1)) expect(page).toContain(line);
    expect(words.at(-1)).toContain('needs JavaScript');
  });
  it('name what the site does and what is free', () => {
    expect(/<title>(.*?)<\/title>/.exec(file)![1]).toBe('Price alerts for Amazon.in and Flipkart | BuyYet');
    expect(/name="description" content="(.*?)"/.exec(file)![1]).toMatch(/Amazon\.in or Flipkart.*Telegram or by email.*Free for five products/);
  });
});
