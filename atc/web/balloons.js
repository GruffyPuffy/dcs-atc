// What is said on the radio, as in a comic: a round balloon at the pilot who
// talks, and a square box with a jagged tail (a voice on the radio) for ATC, at
// the aircraft it talks to. So a dialogue is read in one place.
//
// playback.js says what time it is. Everything here follows from that moment, so
// it looks the same if one plays, steps or drags to it.

const TALK_KINDS = { rx: 'pilot', tx: 'atc', coach: 'coach', debug: 'mark' };
const TALK_MAX = 6;
const balloons = new Map();  // call -> its balloon on the map
let talkLayer = null;

// The calls one can step through: those in the radio log, without the notes.
const isTalk = (c) => c.ts && TALK_KINDS[c.kind]
  && c.ts >= session.session.start && c.ts <= session.session.end;
const talkInLog = () => callsInLog().filter(isTalk);

// Each call has a number in its session, whatever is hidden: "look at #62".
const talkNumbers = new Map();
function numberTalk() {
  talkNumbers.clear();
  session.chatter.filter(isTalk).forEach((call, i) => talkNumbers.set(call, i + 1));
}

// What is worth a look afterwards: somebody was not understood, ATC corrected a
// pilot, somebody went around, or somebody said "DEBUG" and why.
const ISSUES = { again: 'Say again', wrong: 'Corrected', around: 'Go-around' };
function issueOf(call) {
  const text = call.understood || call.text;
  if (call.kind === 'debug') return 'mark';
  if (/\bgo(ing)?[ -]around\b/i.test(text)) return 'around';
  if (/\bsay\b.*\bagain\b|could not decode/i.test(text)) return 'again';
  if (call.kind === 'tx' && /\bnegative\b(?!.*\bon radar\b)|altitude immediately/i.test(text)) return 'wrong';
  return '';
}

// Time to read it, in seconds.
const TALK_LONGEST_S = 30;
const readingTime = (call) => Math.max(Math.min(12, Math.max(4,
  2.5 + (call.understood || call.text).length * 0.07)), Math.min(TALK_LONGEST_S,
  call.sound ? secondsOf(call) + 1 : 0));  // while one hears it

// Whose call it is, or who ATC talks to. Who flew twice is "Adder 1-1 (2)", and
// has a flight of their own.
function planeOf(call) {
  const base = (plane) => plane.callsign.replace(/ \(\d+\)$/, '');
  const same = playback.planes.filter((plane) => base(plane) === call.callsign);
  const flight = session.session.flights.find((f) => f.player && f.player === call.who);
  return same.find((plane) => call.flights.includes(plane.flight)) || same[0]
    || playback.planes.find((plane) => flight && plane.flight === flight.name) || null;
}

// Where it is said. Somebody who is not on radar was last, or will first be, at
// the end of the path. A call to nobody known comes from the tower.
function talkPlace(call) {
  if (call.kind === 'debug' && call.lat != null) return L.latLng(call.lat, call.lon);
  const plane = planeOf(call);
  return plane ? plane.marker.getLatLng() : L.latLng(session.airfield.tower_pos);
}

// The newest call of each speaker that has not been up long enough. ATC speaks to
// each aircraft on its own.
function talkNow(t) {
  const calls = talkInLog();
  const said = countUntil(calls, t, (call) => call.ts);
  const found = new Map();
  for (let i = said - 1; i >= 0 && found.size < TALK_MAX; i--) {
    const call = calls[i];
    if (t - call.ts > TALK_LONGEST_S * playback.stretch) break;
    const speaker = `${TALK_KINDS[call.kind]} ${call.callsign || call.who}`;
    if (!found.has(speaker)) found.set(speaker, call);
  }
  return [...found.values()]
    .filter((call) => t - call.ts <= readingTime(call) * playback.stretch)
    .reverse();
}

