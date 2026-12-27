// The time bar of the viewer: play a saved session, or drag to any moment.
//
// viewer.js draws the whole session, as before. Playback lies on top of it: the
// paths fade, and only what had happened by then is drawn in full. For each
// step only the aircraft and the end of their paths change, nothing is redrawn.

const SPEEDS = [1, 2, 3, 5, 10];
const JUMP_S = 10;       // the arrow keys
const RADAR_GAP_S = 30;  // a longer pause between two points: not on radar

const playback = {
  now: null,        // the moment shown (epoch seconds), or null: everything
  playing: false,
  speed: 1,
  animate: !window.matchMedia?.('(prefers-reduced-motion: reduce)').matches,
  talk: true,       // the balloons of balloons.js
  stretch: 1,       // they stay this much longer: at x10 the time flies
  planes: [],
  calls: 0,         // how many calls of the aircraft had been made
  followed: null,   // the flight pointed at in the list
  tracked: null,    // the flight the map stays with
  skip: false,      // play fast through the silence
  sound: true,      // the voices, see sound.js
};

// How many of `items` (in the order of time) had happened at `t`.
function countUntil(items, t, time) {
  let low = 0, high = items.length;
  while (low < high) {
    const mid = (low + high) >> 1;
    if (time(items[mid]) <= t) low = mid + 1; else high = mid;
  }
  return low;
}

const pointTime = (p) => p[4];

// Where an aircraft was at `t`: between two radar points, on a straight line.
// null before the first point, after the last one, and in a gap.
function placeAt(points, t) {
  const n = countUntil(points, t, pointTime);
  if (!n) return null;
  const a = points[n - 1], b = points[n];
  if (!b && t - a[4] > 3) return null;
  if (!b) return placeBetween(a, a, 0);
  if (b[4] - a[4] > RADAR_GAP_S) return null;
  // A jump is a new start on another place, not a flight there.
  return placeBetween(a, b, nmBetween(a, b) > PATH_JUMP_NM ? 0
    : (t - a[4]) / (b[4] - a[4]));
}

function placeBetween(a, b, part) {
  const between = (i) => (a[i] == null || b[i] == null
    ? a[i] : a[i] + (b[i] - a[i]) * part);
  const turn = ((b[6] - a[6] + 540) % 360) - 180;  // the short way round
  return { from: a, lat: between(0), lon: between(1), alt: between(2),
           speed: between(5), heading: (a[6] || 0) + (turn || 0) * part };
}

// ---- What is drawn ----

function clearPlanes() {
  for (const plane of playback.planes) {
    plane.marker.remove();
    for (const part of plane.parts) part.line.remove();
  }
  playback.planes = [];
}

// viewer.js has drawn the session, or the flights that are ticked: start over.
function rebuildPlayback(aircraft) {
  clearPlanes();
  playback.calls = -1;
  delete document.getElementById('chatter-log').dataset.said;
  playback.aircraft = aircraft;
  if (playback.now !== null) {
    playback.planes = aircraft.map(makePlane).filter(Boolean);
  }
  showMoment();
}

function makePlane(ac) {
  const points = ac.path.filter(pointTime);
  if (points.length < 2) return null;
  const icon = document.createElement('div');
  icon.innerHTML = '<svg viewBox="-12 -12 24 24" width="24" height="24">'
    + '<path d="M0,-10 L7,8 L0,4 L-7,8 Z"/></svg><div><b></b> <i></i><span></span></div>';
  icon.querySelector('b').textContent = ac.callsign;
  return {
    flight: ac.flight, callsign: ac.callsign, points, shown: false,
    marker: L.marker([points[0][0], points[0][1]], {
      icon: L.divIcon({ className: 'plane', html: icon,
                        iconSize: [24, 24], iconAnchor: [12, 12] }),
      keyboard: false, zIndexOffset: 10000,
    }).on('click', () => track(ac.flight)),
    arrow: icon.querySelector('svg'),
    numbers: icon.querySelector('span'),
    label: icon.lastElementChild,
    // A silent wingman is "Idle" for ATC all the way: that says nothing here.
    phases: ac.comms.filter((c) => c.kind === 'state' && c.ts)
      .map((c) => (['Idle', 'Unknown'].includes(c.text) ? { ...c, text: '' } : c)),
    phase: icon.querySelector('i'),
    parts: splitAgencyPath(points).map((seg) => ({
      points: seg.pts,
      places: seg.pts.map((p) => L.latLng(p[0], p[1])),
      flown: 0,
      line: L.polyline([], { color: AGENCY_COLORS[seg.agency] || '#2ea043',
                             weight: 3, opacity: 0.95, interactive: false })
        .addTo(pathLayer),
    })),
  };
}

