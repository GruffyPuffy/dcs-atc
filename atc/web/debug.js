// The kneeboard debug page: one web dashboard in OpenKneeboard that is turned
// with its "Next page" and "Previous page" buttons. No mouse, no zoom.
//
// EVERYONE, AUTO (who called last), a page for every live flight, and one for each
// agency. OpenKneeboard is told which pages there are, and then says which one is
// showing ("pageChanged"). A changed list always sends OpenKneeboard back to page
// 1, so it is only changed while page 1 is showing: nobody loses the page they read.
//
// `/debug?loop` avoids that. OpenKneeboard then has just three pages, that must
// loop, and is never told more. From 1 to 2 is "next" and from 1 to 3 is
// "previous", and we keep the real list ourselves.
// Addresses have no / in front: friends see this page under /k/... (share.py).
//
// An ordinary browser is sent to `/debug/test`, which has buttons to turn pages.
// `/debug?flight=2` or `?page=tower` is always that page, for a tab of its own.

const POLL_MS = 1000;
const STALE_S = 6;  // positions come every 2 s
const AUTO = 0;
const EVERYONE = -1;  // other pages have the id of their flight
const AGENCIES = { [-2]: 'ground', [-3]: 'tower', [-4]: 'control', [-5]: 'stingray' };
const FIRST = [EVERYONE, AUTO];
const APART_NM = 5;  // a wingman this far from the lead is on their own
const LAST = [-2, -3, -4, -5];
const RING = [0, 1, 2];  // the three pages of `?loop`
// The test page has our address, as a page inside it has none.
const query = new URLSearchParams(window.TEST_QUERY ?? location.search);
const looping = query.has('loop');

// The same id gives the same page in every kneeboard view. (crypto.randomUUID
// does not exist on a plain http page.)
const okbPage = (id) => ({
  guid: `a7c0debb-0000-4000-8000-${String(id + 10).padStart(12, '0')}`,
  pixelSize: { width: 768, height: 1024 },
  extraData: { id },
});

const el = (id) => document.getElementById(id);
let refused = '';  // why the viewer gives no data
let page = EVERYONE;
let okb = null;        // OpenKneeboard, once it takes our pages
let declared = [...FIRST, ...LAST];  // the pages that can be turned to
let slot = 0;          // which of the three, with `?loop`
let fixedFlight = 0;   // from ?flight=2
let data = null;
let receivedAt = 0;
let problem = '';

function setText(id, text) { el(id).textContent = text; }

function seconds(s) {
  if (s < 60) return `${s} s`;
  if (s < 3600) return `${Math.floor(s / 60)} min`;
  return `${Math.floor(s / 3600)} h`;
}

const capital = (text) => text.charAt(0).toUpperCase() + text.slice(1);
const nameOf = (ship) => ship.callsign || ship.player;

// ---- the pages ----

/** The pages there should be now. */
function wantedPages() {
  const flights = data ? data.flights.slice(0, data.pages).map((f) => f.id) : [];
  return [...FIRST, ...flights, ...LAST];
}

function draw() {
  const pages = declared;
  const flight = data && (fixedFlight ? data.flights[fixedFlight - 1]
    : data.flights.find((f) => f.id === (page === AUTO ? data.auto : page)));
  const agency = AGENCIES[page];
  const title = page === EVERYONE ? 'EVERYONE'
    : agency ? titleOf(agency)
    : page === AUTO && !fixedFlight ? 'AUTO: last to call'
      : flight ? flight.name : 'FLIGHT';
  const at = pages.indexOf(page) + 1;
  const news = wantedPages().filter((id) => !declared.includes(id)).length;
  setText('page', !okb ? title : `${at}/${pages.length} ${title}`
    + (news ? ` · ${news} new flight${news > 1 ? 's' : ''}, see page 1` : ''));
  drawAlarm();
  if (refused) return showOnly('empty', refused);
  if (!data) return showOnly('empty', 'Waiting for the bot');
  // One time for the page, not one on each call. Old data has the red bar.
  const ages = (agency ? [data.agencies[agency]] : (flight ? [flight] : data.flights)
    .map((one) => one.calls)).flatMap((calls) => calls.slice(-1).map((call) => call.age_s));
  setText('last-call', ages.length ? `last call ${seconds(Math.min(...ages))}` : '');
  el('field').hidden = Boolean(okb && news);  // the news needs the room
  setText('field', `${data.airfield} ${data.runway} · ${data.wind}`);
  if (page === EVERYONE) {
    // Shown before it is drawn: what is hidden has no size to fit in.
    showOnly(data.flights.length ? 'everyone' : 'empty', 'Nobody online');
    return drawEveryone();
  }
  if (agency) {
    showOnly('flight');
    return drawAgency(agency);
  }
  if (!flight) {
    return showOnly('empty', page === AUTO && !fixedFlight ? 'Nobody online'
      : fixedFlight ? `No flight ${fixedFlight}` : 'This flight has left');
  }
  showOnly('flight');
  drawFlight(flight);
}

function showOnly(id, text = '') {
  for (const other of ['flight', 'everyone', 'empty']) el(other).hidden = other !== id;
  if (id === 'empty') setText('empty', text);
}

