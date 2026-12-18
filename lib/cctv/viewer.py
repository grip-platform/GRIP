"""The phone's viewer page: live video with sound, a still image, STOP and start.

Plain HTML and one script, served from the same origin, with no third-party
code. The page asks /status.json every two seconds for the newest recording
session and plays that session's playlist; when a session ends (every hour, and
after STOP) it moves to the next one. Browsers that cannot play HLS natively
show the still image, refreshed every second.
"""

INDEX_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>GRIP CCTV</title>
<style>
body{margin:0;font:16px -apple-system,system-ui,sans-serif;background:#111;color:#eee}
main{max-width:960px;margin:auto;padding:12px}
video,img{width:100%;background:#000;border-radius:6px}
#state{margin:8px 0;font-weight:600}
button{font-size:18px;padding:12px 18px;margin:6px 6px 0 0;border-radius:6px;border:0}
#off{background:#b3261e;color:#fff} #on{background:#2e7d32;color:#fff} #sound{background:#444;color:#fff}
small{color:#aaa}
</style></head>
<body><main>
<div id="state">Connecting...</div>
<video id="video" playsinline muted autoplay controls></video>
<img id="still" alt="Newest frame" hidden>
<div>
<button id="sound">Play with sound</button>
<button id="off">Stop recording</button>
<button id="on">Start recording</button>
</div>
<p><small>Private to the allowed Tailscale logins. Everyone who uses this room has agreed in writing to
being recorded with sound, and a notice is on the door.</small></p>
</main><script src="/app.js"></script></body></html>
"""

APP_JS = """'use strict';
const video = document.getElementById('video');
const still = document.getElementById('still');
const state = document.getElementById('state');
let session = null;
const nativeHls = video.canPlayType('application/vnd.apple.mpegurl') !== '';

function describe(s) {
  if (!s.armed) return 'Recording is OFF (STOP engaged ' + (s.off_since || '') + ')';
  if (s.app !== 'ok') return 'Camera app not running (' + s.app + ')';
  if (s.lid === 'closed') return 'LID CLOSED - camera covered, microphone off';
  const age = s.newest_age_s === null ? 'no footage yet' : 'newest footage ' + s.newest_age_s.toFixed(0) + ' s old';
  const people = s.people === null ? '' : ', people now: ' + s.people;
  return 'Recording, ' + age + people + (s.upload ? ', upload ' + s.upload : '');
}

function play(name, token) {
  if (!nativeHls) { still.hidden = false; video.hidden = true; return; }
  session = name;
  video.src = '/live/' + encodeURIComponent(name) + '.m3u8?t=' + encodeURIComponent(token);
  video.play().catch(() => {});
}

async function poll() {
  try {
    const r = await fetch('/status.json', {cache: 'no-store'});
    if (r.status === 401) { location.href = '/pair'; return; }
    const s = await r.json();
    state.textContent = describe(s);
    if (s.session && s.session !== session && s.armed) play(s.session, s.token);
  } catch (e) { state.textContent = 'No connection to the Mac'; }
  if (!nativeHls) still.src = '/still.jpg?ts=' + Date.now();
}

async function act(what) {
  const r = await fetch('/action/' + what, {method: 'POST', headers: {'X-GRIP-CCTV': '1'}});
  state.textContent = r.ok ? 'Done: ' + what : 'Refused: ' + r.status;
  session = null;
  poll();
}

video.addEventListener('ended', () => { session = null; poll(); });
video.addEventListener('error', () => { session = null; setTimeout(poll, 1000); });
document.getElementById('sound').onclick = () => { video.muted = false; video.play().catch(() => {}); };
document.getElementById('off').onclick = () => act('off');
document.getElementById('on').onclick = () => act('on');
poll();
setInterval(poll, 2000);
"""

PAIR_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Pair - GRIP CCTV</title>
<style>body{font:18px -apple-system,system-ui,sans-serif;max-width:480px;margin:40px auto;padding:12px}
input,button{font-size:20px;padding:10px;width:100%;box-sizing:border-box;margin-top:10px}</style></head>
<body><h1>Pair this phone</h1>
<p>On the Mac, run <code>grip-cctv pair</code> and type the code it prints. A code works once, for ten minutes.</p>
<form method="post" action="/pair"><input name="code" autocomplete="one-time-code" autocapitalize="characters"
 required maxlength="16"><button type="submit">Pair</button></form>
__MESSAGE__</body></html>
"""