function movePlane(plane, t) {
  for (const part of plane.parts) {
    const flown = countUntil(part.points, t, pointTime);
    if (flown === part.flown) continue;
    part.flown = flown;
    part.line.setLatLngs(part.places.slice(0, flown));
  }
  const at = placeAt(plane.points, t);
  if (Boolean(at) !== plane.shown) {
    plane.shown = Boolean(at);
    if (at) plane.marker.addTo(aircraftLayer); else plane.marker.remove();
  }
  if (!at) return;
  plane.marker.setLatLng([at.lat, at.lon]);
  plane.arrow.style.transform = `rotate(${at.heading}deg)`;
  plane.arrow.style.fill = AGENCY_COLORS[at.from[3]] || '#e6edf3';
  const numbers = `${(Math.round(at.alt / 100) * 100).toLocaleString('en')} ft`
    + (at.speed == null ? '' : ` · ${Math.round(at.speed / 5) * 5} kt`);
  if (plane.numbers.textContent !== numbers) plane.numbers.textContent = numbers;
  const phase = plane.phases[countUntil(plane.phases, t, (c) => c.ts) - 1]?.text || '';
  if (plane.phase.textContent !== phase) plane.phase.textContent = phase;
}

// Aircraft in formation: their labels below each other, not on top.
function spreadLabels() {
  const placed = [];
  for (const plane of playback.planes) {
    if (!plane.shown) continue;
    const { x, y } = map.latLngToLayerPoint(plane.marker.getLatLng());
    let top = y;
    for (const other of placed.sort((a, b) => a.top - b.top)) {
      if (Math.abs(other.x - x) < 130 && Math.abs(other.top - top) < 30) {
        top = other.top + 30;
      }
    }
    placed.push({ x, top });
    plane.labelDrop = top - y;
    plane.label.style.transform = `translateY(${top - y}px)`;
  }
}

// The radio marks, bullseye calls and training tasks up to then. They change
// only when somebody calls, so an open popup stays open in between.
function showCalls(t) {
  const until = (ac) => ac.comms.filter((c) => t === null || (c.ts || 0) <= t);
  const aircraft = playback.aircraft.map((ac) => ({ ...ac, comms: until(ac) }));
  const calls = aircraft.reduce((sum, ac) => sum + ac.comms.length, 0);
  if (calls === playback.calls) return;
  playback.calls = calls;
  const tasks = {};
  for (const ac of aircraft) {
    commSources.set(ac.callsign, { comms: ac.comms, active: false });
    tasks[ac.callsign] = ((session.stingray_training_tasks || {})[ac.callsign] || [])
      .filter((task) => t === null || (task.assigned_at || 0) <= t)
      .map((task) => (t === null || (task.completed_at || 0) <= t ? task
        : { ...task, completed: false }));
  }
  drawComms();
  drawStingrayTrainingTasks(tasks);
  drawBullseyeCalls(aircraft, session.airfield, tasks);
}

// The orange D where somebody said "DEBUG", from then on.
function showMarks(t) {
  const marks = lastChatter.filter((c) => c.kind === 'debug' && (t === null || c.ts <= t));
  const key = marks.map((c) => c.guid).join();
  if (key === playback.marks) return;
  playback.marks = key;
  drawDebugMarkers(marks.filter((c) => c.lat != null)
    .map((c) => ({ ...c, label: 'DEBUG', note: c.text })));
}