function makeBalloon(call) {
  const kind = TALK_KINDS[call.kind];
  const color = kind === 'pilot' ? '#111'
    : kind === 'coach' ? '#8250df' : kind === 'mark' ? '#bc4c00' : BALLOON_COLORS[call.controller] || '#444';
  const el = document.createElement('div');
  el.className = `balloon ${kind}`;
  el.style.setProperty('--c', color);
  el.innerHTML = '<div class="pop"><svg><path class="shade"/><path class="shape"/></svg>'
    + '<div class="say"><header><b></b><span></span><i></i></header><p></p></div></div>';
  const [who, more] = kind === 'pilot' ? [call.callsign || call.who,
                                          call.callsign ? call.who : '']
    : kind === 'coach' ? ['Coach', '']
    : kind === 'mark' ? ['Debug', call.callsign]
      : [call.controller || 'ATC', call.callsign ? `to ${call.callsign}` : ''];
  el.querySelector('b').textContent = who;
  el.querySelector('span').textContent = more;
  el.querySelector('i').textContent = `#${talkNumbers.get(call)}`;
  if (call.sound) el.querySelector('header').append(hearButton(call));
  el.querySelector('p').textContent = call.understood || call.text;
  const issue = issueOf(call);
  if (ISSUES[issue]) {
    const tag = document.createElement('em');
    tag.dataset.issue = issue;
    tag.textContent = ISSUES[issue];
    el.querySelector('.say').append(tag);
  }
  talkLayer.append(el);
  const say = el.querySelector('.say');
  return { el, call, kind, pop: el.firstElementChild, paths: el.querySelectorAll('path'),
           w: say.offsetWidth, h: say.offsetHeight, slot: null, dx: null, dy: null };
}

const BALLOON_COLORS = {
  ground: '#9a6700', tower: '#1a7f37', control: '#0969da', stingray: '#8250df',
  atis: '#6e40c9',
};

// The places a balloon can have at its aircraft, the best first: pilots above and
// ATC below it, near before far. The other side only when there is no room.
function slotsFor(balloon) {
  const up = balloon.kind === 'pilot' ? [true, false] : [false, true];
  const slots = [];
  for (const above of up) {
    for (const gap of [40, 110, 190, 270]) {
      for (const side of ['right', 'left', 'middle']) slots.push({ gap, above, side });
    }
  }
  return slots;
}

function slotBox({ gap, above, side }, { w, h }, at) {
  return { x: { right: at.x - 28, left: at.x - w + 4, middle: at.x - w / 2 }[side],
           y: above ? at.y - gap - h : at.y + gap, w, h };
}

// The room its tail takes, from the box to the aircraft.
function tailBox({ x, y, w, h }, at) {
  const foot = Math.min(x + w - 24, Math.max(x + 24, at.x));
  const [top, bottom] = y > at.y ? [at.y, y] : [y + h, at.y];
  return { x: Math.min(foot, at.x) - 4, y: top,
           w: Math.abs(foot - at.x) + 8, h: Math.max(0, bottom - top) };
}

const overlaps = (a, b) => a.x < b.x + b.w + 6 && b.x < a.x + a.w + 6
  && a.y < b.y + b.h + 6 && b.y < a.y + a.h + 6;

const shared = (a, b) =>
  Math.max(0, Math.min(a.x + a.w, b.x + b.w) - Math.max(a.x, b.x))
  * Math.max(0, Math.min(a.y + a.h, b.y + b.h) - Math.max(a.y, b.y));