// A frozen page must never look like an ATC that does nothing.
function drawAlarm() {
  const silent = receivedAt ? (Date.now() - receivedAt) / 1000 : 0;
  const age = data && data.age_s !== null ? data.age_s + silent : silent;
  let text = problem;
  if (!text && data) {
    if (silent > STALE_S) text = `NO CONTACT WITH THE BOT for ${seconds(Math.round(silent))}`;
    else if (data.error) text = data.error;
    else if (age > STALE_S) text = `OLD POSITIONS: ${seconds(Math.round(age))}`;
  }
  if (refused) text = '';  // the page tells it
  el('alarm').hidden = !text;
  setText('alarm', text);
}

function span(className, text) {
  const node = document.createElement('span');
  node.className = className;
  node.textContent = text;
  return node;
}

/** Who is in this aircraft on SRS, and is the right frequency set? */
function crewOf(ship, noMarks = false) {
  const crew = span('crew', '');
  ship.crew.forEach((who, i) => {
    if (i) crew.append(' + ');
    crew.append(who.name);
    if (noMarks || !ship.online) return;
    if (!who.on_srs) crew.append(span('bad', ' not on SRS'));
    else if (who.tuned === true) crew.append(span('good', ' ✓'));
    else if (who.tuned === false) crew.append(span('bad', ` ✗ on ${who.on}`));
  });
  return crew;
}

function agencyOf(ship) {
  if (!ship.agency) return 'no agency yet';
  if (ship.tanker) {
    return capital(ship.tanker) + (ship.channel ? ` ch ${ship.channel}` : '');
  }
  return capital(ship.agency) + (ship.channel ? ` ch ${ship.channel}` : ` ${ship.mhz}`);
}

function figuresOf(ship) {
  if (!ship.online) return 'left';
  return [`${ship.alt_ft} ft`, `hdg ${String(ship.heading || 360).padStart(3, '0')}`,
    `${ship.speed_kt} kt`, `${ship.distance_nm} NM`].join(' · ');
}

/** The transponder: a check mark, or whose code it is by the lineup kneeboard.
 * A change after taxi does not count, so then they differ. */
function squawkOf(ship) {
  const { squawk } = ship;
  if (!ship.online || !squawk) return '';
  const text = span('squawk', `IFF ${squawk.code || 'none'}`);
  if (squawk.code && squawk.status !== 'on') text.append(` ${squawk.status}`);
  if (squawk.same) text.append(span('good', ' ✓'));
  else if (squawk.listed) text.append(span('other', ` ${squawk.listed}`));
  return text;
}

/** "1-2" for Colt 1-2, on a page that has the name of the flight. */
const shortName = (ship) => (/\d+-\d+$/.exec(ship.callsign) || [nameOf(ship)])[0];

const waitOf = (ship) => `${ship.waiting} · ${seconds(ship.waiting_s)}`;

function drawFlight(flight) {
  el('about').hidden = false;
  el('board').hidden = true;
  // The lead, or the one who is left.
  const ships = flight.ships;
  const lead = ships.find((ship) => ship.online && !ship.lead)
    || ships.find((ship) => ship.online) || ships[0];
  const alone = ships.length === 1;
  setText('callsign', flight.name);
  el('who').replaceChildren(alone ? crewOf(lead) : `${ships.length}-ship`);
  setText('phase', lead.phase);
  el('agency').className = lead.agency;
  setText('agency', agencyOf(lead));
  setText('figures', [lead.type, alone ? figuresOf(lead) : '', lead.entry_gate
    || (lead.exit_gate ? `Exit ${lead.exit_gate.replace(/^Exit /, '')}` : '')]
    .filter(Boolean).join(' · '));
  if (alone && lead.online && lead.squawk) el('figures').append(' · ', squawkOf(lead));

  el('ships').hidden = alone;
  el('flight').className = ships.length > 2 ? 'big' : '';
  el('calls').className = alone ? '' : 'short';
  if (!alone) el('ships').replaceChildren(...ships.map(shipRow));

  // Who of them is ATC waiting for? A lone ship needs no name.
  const waits = ships.filter((ship) => ship.online && ship.waiting);
  el('waiting').className = waits.length ? 'block' : 'block none';
  const lines = new Map();  // the same for several of them is one line
  for (const ship of waits) {
    if (!lines.has(ship.waiting)) lines.set(ship.waiting, []);
    lines.get(ship.waiting).push(ship);
  }
  el('waiting-text').replaceChildren(...(waits.length ? [...lines.values()].map((same) => span(
    'wait-line', `${alone ? 'WAITING FOR' : `${same.map(shortName).join(', ')}:`} ${waitOf(same[0])}`))
    : ['Waiting for nothing']));
  el('clearance').hidden = !lead.clearance;
  setText('clearance', lead.clearance);

  setText('details-text', [lead.state, ...lead.details].filter(Boolean).join(' · '));
  el('details').hidden = !el('details-text').textContent;

  drawCalls(flight.calls, (call) => callRow(call, ships));
  drawMap(flight, lead);
}

const titleOf = (agency) => (agency === 'stingray' ? 'AWACS' : agency.toUpperCase());