// The radio log: the newest call stands out, those still to come are faint.
const callsInLog = () => lastChatter
  .filter((call) => !chatterHidden.has(call.controller || 'atc'));

function markLog(t) {
  const log = document.getElementById('chatter-log');
  const rows = log.children;
  const calls = callsInLog();
  const said = t === null ? 0
    : countUntil(calls, t, (call) => call.ts || 0);
  const current = said ? rows[said - 1] : null;
  const mark = t === null ? 'all' : String(said);
  if (log.dataset.said === mark) return;
  log.dataset.said = mark;
  for (let i = 0; i < rows.length; i++) {
    rows[i].dataset.number = talkNumbers.get(calls[i]) || '';
    const issue = isTalk(calls[i]) && issueOf(calls[i]);
    if (issue) rows[i].dataset.issue = issue;
    rows[i].classList.toggle('sound', Boolean(calls[i].sound));
    rows[i].classList.toggle('later', t !== null && i >= said);
    rows[i].classList.toggle('now', rows[i] === current);
  }
  // Not while somebody reads or picks a call in it.
  if (current && !log.matches(':hover')) current.scrollIntoView({ block: 'nearest' });
}

// The clock of who reads it, not of the server.
const clockAt = (t) => new Date(t * 1000).toLocaleTimeString('sv-SE');

// The map stays with one aircraft, until somebody drags the map.
let panning = false, vectorsAt = 0;

function track(flight) {
  playback.tracked = playback.tracked === flight ? null : flight;
  if (playback.tracked && playback.now === null) {
    const ac = playback.aircraft.find((a) => a.flight === flight
      && a.path.filter(pointTime).length > 1);
    if (ac) goTo(ac.path.find(pointTime)[4]);
  }
  showMoment();
  drawFlights();
}

function keepInMiddle() {
  for (const plane of playback.planes) {
    const mine = plane.flight === playback.tracked;
    plane.marker.getElement()?.classList.toggle('followed', mine);
    if (!mine || !plane.shown || map._animatingZoom) continue;
    const off = map.latLngToContainerPoint(plane.marker.getLatLng())
      .subtract(map.getSize().divideBy(2)).round();
    if (!off.x && !off.y) continue;
    panning = true;
    map.panBy(off, { animate: false });
    panning = false;
    // map.js draws the town names anew when the map has come to rest.
    if (performance.now() - vectorsAt > 1500) {
      vectorsAt = performance.now();
      refreshVectors();
    }
  }
}

function showMoment() {
  const t = playback.now;
  for (const plane of playback.planes) movePlane(plane, t);
  keepInMiddle();
  spreadLabels();
  drawTalk();
  showCalls(t);
  showMarks(t);
  markLog(t);
  countTalk();
  const { start, end } = session.session;
  const slider = document.getElementById('play-time');
  slider.value = t === null ? 0 : t - start;
  slider.style.setProperty('--done',
    `${t === null ? 0 : 100 * (t - start) / (end - start)}%`);
  slider.setAttribute('aria-valuetext', clockAt(t === null ? start : t));
  document.getElementById('play-clock').textContent = clockAt(t === null ? start : t);
  document.getElementById('play-all').hidden = t === null;
  fadePaths();
}

// The whole paths are faint while playing. Pointing at a flight in the list
// fades the others.
function fadePaths() {
  const key = `${playback.now === null}|${playback.followed}`;
  if (playback.faded === key && playback.fadedFor === playback.aircraft) return;
  playback.faded = key;
  playback.fadedFor = playback.aircraft;
  const other = (flight) => playback.followed && flight !== playback.followed;
  const thick = (flight) => playback.followed && flight === playback.followed;
  for (const ac of playback.aircraft) {
    const timed = playback.planes.some((plane) => plane.flight === ac.flight);
    const full = timed ? 0.25 : 0.85;
    paths.get(ac.callsign)?.eachLayer((line) => line.setStyle({
      opacity: other(ac.flight) ? Math.min(full, 0.15) : full,
      weight: thick(ac.flight) && !timed ? 5 : 2.5 }));
  }
  for (const plane of playback.planes) {
    for (const part of plane.parts) {
      part.line.setStyle({ opacity: other(plane.flight) ? 0.2 : 0.95,
                           weight: thick(plane.flight) ? 5 : 3 });
    }
    plane.marker.setOpacity(other(plane.flight) ? 0.35 : 1);
  }
}