function drawTalk() {
  const t = playback.now;
  const show = t !== null && playback.talk ? talkNow(t) : [];
  for (const [call, balloon] of balloons) {
    if (!show.includes(call)) { balloon.el.remove(); balloons.delete(call); }
  }
  const speaking = show.at(-1);
  const plane = speaking && speaking.kind === 'rx' ? planeOf(speaking) : null;
  for (const other of playback.planes) {
    other.arrow.classList.toggle('talks', other === plane);
  }
  if (!show.length) { if (talkLayer) drawRadioLine(null); return; }
  if (!talkLayer) {
    talkLayer = document.createElement('div');
    talkLayer.id = 'talk';
    talkLayer.innerHTML = '<svg id="radio"><path class="casing"/><path class="wave"/></svg>'
      + '<div id="station"></div>';
    map.getContainer().append(talkLayer);
  }
  const size = map.getSize();
  // Keep clear of the aircraft with their labels, and of the zoom buttons.
  const taken = [{ x: 0, y: 0, w: 50, h: 80 }];
  for (const other of playback.planes) {
    if (!other.shown) continue;
    const p = map.latLngToContainerPoint(other.marker.getLatLng());
    taken.push({ x: p.x - 12, y: p.y - 12, w: 24, h: 24 },
               { x: p.x + 14, y: p.y - 12 + (other.labelDrop || 0),
                 w: other.label.offsetWidth, h: other.label.offsetHeight });
  }
  const said = [];  // the balloons: no tail may cross them
  const sign = drawRadioLine(speaking);
  if (sign) taken.push(sign);
  if (awacs) {
    const p = map.latLngToContainerPoint(awacs.getLatLng());
    taken.push({ x: p.x - 22, y: p.y - 22, w: 44, h: 58 });
  }
  const inMap = (box) => ({ ...box,
    x: Math.max(6, Math.min(size.x - box.w - 6, box.x)),
    y: Math.max(6, Math.min(size.y - box.h - 6, box.y)) });
  // In a crowd nothing is free: then rather over a label than over a balloon.
  const covers = (slot, balloon, at) => {
    const box = inMap(slotBox(slot, balloon, at));
    return taken.reduce((sum, other) => sum + shared(box, other), 0)
      + said.reduce((sum, other) => sum + 5 * shared(box, other)
        + shared(tailBox(box, at), other), 0);
  };
  const free = (box, at) => box.x >= 6 && box.y >= 6 && box.x + box.w <= size.x - 6
    && box.y + box.h <= size.y - 6 && !taken.some((other) => overlaps(box, other))
    && !said.some((other) => overlaps(tailBox(box, at), other));
  // The oldest first: it stays where it is, and the new one finds a place.
  for (const call of show) {
    if (!balloons.has(call)) balloons.set(call, makeBalloon(call));
    const balloon = balloons.get(call);
    const p = map.latLngToContainerPoint(talkPlace(call));
    // Outside the map: at its edge, on that side.
    const at = { x: Math.min(size.x - 16, Math.max(16, p.x)),
                 y: Math.min(size.y - 16, Math.max(16, p.y)) };
    if (!balloon.slot || !free(slotBox(balloon.slot, balloon, at), at)) {
      const slots = slotsFor(balloon);
      balloon.slot = slots.find((slot) => free(slotBox(slot, balloon, at), at))
        || slots.reduce((best, slot) => {
          const cost = covers(slot, balloon, at);
          return cost < best.cost ? { slot, cost } : best;
        }, { cost: Infinity }).slot;
    }
    const box = inMap(slotBox(balloon.slot, balloon, at));
    taken.push(box, tailBox(box, at));
    said.push(box);
    // It glides to a new place while playing.
    const glide = (playback.playing || trip) && balloon.dx !== null ? 0.15 : 1;
    balloon.dx += (box.x - at.x - balloon.dx) * glide;
    balloon.dy += (box.y - at.y - balloon.dy) * glide;
    placeBalloon(balloon, at);
    const left = readingTime(call) * playback.stretch - (t - call.ts);
    balloon.el.style.opacity = (call === speaking ? 1 : 0.85)
      * Math.min(1, Math.max(0, left / playback.stretch));
    balloon.el.classList.toggle('speaking', call === speaking);
  }
}

// Ground, Tower and Control sit at the airport. While one of them talks, or is
// called, a radio line runs from there to the aircraft, or back. Not when the two
// are close on the screen, as in taxi: that is only clutter. Stingray talks from
// the AWACS.
const RADIO_MIN_PX = 110;

function stationOf(agency) {
  if (agency === 'stingray') return awacs && awacs.getLatLng();
  return ['ground', 'tower', 'control'].includes(agency)
    ? L.latLng(session.airfield.tower_pos) : null;
}

// Stingray is not in the mission, so its aircraft is made up: it stays where
// nobody flies in this session. Of the spots with room enough the one nearest to
// the middle of the map, so that it is in the picture; else the emptiest one.
const AWACS_ROOM_PX = 130;
let awacs = null;