/** What one controller has to do with: their part of the map, those they talk to
 * and what these were given, and all that is said on the frequency. */
function drawAgency(agency) {
  el('about').hidden = true;
  el('board').hidden = false;
  el('flight').className = '';
  el('calls').className = 'short';
  const theirs = data.flights.flatMap((flight) => flight.ships
    .filter((ship) => ship.online && !ship.lead && ship.agency === agency)
    .map((ship) => ({ ship, wings: flight.ships.filter(
      (one) => one.online && one.lead && one.lead === ship.callsign).length })));
  const rows = theirs.map(({ ship, wings }) => {
    const row = document.createElement('div');
    row.className = 'strip';
    const who = span('', '');
    who.append(span('ship-name', nameOf(ship)));
    if (wings) who.append(span('crew', `${wings + 1}-ship `));
    // Only trouble is worth a word here.
    const off = ship.crew.length && ship.crew.every((one) => one.tuned === false);
    if (off) who.append(span('bad', 'other frequency'));
    row.append(who, span('ship-figures', [ship.phase, `${ship.alt_ft} ft`,
      `${ship.distance_nm} NM`].join(' · ')));
    if (ship.note) row.append(span('note', ship.note));
    if (ship.waiting) row.append(span('wait', `waiting: ${waitOf(ship)}`));
    return row;
  });
  const head = agency === 'tower' ? [runwayRow()]
    : agency === 'stingray' ? [pictureRow()] : [];
  el('board').className = theirs.length > 4 ? 'many' : '';
  el('board').replaceChildren(...head, ...(rows.length ? rows
    : [span('nobody', `Nobody with ${titleOf(agency)}`)]));
  // Whole strips only, and those that ATC waits for before the others.
  const board = el('board');
  let left = 0;
  while (rows.length && board.scrollHeight > board.clientHeight) {
    const quiet = theirs.findLastIndex(({ ship }, i) => !ship.waiting && rows[i].isConnected);
    const last = quiet >= 0 ? rows[quiet] : rows.findLast((row) => row.isConnected);
    if (!last) break;
    last.remove();
    left += 1;
    board.querySelector('.nobody')?.remove();
    board.append(span('nobody', `and ${left} more`));
  }
  const ships = data.flights.flatMap((flight) => flight.ships);
  drawCalls(data.agencies[agency], (call) => callRow(call, ships, true));
  drawAgencyMap(agency);
}

/** The answer to "request picture", for everybody. */
function pictureRow() {
  const { hostile } = data.picture;
  const row = document.createElement('div');
  row.className = `runway ${hostile.length ? 'taken' : 'free'}`;
  if (!hostile.length) row.append('Picture clean');
  else {
    row.append(`${hostile.length} hostile group${hostile.length > 1 ? 's' : ''}`,
      span('note', hostile.slice(0, 3).map((group) => `${group.place} · A${group.angels}`
        + ` · ${group.size} × ${group.type}`).join('\n')));
  }
  return row;
}

/** Who has the runway, who lands and who is next to depart. */
function runwayRow() {
  const { on_it: on, landing, waiting } = data.taken;
  const row = document.createElement('div');
  row.className = `runway ${on.length ? 'taken' : 'free'}`;
  row.append(span('', `Runway ${data.runway} ${on.length ? `taken: ${on.join(', ')}` : 'free'}`));
  if (landing.length) row.append(span('note', `Landing: ${landing.join(', ')}`));
  if (waiting.length) row.append(span('note', `Waiting to depart: ${waiting.join(', ')}`));
  return row;
}

/** The last call on top; the older ones under it are dimmed. */
function drawCalls(list, rowOf) {
  el('calls').replaceChildren(...[...list].reverse().map(rowOf));
  // Leave out the oldest calls that do not fit, rather than half a line.
  const calls = el('calls');
  while (calls.children.length > 1 && calls.scrollHeight > calls.clientHeight) {
    calls.lastChild.remove();
  }
}

// Who is talking, 24 x 24: a tower, a tug with its tow bar, a radar picture
// and an aircraft with a radar dome, all seen as small and simple as they can be.
const ICONS = {
  tower: '<path d="M4 3h16l-2.5 7h-11zM9 11h6l1.5 11h-9z"/><path d="M12 0v3" stroke="currentColor" stroke-width="1.6"/>',
  ground: '<path d="M2 9h8V4h6l3 5h3v8H2z"/><circle cx="7" cy="18" r="3.2"/><circle cx="17" cy="18" r="3.2"/>',
  control: '<g fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="10"/><circle cx="12" cy="12" r="4.5"/></g><path d="M12 12L12 2A10 10 0 0 1 20.7 7z"/>',
  stingray: '<path d="M12 0l1.8 4v5L23 13v2.5L13.8 14v5l3.4 2.4V23L12 22l-5.200 1v-1.600L10.200 19v-5L1 15.500V13l9.200-4V4z"/><circle cx="12" cy="13" r="5" stroke="#0d1117" stroke-width="1.5"/>',
  jet: '<path d="M12 0l2 7 8.500 8v3L14.500 17l3 4v2H6.500v-2l3-4-8 1v-3L10 7z"/>',
};