// ---- Moving through time ----

function goTo(t) {
  const { start, end } = session.session;
  const first = playback.now === null;
  playback.now = Math.min(end, Math.max(start, t));
  if (first) rebuildPlayback(playback.aircraft); else showMoment();
}

function showWholeSession() {
  setPlaying(false);
  playback.now = null;
  rebuildPlayback(playback.aircraft);
}

let lastFrame = 0, rate = 1;

// Through the silence it goes as fast as it takes to be there in a moment: from
// when the last call has been read until just before the next one.
function wantedRate() {
  if (!playback.skip) return playback.speed;
  const calls = talkInLog(), t = playback.now;
  const said = countUntil(calls, t, (call) => call.ts);
  const last = calls[said - 1], next = calls[said];
  if (last && t - last.ts < readingTime(last) * playback.speed) return playback.speed;
  const until = next ? next.ts - 1.5 * playback.speed : session.session.end + 1;
  return Math.max(playback.speed, (until - t) / 0.5);
}

function setPlaying(on) {
  trip = null;
  if (!on) hush();
  if (on === playback.playing) return;
  playback.playing = on;
  if (on) playback.stretch = playback.speed;
  const button = document.getElementById('play-btn');
  button.textContent = on ? '⏸' : '▶';
  button.title = on ? 'Pause (space)' : 'Play (space)';
  button.setAttribute('aria-label', on ? 'Pause' : 'Play');
  if (!on) return;
  const { start, end } = session.session;
  if (playback.now === null || playback.now >= end) goTo(start);
  lastFrame = performance.now();
  rate = playback.speed;
  syncSound();
  requestAnimationFrame(playOn);
}

function playOn(at) {
  if (!playback.playing) return;
  // A hidden page gets no frames; go on from there, do not jump.
  const passed = Math.min(0.25, Math.max(0, (at - lastFrame) / 1000));
  lastFrame = at;
  rate += (wantedRate() - rate) * 0.2;
  const before = playback.now;
  goTo(before + passed * rate);
  soundBetween(before, playback.now);
  if (playback.now >= session.session.end) setPlaying(false);
  else requestAnimationFrame(playOn);
}

function mapMoved() {
  if (panning) return;  // showMoment draws the rest
  spreadLabels();
  drawTalk();
}

const stopTracking = () => { if (playback.tracked) track(playback.tracked); };

// Another session is opened: all of it is shown first. The oldest files do not
// say when the aircraft was where, so they have no time bar.
function openPlayback() {
  setPlaying(false);
  clearPlanes();
  playback.now = null;
  playback.followed = playback.tracked = null;
  numberTalk();
  map.off('dragstart', stopTracking).on('dragstart', stopTracking);
  const { start, end } = session.session;
  document.getElementById('play-sound').hidden = !session.chatter.some((c) => c.sound);
  map.off('zoomend move resize', mapMoved).on('zoomend move resize', mapMoved);
  const timed = session.aircraft.some(
    (ac) => ac.path.filter(pointTime).length > 1);
  document.getElementById('playbar').hidden = !timed;
  document.getElementById('play-time').max = end - start;
  document.getElementById('play-end').textContent = clockAt(end);
  document.getElementById('play-marks').replaceChildren(
    ...session.chatter.filter((call) => call.ts && ['rx', 'tx', 'debug'].includes(call.kind))
      .map((call) => {
        const mark = document.createElement('i');
        mark.className = call.kind;
        const issue = issueOf(call);
        if (issue) mark.dataset.issue = issue;
        mark.style.left = `${100 * (call.ts - start) / (end - start)}%`;
        return mark;
      }));
}

