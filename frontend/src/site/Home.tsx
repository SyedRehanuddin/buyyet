import { useEffect, useMemo, useRef, useState } from 'react';
import { answer, day as dayOf, fullDay, inr, lift, outdated, type Tone } from './answer';
import { demoDate, demoHistory, demoLines, demoProducts, enoughForDemo, exampleHistory, homeProducts, onSale } from './demo-data';
import { Footer, Header, useMember } from './Frame';
import { AnswerWords, Field, lean, Photo } from './parts';
import { PriceGraph } from './PriceGraph';
import { askDemo } from './source';
import { Stage, Trace } from './Stage';
import type { Product, Shared } from '../lib/tracker';
import { Strips } from './Strips';

const steps = [['Paste a link', 'From Amazon.in or Flipkart.'], ['Name your price', 'The most you want to pay for it.'], ['We message you', 'As soon as we see that price.']];
const answers: [tone: Tone, words: string][] = [['buy', 'Buy it: at your target or lower'], ['near', 'Almost: less than 5% away'], ['wait', 'Not yet: still too expensive'], ['none', 'Sold out, or no target set']];
const crossed = demoProducts.find(item => item.id === 'keyboard')!, crossedHistory = demoHistory(crossed.id);

const speaker = demoProducts.find(item => item.id === 'speaker')!;
/** An example day of checks. */
const day = ([['Morning', 3999], ['Afternoon', 3799], ['Evening', 3599], ['Night', speaker.price!]] as const).map(([part, price]) => ({ part, price, now: answer({ ...speaker, price }) }));

/** The keyboard at both shops, at the end of its example history when they differed most. */
const versus = (() => {
  const [amazon, flipkart] = demoLines(crossed.id).map(line => line.points), gap = (index: number) => Math.abs(amazon[index].price! - flipkart[index].price!);
  const at = amazon.reduce((best, _, index) => gap(index) >= gap(best) ? index : best, 0), prices = [{ shop: 'Amazon', price: amazon[at].price! }, { shop: 'Flipkart', price: flipkart[at].price! }];
  return { prices, best: Math.min(...prices.map(entry => entry.price)), gap: gap(at) };
})();