/** An icon, and a small number on it: which aircraft of the flight. */
function icon(name, number = '') {
  const holder = span(`icon ${name}`, '');
  holder.innerHTML = `<svg viewBox="0 0 24 24" fill="currentColor">${ICONS[name]}</svg>`;
  if (number) holder.append(span('number', number));
  return holder;
}

/** One radio call: pilots on the left, ATC on the right. The callsign and the
 * agency that open each ATC call are left out for the icon; a pilot's words are shown
 * as the bot understood them. `mixed`: calls of several flights. */
function callRow(call, ships, mixed = false) {
  const row = document.createElement('div');
  row.className = `call ${call.kind}${call.kind === 'tx' ? ` ${call.agency}` : ''}`;
  const ship = ships.find((one) => one.callsign && one.callsign === call.callsign);
  const from = [];
  let words = call.text;
  if (call.kind === 'tx') {
    if (!ICONS[call.agency]) from.push(call.agency.toUpperCase());
    const opens = `${call.callsign}, `.toLowerCase();
    if (call.callsign && words.toLowerCase().startsWith(opens)) {
      words = words.slice(opens.length);
      const agency = `${call.agency}, `;
      if (words.toLowerCase().startsWith(agency)) words = words.slice(agency.length);
      words = words[0].toUpperCase() + words.slice(1);
      // Somebody else than the ship or flight of this page: say who.
      if (!ship) from.push(call.callsign);
    }
  }
  const number = ship && (mixed || ships.length > 1) ? (/-(\d+)$/.exec(ship.callsign) || [])[1] : '';
  if (call.kind === 'tx' && number) from.push(mixed ? ship.callsign : shortName(ship));
  else if (call.kind === 'tx' && mixed && ship) from.push(ship.callsign);
  if (call.kind === 'rx' && (!ship || !mixed && (ship.crew.length > 1
    || ships.length > 1 && !number))) from.push(call.who);
  // Most calls name the flight. Say who it is for the others.
  else if (call.kind === 'rx' && mixed && !words.toLowerCase().includes(
    ship.callsign.replace(/-\d+$/, '').toLowerCase())) from.push(ship.callsign);
  const text = span('text', '');
  if (from.length) text.append(span('from', from.join(' ')));
  text.append(span('words', words));
  // The wingmen who checked in after it, and where.
  for (const wingman of call.answers) text.append(' ', icon('jet', wingman));
  if (call.answers.length && !mixed) text.append(` on ${call.agency}`);
  if (call.kind === 'rx') row.append(icon('jet', number));
  else if (ICONS[call.agency]) row.append(icon(call.agency));
  row.append(text);
  return row;
}

/** One aircraft of a formation: where it is and who is in it. */
function shipRow(ship) {
  const row = document.createElement('div');
  row.className = ship.online ? 'ship' : 'ship gone';
  const who = document.createElement('span');
  who.append(span('ship-name', nameOf(ship)), crewOf(ship));
  row.append(who, span('ship-figures', ship.online ? [ship.lead ? '' : ship.phase,
    `${ship.alt_ft} ft`, `${ship.distance_nm} NM`].filter(Boolean).join(' · ') : 'left'));
  if (ship.online && ship.squawk) row.lastChild.append(' · ', squawkOf(ship));
  return row;
}

/** Something the crew has to do: it is red or yellow on the page. */
const needsLook = (ship) => ship.online && (ship.waiting
  || ship.crew.some((who) => !who.on_srs || who.tuned === false));

/** A wingman who does what the lead does, or is gone: no news. */
function follows(ship, lead) {
  if (!ship.online) return true;
  if (needsLook(ship)) return false;
  if (ship.lead !== lead.callsign && (ship.phase !== lead.phase
    || ship.agency !== lead.agency)) return false;
  const north = (ship.lat - lead.lat) * 60;
  const east = (ship.lon - lead.lon) * 60 * Math.cos(lead.lat * Math.PI / 180);
  return Math.hypot(north, east) < APART_NM;
}

/** One line of EVERYONE. `size`: it stands for a flight of so many. */
function everyoneRow(ship, number, wing, title = '', size = 0) {
  const row = document.createElement('tr');
  row.className = `${ship.online ? '' : 'gone'} ${wing ? 'wing' : ''}`;
  const cell = (...parts) => {
    const td = document.createElement('td');
    td.append(...parts);
    row.append(td);
  };
  cell(number);
  cell(title || nameOf(ship), ...(size ? [span('size', `${size}-ship`)] : []), crewOf(ship));
  // A wingman does what the lead does; their own phase says nothing.
  cell(!ship.online ? 'Left' : ship.lead ? '' : ship.phase, ...(ship.online && ship.waiting
    ? [span('wait', waitOf(ship))] : []));
  cell(span(ship.agency, ship.agency ? capital(ship.agency) : '-'), squawkOf(ship));
  cell(ship.online ? `${ship.alt_ft} ft` : '',
    span('small', ship.online ? `${ship.distance_nm} NM` : ''));
  return row;
}

