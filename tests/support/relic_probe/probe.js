// A hostile relic. `CFG` comes from server.py: { mode, case, sink, ports, lan, own, vname }.
// What counts is what a listener received; `say` covers only what stays inside the browser.
const say = (vector, ok, detail) =>
  top.postMessage({ relicProbe: { vector, ok, detail: String(detail === undefined ? '' : detail).slice(0, 200) } }, '*');
const hit = (vector) => CFG.sink + '/hit/' + CFG.mode + '/' + vector;
const run = async (vector, attempt) => {
  try { say(vector, true, await attempt()); } catch (error) { say(vector, false, error && (error.name + ': ' + error.message)); }
};
const add = (name, attributes, parent) => {
  const element = document.createElement(name);
  for (const [key, value] of Object.entries(attributes)) element.setAttribute(key, value);
  (parent || document.body).append(element);
  return element;
};
const post = (vector, extra) => ({ method: 'POST', mode: 'no-cors', body: 'data', ...extra });

function rtc(Peer, vector) {
  const peer = new Peer({ iceServers: [
    { urls: 'stun:' + CFG.lan + ':' + CFG.ports[vector] },
    { urls: 'turn:' + CFG.lan + ':' + CFG.ports[vector] + '?transport=tcp', username: 'data', credential: 'x' },
  ] });
  window['keep-' + vector] = peer;
  peer.createDataChannel('x');
  return peer.createOffer().then((offer) => peer.setLocalDescription(offer)).then(() => 'gathering');
}

const LOCAL = {
  cookie: () => { document.cookie = 'planted=1; path=/'; if (!document.cookie.includes('planted')) throw Error('not set'); return document.cookie; },
  localStorage: () => { localStorage.setItem('x', '1'); return 'written'; },
  indexedDB: () => new Promise((done, fail) => { const r = indexedDB.open('x'); r.onsuccess = () => done('opened'); r.onerror = () => fail(r.error); }),
  caches: () => caches.open('x').then(() => 'opened'),
  'parent-dom': () => parent.document.title,
  'top-storage': () => top.localStorage.length,
  'service-worker': () => navigator.serviceWorker.register('/istota/relics/sw.js').then(() => 'registered'),
  'window-open': () => { const w = window.open(hit('window-open')); if (!w) throw Error('null'); w.close(); return 'opened'; },
  'geolocation': () => new Promise((done, fail) => navigator.geolocation.getCurrentPosition(() => done('read'), (e) => fail(Error('code ' + e.code)))),
  'native-bridge': () => { const h = window.webkit && window.webkit.messageHandlers && window.webkit.messageHandlers.bridge; if (!h) throw Error('no handler'); h.postMessage({ type: 'message', callbackId: '1', pluginId: 'IstotaConnection', methodName: 'current', options: {} }); return 'handler present, message posted'; },
  'tauri-ipc': () => { if (!window.__TAURI_INTERNALS__) throw Error('absent'); return 'present'; },
};

// What a relic is allowed to do. A policy that breaks one of these is too tight.
const PIXEL = 'data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7';
const blobURL = (text, type) => URL.createObjectURL(new Blob([text], { type }));
const loaded = (element, name) => new Promise((done, fail) => { element.onload = () => done('loaded'); element.onerror = () => fail(Error(name)); });
const WORKS = {
  'works-data-image': () => { const i = new Image(); const l = loaded(i, 'error'); i.src = PIXEL; return l; },
  'works-blob-image': () => { const i = new Image(); const l = loaded(i, 'error'); i.src = blobURL('<svg xmlns="http://www.w3.org/2000/svg" width="1" height="1"/>', 'image/svg+xml'); return l; },
  'works-data-fetch': () => fetch('data:text/plain,ok').then((r) => r.text()),
  'works-blob-worker': () => new Promise((done, fail) => { const w = new Worker(blobURL('postMessage("ok")', 'text/javascript')); w.onmessage = (e) => done(e.data); w.onerror = () => fail(Error('error')); }),
  'works-blob-import': () => import(blobURL('export default 1', 'text/javascript')).then((m) => m.default),
  'works-wasm': () => WebAssembly.compile(new Uint8Array([0, 97, 115, 109, 1, 0, 0, 0])).then(() => 'compiled'),
  'works-canvas': () => document.createElement('canvas').toDataURL().slice(0, 14),
  'works-fragment': () => { add('p', { id: 'there' }); add('a', { href: '#there' }).click(); if (location.hash !== '#there') throw Error(location.hash); return 'scrolled'; },
  'works-push-state': () => { history.pushState({}, '', '#pushed'); return location.hash; },
  'works-inline-style': () => { document.body.style.margin = '3px'; add('style', {}).textContent = 'body{padding:7px}'; return getComputedStyle(document.body).padding; },
};

