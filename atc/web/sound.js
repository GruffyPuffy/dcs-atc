// The voices of the pilots and ATC, for the calls that were recorded (`call.sound`,
// the name of its file). ATIS is text only.
//
// While playing at x1 one hears each call when it is made, also two at once on
// different channels. Going from call to call one hears the call one gets to.
// Faster than x1 there is no sound.

const voices = new Set();  // what is heard now
const secondsOf = (call) => call.speech?.seconds || call.seconds || 0;

function hush() {
  for (const voice of voices) voice.pause();
  voices.clear();
}

function hear(call, from = 0) {
  const voice = new Audio(`/api/voice/${encodeURIComponent(call.sound)}`);
  voices.add(voice);
  voice.addEventListener('ended', () => voices.delete(voice));
  if (from > 0.1) {
    voice.addEventListener('loadedmetadata', () => { voice.currentTime = from; }, { once: true });
  }
  voice.play().catch((e) => {
    voices.delete(voice);
    if (e.name !== 'AbortError') console.warn(`No sound for ${call.sound}:`, e);
  });
}

const callsWithSound = () => (playback.sound ? talkInLog().filter((c) => c.sound) : []);

// Playing went on from one moment to another: who began to talk?
function soundBetween(before, now) {
  if (playback.speed !== 1) return;
  for (const call of callsWithSound()) {
    if (call.ts > before && call.ts <= now) hear(call);
  }
}

// One came to this moment in another way: who is talking here?
function syncSound() {
  hush();
  const t = playback.now;
  if (t === null || (playback.playing && playback.speed !== 1)) return;
  for (const call of callsWithSound()) {
    const into = t - call.ts;
    if (playback.playing ? into >= 0 && into < secondsOf(call)
      : Math.abs(into) < 0.001) hear(call, into);
  }
}

// In the balloon: hear it once more.
function hearButton(call) {
  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'hear';
  button.textContent = '🔊';
  button.title = 'Hear it again';
  button.setAttribute('aria-label', 'Hear it again');
  button.addEventListener('click', () => { hush(); hear(call); });
  return button;
}