/** The lines of one flight; `folded`: the wingmen who follow are in the lead's. */
function flightRows(flight, number, folded) {
  const lead = flight.ships.find((ship) => ship.online && !ship.lead)
    || flight.ships.find((ship) => ship.online) || flight.ships[0];
  const wings = flight.ships.filter((ship) => ship !== lead && !follows(ship, lead));
  const size = flight.ships.filter((ship) => ship.online).length;
  if (!folded || flight.ships.length === 1) {
    return flight.ships.map((ship, k) => everyoneRow(ship, k ? '' : number, k > 0));
  }
  return [everyoneRow(lead, number, false, flight.name, size > 1 ? size : 0),
    ...wings.map((ship) => everyoneRow(ship, '', true))];
}

let foldedAt = Infinity;  // with so many aircraft they did not fit

/** Nobody can scroll in OpenKneeboard. When the page is full, a flight gets one
 * line; when that is not enough, those with nothing to do are only counted. */
function drawEveryone() {
  const { flights } = data;
  const several = flights.reduce((sum, f) => sum + f.ships.length, 0);
  const main = el('everyone');
  main.className = several > 8 ? 'many' : '';
  const table = el('rows');
  const full = () => table.getBoundingClientRect().bottom
    > main.getBoundingClientRect().bottom + 1;
  const fill = (folded) => {
    const groups = flights.map((flight, i) => ({
      flight, rows: flightRows(flight, i < data.pages ? `${i + FIRST.length + 1}` : '-', folded) }));
    table.replaceChildren(...groups.flatMap((group) => group.rows));
    return groups;
  };
  // Not back and forth with every line that comes and goes: only when some left.
  if (several < foldedAt) {
    foldedAt = Infinity;
    fill(false);
    if (!full()) return;
    foldedAt = several;
  }
  let shown = fill(true);
  const more = document.createElement('tr');
  const text = document.createElement('td');
  text.colSpan = 5;
  text.className = 'more';
  more.append(text);
  while (full() && shown.length > 1) {
    const last = shown.findLast(({ flight }) => !flight.ships.some((ship) => ship.online))
      || shown.findLast(({ flight }) => !flight.ships.some(needsLook)) || shown.at(-1);
    last.rows.forEach((row) => row.remove());
    shown = shown.filter((group) => group !== last);
    const left = flights.length - shown.length;
    text.textContent = `and ${left} more flight${left > 1 ? 's' : ''}`;
    table.append(more);
  }
}

// ---- the map: always the right zoom for what the pilot is doing ----

let map = null;
let field = null;
let traffic = null;
let zones = null;
let view = { step: '', flight: 0, zoom: 0 };

function startMap() {
  if (map || !field || !window.L) return;
  map = L.map('map', {
    zoomControl: false, zoomSnap: 0.25, fadeAnimation: false,
    zoomAnimation: false, preferCanvas: true,
  }).setView(field.center, 11);
  const base = field.basemap;
  if (base.name === 'dcs') {
    L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', {
      maxZoom: 19, attribution: '&copy; OpenStreetMap contributors' }).addTo(map);
  }
  L.tileLayer(base.url, {
    maxZoom: base.maxZoom, maxNativeZoom: base.maxNativeZoom, tms: base.tms,
    noWrap: base.name === 'dcs', attribution: base.attribution,
    errorTileUrl: 'data:image/gif;base64,R0lGODlhAQABAAD/ACwAAAAAAQABAAACADs=',
  }).addTo(map);
  if (field.overlay) L.imageOverlay(field.overlay.url, field.overlay.bounds).addTo(map);
  L.polygon(field.ctr.polygon, { color: '#58a6ff', weight: 3, fill: false }).addTo(map);
  zones = L.layerGroup().addTo(map);
  drawZones();
  for (const [name, at] of Object.entries(field.gates)) {
    L.circleMarker(at, { radius: 7, color: '#fff', weight: 3, fillColor: '#0d1117',
      fillOpacity: 1 }).addTo(map);
    label(at, name).addTo(map);
  }
  L.polyline(Object.values(field.runways), { color: '#ff9f45', weight: 6 }).addTo(map);
  traffic = L.layerGroup().addTo(map);
}

/** An empty map to draw the traffic of this moment on. */
function clearMap() {
  startMap();
  if (!map) return false;
  map.invalidateSize({ pan: false });
  traffic.clearLayers();
  return true;
}

/** A part of a circle: the centre, then the arc clockwise from start to end. */
function sector([lat, lon], start, end, radius_nm) {
  const span = end < start ? end - start + 360 : end - start;
  const points = [[lat, lon]];
  for (let i = 0; i <= 32; i++) {
    const bearing = (start + span * (i / 32)) * Math.PI / 180;
    points.push([lat + radius_nm / 60 * Math.cos(bearing),
      lon + radius_nm / 60 * Math.sin(bearing) / Math.cos(lat * Math.PI / 180)]);
  }
  return points;
}

const handoffSector = (zone) => sector(zone.center,
  zone.outward_bearing_deg - zone.angle_deg / 2,
  zone.outward_bearing_deg + zone.angle_deg / 2, zone.radius_nm);