/** The same lines and buttons as the real one (backend/app/tracker/cards.py). */
function Message({ product, price, target, pin }: { product: Product; price: number; target: number; pin: string }) {
  return <figure className="message"><div className="message-bubble"><Photo key={product.id} product={product} morph={false} /><p>🟢 Buy it: {inr(price)}</p><p>{product.name}</p><p>{price < target ? `${inr(target - price)} below` : 'Exactly at'} your target of {inr(target)}</p><p>{/^[1-9]\d{5}$/.test(pin) ? `Confirmed for PIN ${pin}` : 'Confirmed for your PIN'}</p></div>
    <div className="message-buttons" aria-hidden><span>Open on Amazon</span><span>I bought it</span><span>Price chart</span><span>Change target</span><span>Pause messages</span></div><figcaption>An example of the message in Telegram</figcaption></figure>;
}
export function Home() {
  const member = useMember();
  // The prices that the tracker reads for the demo. While there are none, or no answer, the built-in ones of one day are shown with their date.
  const [real, setReal] = useState<Shared[]>([]), [first, setFirst] = useState(homeProducts), [aims, setAims] = useState<Record<string, number>>({}), [chosen, setChosen] = useState(''), [touched, setTouched] = useState(false), [pin, setPin] = useState('110001'), used = useRef(false);
  useEffect(() => {
    let left = false;
    void askDemo().then(found => {
      if (left || !enoughForDemo(found)) return;
      setReal(found);
      // Nothing changes under the hand of somebody who has begun to try it.
      if (!used.current) setFirst(homeProducts(found.map(entry => entry.product)));
    });
    return () => { left = true; };
  }, []);
  const saved = first.find(item => item.id === chosen) ?? first.find(onSale) ?? first[0], gone = saved.available === false, product = { ...saved, target: aims[saved.id] ?? saved.target }, now = answer(product), fresh = !outdated({ checked_at: saved.checked_at });
  const history = useMemo(() => exampleHistory(saved), [saved]);
  const aim = (target: number) => { used.current = true; setTouched(true); setAims(old => ({ ...old, [saved.id]: target })); };
  // The list is the one of the demo, so that a product has the same price and target in both places.
  const listed = useMemo(() => { const points = new Map(real.map(entry => [entry.product.id, entry.points])); return { products: real.length ? real.map(entry => entry.product) : demoProducts, history: async (id: string) => points.get(id) ?? demoHistory(id) }; }, [real]);
  return <>
    <Field tone={now.tone} className={touched ? 'hero moved' : 'hero'} aria-labelledby="home-title">
      <Header />
      <main id="main" className="hero-main">
        <div className="hero-title"><h1 id="home-title">Price alerts for Amazon.in and Flipkart. <span>Free for five products.</span></h1><p className="hero-question">Should you buy the {product.name}?</p></div>
        <p className="hero-answer" aria-live="polite"><AnswerWords product={product} /></p>
        <div className="hero-photo" data-answer={now.tone} style={{ transform: lift(product) }} {...lean}><Photo key={product.id} product={product} morph={false} />{now.tone === 'buy' && <p className="ping"><strong>Your price is here</strong><span>{product.name}</span><span>Price: {inr(product.price!)}</span></p>}</div>
        <p className="hero-hint">{gone ? <><span>It last cost {inr(product.price!)}.</span> <span>We message you when it is back in stock.</span></> : now.tone === 'buy' ? now.detail : <><span>{fresh ? `It costs ${inr(product.price!)}.` : `It cost ${inr(product.price!)} on ${dayOf(product.checked_at!)}.`}</span> <span>Your target is {inr(product.target!)}.</span></>}</p>
        <p className="hero-near">{touched && now.detail}</p>
        <div className="hero-stage">{gone ? <Trace key={product.id} points={history} name={product.name!} /> : <Stage key={product.id} product={product} saved={saved.target} points={history} onTarget={aim} sample hint={touched ? undefined : now.tone === 'buy' ? 'Drag it down' : 'Drag it up'} />}</div>
        <div className="hero-offer"><p>Paste a link and name your price. We message you on Telegram or by email when it gets there.</p><div className="actions">{member ? <a className="button" href="#/products">Open my products</a> : <><a className="button" href="#/demo">Try the demo</a><a className="button button-line" href="#/register">Create account</a></>}</div></div>
        <div className="hero-pick" role="group" aria-label="Choose a product">{first.map(item => <button key={item.id} type="button" aria-pressed={item.id === saved.id} aria-label={item.name! + (item.available === false ? ', sold out' : '')} data-gone={item.available === false || undefined} onClick={() => { used.current = true; setChosen(item.id); setTouched(false); }}><Photo product={item} morph={false} />{item.available === false && <small aria-hidden>Sold out</small>}</button>)}<span>{gone ? `It was sold out when we looked on ${fullDay(product.checked_at!)}. Its price history is an example.` : `The price is real, read on ${fullDay(product.checked_at!)}. Its history and the target are examples.`}</span></div>
      </main>
    </Field>

    <section className="steps wrap" aria-label="How it works"><ol>{steps.map(([title, words]) => <li key={title}><h2>{title}</h2><p>{words}</p></li>)}</ol></section>

    <section className="tell field" data-tone="buy"><div className="tell-words"><h2>Get a message when it hits your price</h2><p>It comes on Telegram or by email, with a button that opens the product in the shop.</p>
      <label className="pin-try"><span>Prices can differ between cities. Add your PIN code, and yours is checked before we message you. Type one to see it in the example.</span><input inputMode="numeric" autoComplete="off" aria-label="Try a PIN code" maxLength={6} value={pin} onChange={event => setPin(event.target.value.replace(/\D/g, '').slice(0, 6))} /><output>{pin.length === 6 && pin[0] !== '0' ? '' : 'Indian PIN codes have six digits and don’t start with 0.'}</output></label></div><Message product={product} price={product.target!} target={product.target!} pin={pin} /></section>

    {!member && <section className="many"><div className="wrap"><h2>The closest to your price comes first</h2>
      <ul className="answers">{answers.map(([tone, words]) => <li key={tone} data-tone={tone}>{words}</li>)}</ul></div><Strips products={listed.products} history={listed.history} href={item => '#/demo/' + item.id} morph={false} sample={!real.length} />
      <p className="small wrap">{real.length ? 'These are the products of the demo, with real prices and example targets.' : `These are the products of the demo, with real prices of ${demoDate}. The targets and price histories are examples.`}</p></section>}

    <section className="versus"><div className="wrap"><div className="past-words"><h2>Compare Amazon and Flipkart</h2><p>Add the link from both shops. You see both prices side by side, and one target counts for both.</p></div>
      <div className="versus-row"><Photo product={crossed} morph={false} /><ul>{versus.prices.map(({ shop, price }) => <li key={shop} data-best={price === versus.best || undefined}><h3>{shop}</h3><strong>{inr(price)}</strong><span>{price === versus.best ? `${inr(versus.gap)} cheaper` : `${inr(versus.gap)} more`}</span></li>)}</ul></div>
      <p className="small">These are example prices, to show how it looks.</p></div></section>

    <section className="past wrap"><div className="past-words"><h2>“47% off” doesn’t mean it is cheap</h2><p>On {demoDate}, Amazon asked {inr(crossed.price!)} for this keyboard and crossed out {inr(crossed.list_price!)}. A crossed-out price says little, so BuyYet compares with the prices it has seen itself.</p></div><PriceGraph points={crossedHistory} target={crossed.target} name={crossed.name!} sample /><p className="small">{crossed.name}. This price history is an example.</p></section>

    <section className="clock"><div className="wrap"><div className="clock-words"><h2>Checked two to four times a day</h2><p>That includes the night. If you don’t want to wait, press Check now on a product, and you see today’s price in about a minute.</p></div>
      <ol className="day">{day.map(({ part, price, now }) => <li key={part} data-tone={now.tone}><span>{part}</span>{part === 'Night' && <Photo product={speaker} morph={false} />}<strong>{now.words}</strong><b>{inr(price)}</b></li>)}</ol>
      <p className="small">An example day for the {speaker.name}, with a target of {inr(speaker.target!)}.</p></div></section>

    <section className="limits"><div className="wrap"><h2>Before you start</h2><dl><div><dt>It never buys anything</dt><dd>You get a message with a link, and you decide.</dd></div><div><dt>You can watch five products</dt><dd>The site is free, so every account has the same limit.</dd></div><div><dt>Very short deals can be missed</dt><dd>A price that lasts only an hour or two can come and go between two checks.</dd></div></dl></div></section>

    <section className="last field" data-tone="buy"><h2>Name<br />your price.</h2><Photo key={product.id} product={product} morph={false} /><div className="actions">{member ? <a className="button" href="#/products">Open my products</a> : <><a className="button" href="#/register">Create a free account</a><a className="button button-line" href={'#/demo/' + product.id}>See it in the demo</a></>}</div></section>
    <Footer />
  </>;
}
