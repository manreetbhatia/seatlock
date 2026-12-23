// SeatLock's web page. Plain JavaScript, no build step.
const $ = id => document.getElementById(id);
const page = $('page');

// ---- small helpers ------------------------------------------------------
// Builds an element. Text always goes in as text, never as HTML.
function h(tag, props = {}, ...children) {
  const [name, ...classes] = tag.split('.');
  const el = document.createElement(name || 'div');
  if (classes.length) el.className = classes.join(' ');
  for (const [key, value] of Object.entries(props)) {
    if (key.startsWith('on')) el.addEventListener(key.slice(2), value);
    else if (key in el && key !== 'list') el[key] = value;
    else el.setAttribute(key, value);
  }
  el.append(...children.flat().filter(child => child != null && child !== false));
  return el;
}
const rupees = paise => '₹' + (paise / 100).toLocaleString('en-IN');
const india = (iso, options) => new Intl.DateTimeFormat('en-IN', { timeZone: 'Asia/Kolkata', ...options }).format(new Date(iso));
const timeOf = iso => india(iso, { hour: 'numeric', minute: '2-digit' }).toUpperCase();
const dayOf = iso => india(iso, { weekday: 'short', day: 'numeric', month: 'short' });
const duration = minutes => `${Math.floor(minutes / 60)}h ${minutes % 60}m`;
const clock = seconds => `${Math.floor(seconds / 60)}:${String(Math.floor(seconds % 60)).padStart(2, '0')}`;
const poster = slug => slug ? `/static/posters/${encodeURIComponent(slug)}.svg` : '/static/icon.svg';
const plural = (n, word) => `${n} ${word}${n === 1 ? '' : 's'}`;
const randomId = () => [...crypto.getRandomValues(new Uint32Array(4))].join('-');

let toastTimer;
function toast(text) {
  $('toast').textContent = text; $('toast').classList.add('on');
  clearTimeout(toastTimer); toastTimer = setTimeout(() => $('toast').classList.remove('on'), 3500);
}

// ---- login and API ------------------------------------------------------
// sessionStorage is separate for each tab, so two tabs can be two different buyers.
const store = sessionStorage;
async function api(method, path, body, headers = {}) {
  const res = await fetch(path, { method, body: body && JSON.stringify(body),
    headers: { 'Content-Type': 'application/json', ...(store.token && { Authorization: 'Bearer ' + store.token }), ...headers } });
  const data = res.status === 204 ? null : await res.json().catch(() => ({}));
  if (res.ok) return data;
  if (res.status === 401 && store.token) logOut();
  throw Object.assign(new Error(data.message || 'Something went wrong. Please try again.'), { code: data.error });
}
function drawAccount() { $('account').textContent = store.token ? `Log out ${store.name}` : 'Log in'; }
function logOut() { store.clear(); drawAccount(); }

let loggedIn = null; // called with true or false when the login box closes
function askLogin() {
  if (store.token) return Promise.resolve(true);
  $('loginError').textContent = ''; $('login').showModal();
  return new Promise(done => loggedIn = done);
}
async function enter(kind, username, password) {
  try {
    store.token = (await api('POST', '/auth/' + kind, { username, password })).access_token;
    store.name = username; drawAccount(); $('login').close();
  } catch (e) { $('loginError').textContent = e.message; }
}
$('login').querySelector('form').addEventListener('submit', e => {
  e.preventDefault(); enter(e.submitter?.value || 'login', e.target.username.value, e.target.password.value);
});
$('guest').addEventListener('click', () => enter('register', 'guest-' + crypto.getRandomValues(new Uint32Array(1))[0], randomId()));
$('closeLogin').addEventListener('click', () => $('login').close());
$('login').addEventListener('close', () => { loggedIn?.(!!store.token); loggedIn = null; });
$('account').addEventListener('click', async () => { if (store.token) { logOut(); route(); } else if (await askLogin()) route(); });

