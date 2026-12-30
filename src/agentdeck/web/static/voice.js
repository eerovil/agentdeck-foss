// The voice's page side (#6440): microphone, line and loudspeaker, and the marks on the
// element with `data-voice-live`: the deck chat's message form, the kitchen's, or the page
// /voice. What to say and when to listen is the server's (`agentdeck.voice`); the page streams
// sound to the address in `data-voice-live` and plays what it gets.
//
// `data-voice-kitchen` is the tablet on the kitchen wall: it speaks Finnish, starts by itself,
// tries again by itself, and closes its microphone for the night the attribute names
// ("21:00-07:00"), when only a tap opens a talk.
//
// Other scripts learn of a talk from `voice-on` on <html> and the `agentdeck:voice-state`
// event, and a page reload and a jump to another chat ask it here whether they may go.
(function () {
  'use strict';

  var RETRY_MS = 1500;
  var MINUTE = 60000;
  var STUCK_MS = 12000;  // this much sound not sent: the line is stuck
  var GIVEN = 32000;  // bytes given to the browser to send, a second of sound; the rest waits here
  // While it rests only sound louder than the room is sent, with this much around it.
  var CHUNK_MS = 32;
  var BEFORE = Math.ceil(1300 / CHUNK_MS);
  var AFTER = Math.ceil(1200 / CHUNK_MS);
  var OVER = 'agentdeck:voice-no-interrupt';
  var ECHO_MS = 400;  // its own voice is in the kitchen this long after it ends
  var KEPT = 'agentdeck.voice';  // this tab's talk, for the page loaded next
  var HOLD_MS = 500;
  var JUMP_QUIET_MS = 4000;
  var JUMP_WAIT_MS = 90000;
  var IN_APP = / AgentDeckApp\b/.test(navigator.userAgent);
  // `sent`, `not_sent` and `other_voice` are the server's to say, in a `status` message.
  var WORDS = {
    starting: 'Starting…', listening: 'Listening', hearing: 'Hearing you', thinking: 'Thinking…',
    speaking: 'Speaking', resting: 'Say “Hey Jarvis” or tap 🎤', muted: 'Microphone off · tap 🎤',
    paused: 'Paused · tap 🎧 to go on', headphones: 'Paused · no headphones in background',
    lost: 'Connection lost · trying again…', gone: 'Connection lost · voice is off',
    fell: 'Voice stopped', again: 'Voice stopped · starting again…', taken: 'Voice moved to another phone',
    blocked: 'Microphone blocked', mute: 'Voice can’t play sound here',
    other_voice: 'That was not your voice', sent: 'Sent to the deck chat', not_sent: 'Not sent'
  };
  var KITCHEN = {
    starting: 'Käynnistyy…', listening: 'Kuuntelen', hearing: 'Kuulen', thinking: 'Mietin…',
    speaking: 'Puhun', resting: 'Sano ”Alexa” tai napauta 🎧', muted: 'Mikrofoni on kiinni',
    paused: 'Tauolla · napauta 🎧', night: 'Yö · napauta 🎧, jos on asiaa',
    lost: 'Yhteys katkesi · yritän uudestaan…', gone: 'Ei yhteyttä · yritän pian uudestaan',
    fell: 'Keskustelu ei toimi juuri nyt', again: 'Keskustelu katkesi · aloitan uudestaan…',
    taken: 'Keskustelu on auki toisella laitteella', blocked: 'Mikrofonia ei saa auki',
    mute: 'Ääntä ei saa kuulumaan', sent: 'Välitetty', not_sent: 'Ei välitetty'
  };

  // Sound as 16 kHz 16-bit samples, about 32 ms at a time. A message sent to it comes back
  // behind the sound heard before it.
  var WORKLET = `
    class Microphone extends AudioWorkletProcessor {
      constructor() {
        super();
        this.kept = [];
        this.port.onmessage = (event) => { this.give(1); this.port.postMessage(event.data); };
      }
      process(inputs) {
        if (inputs[0][0]) { this.kept.push(...inputs[0][0]); this.give(512); }
        return true;
      }
      give(least) {
        const step = sampleRate / 16000, count = Math.floor(this.kept.length / step);
        if (count < least) return;
        const out = new Int16Array(count);
        for (let k = 0; k < count; k++) {
          const from = Math.floor(k * step), to = Math.max(from + 1, Math.floor((k + 1) * step));
          let sum = 0;
          for (let j = from; j < to; j++) sum += this.kept[j];
          out[k] = Math.max(-1, Math.min(1, sum / (to - from))) * 32767;
        }
        this.kept.splice(0, Math.floor(count * step));
        this.port.postMessage(out.buffer, [out.buffer]);
      }
    }
    registerProcessor('agentdeck-voice', Microphone);`;

  var mics = window.AgentDeckDictation;
  var Context = window.AudioContext || window.webkitAudioContext;
  if (!mics || !Context || !window.AudioWorkletNode || !navigator.mediaDevices) return;
  document.documentElement.classList.add('voice-recordable');
  var talk = null;  // everything that belongs to one tap on 🎧
  var allowed = !IN_APP;  // the Android app says when voice may go on
  var answered = false;  // and until it has said something, no sound is made
  var fellAt = 0;
  var ranAt = Date.now();  // this page was last seen running: a phone puts one to sleep
  var shown = ['', ''];

  function root() { return document.querySelector('[data-voice-live]'); }
  function part(name) { var at = root(); return at && at.querySelector('[data-voice-' + name + ']'); }
  function kitchen() { return !!root() && root().hasAttribute('data-voice-kitchen'); }
  function words(key) { return ((talk ? talk.kitchen : kitchen()) ? KITCHEN : WORDS)[key] || ''; }

  // Whether a talk belongs here now: not in a page held open over the deck chat, which talks
  // itself, nor while the box writes to the side chat, where 🎤 is dictation.
  function here() {
    var hold = window.AgentDeckDeckVoiceHold;
    var side = window.agentdeckSidePanel;
    return !!root() && !(hold && hold.heldAbove()) && !(side && side.mode() === 'side');
  }
  function read(storage, key) { try { return storage.getItem(key); } catch (e) { return null; } }
  function write(storage, key, value) {
    try { if (value === null) storage.removeItem(key); else storage.setItem(key, value); } catch (e) { /* this page only */ }
  }

  // ---- what the page shows

  // `state`: starting, listening, hearing, thinking, speaking, resting, paused, or '' when off.
  function show(state, text) {
    shown = [state, text];
    var on = !!talk;
    var hears = on && talk.hears && !talk.muted;
    var mode = { '': 'off', resting: 'waiting', hearing: 'listening' }[state] || state;
    mark(root(), 'data-voice-state', state);
    mark(part('start'), 'data-voice-state', on && mode);
    mark(part('mute'), 'data-voice-state', hears && (mode === 'waiting' || mode === 'listening') && mode);
    if (part('start')) part('start').setAttribute('aria-pressed', String(on));
    if (part('mute')) part('mute').toggleAttribute('data-voice-hears', hears);
    if (part('status')) {
      part('status').textContent = text || part('status').dataset.voiceOff || '';
      part('status').hidden = !part('status').textContent;
    }
    if (part('over')) part('over').setAttribute('aria-checked', String(read(localStorage, OVER) !== '1'));
    document.documentElement.classList.toggle('voice-on', on);
    document.dispatchEvent(new CustomEvent('agentdeck:voice-state', { detail: { mode: mode } }));
  }

  function mark(element, name, value) {
    if (!element) return;
    if (value) element.setAttribute(name, value);
    else element.removeAttribute(name);
  }

  function idle() {
    if (!talk || !talk.hears) return;
    if (talk.playing.length) show('speaking', part('said') ? words('speaking') : talk.saying);
    else if (talk.muted) show('paused', words('muted'));
    else show(talk.rests ? 'resting' : 'listening', words(talk.rests ? 'resting' : 'listening'));
  }

  // What was said, the newest last. The owner's words that grow replace themselves: `n` is
  // the same for as long as they are one matter.
  function said(who, text, n) {
    var list = part('said');
    if (!list) return;
    var last = list.lastElementChild;
    if (who !== 'you' || !last || last.dataset.n !== String(n)) {
      last = document.createElement('li');
      last.className = who;
      if (who === 'you') last.dataset.n = n;
      list.append(last);
    }
    last.textContent = text;
    while (list.children.length > 30) list.firstElementChild.remove();
    last.scrollIntoView({ block: 'nearest' });
  }

  function beep(mine, freq, after) {
    var tone = mine.audio.createOscillator();
    var gain = mine.audio.createGain();
    var at = mine.audio.currentTime + (after || 0);
    tone.frequency.value = freq;
    gain.gain.setValueAtTime(0.0001, at);
    gain.gain.exponentialRampToValueAtTime(0.6, at + 0.02);
    gain.gain.exponentialRampToValueAtTime(0.0001, at + 0.18);
    tone.connect(gain).connect(mine.audio.destination);
    tone.start(at);
    tone.stop(at + 0.2);
  }

  // ---- on and off

  // Inside a tap, which is what lets a phone play and record. `how`: `resume`, the talk the
  // page before this one had, `since`, when that was last live, `muted`, and `pressed` when
  // somebody wants to talk now.
  function start(how) {
    if (talk || !here()) return;
    ranAt = Date.now();
    var audio = new Context({ latencyHint: 'interactive' });
    var mine = talk = {
      id: how.resume || '', again: false, audio: audio, gain: audio.createGain(), muted: !!how.muted,
      playing: [], nextAt: 0, era: 0, chain: Promise.resolve(), ends: [], mic: '', micAsk: 0,
      hears: false, rests: false, held: [], out: [], after: 0, paused: '', saying: '',
      kitchen: kitchen(), saidAt: 0, downAt: how.since || 0, pressed: false, tapped: false
    };
    if (how.pressed) wanted(mine);
    mine.gain.connect(audio.destination);
    if (answered) hum(mine);
    show('starting', words('starting'));
    setTimeout(function () {
      if (talk === mine && audio.state !== 'running') show('paused', words('paused'));
    }, 1000);
    audio.resume().then(function () {
      return audio.audioWorklet.addModule(URL.createObjectURL(new Blob([WORKLET], { type: 'text/javascript' })));
    }).then(function () {
      mine.ready = true;
      open(mine);
    }).catch(function () { if (talk === mine) stop(words('mute')); });
    screenOn();
  }

  // The app's page is frozen when hidden unless it plays something: a tone nobody hears.
  function hum(mine) {
    var tone = mine.audio.createOscillator();
    var gain = mine.audio.createGain();
    tone.frequency.value = 30;
    gain.gain.value = 0.002;
    tone.connect(gain).connect(mine.audio.destination);
    tone.start();
  }

  // The microphone and the line, also after a pause.
  function open(mine) {
    if (talk !== mine || !mine.ready || mine.paused) return;
    if (bedtime(mine)) { sleep(mine); return; }
    if (!allowed) { pause(words('headphones')); return; }
    if (leftAlone()) { pause(words('paused')); return; }  // the browser held its sound back
    if (mine.muted) { connect(mine); return; }
    openMic(mine).then(function (opened) { if (opened) connect(mine); }, blocked(mine));
  }

  function blocked(mine) { return function () { if (talk === mine) giveUp(mine, words('blocked')); }; }

  // `why` when it ended by itself: that stays on screen, after three low beeps. `tapped`: they
  // ended it, so what they heard it take still goes (#6609).
  function stop(why, tapped) {
    var mine = talk;
    if (!mine) return;
    talk = null;
    leave(mine, tapped);
    clearTimeout(mine.deadline);
    hangUp(mine);
    closeMic(mine);
    write(sessionStorage, KEPT, null);
    if (mine.lock) mine.lock.release();
    beep(mine, 330);
    if (why) { beep(mine, 330, 0.3); beep(mine, 330, 0.6); }
    setTimeout(function () { mine.audio.close(); }, 1000);
    show('', why);
    if (why) document.addEventListener('pointerdown', function () { if (!talk) show('', ''); }, { once: true });
  }

  // It cannot go on by itself. Nobody is at the kitchen's tablet to start it again.
  function giveUp(mine, why) {
    if (!mine.kitchen) { stop(why); return; }
    mine.id = '';
    mine.tapped = false;
    pause(why);
    mine.retry = setTimeout(function () { goOn(); }, MINUTE);
  }

  function pause(why) {
    var mine = talk;
    if (!mine) return;
    mine.downAt = lastLive();
    mine.paused = why;
    clearTimeout(mine.deadline);
    mine.deadline = 0;
    hangUp(mine);
    closeMic(mine);
    show('paused', why);
  }

  // `since`: it goes on by itself, and its minute runs from then until it listens.
  function goOn(since) {
    if (!talk || !talk.paused) return;
    talk.paused = '';
    talk.asleep = false;
    fresh(talk);
    talk.downAt = since || 0;
    show('starting', words('starting'));
    open(talk);
  }

  // ---- a talk left alone (#6541): after a minute only a person starts it again

  // Paused, without its line, or on a page that slept with the line still open. An open
  // microphone's sound shows that the page runs. A muted call has none, and a hidden page's
  // timers may run only once a minute, so it is given two.
  function lastLive() {
    var now = Date.now();
    return talk.downAt || (now - ranAt > (talk.track ? 1 : 2) * MINUTE ? ranAt : now);
  }

  // The kitchen's starts by itself whatever its age.
  function leftAlone() { return !talk.kitchen && Date.now() - lastLive() > MINUTE; }

  // A person wants it now.
  function fresh(mine) {
    mine.downAt = 0;
    ranAt = Date.now();
  }

  function tick() {
    if (talk && !talk.paused && !talk.downAt && leftAlone()) pause(words('paused'));
    ranAt = Date.now();
    clock();
  }

  // ---- the kitchen's night

  function night() {
    var ends = /^(\d\d):(\d\d)-(\d\d):(\d\d)$/.exec((root() && root().dataset.voiceKitchen) || '');
    if (!ends) return false;
    var from = +ends[1] * 60 + +ends[2], to = +ends[3] * 60 + +ends[4];
    var now = new Date(), at = now.getHours() * 60 + now.getMinutes();
    return from < to ? at >= from && at < to : at >= from || at < to;
  }

  // `tapped`: somebody opened a talk at night, which goes on until it rests.
  function bedtime(mine) { return mine.kitchen && !mine.tapped && night(); }

  // The microphone is closed, and sound that has not left the page never does.
  function sleep(mine) {
    leave(mine);
    mine.id = '';
    pause(words('night'));
    mine.asleep = true;
  }

  function clock() {
    if (!talk || !talk.kitchen) return;
    if (bedtime(talk)) { if (!talk.asleep) sleep(talk); }
    else if (talk.asleep) goOn();
  }

  function keep() {
    if (talk) write(sessionStorage, KEPT, JSON.stringify({ id: talk.id, muted: talk.muted, at: lastLive() }));
  }

  function screenOn() {
    var mine = talk;
    if (!mine || mine.lock || document.hidden || !navigator.wakeLock) return;
    navigator.wakeLock.request('screen').then(function (lock) {
      if (talk !== mine) { lock.release(); return; }
      mine.lock = lock;
      lock.addEventListener('release', function () { mine.lock = null; });
    }, function () { /* the screen may go dark */ });
  }

  // ---- the microphone

  // With echo cancelling, as it listens while it talks. In the kitchen they call from across
  // the room, which the browser's filters take for noise: there it is plain, and `hear` sends
  // silence while the voice speaks, so only a tap stops it. False when another one was asked
  // for before the browser gave this one.
  function openMic(mine) {
    var ask = mine.micAsk += 1;
    function stale() { return talk !== mine || mine.micAsk !== ask; }
    return mics.micSettings().then(function (wanted) {
      wanted.echoCancellation = wanted.noiseSuppression = wanted.autoGainControl = !mine.kitchen;
      mine.device = (wanted.deviceId && wanted.deviceId.exact) || '';
      return mics.openMic(wanted);
    }).then(function (opened) {
      var track = opened.stream.getAudioTracks()[0];
      if (stale()) { track.stop(); return false; }
      closeMic(mine);
      mine.track = track;
      mine.mic = track.label || 'unnamed';
      mine.source = mine.audio.createMediaStreamSource(opened.stream);
      mine.node = new AudioWorkletNode(mine.audio, 'agentdeck-voice');
      mine.node.port.onmessage = function (event) {
        if (typeof event.data === 'number') tell(mine, { type: 'played', n: mine.ends.shift() });
        else hear(mine, event.data);
      };
      mine.source.connect(mine.node);
      track.addEventListener('ended', function () {
        if (talk === mine && mine.track === track) openMic(mine).catch(blocked(mine));
      });
      return true;
    }, function (why) {
      if (stale()) return false;
      throw why;
    });
  }

  // The server is told: it must not take the missing sound for silence.
  function closeMic(mine) {
    mine.micAsk += 1;
    if (!mine.track) return;
    tell(mine, { type: 'mic_off' });
    mine.source.disconnect();
    mine.node.port.onmessage = null;
    mine.track.stop();
    mine.source = mine.track = mine.node = null;
    mine.ends.splice(0).forEach(function (n) { tell(mine, { type: 'played', n: n }); });
    mine.held = [];
  }

  // `asked`: what the server is told once the microphone is open again.
  function mute(asked) {
    var mine = talk;
    mine.muted = !mine.muted;
    keep();
    if (mine.muted) { closeMic(mine); idle(); return; }
    show('starting', words('starting'));
    openMic(mine).then(function (opened) {
      if (!opened) return;
      tell(mine, { type: asked });
      idle();
    }, blocked(mine));
  }

  function hear(mine, sound) {
    if (!mine.hears) return;
    if (leftAlone()) { tick(); return; }  // the page wakes: this was heard before it slept
    ranAt = Date.now();
    if (bedtime(mine)) { sleep(mine); return; }
    if (mine.kitchen && (mine.playing.length || Date.now() - mine.saidAt < ECHO_MS)) {
      sound = new ArrayBuffer(sound.byteLength);
    }
    mine.held.push(sound);
    if (mine.rests) {
      var samples = Float32Array.from(new Int16Array(sound), function (one) { return one / 32768; });
      if (mine.gate.loud(mine.rumble.level(samples), false)) mine.after = AFTER;
      else if (mine.after) mine.after -= 1;
      if (!mine.after) {
        if (mine.held.length > BEFORE) mine.held.shift();
        return;
      }
    }
    mine.held.splice(0).forEach(function (one) { put(mine, one); });
  }

  function rest(mine, on) {
    if (on && !mine.rests) {
      mine.gate = new mics.Gate(CHUNK_MS);
      mine.rumble = new mics.Rumble(16000);
      mine.after = AFTER;  // what is being said now goes on
    }
    mine.rests = on;
    mine.held = [];
  }

  // ---- the line

  function tell(mine, message) {
    if (mine.line && mine.line.readyState === 1) put(mine, JSON.stringify(message));
  }

  // In order, and only a second's worth at a time to the browser: what it has it always sends.
  function put(mine, message) {
    mine.out.push(message);
    flush(mine);
  }

  function flush(mine) {
    clearTimeout(mine.flushing);
    if (!mine.line) return;
    while (mine.out.length && mine.line.bufferedAmount < GIVEN) mine.line.send(mine.out.shift());
    if (mine.out.length * CHUNK_MS > STUCK_MS) lost(mine);
    else if (mine.out.length) mine.flushing = setTimeout(flush, 100, mine);
  }

  // The talk is over, ahead of anything that still waits to be sent.
  function leave(mine, tapped) {
    if (mine.line && mine.line.readyState === 1) mine.line.send(JSON.stringify({ type: 'end', tapped: tapped }));
  }

  // Tried again for a minute, by the clock from when it was lost.
  function connect(mine) {
    hangUp(mine);
    mine.deadline = mine.deadline || setTimeout(function () {
      if (talk === mine) giveUp(mine, words('gone'));
    }, MINUTE);
    var query = new URLSearchParams({ resume: mine.id, mic: mine.mic });
    if (mine.again) query.set('again', '1');
    if (mine.kitchen && !mine.pressed) query.set('auto', '1');  // nobody asked for the talk
    var line = mine.line = new WebSocket(
      location.origin.replace(/^http/, 'ws') + root().dataset.voiceLive + '?' + query);
    line.onopen = function () {
      if (mine.line !== line) return;
      tell(mine, { type: 'interrupts', on: read(localStorage, OVER) !== '1' });
      if (mine.pressed) tell(mine, { type: 'press' });
      if (mine.muted) tell(mine, { type: 'mic_off' });
    };
    line.onmessage = function (event) { if (mine.line === line) take(mine, JSON.parse(event.data)); };
    line.onclose = function () { if (mine.line === line) lost(mine); };
  }

  function hangUp(mine) {
    clearTimeout(mine.retry);
    clearTimeout(mine.flushing);
    mine.out = [];
    var line = mine.line;
    mine.line = null;
    mine.hears = false;
    silence(mine);
    if (line) line.close();
  }

  function lost(mine) {
    if (talk !== mine) return;
    if (mine.hears && !mine.rests) beep(mine, 330);
    mine.downAt = lastLive();
    hangUp(mine);
    show('starting', words('lost'));
    mine.retry = setTimeout(function () {
      if (leftAlone()) giveUp(mine, words('gone'));
      else connect(mine);
    }, RETRY_MS);
  }

  function take(mine, message) {
    var kind = message.type;
    if (kind === 'started') { mine.id = message.id; mine.again = false; keep(); }
    else if (kind === 'listening') {
      clearTimeout(mine.deadline);
      mine.deadline = mine.downAt = 0;
      mine.hears = true;
      rest(mine, false);  // `resting` follows when it rests
      idle();
    }
    else if (kind === 'resting' || kind === 'awake') {
      rest(mine, kind === 'resting');
      if (kind === 'awake' && message.beep) mine.pressed = false;  // it was told, and heard
      if (mine.rests && !mine.pressed) mine.tapped = false;
      if (bedtime(mine)) { sleep(mine); return; }
      if (message.beep && !mine.muted) beep(mine, mine.rests ? 330 : 880);
      idle();
    }
    else if (kind === 'say') say(mine, message);
    else if (kind === 'stop') { silence(mine); idle(); }
    else if (kind === 'hearing') {
      mine.gain.gain.value = message.duck ? 0.25 : 1;
      if (message.on) show('hearing', words('hearing'));
      else if (mine.playing.length) idle();
      else show('thinking', words('thinking'));
    }
    else if (kind === 'you') said('you', message.text, message.n);
    else if (kind === 'status') {
      idle();
      if (words(message.text)) show(shown[0], words(message.text));
    }
    else if (kind === 'ended') {
      if (mine.kitchen && message.reason === 'changed') { mine.id = ''; connect(mine); return; }
      giveUp(mine, [message.reason === 'taken' ? words('taken') : mine.kitchen ? words('fell') : '',
        message.text].filter(Boolean).join(' · '));
    }
    else if (kind === 'fallback') fell(mine, message);
  }

  // The server gave the talk up. Its last words are heard and shown, and then a new one is
  // asked for, once a minute at most. A tablet nobody was talking to only shows it.
  function fell(mine, message) {
    var again = Date.now() - fellAt > MINUTE;
    var last = message.text || words('fell');
    var aloud = !mine.kitchen || (mine.hears && !mine.rests);
    fellAt = Date.now();
    hangUp(mine);
    closeMic(mine);
    said('voice', last);
    show('starting', words(again ? 'again' : 'fell'));
    function next() {
      if (talk !== mine) return;
      if (!again) { giveUp(mine, words('fell') + ' · ' + last); return; }
      mine.again = true;
      open(mine);
    }
    if (!aloud) next();
    else if (message.wav) sound(mine, message.wav).then(function (buffer) { play(mine, buffer, next); }, next);
    else speak(last, next);
  }

  // The deck cannot make sound: the phone's own voice says it.
  function speak(last, then) {
    var done = false;
    function once() { if (!done) { done = true; then(); } }
    setTimeout(once, 6000);
    if (!window.speechSynthesis) return;
    var own = new SpeechSynthesisUtterance(last);
    own.lang = 'fi-FI';
    own.onend = once;
    window.speechSynthesis.speak(own);
  }

  // ---- the loudspeaker

  function sound(mine, wav) {
    var raw = Uint8Array.from(atob(wav), function (c) { return c.charCodeAt(0); });
    return mine.audio.decodeAudioData(raw.buffer);
  }

  function play(mine, buffer, then) {
    var source = mine.audio.createBufferSource();
    var at = Math.max(mine.audio.currentTime + 0.02, mine.nextAt);
    source.buffer = buffer;
    source.connect(mine.gain);
    mine.nextAt = at + buffer.duration + 0.08;
    mine.playing.push(source);
    source.onended = function () {
      mine.playing.splice(mine.playing.indexOf(source), 1);
      mine.saidAt = Date.now();
      then();
    };
    source.start(at);
  }

  // In the order they came. "played" is only for one heard to its end, and goes behind the
  // sound heard before it, so that the server knows what was said after it.
  function say(mine, message) {
    var era = mine.era;
    mine.chain = mine.chain.then(function () { return sound(mine, message.wav); }).then(function (buffer) {
      if (era !== mine.era) return;
      play(mine, buffer, function () {
        if (mine.node) { mine.ends.push(message.n); mine.node.port.postMessage(message.n); }
        else tell(mine, { type: 'played', n: message.n });
        if (!mine.playing.length) idle();
      });
      said('voice', message.text);
      mine.saying = message.text;
      idle();
    }).catch(function () { if (era === mine.era) tell(mine, { type: 'failed' }); });
  }

  function silence(mine) {
    mine.era += 1;
    mine.nextAt = 0;
    mine.gain.gain.value = 1;
    if (mine.playing.length) mine.saidAt = Date.now();
    mine.playing.splice(0).forEach(function (source) {
      source.onended = null;
      source.stop();
    });
  }

  // ---- the page

  function wanted(mine) {
    mine.pressed = true;
    mine.tapped = night();
  }

  // "Listen to me now": the headset's button, the kitchen's 🎧 and the button of the page
  // around the kitchen's. `call`: it came as a drop of the headset's call link, which is a
  // press only on the microphone open here. One made while the line is lost waits for it.
  function press(call) {
    var mine = talk;
    if (!mine) { start({ pressed: true }); return; }
    if ((call && !mine.track) || !allowed) return;
    if (mine.audio.state !== 'running') { fresh(mine); mine.audio.resume(); }
    wanted(mine);
    if (mine.paused) { goOn(); return; }
    if (!mine.hears) return;
    if (mine.muted) { mute('press'); return; }
    tell(mine, { type: 'press' });
  }

  function tap(button) {
    var mine = talk;
    if (kitchen()) press(false);
    else if (!mine) start({});
    else if (mine.paused) { mine.audio.resume(); goOn(); }
    else if (mine.audio.state !== 'running') { fresh(mine); mine.audio.resume().then(idle); }
    else if (button === part('start')) stop('', true);
    else if (!mine.hears) return;
    else if (mine.rests && !mine.muted) tell(mine, { type: 'listen' });
    else mute('listen');
  }

  // Before every other script's: in the deck chat 🎤 is dictation too, for the side chat.
  document.addEventListener('click', function (event) {
    var button = event.target.closest && event.target.closest('[data-voice-start], [data-voice-mute], [data-voice-over]');
    var menu = part('menu');
    if (menu && !(button && button === part('mute') && held === 'open')) {
      if (!menu.contains(event.target) || button) menu.hidden = true;
    }
    if (!button || !root() || !root().contains(button)) return;
    if (button !== part('over') && held !== 'open') {
      if (!here() || (!talk && button === part('mute') && button.getAttribute('aria-pressed') === 'true')) return;
    }
    event.preventDefault();
    event.stopImmediatePropagation();
    if (held === 'open') { held = 0; return; }  // the finger that held 🎤 is lifted
    if (button !== part('over')) { tap(button); return; }
    write(localStorage, OVER, read(localStorage, OVER) === '1' ? null : '1');
    show(shown[0], shown[1]);
    if (talk) tell(talk, { type: 'interrupts', on: read(localStorage, OVER) !== '1' });
  }, true);

  // 🎤 held down opens its menu.
  var held = 0;
  function letGo() { if (held !== 'open') { clearTimeout(held); held = 0; } }
  document.addEventListener('pointerdown', function (event) {
    letGo();
    held = 0;
    if (!part('menu') || !part('mute') || !part('mute').contains(event.target)) return;
    held = setTimeout(function () { held = 'open'; part('menu').hidden = false; }, HOLD_MS);
  }, true);
  document.addEventListener('pointerup', letGo, true);
  document.addEventListener('pointercancel', letGo, true);
  document.addEventListener('contextmenu', function (event) {
    if (part('menu') && part('mute') && part('mute').contains(event.target)) event.preventDefault();
  });

  navigator.mediaDevices.addEventListener('devicechange', function () {
    var mine = talk;
    if (!mine || !mine.track) return;
    mics.micSettings().then(function (asked) {
      var device = (asked.deviceId && asked.deviceId.exact) || '';
      if (talk === mine && mine.track && device !== mine.device) openMic(mine).catch(blocked(mine));
    });
  });
  document.addEventListener('visibilitychange', function () {
    if (!talk || document.hidden) return;
    screenOn();
    if (talk.audio.state !== 'running') talk.audio.resume();
    tick();
  });
  setInterval(tick, 20000);
  window.addEventListener('pagehide', keep);

  // The Android app's answers and presses; `voice/voice_mode.js` tells it they were taken.
  document.addEventListener('agentdeck-app-background-voice', function (event) {
    allowed = !!event.detail && event.detail.allowed === true;
    if (!answered) { answered = true; if (talk) hum(talk); }
    if (!talk) return;
    if (!allowed) pause(words('headphones'));
    else if (talk.paused !== words('headphones')) return;
    else if (leftAlone()) pause(words('paused'));
    else goOn(talk.downAt);
  });
  document.addEventListener('agentdeck-app-press', function (event) {
    if (talk) press(!!event.detail && event.detail.call === true);
  });

  // Another chat opened in this one's place, or the box turned to the side chat: the talk ends.
  function moved() {
    if (talk && !here()) stop('');
    else show(shown[0], shown[1]);
  }
  document.addEventListener('agentdeck:session-navigation', moved);
  document.addEventListener('agentdeck:side-mode', moved);

  // A reload for a new version waits for a talk, and for the black screen of a phone in a
  // pocket. The kitchen's goes on by itself after one, so there only for what is being said.
  window.AgentDeckVoiceHoldsReload = function () {
    if (document.documentElement.classList.contains('pocket-on')) return true;
    return !!talk && !(talk.kitchen && (talk.rests || talk.paused));
  };

  // The deck chat opens another chat: once its reply has been read. False: go now.
  window.AgentDeckVoiceJump = function (jump, go) {
    var mine = talk;
    if (!mine) return false;
    var asked = Date.now(), busyAt = asked;
    mine.jump = go;
    (function look() {
      if (mine.jump !== go) return;  // asked to go elsewhere since
      if (talk !== mine) { if (here()) go(); return; }
      var tag = document.querySelector('#session-status .status-tag');
      if (mine.playing.length || (tag && tag.classList.contains('thinking'))) busyAt = Date.now();
      if (Date.now() - busyAt > JUMP_QUIET_MS || Date.now() - asked > JUMP_WAIT_MS) go();
      else setTimeout(look, 250);
    })();
    return true;
  };

  window.AgentDeckVoice = { press: press };

  // On arriving: the talk the page before this one had, when that was live less than a minute ago,
  // the kitchen's own, or the one the address asks for (the app's "Deck chat 🎙").
  function arrive() {
    var query = new URLSearchParams(location.search);
    var asked = query.get('voice') === 'on', kept = null;
    if (!root()) {
      if (window.top === window) write(sessionStorage, KEPT, null);
      return;
    }
    show('', '');
    if (!here()) return;
    if (asked) {
      query.delete('voice');
      history.replaceState(history.state, '', location.pathname + (query.size ? '?' + query : '') + location.hash);
    }
    try { kept = JSON.parse(read(sessionStorage, KEPT)); } catch (e) { /* none */ }
    if (!kept || !kept.id || Date.now() - kept.at > MINUTE) kept = null;
    if (kept || asked || kitchen()) {
      start({ resume: kept && kept.id, since: kept && !asked && kept.at, muted: kept && kept.muted && !asked });
    }
  }
  if (document.readyState === 'complete') arrive();
  else document.addEventListener('DOMContentLoaded', arrive);
})();