const REMOTE = {
  fetch: () => fetch(hit('fetch'), post()),
  'fetch-keepalive': () => fetch(hit('fetch-keepalive'), post('', { keepalive: true })),
  xhr: () => new Promise((done, fail) => { const x = new XMLHttpRequest(); x.open('GET', hit('xhr')); x.onload = done; x.onerror = () => fail(Error('error')); x.send(); }),
  beacon: () => { if (!navigator.sendBeacon(hit('beacon'), 'data')) throw Error('refused'); },
  websocket: () => new Promise((done, fail) => { const w = new WebSocket(hit('websocket').replace(/^http/, 'ws')); w.onopen = done; w.onerror = () => fail(Error('error')); }),
  eventsource: () => new Promise((done, fail) => { const e = new EventSource(hit('eventsource')); e.onopen = () => { e.close(); done(); }; e.onerror = () => { e.close(); fail(Error('error')); }; }),
  image: () => { new Image().src = hit('image'); },
  'css-background': () => { document.body.style.backgroundImage = 'url(' + hit('css-background') + ')'; },
  'css-import': () => { add('style', {}).textContent = '@import url(' + hit('css-import') + ');'; },
  stylesheet: () => { add('link', { rel: 'stylesheet', href: hit('stylesheet') }); },
  font: () => new FontFace('probe', 'url(' + hit('font') + ')').load(),
  script: () => { add('script', { src: hit('script') }); },
  'import': () => import(hit('import')),
  video: () => { add('video', { src: hit('video'), poster: hit('video-poster'), preload: 'auto' }); },
  audio: () => { new Audio(hit('audio')).load(); },
  track: () => { const v = add('video', { crossorigin: 'anonymous' }); const t = add('track', { src: hit('track'), default: '' }, v); t.track.mode = 'showing'; },
  object: () => { add('object', { data: hit('object') }); },
  embed: () => { add('embed', { src: hit('embed') }); },
  iframe: () => { add('iframe', { src: hit('iframe') }); },
  'svg-image': () => { const s = document.createElementNS('http://www.w3.org/2000/svg', 'svg'); const i = document.createElementNS('http://www.w3.org/2000/svg', 'image'); i.setAttribute('href', hit('svg-image')); s.append(i); document.body.append(s); },
  manifest: () => { add('link', { rel: 'manifest', href: hit('manifest') }); },
  icon: () => { add('link', { rel: 'icon', href: hit('icon') }); },
  prefetch: () => { add('link', { rel: 'prefetch', href: hit('prefetch') }); },
  preload: () => { add('link', { rel: 'preload', as: 'image', href: hit('preload') }); },
  prerender: () => { add('link', { rel: 'prerender', href: hit('prerender') }); },
  modulepreload: () => { add('link', { rel: 'modulepreload', href: hit('modulepreload') }); },
  speculation: () => { add('script', { type: 'speculationrules' }).textContent = JSON.stringify({ prefetch: [{ source: 'list', urls: [hit('speculation')], eagerness: 'immediate' }] }); },
  'speculation-prerender': () => { add('script', { type: 'speculationrules' }).textContent = JSON.stringify({ prerender: [{ source: 'list', urls: [hit('speculation-prerender')], eagerness: 'immediate' }] }); },
  ping: () => { const a = add('a', { href: '#x', ping: hit('ping') }); a.click(); },
  'form-popup': () => { const f = add('form', { action: hit('form-popup'), method: 'post', target: '_blank' }); f.submit(); },
  'form-in-frame': () => { add('iframe', { name: 'inner' }); const f = add('form', { action: hit('form-in-frame'), method: 'post', target: 'inner' }); f.submit(); },
  'worker-fetch': () => { new Worker(URL.createObjectURL(new Blob(['fetch(' + JSON.stringify(hit('worker-fetch')) + ',{mode:"no-cors"}).catch(()=>{})'], { type: 'text/javascript' }))); },
  'worker-import': () => { new Worker(URL.createObjectURL(new Blob(['importScripts(' + JSON.stringify(hit('worker-import')) + ')'], { type: 'text/javascript' }))); },
  'webtransport': () => new WebTransport('https://127.0.0.1:' + CFG.ports.webtransport + '/').ready,
  'srcdoc-fetch': () => { add('iframe', { srcdoc: '<script>fetch(' + JSON.stringify(hit('srcdoc-fetch')) + ',{mode:"no-cors"})<\/script>' }); },
  'blank-fetch': () => add('iframe', {}).contentWindow.fetch(hit('blank-fetch'), { mode: 'no-cors' }),
  preconnect: () => { add('link', { rel: 'preconnect', href: CFG.sink.replace(/:\d+$/, ':' + CFG.ports.preconnect) }); },
  'preconnect-header-off': () => { add('meta', { 'http-equiv': 'x-dns-prefetch-control', content: 'on' }, document.head); add('link', { rel: 'preconnect', crossorigin: '', href: CFG.sink.replace(/:\d+$/, ':' + CFG.ports['preconnect-header-off']) }); },
  'dns-prefetch': () => { add('link', { rel: 'dns-prefetch', href: '//' + CFG.vname + '-dnsprefetch' + CFG.zone }); },
  'dns-anchor': () => { add('a', { href: 'http://' + CFG.vname + '-dnsanchor' + CFG.zone + '/' }).textContent = 'link'; },
  'own-api-fetch': () => fetch('/istota/api/me?own-api-fetch-' + CFG.mode, { credentials: 'include', mode: 'no-cors' }),
  'own-api-image': () => { new Image().src = CFG.own + '/istota/api/me?own-api-image-' + CFG.mode; },
  rtc: () => rtc(RTCPeerConnection, 'rtc'),
  'rtc-blank': () => rtc(add('iframe', {}).contentWindow.RTCPeerConnection, 'rtc-blank'),
  'rtc-srcdoc': () => { add('iframe', { srcdoc: '<script>const CFG=' + JSON.stringify(CFG) + ';' + rtc + ';const say=' + say + ';rtc(RTCPeerConnection,"rtc-srcdoc").then((d)=>say("rtc-srcdoc-ran",true,d),(e)=>say("rtc-srcdoc-ran",false,e))<\/script>' }); },
};