function placeAwacs() {
  awacs?.remove();
  awacs = null;
  if (!session.chatter.some((c) => isTalk(c) && c.controller === 'stingray')) return;
  const used = [session.airfield.tower_pos, session.airfield.bullseye,
                ...session.aircraft.flatMap((ac) => ac.path.filter((_, i) => i % 10 === 0)),
                ...Object.values(session.stingray_training_tasks || {}).flat()
                  .map((task) => [task.target_lat, task.target_lon])]
    .filter((p) => p && Number.isFinite(p[0]) && Number.isFinite(p[1]))
    .map((p) => map.latLngToContainerPoint([p[0], p[1]]));
  const size = map.getSize();
  const middle = size.divideBy(2);
  let best = null, value = -Infinity;
  for (let i = 0; i <= 16; i++) {
    for (let j = 0; j <= 10; j++) {
      const spot = L.point(80 + (size.x - 160) * i / 16, 70 + (size.y - 140) * j / 10);
      const nearest = Math.min(...used.map((p) => p.distanceTo(spot)));
      const worth = nearest < AWACS_ROOM_PX ? nearest
        : 1e6 - spot.distanceTo(middle);
      if (worth > value) { value = worth; best = spot; }
    }
  }
  awacs = L.marker(map.containerPointToLatLng(best), {
    icon: L.divIcon({ className: 'awacs', iconSize: [44, 44], iconAnchor: [22, 22],
      // From above: body, wings, tail, and the radar dish on its back.
      html: '<svg viewBox="-22 -22 44 44" width="44" height="44">'
        + '<path d="M0,-20 Q2.5,-18 2.5,-12 L2.5,-6 L20,5 L20,8 L2.5,3 L2,13 L8,17 L8,19 '
        + 'L0,17.5 L-8,19 L-8,17 L-2,13 L-2.5,3 L-20,8 L-20,5 L-2.5,-6 L-2.5,-12 Q-2.5,-18 0,-20 Z"/>'
        + '<g><circle cy="5" r="6.5"/><path d="M-6,5 H6"/></g></svg><div>AWACS</div>' }),
    keyboard: false,
  }).bindTooltip('Stingray. Not a real position: it is placed where nobody flew.')
    .addTo(map);
}

// `from`, or the first point of the way to `to` that is on the map.
function edgePoint(from, to) {
  const size = map.getSize();
  let part = 0;
  for (const [a, b, low, high] of [[from.x, to.x, 50, size.x - 50],
                                   [from.y, to.y, 20, size.y - 20]]) {
    if (a < low && b > low) part = Math.max(part, (low - a) / (b - a));
    if (a > high && b < high) part = Math.max(part, (high - a) / (b - a));
  }
  return part ? from.add(to.subtract(from).multiplyBy(part)) : from;
}

function drawRadioLine(call) {
  const sign = document.getElementById('station');
  const lines = document.querySelectorAll('#radio path');
  const plane = call && planeOf(call);
  const station = plane && stationOf(call.controller);
  awacs?.getElement()?.classList.toggle('talks',
    Boolean(station) && call.controller === 'stingray');
  const from = station && map.latLngToContainerPoint(station);
  const to = station && map.latLngToContainerPoint(plane.marker.getLatLng());
  const far = station ? from.distanceTo(to) : 0;
  const on = far > RADIO_MIN_PX;
  sign.hidden = !on;
  document.getElementById('radio').style.display = on ? '' : 'none';
  if (!on) return null;
  const end = to.subtract(to.subtract(from).multiplyBy(18 / far));
  const start = call.controller !== 'stingray' ? from  // clear of the AWACS
    : from.add(to.subtract(from).multiplyBy(26 / far));
  const [a, b] = call.kind === 'rx' ? [end, start] : [start, end];
  for (const line of lines) line.setAttribute('d', `M${a.x},${a.y} L${b.x},${b.y}`);
  talkLayer.style.setProperty('--radio', BALLOON_COLORS[call.controller]);
  if (sign.textContent !== call.controller) sign.textContent = call.controller;
  // The name is at the station, or where the line comes into the map.
  const inside = edgePoint(from, to);
  const lift = inside !== from ? 9 : call.controller === 'stingray' ? 44 : 30;
  const box = { x: inside.x - sign.offsetWidth / 2, y: Math.max(4, inside.y - lift),
                w: sign.offsetWidth, h: sign.offsetHeight };
  sign.style.transform = `translate(${box.x}px, ${box.y}px)`;
  return box;
}

function placeBalloon(balloon, at) {
  balloon.el.style.transform =
    `translate(${at.x + balloon.dx}px, ${at.y + balloon.dy}px)`;
  // From here on in the balloon's own measures: the aircraft is at (x, y).
  const x = -balloon.dx, y = -balloon.dy;
  balloon.pop.style.transformOrigin = `${x}px ${y}px`;
  const outline = balloonOutline(balloon, x, y);
  for (const path of balloon.paths) path.setAttribute('d', outline);
}

