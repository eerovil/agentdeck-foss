// The voice conversation (#5767): in the deck chat 🎧 opens one live talk instead of
// reading the chat aloud. The page is only the microphone and the loudspeaker: it streams
// what it hears to `/api/voice/talk` and plays the sentences it gets back. When to talk,
// when to stop and what to pass on to the deck chat is the server's (`voice_talk.py`).
//
// It is the deck chat's only voice mode (#6348): voice mode (voice_mode.js) never starts
// there and hands every start over (`only`). The two never run together. Another chat opened
// in the deck chat's place, or its side chat, goes on in voice mode, and the way back in the conversation. When
// the server gives one up a new one starts, once a minute at most; one that cannot come back
// ends with three low beeps and says so until the next tap. While it runs the page carries
// voice mode's own marks (`voice-on`, 🎧's and 🎤's states, the status bubble), so pocket
// mode, "Stay on deck chat" and the stream kept open on a hidden page work as with it.
//
// A lost line is tried again for a minute with the conversation's id. A 🎤 tap turns the
// microphone off and on while it runs. After eight seconds with nothing said the server
// rests (`resting`): "Hey Jarvis" or a 🎤 tap opens it again, and until then only what is
// louder than the room is sent. In the Android app it keeps voice mode's rule: no
// microphone in the background without headphones.
(function () {
  'use strict';

  var OVER_KEY = 'agentdeck:voice-talk-no-interrupt';
  // This tab's conversation, for the page loaded next.
  var KEPT_KEY = 'agentdeck.voiceTalk';
  var RETRY_MS = 1500;
  var LOST_MS = 60000;
  // How long its last words show when they cannot be spoken.
  var READ_MS = 6000;
  // A jump the deck chat asked for waits for its reply to be read: this much quiet.
  var JUMP_QUIET_MS = 4000;
  var JUMP_WAIT_MS = 90000;
  // Sound the browser starts without a tap has started by then.
  var START_MS = 1000;
  // More sound than this waiting to be sent (twelve seconds): the line counts as lost, so the
  // server cancels what it was about to send, as words may be missing.
  var MAX_WAITING = 400000;
  // Resting, as voice mode waits for its name (`WAKE_BEFORE_MS`): this much sound from
  // before the first loud moment goes too, and this much after the last one.
  var CHUNK_MS = 32;
  var BEFORE = Math.ceil(1300 / CHUNK_MS);
  var AFTER = Math.ceil(1200 / CHUNK_MS);
  var IN_APP = / AgentDeckApp\b/.test(navigator.userAgent);
  var ENDED = {
    taken: 'Voice moved to another phone'
  };

  // Sound from the microphone as 16 kHz 16-bit samples, about 32 ms at a time. A message to
  // it comes back behind the sound heard before it.
  var WORKLET = 'class Mic extends AudioWorkletProcessor {' +
    'constructor() { super(); this.kept = new Float32Array(0);' +
    'this.port.onmessage = (event) => { this.give(1); this.port.postMessage(event.data); }; }' +
    'process(inputs) { const heard = inputs[0][0]; if (!heard) return true;' +
    'const all = new Float32Array(this.kept.length + heard.length);' +
    'all.set(this.kept); all.set(heard, this.kept.length);' +
    'this.kept = all; this.give(512); return true; }' +
    'give(least) { const all = this.kept;' +
    'const step = sampleRate / 16000, n = Math.floor(all.length / step);' +
    'if (n < least) return;' +
    'const out = new Int16Array(n);' +
    'for (let k = 0; k < n; k++) { const from = Math.floor(k * step);' +
    'const to = Math.max(from + 1, Math.floor((k + 1) * step)); let sum = 0;' +
    'for (let j = from; j < to; j++) sum += all[j];' +
    'out[k] = Math.max(-1, Math.min(1, sum / (to - from))) * 32767; }' +
    'this.kept = all.slice(Math.floor(n * step));' +
    'this.port.postMessage(out.buffer, [out.buffer]); } }' +
    'registerProcessor("agentdeck-mic", Mic);';

  var Context = window.AudioContext || window.webkitAudioContext;
  var shared = window.AgentDeckDictation;
  var worklet = '';
  // The running conversation: everything that belongs to one 🎧 tap.
  var talk = null;
  var allowed = !IN_APP;  // the Android app says when voice may go on

  function stored(key) { try { return localStorage.getItem(key) === '1'; } catch (e) { return false; } }
  function store(key, yes) {
    try { if (yes) localStorage.setItem(key, '1'); else localStorage.removeItem(key); } catch (e) { /* this page only */ }
  }
  function detail() { return document.querySelector('.session-detail[data-deck-chat], .session-detail[data-family-talk]'); }
  // Whether `form` is the deck chat's own, where the conversation is the only voice mode. The
  // side chat's words are voice mode's.
  function only(form) {
    var chat = detail();
    var side = window.agentdeckSidePanel;
    return !!(form && chat && chat.contains(form) && chat.hasAttribute('data-deck-chat') &&
      !(side && side.mode() === 'side'));
  }
  function family() { return detail() && detail().dataset.familyTalk; }
  function night() { return family() && window.agentdeckVoiceMode.quietNight(); }
  function checkNight() {
    if (!talk || !talk.family) return;
    if (night()) voiceMode('');
    else if (Date.now() >= talk.nightAt) {
      // The tablet slept through the night. Start over waiting for the name.
      stop('');
      if (!start()) voiceMode('');
    }
  }
  document.addEventListener('visibilitychange', checkNight);
  window.addEventListener('pageshow', checkNight);
  function part(selector) {
    var chat = detail();
    return chat && chat.querySelector('form.inject-form ' + selector);
  }

  // Whether 🎧 opens the conversation here.
  function here() {
    var hold = window.AgentDeckDeckVoiceHold;
    var side = window.agentdeckSidePanel;  // words for the side chat are voice mode's
    return !!(shared && Context && window.AudioWorkletNode && window.WebSocket &&
      part('.voice-control[data-host-speech] [data-voice-button]') &&
      (family() ? !night() : !document.querySelector('[data-kiosk]')) && !(hold && hold.heldAbove()) &&
      !(side && side.mode() === 'side'));
  }

  // ---- what the page shows --------------------------------------------------

  function status(text) {
    var bubble = part('.voice-control .speech-status');
    if (!bubble) return;
    bubble.textContent = text;
    bubble.hidden = !text;
    bubble.style.right = '';
    var left = text ? bubble.getBoundingClientRect().left : 8;
    if (left < 8) bubble.style.right = (left - 8) + 'px';
  }

  function show(mode, text) {
    var button = part('[data-voice-button]');
    var mic = part('[data-voice-mic]');
    var on = mode !== 'off';
    var hears = on && !!talk && talk.hears && !talk.muted;
    if (button) {
      button.setAttribute('aria-pressed', on ? 'true' : 'false');
      if (on) button.setAttribute('data-voice-state', mode);
      else button.removeAttribute('data-voice-state');
      button.title = family() ? 'Puhetila' : on ? 'Talking with the deck chat · tap to stop' : 'Talk with the deck chat';
    }
    if (mic) {
      mic.toggleAttribute('data-voice-hears', hears);
      if (hears && mode === 'waiting') mic.setAttribute('data-voice-state', 'waiting');
      else if (hears && mode === 'listening') mic.setAttribute('data-voice-state', 'listening');
      else mic.removeAttribute('data-voice-state');
      mic.title = hears && talk.rests ? 'Tap to talk, or say “Hey Jarvis” · hold for the menu' : on ? 'Tap to turn the microphone off or on · hold for the menu' : 'Tap to talk · hold for the menu';
    }
    document.documentElement.classList.toggle('voice-on', on);
    document.dispatchEvent(new CustomEvent('agentdeck:voice-state', { detail: { mode: mode } }));
    if (text !== undefined) status(text);
  }

  function resting() {
    if (!talk) return;
    if (!talk.hears) return;
    if (talk.rests && !talk.muted) { show('waiting', talk.family ? 'Sano Alexa tai napauta 🎧' : 'Say “Hey Jarvis” or tap 🎤'); return; }
    show(talk.playing.length ? 'speaking' : 'listening', talk.muted ? 'Microphone off · tap 🎤' : talk.family ? 'Kuuntelen' : 'Listening');
  }

  function beep(mine, freq, after) {
    try {
      var tone = mine.audio.createOscillator();
      var gain = mine.audio.createGain();
      var now = mine.audio.currentTime + (after || 0);
      tone.frequency.value = freq;
      gain.gain.setValueAtTime(0.0001, now);
      gain.gain.exponentialRampToValueAtTime(0.6, now + 0.02);
      gain.gain.exponentialRampToValueAtTime(0.0001, now + 0.18);
      tone.connect(gain).connect(mine.audio.destination);
      tone.start(now);
      tone.stop(now + 0.2);
    } catch (e) { /* no sound here */ }
  }

  // ---- on and off -----------------------------------------------------------

  // Runs inside the tap, which is what lets a phone play and record. `resume` is the id
  // of the conversation the page before this one had. `muted`: 🎤 was off there, or in the
  // voice mode this takes over from, and only a tap opens it (#6348).
  function start(resume, muted) {
    if (talk) return true;
    if (!here()) return false;
    var audio;
    try { audio = new Context({ latencyHint: 'interactive' }); } catch (e) { return false; }
    var mode = window.agentdeckVoiceMode;
    if (mode && mode.off) mode.off();
    var mine = talk = {
      family: family(), id: resume || '', key: detail().dataset.sessionKey, audio: audio, gain: audio.createGain(),
      playing: [], nextAt: 0, era: 0, chain: Promise.resolve(), hears: false, muted: !!muted, mic: 'off',
      lostAt: 0, deadline: 0, saidAt: 0, micAsk: 0, ends: [],
      rests: false, held: [], after: 0
    };
    if (mine.family) {
      var remaining = window.agentdeckVoiceMode.untilNight();
      mine.nightAt = remaining ? Date.now() + remaining : Infinity;
      if (remaining) mine.nightTimer = setTimeout(checkNight, remaining);
    }
    mine.gain.connect(audio.destination);
    show('starting', mine.family ? 'Käynnistyy…' : 'Starting…');
    keep();
    wake();
    if (IN_APP) hum(mine);
    var running = audio.resume ? audio.resume() : Promise.resolve();
    setTimeout(function () {
      if (talk === mine && mine.family && audio.state !== 'running') voiceMode('');
      else if (talk === mine && audio.state !== 'running') show('starting', 'Paused · tap 🎧 to go on');
    }, START_MS);
    running.then(function () {
      return audio.audioWorklet.addModule(worklet = worklet ||
        URL.createObjectURL(new Blob([WORKLET], { type: 'text/javascript' })));
    }).then(function () {
      if (talk !== mine) return;
      mine.ready = true;
      goOn(mine);
    }).catch(function () { if (talk === mine) { if (mine.family) voiceMode(''); else stop('Voice can’t play audio here'); } });
    return true;
  }

  // The microphone and the line, opened again after each pause.
  function goOn(mine) {
    if (talk !== mine || !mine.ready) return;
    if (!allowed) { pause(mine); return; }
    mine.paused = false;
    if (mine.muted) { connect(mine); return; }
    openMic(mine).then(function (opened) { if (opened) connect(mine); }, function () {
      if (talk === mine) stop('Microphone blocked');
    });
  }

  function pause(mine) {
    mine.paused = true;
    mine.lostAt = 0;
    onLine(mine);
    closeLine(mine);
    closeMic(mine);
    show('paused', 'Paused · no headphones in background');
  }

  function stop(why) {
    var mine = talk;
    if (!mine) return;
    talk = null;
    clearTimeout(mine.nightTimer);
    tell(mine, { type: 'end' });
    onLine(mine);
    closeLine(mine);
    closeMic(mine);
    try { sessionStorage.removeItem(KEPT_KEY); } catch (e) { /* not stored */ }
    if (mine.lock) mine.lock.release().catch(function () { /* gone */ });
    // The last beep is heard out. Three when it ended by itself, whose reason stays shown.
    beep(mine, 330);
    if (why) { beep(mine, 330, 0.3); beep(mine, 330, 0.6); }
    setTimeout(function () { mine.audio.close().catch(function () { /* closed */ }); }, why ? 1000 : 400);
    if (mine.jump) setTimeout(mine.jump, 0);
    show('off', why || '');
    if (why) tellUntilTap();
  }

  function tellUntilTap() {
    document.addEventListener('pointerdown', function () {
      if (!document.documentElement.classList.contains('voice-on')) status('');
    }, { once: true, capture: true });
  }

  // The family's, and the side chat's: voice mode in its place, 🎧 and 🎤 both on (`carryOn` in voice_mode.js).
  function voiceMode(why, muted) {
    stop(why);
    var mode = window.agentdeckVoiceMode;
    if (mode && mode.start) mode.start(muted);
  }

  function keep() {
    if (!talk || talk.family) return;
    try { sessionStorage.setItem(KEPT_KEY, JSON.stringify({ id: talk.id, muted: talk.muted, at: Date.now() })); } catch (e) { /* this page only */ }
  }

  function wake() {
    var mine = talk;
    if (!mine || mine.lock || document.hidden || !navigator.wakeLock) return;
    navigator.wakeLock.request('screen').then(function (lock) {
      if (talk !== mine) { lock.release(); return; }
      mine.lock = lock;
      lock.addEventListener('release', function () { mine.lock = null; });
    }).catch(function () { /* the screen may go dark */ });
  }

  // The Android app's page is frozen when hidden unless it plays something: voice mode's
  // own inaudible 30 Hz tone (#4958).
  function hum(mine) {
    var tone = mine.audio.createOscillator();
    var gain = mine.audio.createGain();
    tone.frequency.value = 30;
    gain.gain.value = 0.002;
    tone.connect(gain).connect(mine.audio.destination);
    tone.start();
  }

  // ---- the microphone -------------------------------------------------------

  // Always with echo cancelling, unlike voice mode's: it listens while it talks. False
  // when it was closed, or asked for again, before the browser gave it. One that replaces
  // another (a headset change) leaves a gap, which the server must not take for silence.
  function openMic(mine) {
    if (mine.track) tell(mine, { type: 'mic_off' });
    var ask = mine.micAsk += 1;
    function stale() { return talk !== mine || mine.micAsk !== ask; }
    return shared.micSettings().then(function (audio) {
      audio.echoCancellation = audio.noiseSuppression = audio.autoGainControl = true;
      mine.wanted = (audio.deviceId && audio.deviceId.exact) || '';
      return shared.openMic(audio);
    }).then(function (opened) {
      var track = opened.stream.getAudioTracks()[0];
      if (stale()) { track.stop(); return false; }
      if (mine.track) tell(mine, { type: 'mic_off' });
      closeMic(mine);
      mine.track = track;
      mine.mic = (track.label || 'unnamed') + (opened.missed ? ' · not the headset asked for' : '');
      mine.source = mine.audio.createMediaStreamSource(opened.stream);
      mine.node = new AudioWorkletNode(mine.audio, 'agentdeck-mic');
      mine.node.port.onmessage = function (event) {
        if (typeof event.data === 'number') played(mine, mine.ends.shift());
        else hear(mine, event.data);
      };
      mine.source.connect(mine.node);
      track.addEventListener('ended', function () { if (talk === mine && mine.track === track) goOn(mine); });
      return true;
    }).catch(function (why) {
      if (stale()) return false;
      throw why;
    });
  }

  function closeMic(mine) {
    mine.micAsk += 1;
    if (mine.source) mine.source.disconnect();
    if (mine.track) mine.track.stop();
    if (mine.node) mine.node.port.onmessage = null;
    mine.source = mine.track = mine.node = null;
    mine.ends.splice(0).forEach(function (n) { played(mine, n); });
    mine.held = [];
  }

  // 🎤 off closes the microphone, and the server is told: it must not take the missing
  // sound for silence and send what it was about to.
  function mute(mine, pressed) {
    mine.muted = !mine.muted;
    if (mine.muted) {
      tell(mine, { type: 'mic_off' });
      closeMic(mine);
      mine.gain.gain.value = 1;
      resting();
      return;
    }
    status('Starting…');
    openMic(mine).then(function (opened) {
      if (!opened) return;
      if (pressed) tellPress(mine);
      else tell(mine, { type: 'listen' });
      resting();
    }, function () {
      if (talk === mine) stop('Microphone blocked');
    });
  }

  function hear(mine, sound) {
    if (!mine.hears || !mine.line) return;
    if (mine.family && Date.now() >= mine.nightAt) { checkNight(); return; }
    if (mine.line.bufferedAmount > MAX_WAITING) { lost(mine, 'sound stuck'); return; }
    if (mine.rests) {
      mine.held.push(sound);
      if (loud(mine, sound)) mine.after = AFTER;
      else {
        if (mine.after) mine.after -= 1;
        var line = mine.gate.line();
        if (!mine.quiet || mine.gate.last / line > mine.quiet.level / mine.quiet.line) {
          mine.quiet = { type: 'kept_back', level: mine.gate.last, line: line };
        }
      }
      if (!mine.after) {
        if (mine.held.length > BEFORE) mine.held.shift();
        return;
      }
      sendHeld(mine);
      return;
    }
    mine.line.send(sound);
  }

  // The room is learned all the time, as a phrase's end is the server's to find: a steady
  // noise would otherwise be one long phrase, and all of it sent.
  function loud(mine, sound) {
    var samples = Float32Array.from(new Int16Array(sound), function (one) { return one / 32768; });
    mine.gate.last = mine.rumble.level(samples);
    return mine.gate.loud(mine.gate.last, false);
  }

  function sendHeld(mine) {
    mine.held.forEach(function (sound) { mine.line.send(sound); });
    mine.held = [];
  }

  function rest(mine, on) {
    if (on && !mine.rests) {
      mine.gate = new shared.Gate(CHUNK_MS);
      mine.rumble = new shared.Rumble(16000);
      mine.after = AFTER;  // what is being said now goes on
    }
    if (!on && mine.quiet) tell(mine, mine.quiet);  // for the voice log
    mine.quiet = null;
    mine.rests = on;
    mine.held = [];  // the room, from before it was spoken to
  }

  // A headset put in or taken out while it runs.
  if (navigator.mediaDevices && navigator.mediaDevices.addEventListener && shared) {
    navigator.mediaDevices.addEventListener('devicechange', function () {
      var mine = talk;
      if (!mine || !mine.track) return;
      shared.micSettings().then(function (audio) {
        var wanted = (audio.deviceId && audio.deviceId.exact) || '';
        if (talk === mine && mine.track && wanted !== mine.wanted) {
          openMic(mine).catch(function () { if (talk === mine) stop('Microphone blocked'); });
        }
      });
    });
  }

  // ---- the line -------------------------------------------------------------

  function tell(mine, message) {
    if (mine.line && mine.line.readyState === 1) mine.line.send(JSON.stringify(message));
  }

  // A minute without a conversation on the line ends it, also when a connection hangs.
  function connect(mine) {
    closeLine(mine);
    mine.deadline = mine.deadline || setTimeout(function () {
      if (talk === mine && mine.family) voiceMode('');
      else if (talk === mine) stop('Connection lost · voice is off');
    }, LOST_MS);
    var query = new URLSearchParams({ session: mine.key, resume: mine.id, mic: mine.mic });
    if (mine.lostAt) {
      query.set('lost', mine.lostWhy);
      query.set('away', Date.now() - mine.lostAt);
    }
    var line = mine.line = new WebSocket(location.origin.replace(/^http/, 'ws') + (mine.family || '/api/voice/talk') + '?' + query);
    line.onopen = function () {
      tell(mine, { type: 'interrupts', on: !stored(OVER_KEY) });
      // No sound comes to count its eight seconds in: the server goes by the clock.
      if (mine.muted) tell(mine, { type: 'mic_off' });
    };
    line.onmessage = function (event) { if (mine.line === line) take(mine, JSON.parse(event.data)); };
    line.onclose = function (event) { if (mine.line === line) lost(mine, event.code); };
  }

  function onLine(mine) {
    clearTimeout(mine.deadline);
    mine.deadline = 0;
  }

  function lost(mine, why) {
    if (talk !== mine || mine.leaving) return;
    closeLine(mine);
    if (!mine.lostAt) {
      mine.lostAt = Date.now();
      mine.lostWhy = why;
      if (!mine.rests) beep(mine, 330);
    }
    show('starting', 'Connection lost · trying again…');
    mine.retry = setTimeout(function () { connect(mine); }, RETRY_MS);
  }

  function closeLine(mine) {
    clearTimeout(mine.retry);
    var line = mine.line;
    mine.line = null;
    mine.hears = false;
    silence(mine);
    if (line) line.close();
  }

  function take(mine, message) {
    var kind = message.type;
    if (kind === 'started') { mine.id = message.id; keep(); }
    else if (kind === 'listening') {
      mine.hears = true;
      if (mine.lostAt && !mine.rests) beep(mine, 880);
      mine.lostAt = 0;
      onLine(mine);
      mine.gain.gain.value = 1;
      rest(mine, false);  // `resting` follows when it rests
      if (mine.pressed && !mine.muted && allowed) tellPress(mine);
      mine.pressed = false;
      resting();
    }
    else if (kind === 'resting' || kind === 'awake') {
      rest(mine, kind === 'resting');
      if (message.beep && !mine.muted) beep(mine, mine.rests ? 330 : 880);
      resting();
    }
    else if (kind === 'say') say(mine, message);
    else if (kind === 'stop') silence(mine);
    else if (kind === 'hearing') {
      mine.gain.gain.value = message.duck ? 0.25 : 1;
      if (message.on) show('listening', mine.family ? 'Kuuntelen' : 'Hearing you');
      else if (!mine.playing.length) show('listening', mine.family ? 'Mietin…' : 'Thinking…');
    }
    else if (kind === 'you') status('“' + message.text + '”');
    else if (kind === 'status') {
      resting();  // no words in it, so no answer comes
      if (message.text === 'other_voice') status('That was not your voice');
    }
    else if (kind === 'sent') status(mine.family ? 'Lähetetty' : 'Sent to the deck chat');
    else if (kind === 'cancelled') status('Not sent');
    else if (kind === 'ended') {
      stop([ENDED[message.reason], message.text].filter(Boolean).join(' · '));
    }
    else if (kind === 'fallback') fallBack(mine, message);
  }

  function leave(mine) {
    mine.leaving = true;
    mine.hears = false;
    onLine(mine);
    closeMic(mine);
  }

  // The server gave the conversation up. Its last words are heard first, or shown for a while
  // when there is no sound of them: they may say that a request was not sent. Then a new one
  // starts (the family's goes on in voice mode). One given up before it could listen is asked
  // for again until `connect`'s minute is out; one that listened, once a minute.
  function fallBack(mine, message) {
    var again = mine.fellAt && Date.now() - mine.fellAt < LOST_MS;
    var end = message.reason === 'not the deck chat' ? 'This is no longer the deck chat · voice is off' :
      mine.hears && again ? ['Conversation stopped · voice is off', message.text].filter(Boolean).join(' · ') : '';
    if (mine.hears) mine.fellAt = Date.now();
    if (!mine.family && !mine.hears && !end && (!message.text || message.text === mine.lastWords)) {
      mine.id = '';
      lost(mine, 'fallback');
      return;
    }
    mine.lastWords = message.text;
    leave(mine);
    silence(mine);
    var gone = false;
    function go() {
      if (talk !== mine || gone) return;
      gone = true;
      if (mine.family) { voiceMode(''); return; }
      if (end) { stop(end); return; }
      mine.leaving = false;
      mine.id = '';
      closeLine(mine);
      mine.lostAt = Date.now();
      mine.lostWhy = 'fallback';
      show('starting', 'Conversation stopped · starting again…');
      goOn(mine);
    }
    function shown() {
      beep(mine, 330);
      setTimeout(go, READ_MS);
    }
    if (!message.text) { go(); return; }
    show('speaking', message.text);
    if (!message.wav) { shown(); return; }
    sound(mine, message.wav).then(function (buffer) {
      play(mine, buffer, go);
      setTimeout(go, buffer.duration * 1000 + 1500);
    }).catch(shown);
  }

  // ---- the loudspeaker ------------------------------------------------------

  function sound(mine, wav) {
    var raw = Uint8Array.from(atob(wav), function (c) { return c.charCodeAt(0); });
    return mine.audio.decodeAudioData(raw.buffer);
  }

  function play(mine, buffer, then) {
    var source = mine.audio.createBufferSource();
    source.buffer = buffer;
    source.connect(mine.gain);
    var at = Math.max(mine.audio.currentTime + 0.02, mine.nextAt);
    mine.nextAt = at + buffer.duration + 0.08;
    mine.playing.push(source);
    source.onended = function () {
      mine.playing = mine.playing.filter(function (one) { return one !== source; });
      mine.saidAt = Date.now();
      then();
    };
    source.start(at);
  }

  function played(mine, n) { tell(mine, { type: 'played', n: n }); }

  // A sentence ended. The server takes what is said after "played" for an answer to it, so
  // that goes behind the sound still in the worklet.
  function ended(mine, n) {
    if (!mine.node) { played(mine, n); return; }
    mine.ends.push(n);
    mine.node.port.postMessage(n);
  }

  // Sentences in the order they came; "played" only for one heard to its end.
  function say(mine, message) {
    var era = mine.era;
    mine.chain = mine.chain.then(function () { return sound(mine, message.wav); }).then(function (buffer) {
      if (talk !== mine || era !== mine.era) return;
      play(mine, buffer, function () {
        ended(mine, message.n);
        if (talk === mine && !mine.playing.length) resting();
      });
      show('speaking', message.text);
    }).catch(function () { if (era === mine.era) tell(mine, { type: 'failed', n: message.n }); });
  }

  function silence(mine) {
    mine.era += 1;
    mine.nextAt = 0;
    mine.gain.gain.value = 1;
    mine.playing.forEach(function (source) {
      source.onended = null;
      try { source.stop(); } catch (e) { /* not started */ }
    });
    mine.playing = [];
  }

  // ---- the buttons ----------------------------------------------------------

  function marks() {
    document.querySelectorAll('[data-voice-talk-over]').forEach(function (item) {
      item.setAttribute('aria-checked', stored(OVER_KEY) ? 'false' : 'true');
    });
  }

  // The menu's item. 🎧 and 🎤 are voice_mode.js's to hear, which asks `tap` first.
  document.addEventListener('click', function (event) {
    var target = event.target.closest && event.target.closest('[data-voice-talk-over]');
    if (!target) return;
    event.preventDefault();
    event.stopPropagation();
    var menu = target.closest('[data-voice-mic-menu]');
    if (menu) menu.hidden = true;
    store(OVER_KEY, !stored(OVER_KEY));
    marks();
    if (talk) tell(talk, { type: 'interrupts', on: !stored(OVER_KEY) });
  }, true);

  // A tap on 🎧 (`button`) or 🎤 (`mic`): true when the conversation took it. Another
  // chat's, open beside the deck chat, are voice mode's, which ends the conversation.
  function tap(which, tapped) {
    var mine = talk;
    var chat = detail();
    if (!chat || !chat.contains(tapped)) return false;
    if (!mine) {
      return (which === 'button' || !family()) && !document.documentElement.classList.contains('voice-on') && start();
    }
    if (mine.audio.state !== 'running') { mine.audio.resume(); return true; }
    if (which === 'button' && !mine.family) stop('');
    else if (mine.paused) goOn(mine);
    else if (mine.hears && mine.rests && !mine.muted) tell(mine, { type: 'listen' });
    else if (mine.hears && !mine.family) mute(mine);
    return true;
  }

  // One made while the line is lost is told once it is back (#6103).
  function tellPress(mine) {
    if (mine.hears) tell(mine, { type: 'press' });
    else mine.pressed = true;
  }

  // A headset press in the Android app (#5003) always opens the listening, also over a
  // reading and with 🎤 off; `call` is a drop of the headset's call link, a press only on
  // the microphone open here. The answer is for the log.
  function press(call) {
    var mine = talk;
    if (call && !mine.track) return 'ignored: call link with the microphone closed';
    if (!allowed) return 'ignored: voice paused in the background';
    if (mine.audio.state !== 'running') mine.audio.resume();
    if (mine.paused) { goOn(mine); return 'conversation: went on after a pause'; }
    if (mine.muted) { mute(mine, true); return 'conversation: microphone opened'; }
    if (!mine.hears) { tellPress(mine); return 'conversation: told once connected'; }
    if (!mine.rests) beep(mine, 880);  // `awake` beeps otherwise
    var was = mine.rests ? 'resting' : mine.playing.length ? 'speaking' : 'listening';
    tellPress(mine);
    return 'conversation: listening (was ' + was + ')';
  }

  // ---- the page -------------------------------------------------------------

  document.addEventListener('agentdeck-app-background-voice', function (event) {
    allowed = !!(event.detail && event.detail.allowed === true);
    var mine = talk;
    if (!mine) return;
    if (!allowed) pause(mine);
    else if (mine.paused) goOn(mine);
  });

  document.addEventListener('visibilitychange', function () {
    if (!talk || document.hidden) return;
    wake();
    if (talk.ready && talk.audio.state !== 'running') talk.audio.resume();
  });

  // Another chat in the deck chat's place ends it; voice mode goes on there, as it does
  // from a chat left (`carryOn`, which runs after this on the same event), and gives the
  // deck chat back to a conversation when it is opened again.
  document.addEventListener('agentdeck:session-navigation', function () {
    marks();
    if (!talk) return;
    if (detail()) { resting(); return; }
    var muted = talk.muted;
    stop('');
    carry(muted);
  });

  // The side chat opened under a running conversation: its words are voice mode's, and so
  // are 🎧 and 🎤 there (#6348). voice_mode.js gives the way back to a conversation.
  document.addEventListener('agentdeck:side-mode', function (event) {
    if (talk && !talk.family && event.detail && event.detail.mode === 'side') voiceMode('', talk.muted);
  });

  function carry(muted) {
    var mode = window.agentdeckVoiceMode;
    if (mode && mode.carry) mode.carry(muted);
  }

  window.addEventListener('pagehide', keep);

  window.AgentDeckVoiceTalk = {
    on: function () { return !!talk; },
    start: function () { return start(); },
    only: only,
    // Voice mode was about to start in the deck chat: the conversation, or why there is none.
    startOnly: function (muted) {
      if (start('', muted)) return;
      show('off', 'The conversation can’t run in this browser');
      tellUntilTap();
    },
    stop: function () { stop(''); },
    tap: tap,
    press: press,
    // The conversation a page load left, taken up again here, or voice mode where this
    // page is another chat. True when it took over from voice mode's own start.
    takeUp: function () {
      if (family()) return start();
      var kept = null;
      try { kept = JSON.parse(sessionStorage.getItem(KEPT_KEY) || 'null'); } catch (e) { kept = null; }
      try { sessionStorage.removeItem(KEPT_KEY); } catch (e) { /* not stored */ }
      if (!kept || !(Date.now() - kept.at < LOST_MS)) return false;
      if (here()) return start(kept.id, kept.muted);
      carry(kept.muted);
      return false;
    },
    // A jump to another chat waits until the deck chat's reply has been read.
    jump: function (go) {
      var mine = talk;
      if (!mine) return false;
      var asked = Date.now();
      mine.jump = go;
      (function look() {
        if (talk !== mine || mine.jump !== go) return;
        var tag = document.querySelector('#session-status .status-tag');
        var busy = mine.playing.length || (tag && tag.classList.contains('thinking'));
        if (busy) mine.saidAt = Date.now();
        if (Date.now() - Math.max(asked, mine.saidAt) < JUMP_QUIET_MS && Date.now() - asked < JUMP_WAIT_MS) {
          setTimeout(look, 250);
          return;
        }
        mine.jump = null;
        go();
      })();
      return true;
    }
  };

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', marks);
  else marks();
})();