// ---- routing ------------------------------------------------------------
// Each page gets a `life` object. When the visitor moves on, its timers and
// live connection stop, and late answers are ignored.
let life = { over: false, stop: [] };
const every = (own, ms, job) => { const t = setInterval(() => { if (!document.hidden) job(); }, ms); own.stop.push(() => clearInterval(t)); };
const pages = [[/^#\/title\/([\w-]+)$/, titlePage], [/^#\/show\/(\d+)$/, seatPage], [/^#\/pay\/([\w-]+)$/, payPage],
  [/^#\/ticket\/([\w-]+)$/, ticketPage], [/^#\/bookings$/, bookingsPage], [/^(?:#\/?)?$/, homePage]];
async function route() {
  life.over = true; life.stop.forEach(stop => stop());
  const own = life = { over: false, stop: [] };
  scrollTo(0, 0);
  const found = pages.map(([pattern, show]) => [location.hash.match(pattern), show]).find(([match]) => match);
  try {
    if (!found) throw new Error('We could not find that page.');
    await found[1](own, found[0][1]);
  } catch (e) {
    if (!own.over) page.replaceChildren(h('.wrap', {}, h('h1', {}, 'Sorry'), h('p', {}, e.message), h('p', {}, h('a', { href: '#/' }, 'See what is on'))));
  }
}
addEventListener('hashchange', route);

// ---- home ---------------------------------------------------------------
let category = 'All';
$('search').addEventListener('input', () => { if (!/^(#\/?)?$/.test(location.hash)) location.hash = '#/'; else life.redraw?.(); });
async function homePage(own) {
  let titles = await api('GET', '/titles');
  if (own.over) return;
  if (!titles.length) throw new Error('No shows are on sale right now.');
  const star = titles[0], tabs = h('.tabs'), grid = h('.grid');
  page.replaceChildren(
    h('.hero', {}, h('.wrap', {},
      h('div', {}, h('h1', {}, star.name), h('p', {}, `${star.genre}, ${star.language}, ${duration(star.minutes)}. Seats from ${rupees(star.price_from_paise)}.`),
        h('a.cta', { href: `#/title/${star.slug}` }, 'Book seats')),
      h('img', { src: poster(star.slug), alt: `Poster for ${star.name}` }))),
    h('.wrap', {}, tabs, grid));
  own.redraw = () => {
    const words = $('search').value.trim().toLowerCase();
    const shown = titles.filter(t => (category === 'All' || t.category === category) && `${t.name} ${t.category} ${t.genre} ${t.language}`.toLowerCase().includes(words));
    tabs.replaceChildren(...['All', ...new Set(titles.map(t => t.category))].map(name =>
      h('button', { ariaPressed: String(name === category), onclick: () => { category = name; own.redraw(); } }, name)));
    grid.replaceChildren(...shown.map(t => h('a.card', { href: `#/title/${t.slug}` },
      h('img', { src: poster(t.slug), alt: '' }), h('h3', {}, t.name), h('p.soft', {}, `${t.certificate}, ${t.genre}`),
      t.booked_24h ? h('p.hot', {}, `${t.booked_24h} booked in the last day`) : h('p.soft', {}, `From ${rupees(t.price_from_paise)}`))));
    if (!shown.length) grid.append(h('p', {}, 'Nothing matches. Try another word or category.'));
  };
  own.redraw();
  every(own, 10000, async () => {
    const fresh = await api('GET', '/titles').catch(() => titles);
    if (!own.over && JSON.stringify(fresh) !== JSON.stringify(titles)) { titles = fresh; own.redraw(); }
  });
}

// ---- one title and its shows --------------------------------------------
function howFull(show) {
  const left = show.available / show.seats;
  if (!show.available) return ['out', 'Sold out'];
  if (left < 0.15) return ['fast', `Only ${show.available} left`];
  if (left < 0.5) return ['fast', 'Filling fast'];
  return ['', `${show.available} seats left`];
}
async function titlePage(own, slug) {
  let title = await api('GET', `/titles/${slug}`), day = null;
  if (own.over) return;
  const days = h('.days'), venues = h('div');
  page.replaceChildren(
    h('.titleTop', {}, h('.wrap', {}, h('img', { src: poster(slug), alt: `Poster for ${title.name}` }),
      h('div', {}, h('h1', {}, title.name), h('p', {}, `${title.certificate}, ${duration(title.minutes)}, ${title.genre}, ${title.language}`), h('p.about', {}, title.about)))),
    h('.wrap', {}, days, venues, h('p.soft', {}, 'Times are in India. Seats left update by themselves.')));
  const draw = () => {
    const allDays = [...new Set(title.shows.map(s => dayOf(s.starts_at)))].slice(0, 3);
    if (!allDays.includes(day)) day = allDays[0];
    days.replaceChildren(...allDays.map(d => {
      const [weekday, number, month] = d.replace(',', '').split(' ');
      return h('button', { ariaPressed: String(d === day), onclick: () => { day = d; draw(); } }, weekday, h('b', {}, number), month);
    }));
    const today = title.shows.filter(s => dayOf(s.starts_at) === day);
    venues.replaceChildren(...[...new Set(today.map(s => s.venue))].map(venue => h('.venue', {},
      h('div', {}, h('h3', {}, venue), today.some(s => s.has_queue) && h('p.soft', {}, 'Entry through a waiting room')),
      h('.times', {}, today.filter(s => s.venue === venue).map(s => {
        const [state, words] = howFull(s);
        return h('a' + '.time' + (state && '.' + state), { href: `#/show/${s.event_id}` }, h('b', {}, timeOf(s.starts_at)), h('span', {}, words));
      })))));
    if (!today.length) venues.replaceChildren(h('p', {}, 'No more shows are on sale.'));
  };
  draw();
  every(own, 3000, async () => {
    const fresh = await api('GET', `/titles/${slug}`).catch(() => title);
    if (!own.over && JSON.stringify(fresh) !== JSON.stringify(title)) { title = fresh; draw(); }
  });
}

// ---- seat map -----------------------------------------------------------
async function waitForTurn(own, show) {
  while (!own.over) {
    const place = await api('POST', `/events/${show.event_id}/queue`);
    if (own.over || place.admitted) return;
    page.replaceChildren(h('.queue', {}, h('h1', {}, 'You are in the queue'), h('b', {}, String(place.ahead)),
      h('p', {}, place.ahead === 1 ? 'person ahead of you' : 'people ahead of you'), h('p.soft', {}, `About ${plural(place.wait_s + 1, 'second')}. Keep this page open; you keep your place if you refresh.`)));
    await new Promise(done => setTimeout(done, 1000));
  }
}

async function seatPage(own, id) {
  const show = await api('GET', `/events/${id}`);
  if (show.queue_rate) {
    if (!await askLogin()) throw new Error('This show has a waiting room, so please log in first.');
    await waitForTurn(own, show);
  }
  const seats = new Map(), buttons = new Map(), touched = new Map();
  let want = Math.min(2, show.max_seats), picked = [];

  const live = h('.live', {}, h('i'), h('span', {}, 'Connecting')), activity = h('p', { id: 'activity' });
  const how = h('.how'), notice = h('div'), hall = h('.hall'), total = h('span'), go = h('button.primary', { onclick: proceed }, 'Continue');
  const bar = h('.payBar', { hidden: true }, h('.wrap', {}, total, go));

  const rowOf = seat => seat.seat.replace(/\d+$/, '');
  function drawHall() {
    const tiers = new Map();
    for (const seat of seats.values()) {
      if (!tiers.has(seat.tier)) tiers.set(seat.tier, new Map());
      const rows = tiers.get(seat.tier);
      if (!rows.has(rowOf(seat))) rows.set(rowOf(seat), []);
      rows.get(rowOf(seat)).push(seat);
    }
    hall.replaceChildren(...[...tiers].map(([tier, rows]) => h('.tier', {},
      h('h3', {}, `${tier}, ${rupees([...rows.values()][0][0].price_paise)}`),
      [...rows].map(([row, list]) => h('.seatRow', {}, h('span', {}, row), list.map((seat, i) => {
        const button = h('button', { onclick: () => pick(seat.seat_id) }, seat.seat.slice(row.length));
        buttons.set(seat.seat_id, button);
        button.dataset.aisle = i + 1 === Math.ceil(list.length / 2) && list.length > 6 ? ' aisle' : '';
        return button;
      }))))), h('.screen', {}, show.category === 'Movies' ? 'Screen this way' : 'Stage this way'));
    seats.forEach(drawSeat);
  }
  function drawSeat(seat, _, __, pulse = false) {
    const button = buttons.get(seat.seat_id), mine = picked.includes(seat.seat_id);
    button.className = `seat ${seat.status}${mine ? ' picked' : ''}${button.dataset.aisle}`;
    button.disabled = seat.status !== 'AVAILABLE';
    button.setAttribute('aria-pressed', String(mine));
    button.setAttribute('aria-label', `Seat ${seat.seat}, ${seat.tier}, ${{ AVAILABLE: rupees(seat.price_paise), HELD: 'being booked by someone', BOOKED: 'sold' }[seat.status]}`);
    if (pulse) { void button.offsetWidth; button.classList.add('changed'); }
  }
  function drawPicked() {
    seats.forEach(seat => drawSeat(seat));
    const chosen = picked.map(seatId => seats.get(seatId));
    bar.hidden = !chosen.length;
    total.replaceChildren(h('b', {}, rupees(chosen.reduce((sum, s) => sum + s.price_paise, 0))), ` for ${chosen.map(s => s.seat).join(', ')}`);
    go.disabled = chosen.length !== want;
    go.textContent = chosen.length < want ? `Pick ${want - chosen.length} more` : 'Continue';
  }
  // Like a cinema counter: one click takes that seat and the free ones beside it.
  function pick(seatId) {
    if (picked.includes(seatId)) picked = picked.filter(p => p !== seatId);
    else {
      if (picked.length >= want) picked = [];
      const list = [...seats.values()], start = list.findIndex(s => s.seat_id === seatId), row = rowOf(list[start]);
      for (let i = start; i < list.length && picked.length < want; i++) {
        if (list[i].status !== 'AVAILABLE' || rowOf(list[i]) !== row || picked.includes(list[i].seat_id)) break;
        picked.push(list[i].seat_id);
      }
    }
    drawPicked();
  }
  function drawHow() {
    how.replaceChildren(h('span', {}, 'How many seats?'), ...Array.from({ length: show.max_seats }, (_, i) =>
      h('button', { ariaPressed: String(i + 1 === want), onclick: () => { want = i + 1; picked = picked.slice(0, want); drawHow(); drawPicked(); } }, String(i + 1))));
  }
  function change(seatId, status, fromLive) {
    const seat = seats.get(seatId);
    if (!seat || seat.status === status) return null;
    seat.status = status;
    if (fromLive) touched.set(seatId, Date.now());
    const lost = status !== 'AVAILABLE' && picked.includes(seatId);
    if (lost) picked = picked.filter(p => p !== seatId);
    drawSeat(seat, null, null, fromLive);
    if (lost) drawPicked();
    return { seat, lost };
  }

  async function proceed() {
    if (!await askLogin() || own.over) return;
    go.disabled = true;
    try {
      const hold = await api('POST', `/events/${id}/holds`, { seat_ids: picked });
      store.hold = JSON.stringify({ hold_id: hold.hold_id, event_id: +id });
      location.hash = `#/pay/${hold.hold_id}`;
    } catch (e) { toast(e.message); await reload(); if (!own.over) drawPicked(); }
  }

  // The full map, at the start and now and then, in case a live message was lost.
  async function reload() {
    const asked = Date.now(), list = await api('GET', `/events/${id}/seats`);
    if (own.over) return;
    if (!seats.size) { list.forEach(s => seats.set(s.seat_id, s)); return; }
    // This copy can be a second old, so it must not undo a newer live message.
    for (const s of list) if (!(touched.get(s.seat_id) > asked - 2000)) change(s.seat_id, s.status, false);
  }

  function connect(wait = 1000) {
    if (own.over) return;
    const socket = new WebSocket(`${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/events/${id}/live`);
    own.socket = socket;
    socket.onopen = () => { wait = 1000; live.classList.add('on'); live.lastChild.textContent = 'Live'; reload().catch(() => {}); };
    socket.onmessage = event => {
      const message = JSON.parse(event.data);
      if (message.viewers) live.lastChild.textContent = message.viewers === 1 ? 'Live, only you are here' : `Live, ${message.viewers} people viewing`;
      const changes = Object.entries(message.seats || {}).map(([seatId, status]) => change(+seatId, status, true)).filter(Boolean);
      if (!changes.length) return;
      const names = changes.slice(0, 4).map(c => c.seat.seat).join(', ') + (changes.length > 4 ? ` and ${changes.length - 4} more` : '');
      const were = changes.length === 1 ? 'was' : 'were';
      activity.textContent = { HELD: `Someone is booking ${names}`, BOOKED: `${names} ${were} just booked`, AVAILABLE: `${names} ${changes.length === 1 ? 'is' : 'are'} free again` }[changes.at(-1).seat.status];
      const lost = changes.filter(c => c.lost).map(c => c.seat.seat);
      if (lost.length) toast(`${lost.join(', ')} ${lost.length === 1 ? 'was' : 'were'} just taken. Please pick again.`);
    };
    socket.onclose = () => {
      live.classList.remove('on'); live.lastChild.textContent = 'Reconnecting';
      if (!own.over) setTimeout(() => connect(Math.min(wait * 2, 15000)), wait);
    };
  }
  own.stop.push(() => own.socket?.close());

  await reload();
  if (own.over) return;
  drawHall(); drawHow(); drawPicked();
  page.replaceChildren(
    h('.showBar', {}, h('.wrap', {}, h('div', {}, h('h1', {}, show.name), show.starts_at && h('p.soft', {}, `${show.venue}, ${dayOf(show.starts_at)}, ${timeOf(show.starts_at)}`)), live)),
    h('.wrap', {}, notice, how, activity, h('.scroll', {}, hall),
      h('.key', {}, ...[['#fff', 'Free'], ['var(--red)', 'Your pick'], ['var(--held)', 'Being booked'], ['var(--sold)', 'Sold']].map(([color, name]) => h('span', {}, h('i', { style: `background:${color}` }), name)))),
    bar);
  connect();
  // Slow when live messages arrive, quick when they do not.
  let ticks = 0;
  every(own, 2000, () => { if (own.socket?.readyState !== 1 || ++ticks % 8 === 0) reload().catch(() => {}); });

  const saved = JSON.parse(store.hold || 'null');
  if (saved?.event_id === +id && store.token) {
    const hold = await api('GET', `/holds/${saved.hold_id}`).catch(() => null);
    if (hold && !own.over) notice.replaceChildren(h('.notice', {}, h('span', {}, `You are holding ${hold.seats.map(s => s.seat).join(', ')}.`),
      h('button.primary', { onclick: () => location.hash = `#/pay/${hold.hold_id}` }, 'Go to payment'),
      h('button', { onclick: async () => { await api('DELETE', `/holds/${hold.hold_id}`).catch(e => toast(e.message)); delete store.hold; notice.replaceChildren(); } }, 'Give them back')));
  }
}

// ---- payment ------------------------------------------------------------
async function payPage(own, holdId) {
  if (!await askLogin()) throw new Error('Please log in to pay.');
  const hold = await api('GET', `/holds/${holdId}`), show = await api('GET', `/events/${hold.event_id}`);
  if (own.over) return;
  const ends = Date.now() + hold.seconds_left * 1000, left = h('b'), problem = h('p.error', { role: 'alert' });
  const button = h('button.primary.wide', { onclick: pay }, `Pay ${rupees(hold.total_paise)}`);
  const back = h('button.ghost.wide', { onclick: giveBack }, 'Cancel and give the seats back');
  const methods = [['tok_upi', 'UPI', 'Always works'], ['tok_visa', 'Card', 'Always works'], ['tok_decline', 'A card that gets declined', 'To see what happens when payment fails']];
  page.replaceChildren(h('.wrap', {}, h('.pay', {},
    h('div', {}, h('h1', {}, 'Choose how to pay'),
      methods.map(([token, name, note], i) => h('label.method', {}, h('input', { type: 'radio', name: 'method', value: token, checked: !i }), h('span', {}, name, h('br'), h('span.soft', {}, note)))),
      h('p.soft', {}, 'This is a simulated payment. No real money is taken and no card details are needed.')),
    h('.summary', {}, h('.timer', {}, h('span', {}, 'Seats held for'), left), h('h2', {}, show.name),
      show.starts_at && h('p.soft', {}, `${show.venue}, ${dayOf(show.starts_at)}, ${timeOf(show.starts_at)}`),
      h('dl', {}, hold.seats.flatMap(s => [h('dt', {}, `${s.seat}, ${s.tier}`), h('dd', {}, rupees(s.price_paise))]), h('dt.total', {}, 'Total'), h('dd.total', {}, rupees(hold.total_paise))),
      problem, button, back))));
  let paying = false;
  const tick = () => {
    const seconds = Math.max(0, (ends - Date.now()) / 1000);
    left.textContent = clock(seconds);
    if (!seconds && !paying && !own.over) { toast('Your time ran out, so the seats went back on sale'); location.hash = `#/show/${hold.event_id}`; }
  };
  tick(); every(own, 250, tick);

  async function pay() {
    const token = document.querySelector('[name=method]:checked').value, slot = `key:${holdId}:${token}`;
    // One key per attempt. If the network drops, trying again reuses it, so it can never charge twice.
    store[slot] ??= 'web-' + randomId();
    paying = true; button.disabled = back.disabled = true; button.textContent = 'Paying'; problem.textContent = '';
    try {
      const order = await api('POST', '/orders', { hold_id: holdId, card_token: token }, { 'Idempotency-Key': store[slot] });
      delete store.hold; store.justBooked = order.order_id;
      if (!own.over) location.hash = `#/ticket/${order.order_id}`;
    } catch (e) {
      if (['HOLD_EXPIRED', 'PAYMENT_FAILED', 'SEAT_LOST', 'TOO_MANY_ATTEMPTS'].includes(e.code)) delete store[slot]; // finished, so a new try needs a new key
      problem.textContent = e.message;
      paying = false; button.disabled = back.disabled = false; button.textContent = `Pay ${rupees(hold.total_paise)}`;
    }
  }
  async function giveBack() {
    try { await api('DELETE', `/holds/${holdId}`); delete store.hold; location.hash = `#/show/${hold.event_id}`; } catch (e) { problem.textContent = e.message; }
  }
}

// ---- tickets ------------------------------------------------------------
const ticket = b => h('.ticket', {}, h('img', { src: poster(b.slug), alt: '' }),
  h('.body', {}, h('h2', {}, b.name), b.starts_at && h('p', {}, `${dayOf(b.starts_at)}, ${timeOf(b.starts_at)}`), b.venue && h('p.soft', {}, b.venue),
    h('p.seats', {}, b.seats.join(', ')), h('p.soft', {}, `${b.tiers.join(', ')}, ${rupees(b.amount_paise)}`)),
  h('.stub', {}, h('span', {}, 'Booking'), h('b', {}, b.booking_code), h('span', {}, plural(b.seats.length, 'seat'))));
async function ticketPage(own, orderId) {
  if (!await askLogin()) throw new Error('Please log in to see your ticket.');
  const booking = (await api('GET', '/me/bookings')).find(b => b.order_id === orderId);
  if (own.over) return;
  if (!booking) throw new Error('We could not find that ticket in this account.');
  const fresh = store.justBooked === orderId; delete store.justBooked;
  page.replaceChildren(h('.wrap', {}, h('.done', {}, h('h1', {}, fresh ? 'You are booked' : 'Your ticket'), fresh && h('p', {}, 'Show this ticket at the door.')), ticket(booking),
    h('.row', {}, h('button', { onclick: () => print() }, 'Print'), h('button', { onclick: () => location.hash = '#/bookings' }, 'All my bookings'), h('button', { onclick: () => location.hash = '#/' }, 'Book something else'))));
}
async function bookingsPage(own) {
  if (!await askLogin()) throw new Error('Please log in to see your bookings.');
  const bookings = await api('GET', '/me/bookings');
  if (own.over) return;
  page.replaceChildren(h('.wrap', {}, h('.done', {}, h('h1', {}, 'My bookings')),
    bookings.length ? bookings.map(ticket) : h('p', {}, 'Nothing booked yet. ', h('a', { href: '#/' }, 'See what is on'))));
}

drawAccount();
route();