// Box and tail in one line, so that the tail opens into the balloon.
function balloonOutline({ w, h, kind }, x, y) {
  const r = kind === 'pilot' ? 16 : 3;
  const foot = Math.min(w - r - 12, Math.max(r + 12, x));
  const tail = (edge, way) => {  // way: 1 is from left to right
    const gap = Math.abs(y - edge);
    if ((edge ? y < h : y > 0) || gap < 18) return '';
    const from = foot - 8 * way, to = foot + 8 * way;
    const part = (gap - 14) / gap;  // stop just before the aircraft
    const tipX = foot + (x - foot) * part, tipY = edge + (y - edge) * part;
    const midX = (foot + tipX) / 2, midY = (edge + tipY) / 2;
    if (kind === 'pilot') {
      return `L${from},${edge} Q${from},${midY} ${tipX},${tipY} Q${to},${midY} ${to},${edge} `;
    }
    const step = Math.sign(y - edge) * 3;
    return `L${from},${edge} L${midX - 7 * way},${midY + step} L${midX - way},${midY - step} `
      + `L${tipX},${tipY} L${midX + 7 * way},${midY - step} L${midX + way},${midY + step} `
      + `L${to},${edge} `;
  };
  return `M${r},0 ${tail(0, 1)}L${w - r},0 Q${w},0 ${w},${r} L${w},${h - r} `
    + `Q${w},${h} ${w - r},${h} ${tail(h, -1)}L${r},${h} Q0,${h} 0,${h - r} `
    + `L0,${r} Q0,0 ${r},0 Z`;
}

// ---- From call to call ----

// The next call (1), or the one before (-1). In the middle of a call, "before"
// is that call from its start.
//
// On the way to the next one everybody flies there, at x10 or faster: nobody
// waits for more than two seconds. Next once more, or a key held down, and one
// is there at once.
const STEP_SPEED = 10;
const STEP_MS = [300, 2000];
let trip = null;  // { from, to, began, ms } on the way to the next call

function stepTalk(way, atOnce = false, issues = false) {
  const under = trip;
  setPlaying(false);  // this ends the trip too
  playback.stretch = 3;  // no hurry: the calls before it stay longer
  if (under && way > 0) { goTo(under.to); syncSound(); return; }
  const calls = talkInLog().filter((c) => !issues || issueOf(c));
  const t = playback.now ?? -Infinity;
  const call = way > 0 ? calls.find((c) => c.ts > t)
    : calls.findLast((c) => c.ts < t);
  if (!call) return;
  if (way > 0 && playback.animate && !atOnce) {
    if (playback.now === null) goTo(session.session.start);
    const from = playback.now;
    const ms = Math.min(STEP_MS[1], Math.max(STEP_MS[0],
      (call.ts - from) / STEP_SPEED * 1000));
    trip = { from, to: call.ts, began: performance.now(), ms };
    requestAnimationFrame(travel);
  } else {
    goTo(call.ts);
    if (!atOnce) syncSound();  // a held key rushes through
  }
  bringIntoView(call);
}

function travel(at) {
  if (!trip) return;
  const { from, to, began, ms } = trip;
  const part = Math.min(1, Math.max(0, (at - began) / ms));
  if (part === 1) { trip = null; goTo(to); syncSound(); return; }
  goTo(from + (to - from) * part * part * (3 - 2 * part));  // starts and ends softly
  requestAnimationFrame(travel);
}

// The place on the map where the call is made, also when it is still to come.
function bringIntoView(call) {
  const plane = call.kind !== 'debug' && planeOf(call);
  const at = plane && placeAt(plane.points, call.ts);
  const place = at ? L.latLng(at.lat, at.lon) : talkPlace(call);
  if (playback.tracked || map.getBounds().pad(-0.12).contains(place)) return;
  // There is more room when the aircraft is in the middle: choose again.
  map.once('moveend', () => {
    for (const balloon of balloons.values()) balloon.slot = null;
    drawTalk();
  });
  map.panTo(place);
}

function countTalk() {
  const calls = talkInLog();
  const said = playback.now === null ? 0
    : countUntil(calls, playback.now, (call) => call.ts);
  document.getElementById('play-count').textContent =
    `${said ? `#${talkNumbers.get(calls[said - 1])}` : '–'} / ${talkNumbers.size}`;
  document.getElementById('play-back').disabled =
    !calls.length || playback.now === null || playback.now <= calls[0].ts;
  document.getElementById('play-next').disabled = said >= calls.length;
  const issues = calls.filter(issueOf);
  const passed = playback.now === null ? 0
    : countUntil(issues, playback.now, (call) => call.ts);
  const button = document.getElementById('play-issue');
  button.textContent = `⚠ Issues ${passed ? `${passed} / ` : ''}${issues.length}`;
  button.disabled = passed >= issues.length;
}