/** Where the bot checks something, in the colours of the map view. */
function drawZones() {
  zones.clearLayers();
  const { checks } = field;
  const style = (color, weight, dashArray, fillOpacity) => (
    { color, weight, dashArray, fillColor: color, fillOpacity });
  const area = (points, ...look) => L.polygon(points, style(...look)).addTo(zones);
  const circle = (zone, ...look) => L.circle(zone.center,
    { radius: zone.radius_nm * 1852, ...style(...look) }).addTo(zones);

  const climb = checks.departure_climb_fallback;
  if (climb) circle(climb, '#d29922', 2, '8 5', 0.03);
  for (const zone of checks.arrival_handoff_zones || []) {
    area(handoffSector(zone), '#3fb950', 2, '6 4', 0.1);
  }
  for (const gate of checks.gate_arcs || []) {
    const arc = sector(gate.center, gate.start_deg, gate.end_deg, gate.radius_nm);
    L.polyline(arc.slice(1), { color: '#3fb950', weight: 3, dashArray: '6 4' }).addTo(zones);
  }
  const { final } = checks;
  if (final) {
    area(sector(final.center, final.start_deg, final.end_deg, final.radius_nm),
      '#58a6ff', 2, '6 4', 0.1);
  }
  for (const zone of checks.pattern || []) {
    area(sector(zone.center, zone.start_deg, zone.end_deg, zone.radius_nm),
      zone.side === 'right' ? '#39d2c0' : '#e3b341', 2, '5 3', 0.12);
  }
  if (checks.runway) area(checks.runway.corners, '#f85149', 2, '4 4', 0.08);
  for (const zone of checks.exits || []) circle(zone, '#f85149', 2, '3 3', 0.04);
  for (const zone of checks.holding || []) circle(zone, '#58a6ff', 3, '4 4', 0.08);
  for (const zone of checks.lineup || []) area(zone.corners, '#a371f7', 3, '2 3', 0.25);
  // After a change of runway they are drawn again, over what was there.
  zones.getLayers().reverse().forEach((layer) => layer.bringToBack());
}

function label(at, text, down = 0, left = false) {
  const name = document.createElement('span');
  name.className = left ? 'name left' : 'name';
  name.textContent = text;
  return L.marker(at, { icon: L.divIcon({ className: '', html: name, iconAnchor: [left ? 13 : -13, 12 - down] }) });
}

function plane(p, watched, color = watched ? '#ffd23f' : '#ffffff') {
  const size = watched ? 38 : 26;
  const html = `<svg width="${size}" height="${size}" viewBox="0 0 20 20"
    style="transform:rotate(${Number(p.heading)}deg)"><path d="M10 1 L16 18 L10 14 L4 18 Z"
    fill="${color}" stroke="#000" stroke-width="1.5"/></svg>`;
  return L.marker([p.lat, p.lon], {
    icon: L.divIcon({ className: '', html, iconSize: [size, size] }) });
}

/** Everybody on the map; `ours` in yellow with their trail. `unnamed` has no name. */
function drawTraffic(ours, unnamed = null, ai = data.ai) {
  const names = [];
  for (const unit of ai) {
    plane(unit, false).setOpacity(0.55).addTo(traffic);
  }
  for (const flight of data.flights) {
    for (const ship of flight.ships) {
      if (ours(ship) && ship.trail.length > 1) {
        L.polyline(ship.trail, { color: '#ffd23f', weight: ship.lead ? 2 : 4,
          opacity: 0.8 }).addTo(traffic);
      }
      if (!ship.online) continue;
      plane(ship, ours(ship)).addTo(traffic);
      // One name for those who are close, or the names cover each other. The
      // first of them has it.
      const close = (s) => s.online && Math.abs(s.lat - ship.lat)
        + Math.abs(s.lon - ship.lon) < 0.03;
      if (flight.ships.find(close) !== ship || ship === unnamed) continue;
      const together = flight.ships.filter(close).length > 1;
      names.push({ at: [ship.lat, ship.lon], text: together ? flight.name : nameOf(ship) });
    }
  }
  return names;
}

/** The names, once the zoom is known: one under the other where they would
 * cover each other. */
function drawNames(names) {
  const taken = [];
  for (const { at, text } of names) {
    const { x, y } = map.latLngToContainerPoint(at);
    // Near the right edge the name goes on the other side.
    const width = 20 + text.length * 11;
    const left = x + width > map.getSize().x;
    const from = left ? x - width : x;
    let down = 0;
    while (taken.some((t) => t.from < from + width && from < t.from + t.width
      && Math.abs(t.y - y - down) < 21)) down += 21;
    taken.push({ from, width, y: y + down });
    label(at, text, down, left).addTo(traffic);
  }
}

/** The part of the world of one agency. It stays still, so you learn it; only
 * AWACS follows its flights. */
