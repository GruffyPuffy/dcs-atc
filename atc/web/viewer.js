// Read-only viewer page: reuses the map rendering from map.js but replaces the
// bot-coupled behaviors (POST-based debrief loading, restart/stop controls)
// with client-side playback from the viewer's GET-only API.

// Hide the restart/stop controls: the viewer has no authority and no POST
// endpoints, so the buttons would only produce errors.
document.addEventListener('DOMContentLoaded', () => {
  const control = document.getElementById('control');
  if (control) control.remove();
});

// The viewer is replay-only: it always shows a saved session, which is
// everybody who flew at the same time (the newest one on load, or the one
// picked from the dropdown). No live feed, no polling of changing data — once
// drawn, a session stays exactly as saved.
let session = null;            // the payload currently shown
let hiddenFlights = new Set(); // file names of the flights that are deselected
let loading = 0;               // only the last one picked may be drawn

// Client-side playback: fetch the saved payload and feed it to the same draw
// functions the live page uses. No server state is changed.
async function loadSession(id) {
  const mine = ++loading;
  const status = document.getElementById('status');
  try {
    const res = await fetch(`/api/session/${encodeURIComponent(id)}`,
                            { cache: 'no-store' });
    if (!res.ok) {
      alert(`Could not load session ${id}: HTTP ${res.status}`);
      return;
    }
    const data = await res.json();
    if (mine !== loading) return;
    session = data;
    hiddenFlights = new Set();
    if (!map) initMap(data.airfield.center);
    document.getElementById('title').textContent =
      `ATC Map · ${data.airfield.name} · RWY ${data.airfield.active_runway}`;
    showBuildVersion(data.version);
    setBaseMap(data.airfield.basemap);
    drawOverlay(data.airfield);
    drawAirspace(data.airfield);
    openPlayback();
    fitSession();
    placeAwacs();
    drawSession();
    document.getElementById('chatter-log').scrollTop = 0;  // from the start
    status.textContent = 'replay';
    status.className = 'status ok';
    status.title = '';
  } catch (e) {
    status.textContent = 'server offline';
    status.className = 'status bad';
    status.title = String(e);
    console.error('Session load failed:', e);
  }
}

// All paths in view. The radio log and the time bar take room from the map
// instead of covering it: when they grow, the paths are fitted again, unless the
// reader has moved the map.
let fitted = '';
const view = () => `${map.getZoom()} ${map.getCenter()}`;

function fitSession() {
  fitReplayPaths(session.aircraft);
  fitted = view();
}

function makeRoomForLog() {
  document.getElementById('map').style.bottom =
    `${document.getElementById('chatter').offsetHeight}px`;
  if (!map || !session) return;
  const untouched = view() === fitted;
  map.invalidateSize({ pan: false });
  if (untouched) fitSession();
}

// The flights that are ticked: their paths, radio marks, tasks and radio calls.
function drawSession() {
  const aircraft = session.aircraft.filter((ac) => !hiddenFlights.has(ac.flight));
  const reading = topOfLog();
  resetClientState();
  clearBullseyeCompass();
  drawAircraft(aircraft);
  drawChatter(session.chatter.filter(
    (call) => call.flights.some((name) => !hiddenFlights.has(name))),
    session.airfield.agencies || []);
  if (reading) scrollLogTo(reading);
  rebuildPlayback(aircraft);  // the marks, tasks and aircraft, at that moment
  drawFlights();
}

// The radio log stays at the time one was reading when a flight is hidden.
const logRows = () => [...document.querySelectorAll('#chatter-log .chat-row')];
const clock = (row) => row.querySelector('.t').textContent;

function topOfLog() {
  const log = document.getElementById('chatter-log');
  if (!log.scrollTop) return null;
  const top = log.getBoundingClientRect().top;
  const row = logRows().find((r) => r.getBoundingClientRect().bottom > top + 2);
  return row ? clock(row) : null;
}

function scrollLogTo(when) {
  const row = logRows().find((r) => clock(r) >= when);
  if (row) row.scrollIntoView({ block: 'start' });
}

function showOnly(names) {
  hiddenFlights = new Set(session.session.flights.map((f) => f.name)
    .filter((name) => names && !names.includes(name)));
  drawSession();
}

// Point at a flight in the list: the others fade, so one can be followed.
function follow(name) {
  playback.followed = name;
  fadePaths();
}

function drawFlights() {
  const box = document.getElementById('flights');
  const flights = session.session.flights;
  box.replaceChildren(...flights.map((flight) => {
    const row = document.createElement('div');
    const on = !hiddenFlights.has(flight.name);
    row.className = `flight${on ? '' : ' off'}`;
    const label = document.createElement('label');
    const tick = document.createElement('input');
    tick.type = 'checkbox';
    tick.checked = on;
    tick.addEventListener('change', () => {
      if (tick.checked) hiddenFlights.delete(flight.name);
      else hiddenFlights.add(flight.name);
      drawSession();
    });
    const who = document.createElement('span');
    who.className = 'who';
    who.textContent = flight.callsign;
    const more = document.createElement('small');
    more.textContent = [flight.player, flight.time].filter(Boolean).join(' · ');
    who.append(more);
    label.append(tick, who);
    row.append(label);
    if (flights.length > 1) {
      const only = document.createElement('button');
      only.type = 'button';
      only.textContent = 'only';
      only.title = `Show only ${flight.callsign}`;
      only.addEventListener('click', () => showOnly([flight.name]));
      row.append(only);
      row.addEventListener('mouseenter', () => on && follow(flight.name));
      row.addEventListener('mouseleave', () => follow(null));
    }
    return row;
  }));
  document.getElementById('flights-all').hidden = !hiddenFlights.size;
}

function sessionLabel(s) {
  const who = [...new Set(s.flights.map((f) => f.callsign))];
  return `${s.time} · ${who.slice(0, 4).join(', ')}`
    + (who.length > 4 ? ` +${who.length - 4}` : '');
}

document.addEventListener('DOMContentLoaded', () => {
  // Stop map.js's auto-run timers (its tick() polls /api/atc and would stomp
  // the selected replay every 2 s). viewer.js installs its own timers below.
  for (const id of window.__mapIntervals || []) clearInterval(id);
  window.__mapIntervals = [];
  window.__viewerTimersActive = true;  // our own intervals are not tagged

  // Not map.js's #debrief-select: that one gets "— live —" and single flights.
  new ResizeObserver(makeRoomForLog).observe(document.getElementById('chatter'));

  const sel = document.getElementById('session-select');
  const refreshSessions = async () => {
    try {
      const res = await fetch('/api/sessions', { cache: 'no-store' });
      const sessions = (await res.json()).sessions || [];
      const current = sel.value;
      const placeholder = new Option('— pick a session —', '');
      placeholder.disabled = true;
      sel.replaceChildren(placeholder,
        ...sessions.map((s) => new Option(sessionLabel(s), s.id)));
      sel.value = current;
      return sessions;
    } catch (e) { return []; /* server offline; leave the list as is */ }
  };
  sel.addEventListener('change', () => {
    if (sel.value) loadSession(sel.value);
  });
  document.getElementById('flights-all')
    .addEventListener('click', () => showOnly(null));
  // Open on the newest session.
  refreshSessions().then((sessions) => {
    if (!sessions.length) {
      document.getElementById('status').textContent = 'no saved flights yet';
      return;
    }
    if (sel.value) return;
    sel.value = sessions[0].id;
    loadSession(sel.value);
  });
  setInterval(refreshSessions, 10000);
});