// A link to what is shown now. Whoever opens it logs in first, if needed.
async function copyLink() {
  const at = playback.now === null ? ''
    : `&t=${Math.ceil(playback.now * 1000) / 1000}`;  // up, or the call is not yet made
  const link = `${location.href.split('#')[0]}#s=${session.session.id}${at}`;
  const button = document.getElementById('play-link');
  try {
    await navigator.clipboard.writeText(link);
    button.textContent = 'Copied ✓';
    setTimeout(() => { button.textContent = 'Copy link'; }, 1500);
  } catch (e) {  // only https pages may write to the clipboard
    prompt('Copy this link:', link);
  }
}

const canPlay = () => session && !document.getElementById('playbar').hidden;

document.addEventListener('DOMContentLoaded', () => {
  const button = document.getElementById('play-btn');
  const slider = document.getElementById('play-time');
  button.addEventListener('click', () => setPlaying(!playback.playing));
  slider.addEventListener('input', () => {
    trip = null;
    if (!playback.playing) playback.stretch = 3;
    goTo(session.session.start + Number(slider.value));
    if (playback.playing) syncSound(); else hush();  // not while one drags
  });
  document.getElementById('play-back').addEventListener('click', () => stepTalk(-1));
  document.getElementById('play-next').addEventListener('click', () => stepTalk(1));
  document.getElementById('play-issue')
    .addEventListener('click', () => stepTalk(1, false, true));
  document.getElementById('play-link').addEventListener('click', copyLink);
  for (const what of ['talk', 'animate', 'skip', 'sound']) {
    const toggle = document.getElementById(`play-${what}`);
    toggle.setAttribute('aria-pressed', String(playback[what]));
    toggle.addEventListener('click', () => {
      playback[what] = !playback[what];
      toggle.setAttribute('aria-pressed', String(playback[what]));
      if (session) drawTalk();
      if (what === 'sound') syncSound();
    });
  }
  document.getElementById('play-all').addEventListener('click', showWholeSession);
  document.getElementById('play-speeds').append(...SPEEDS.map((speed) => {
    const pick = document.createElement('button');
    pick.type = 'button';
    pick.textContent = `x${speed}`;
    pick.setAttribute('aria-pressed', String(speed === playback.speed));
    pick.addEventListener('click', () => {
      playback.speed = speed;
      if (playback.playing) { playback.stretch = speed; syncSound(); }
      for (const other of pick.parentNode.children) {
        other.setAttribute('aria-pressed', String(other === pick));
      }
    });
    return pick;
  }));

  // A click on a call goes to when it was made; marking text to copy does not.
  document.getElementById('chatter-log').addEventListener('click', (event) => {
    const row = event.target.closest('.chat-row');
    if (!row || !canPlay() || String(window.getSelection())) return;
    const call = callsInLog()[[...row.parentNode.children].indexOf(row)];
    if (!call || !call.ts) return;
    trip = null;
    if (!playback.playing) playback.stretch = 3;
    goTo(call.ts);
    syncSound();
  });

  document.getElementById('chatter-filters')
    .addEventListener('change', () => {
      delete document.getElementById('chatter-log').dataset.said;
      showMoment();
    });

  // Before the map gets them: it would move sideways with the arrows.
  document.addEventListener('keydown', (event) => {
    if (!canPlay() || event.ctrlKey || event.altKey || event.metaKey) return;
    const on = event.target;
    if (on.matches('select, textarea, input:not(#play-time, [type=checkbox])')) return;
    const jump = { ArrowLeft: -JUMP_S, ArrowRight: JUMP_S }[event.key];
    const pressed = on.closest('button, a, [type=checkbox]') && !on.closest('#play-speeds');
    if (event.key === ' ' && !pressed) {
      if (!event.repeat) setPlaying(!playback.playing);
    } else if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      stepTalk(event.key === 'ArrowDown' ? 1 : -1, event.repeat, event.shiftKey);
    } else if (jump) {
      trip = null;
      goTo((playback.now ?? session.session.start) + jump);
      syncSound();
    } else return;
    event.preventDefault();
    event.stopPropagation();
  }, true);
});