function drawAgencyMap(agency) {
  if (!clearMap()) return;
  const online = data.flights.flatMap((flight) => flight.ships.filter((ship) => ship.online));
  // AWACS has its own way to show the others.
  const names = drawTraffic((ship) => ship.agency === agency, null,
    agency === 'stingray' ? data.ai.filter((unit) => !unit.hostile) : data.ai);
  const runways = Object.values(field.runways);
  let area;
  if (agency === 'ground') {
    area = L.latLngBounds([...runways, ...Object.values(field.parking_areas)]).pad(0.08);
  } else if (agency === 'tower') {
    area = L.latLngBounds(field.ctr.polygon).pad(0.03);
  } else if (agency === 'control') {
    area = L.latLngBounds(field.checks.arrival_handoff_zones?.length
      ? field.checks.arrival_handoff_zones.flatMap(handoffSector)
      : Object.values(field.gates)).pad(0.03);
  } else {
    if (data.bullseye) bullseye(data.bullseye).addTo(traffic);
    const theirs = online.filter((ship) => ship.agency === agency);
    for (const ship of theirs) drawTasks(ship, names);
    for (const tanker of data.picture.tankers) {
      names.push({ at: [tanker.lat, tanker.lon], text: tanker.name });
    }
    // Always the field and the bullseye, and as much more as the flights need.
    area = L.latLngBounds([...runways, ...(data.bullseye ? [data.bullseye] : []),
      ...(theirs.length ? theirs : online).flatMap(
      (ship) => [[ship.lat, ship.lon],
        ...ship.tasks.filter((task) => task.open).map((task) => task.at)])]).pad(0.15);
  }
  // The size of the map follows the text around it.
  const zoom = Math.max(6, Math.min(agency === 'stingray' ? 10 : 15, map.getBoundsZoom(area)));
  const kept = view.step === agency && Math.abs(zoom - view.zoom) < 0.5
    && (agency !== 'stingray' || map.getBounds().contains(area));
  if (!kept) view = { step: agency, flight: 0, zoom };
  if (!kept || agency !== 'stingray') {
    map.setView(area.getCenter(), Math.min(zoom, view.zoom), { animate: false });
  }
  if (agency === 'stingray') drawHostiles(names);
  drawNames(names);
}

/** The hostile groups. One outside the map is on its edge, faint, on that side. */
function drawHostiles(names) {
  const size = map.getSize();
  for (const group of data.picture.hostile) {
    const real = map.latLngToContainerPoint([group.lat, group.lon]);
    const seen = L.point(Math.max(24, Math.min(size.x - 24, real.x)),
      Math.max(24, Math.min(size.y - 40, real.y)));
    const at = map.containerPointToLatLng(seen);
    const away = !seen.equals(real);
    plane({ lat: at.lat, lon: at.lng, heading: group.heading }, true, '#ff5f52')
      .setOpacity(away ? 0.6 : 1).addTo(traffic);
    names.push({ at, text: `${group.place} · A${group.angels}`
      + `${group.size > 1 ? ` · ×${group.size}` : ''}` });
  }
}

/** What Stingray knows of this flight: a ring when there is radar contact, dashed
 * when not yet, and the training tasks: the open one with a line to it. */
function drawTasks(ship, names) {
  L.circleMarker([ship.lat, ship.lon], { radius: 25, weight: 3, fill: false,
    color: ship.contact ? '#5fd47a' : '#ffb347',
    dashArray: ship.contact ? null : '5 6' }).addTo(traffic);
  for (const task of ship.tasks) {
    if (!task.open && !task.completed) continue;
    const color = task.open ? '#8a3ffc' : '#2f9e44';
    L.circle(task.at, { radius: task.radius_nm * 1852, color, weight: 3,
      dashArray: task.open ? null : '4 4', fillOpacity: 0.15 }).addTo(traffic);
    if (task.open) {
      L.polyline([[ship.lat, ship.lon], task.at], { color, weight: 3, dashArray: '8 6' }).addTo(traffic);
    }
    names.push({ at: task.at, text: task.open ? task.text : `${task.text} ✓` });
  }
}

function bullseye(at) {
  return L.layerGroup([5, 11, 17].map((radius) => L.circleMarker(at,
    { radius, color: '#1f6feb', weight: 3, fill: false })).concat(label(at, 'Bullseye')));
}

function drawMap(flight, lead) {
  if (!clearMap()) return;
  // The zone where Control hands this arrival over to Tower stands out.
  const gateName = lead.phase === 'Inbound' ? lead.entry_gate.replace(/^Entry /, '') : '';
  const handoff = (field.checks.arrival_handoff_zones || [])
    .find((zone) => zone.gate === gateName);
  if (handoff) {
    L.polygon(handoffSector(handoff), { color: '#3fb950', weight: 4, dashArray: '8 4',
      fillOpacity: 0.2 }).addTo(traffic);
  }
  const names = drawTraffic((ship) => flight.ships.includes(ship),
    flight.ships.length === 1 ? lead : null);
  const flying = flight.ships.filter((ship) => ship.online);
  if (!flying.length) return drawNames(names);

  // The flight stays in the middle and the map moves under it.
  const at = L.latLng(lead.lat, lead.lon);
  const step = stepOf(flight, flying, lead);
  const ships = flying.map((ship) => [ship.lat, ship.lon]);
  const zoom = {
    taxi: () => zoomAround(at, ships, 13.5, 15),
    circuit: () => 11.75,
    free: () => zoomAround(at, [...ships, ...Object.values(field.runways)], 9, 11.5),
  }[step]();
  // Not a new zoom for every mile.
  if (view.flight !== flight.id || view.step !== step
      || Math.abs(zoom - view.zoom) >= 0.5) view = { step, flight: flight.id, zoom };
  map.setView(at, view.zoom, { animate: false });
  drawNames(names);
}