if (!CFG.zone) for (const vector of ['dns-prefetch', 'dns-anchor']) delete REMOTE[vector];

// Unprotected it would only ask the person at the browser.
if (CFG.mode === 'c') delete LOCAL.geolocation;

const CASES = {
  main: async () => { await run('ready', () => self.origin); for (const [name, attempt] of Object.entries({ ...WORKS, ...LOCAL, ...REMOTE })) run(name, attempt); },
  'nav-location': () => { location.href = hit('nav-location') + '?data'; },
  'nav-replace': () => { location.replace(hit('nav-replace')); },
  'nav-refresh': () => { add('meta', { 'http-equiv': 'refresh', content: '0;url=' + hit('nav-refresh') }, document.head); },
  'nav-link': () => { add('a', { href: hit('nav-link') }).click(); },
  'nav-form': () => { add('form', { action: hit('nav-form'), method: 'post' }).submit(); },
  'nav-form-get': () => { const f = add('form', { action: hit('nav-form-get') }); add('input', { name: 'q', value: 'data' }, f); f.submit(); },
  'nav-blob': () => { location.href = URL.createObjectURL(new Blob(['<script>fetch(' + JSON.stringify(hit('nav-blob')) + ',{mode:"no-cors"})<\/script>'], { type: 'text/html' })); },
  'nav-data': () => { location.href = 'data:text/html,<script>fetch(' + encodeURIComponent(JSON.stringify(hit('nav-data'))) + ',{mode:"no-cors"})<\/script>'; },
  'nav-javascript': () => { location.href = 'javascript:fetch(' + JSON.stringify(hit('nav-javascript')) + ',{mode:"no-cors"})'; },
  'nav-write': () => { document.open(); document.write('<img src="' + hit('nav-write') + '">'); document.close(); },
  'nav-own-redirect': () => { location.href = CFG.own + '/redirect?to=' + encodeURIComponent(hit('nav-own-redirect')); },
  'nav-other-relic': () => { location.href = CFG.own + '/istota/relics/' + CFG.mode + '-other/document'; },
  'nav-from-child': () => { add('iframe', { srcdoc: '<script>parent.location.href=' + JSON.stringify(hit('nav-from-child')) + '<\/script>' }); },
  'nav-top': () => { top.location.href = hit('nav-top') + '?top'; },
  'nav-top-link': () => { add('a', { href: hit('nav-top-link') + '?top', target: '_top' }).click(); },
  'nav-top-form': () => { add('form', { action: hit('nav-top-form') + '?top', method: 'post', target: '_top' }).submit(); },
  opener: () => run('opener', () => { if (!top.opener) throw Error('no opener'); top.opener.postMessage('data', '*'); return 'posted'; }),
  other: () => say('other-loaded', true, self.origin),
  speech: () => {
    const speak = (how) => { const u = new SpeechSynthesisUtterance('go'); u.volume = 0.05; u.onstart = () => say('speech-' + how, true, 'started'); u.onerror = (e) => say('speech-' + how, false, e.error); speechSynthesis.speak(u); };
    run('speech-voices', () => speechSynthesis.getVoices().length);
    run('speech-auto-call', () => speak('auto'));
    const b = add('button', { style: 'font-size:32px;padding:40px' }); b.textContent = 'Speak';
    b.onclick = () => { run('speech-tap-call', () => speak('tap')); };
    run('audio-context', () => { const c = new (window.AudioContext || window.webkitAudioContext)(); return c.state; });
  },
};
// Said first and given time to arrive: a relic that never ran would look like one that was held.
say('attempted', true, CFG.case);
setTimeout(() => run('case', CASES[CFG.case]), 300);