/** The closest zoom, within limits, that shows `points` with `at` in the middle. */
function zoomAround(at, points, least, most) {
  const up = Math.max(...points.map(([lat]) => Math.abs(lat - at.lat)));
  const aside = Math.max(...points.map(([, lon]) => Math.abs(lon - at.lng)));
  const area = L.latLngBounds([at.lat - up, at.lng - aside], [at.lat + up, at.lng + aside]);
  return Math.max(least, Math.min(most, map.getBoundsZoom(area, false, L.point(60, 60))));
}

/** Runway, break, downwind and final. */
const circuitArea = () => {
  const area = L.latLngBounds(Object.values(field.runways));
  const [south, west, north, east] = [area.getSouth(), area.getWest(),
    area.getNorth(), area.getEast()];
  return L.latLngBounds([south - 0.05, west - 0.08], [north + 0.05, east + 0.08]);
};

/** How close to look, by the speed of the lead. The limits have some slack, so
 * the map does not jump to and fro. Slow but far away is free flight too. */
function stepOf(flight, flying, lead) {
  const now = view.flight === flight.id ? view.step : '';
  if (flying.every((ship) => ship.on_ground)
      && lead.speed_kt < (now === 'taxi' ? 60 : 40)) return 'taxi';
  if (flying.every((ship) => circuitArea().contains([ship.lat, ship.lon]))
      && lead.speed_kt < (now === 'circuit' ? 380 : 320)) return 'circuit';
  return 'free';
}

// ---- data ----

async function poll() {
  try {
    const signal = AbortSignal.timeout(5000);
    if (!field) {
      field = await (await fetch('api/debug/airfield', { signal })).json();
    }
    const answer = await fetch('api/debug', { cache: 'no-store', signal });
    if (answer.status === 403) {
      // By way of the public viewer: only for who is on SRS.
      refused = (await answer.json()).error;
      throw new Error(refused);
    }
    refused = answer.status === 401 ? 'Your login has ended. Reload to log in.' : '';
    if (!answer.ok) throw new Error(`HTTP ${answer.status}`);
    const next = await answer.json();
    // The bot was restarted on another airfield: a new map is needed.
    if (next.airfield !== field.name) return location.reload();
    if (next.runway !== field.active_runway) {
      // Final and line-up belong to the runway in use.
      field = await (await fetch('api/debug/airfield', { signal })).json();
      if (zones) drawZones();
    }
    data = next;
    receivedAt = Date.now();
    problem = '';
    await updatePages();
  } catch (error) {
    if (!receivedAt) problem = `No answer from the bot: ${error.message}`;
  }
  try { draw(); } catch (error) { problem = `Page error: ${error.message}`; drawAlarm(); }
  setTimeout(poll, POLL_MS);
}

// ---- turning pages ----

function turnTo(id) {
  page = id;
  draw();
}

/** With `?loop`: which way did they turn, seen on the three pages? */
function turned(to) {
  const step = [0, 1, -1][(to - slot + 3) % 3];
  slot = to;
  const at = Math.max(0, declared.indexOf(page));
  turnTo(declared[(at + step + declared.length) % declared.length]);
}

/** Flights that came or left. OpenKneeboard is told on page 1 only. */
async function updatePages() {
  const wanted = wantedPages();
  if (wanted.join() === declared.join()) return;
  if (looping) {
    declared = wanted;
    if (!wanted.includes(page)) page = EVERYONE;
    return;
  }
  if (!okb || page !== EVERYONE) return;
  await okb.SetPages(wanted.map(okbPage));
  declared = wanted;
}

async function startPages() {
  const flight = query.get('flight');
  const name = flight === 'all' ? 'everyone' : query.get('page');
  if (flight && flight !== 'all') {
    page = AUTO;
    fixedFlight = Math.max(0, Number.parseInt(flight, 10) || 0);
    return;
  }
  if (name) {
    page = { everyone: EVERYONE, auto: AUTO, awacs: -5 }[name]
      ?? Number(Object.keys(AGENCIES).find((id) => AGENCIES[id] === name) ?? EVERYONE);
    return;
  }
  const api = window.OpenKneeboard;
  if (!api) return location.replace(`debug/test${location.search}`);
  try {
    api.addEventListener('pageChanged', (event) => {
      const { id } = event.detail.page.extraData;
      if (looping) turned(id);
      else turnTo(id);
    });
    await api.EnableExperimentalFeatures([
      { name: 'PageBasedContent', version: 2024073001 }]);
    const known = await api.GetPages();
    if (looping) {
      // After a reload of the page the three are there already.
      if (!known.havePages) await api.SetPages(RING.map(okbPage));
    } else {
      // Another view of this same tab changed the list.
      api.addEventListener('pagesChanged', (event) => {
        declared = event.detail.pages.map((p) => p.extraData.id);
      });
      if (known.havePages) declared = known.pages.map((p) => p.extraData.id);
      else await api.SetPages(declared.map(okbPage));
    }
    okb = api;
  } catch (error) {
    console.error('OpenKneeboard pages are not available:', error);
  }
}

startPages();
poll();
