// Voice mode stays on the deck chat (#4959). The deck chat's 🎤 menu has "Stay on deck
// chat", kept on the device and off at first. While it is ticked, the deck chat is shown
// and voice mode is on there, any other page the owner opens — a link tapped, Back to the
// front page, or the deck chat's own open-chat jump (chat_jump.js) — opens in a frame over
// the deck chat instead of in its place. The deck chat's page stays loaded under it, so
// voice mode goes on there untouched: the owner's words still go to the deck chat, and its
// replies are still read, Hey Jarvis included. The frame's head says the deck chat is
// listening, with its voice status, and has two ways out: × (or Back) closes the frame,
// and "Talk here" opens the framed page in the deck chat's place, which voice mode then
// carries on into as into any chat opened (#3548). Its ← opens the front page in the frame
// (#5008): a chat there shows as a bare pane, without the top bar that leads on. Inside
// the frame, Back first walks back through pages the owner opened there, then closes it.
//
// Inside the frame voice mode never starts (voice_mode.js asks `heldAbove`), and its 🎧
// and 🎤 are hidden, so two pages never fight over the microphone. A link to the deck chat
// in the frame closes the frame instead.
(function () {
  'use strict';

  var KEY = 'agentdeck:deck-voice-hold';
  var OPEN = 'agentdeckDeckVoiceFrame';

  function chosen() {
    try { return localStorage.getItem(KEY) === '1'; } catch (_) { return false; }
  }

  function choose(yes) {
    try {
      if (yes) localStorage.setItem(KEY, '1');
      else localStorage.removeItem(KEY);
    } catch (_) { /* this page only */ }
  }

  function deckDetail() {
    return document.querySelector('.session-detail[data-deck-chat]');
  }

  // The deck chat's own addresses: its page as loaded, as cards and jumps link it
  // (`/chats/<id>`), by its key, and the top bar's link to it.
  function isDeckPath(path) {
    if (path === '/meta') return true;
    var detail = deckDetail();
    if (!detail) return false;
    return path === detail.dataset.sessionPath || path === detail.dataset.deckChat ||
      path === '/sessions/' + detail.dataset.sessionKey ||
      path === '/sessions/' + encodeURIComponent(detail.dataset.sessionKey || '');
  }

  // Holding: this tab's top page shows the deck chat, with voice mode on, and it is ticked.
  function holding() {
    return window.top === window && chosen() && !!deckDetail() &&
      document.documentElement.classList.contains('voice-on');
  }

  // A page in this deck's frame, whose voice mode must stay off.
  function heldAbove() {
    try {
      var above = window.parent !== window && window.parent.AgentDeckDeckVoiceHold;
      return !!(above && above.frameOf(window));
    } catch (_) { return false; }
  }

  // ---- the frame ------------------------------------------------------------

  var layer = null;

  function framePath(path) {
    if (!/^\/(sessions|chats)\//.test(path)) return path;
    return path + (path.indexOf('?') === -1 ? '?' : '&') + 'pane=extra';
  }

  // What the frame shows now, without the frame's own `pane=extra`.
  function shownPath() {
    var frame = layer && layer.querySelector('iframe');
    var path = frame ? frame.getAttribute('data-path') : '';
    try {
      var at = frame.contentWindow.location;
      if (at.origin === location.origin && at.pathname.charAt(0) === '/') {
        var search = new URLSearchParams(at.search);
        search.delete('pane');
        var rest = search.toString();
        path = at.pathname + (rest ? '?' + rest : '');
      }
    } catch (_) { /* the address it was given */ }
    return path;
  }

  function build() {
    var el = document.createElement('div');
    el.className = 'deck-voice-frame';
    el.setAttribute('data-deck-voice-frame', '');
    el.setAttribute('role', 'dialog');
    el.setAttribute('aria-label', 'Another chat, open over the deck chat');
    var head = document.createElement('div');
    head.className = 'deck-voice-frame-head';
    var who = document.createElement('span');
    who.className = 'deck-voice-frame-who';
    who.setAttribute('data-deck-voice-who', '');
    var status = document.createElement('span');
    status.className = 'deck-voice-frame-status';
    status.setAttribute('data-deck-voice-status', '');
    status.setAttribute('aria-live', 'polite');
    var front = document.createElement('button');
    front.type = 'button';
    front.className = 'deck-voice-frame-front';
    front.setAttribute('data-deck-voice-front', '');
    front.setAttribute('aria-label', 'Front page, in this frame');
    front.title = 'Front page, the deck chat still listening';
    front.textContent = '←';
    var here = document.createElement('button');
    here.type = 'button';
    here.className = 'deck-voice-frame-here';
    here.setAttribute('data-deck-voice-here', '');
    here.title = 'Open this page in the deck chat’s place; voice mode moves here';
    here.textContent = 'Talk here';
    var close = document.createElement('button');
    close.type = 'button';
    close.className = 'deck-voice-frame-close';
    close.setAttribute('data-deck-voice-close', '');
    close.setAttribute('aria-label', 'Close, back to the deck chat');
    close.title = 'Back to the deck chat';
    close.textContent = '×';
    head.appendChild(front);
    head.appendChild(who);
    head.appendChild(status);
    head.appendChild(here);
    head.appendChild(close);
    var frame = document.createElement('iframe');
    frame.className = 'deck-voice-frame-page';
    frame.title = 'Open chat';
    // A page load in the frame, and a chat opened or closed in place there (the front
    // page's session navigation, a Back step inside the frame), each say what it shows.
    frame.addEventListener('load', function () {
      showHere();
      try {
        frame.contentDocument.addEventListener('agentdeck:session-navigation', showHere);
        frame.contentWindow.addEventListener('popstate', showHere);
      } catch (_) { /* another origin: its load alone */ }
    });
    el.appendChild(head);
    el.appendChild(frame);
    document.body.appendChild(el);
    return el;
  }

  function open(path) {
    var fresh = !layer;
    if (fresh) layer = build();
    var frame = layer.querySelector('iframe');
    frame.setAttribute('data-path', path);
    // A second page opened over the first replaces it, adding no Back step of its own.
    if (fresh) frame.src = framePath(path);
    else {
      try { frame.contentWindow.location.replace(framePath(path)); } catch (_) { frame.src = framePath(path); }
    }
    document.documentElement.classList.add('deck-voice-framed');
    mirrorStatus();
    watchMic();
    showListening();
    showHere();
    // Back closes the frame (an Android phone's back button above all), so it gets an
    // entry of its own. Pages the owner opens inside the frame are the frame's own Back
    // steps: Back walks back through them first, then closes it.
    if (fresh) {
      var next = Object.assign({}, history.state || {});
      next[OPEN] = true;
      try { history.pushState(next, '', location.href); onFrameEntry = true; } catch (_) { /* × only */ }
    }
  }

  function drop() {
    if (!layer) return;
    layer.remove();
    layer = null;
    document.documentElement.classList.remove('deck-voice-framed');
  }

  // Closed from the page: its own Back entry goes too, so Back then leaves the deck chat.
  function close() {
    if (!layer) return;
    drop();
    if (history.state && history.state[OPEN]) {
      closingByBack = true;
      history.back();
    }
  }

  var closingByBack = false;
  var claimed = null;
  // Whether the entry shown is the frame's own; a reload keeps the entry, so read it.
  var onFrameEntry = !!(history.state && history.state[OPEN]);
  // Back past the frame's entry, by the phone or by `close`: only the frame goes. Session
  // navigation must not open the deck chat again in place, or voice mode would leave it
  // and start over, so it asks `claims` first; whichever listener runs first, both agree.
  // With the frame closed, a step is ours only when it lands on or leaves the frame's own
  // entry, at the deck chat's address, with the deck chat shown: Forward onto the entry
  // after it closed, and Back off it again. Other entries at the same address (the diff
  // pane's) stay their owners'. Known limit, the owner's pick (#4959): a diff pane opened
  // on top of a closed frame's entry copies its marker, and Back does not close that pane.
  function claims(event) {
    if (event === claimed) return true;
    if (closingByBack || layer) return true;
    var landed = !!(event.state && event.state[OPEN]);
    return (landed || onFrameEntry) && !!deckDetail() && isDeckPath(location.pathname);
  }
  window.addEventListener('popstate', function (event) {
    var ours = claims(event);
    onFrameEntry = !!(event.state && event.state[OPEN]);
    closingByBack = false;
    if (!ours) return;
    claimed = event;
    if (!(event.state && event.state[OPEN])) drop();
    event.stopImmediatePropagation();
  }, true);

  // "Talk here": the framed page takes the deck chat's place.
  // "Talk here" moves voice mode into a chat; on the front page or a Work there is none to
  // move into, and loading it in the deck chat's place would end voice mode (#5008).
  function chatPath(path) { return /^\/(sessions|chats)\/[^/?#]+/.test(path || ''); }
  function showHere() {
    var here = layer && layer.querySelector('[data-deck-voice-here]');
    if (here) here.hidden = !chatPath(shownPath());
  }

  function talkHere() {
    var path = shownPath();
    drop();
    if (history.state && history.state[OPEN]) {
      var kept = Object.assign({}, history.state);
      delete kept[OPEN];
      try { history.replaceState(kept, '', location.href); onFrameEntry = false; } catch (_) { /* kept as it is */ }
    }
    if (!path) return;
    var nav = window.AgentDeckSessionNavigation;
    if (chatPath(path) && nav && nav.open) nav.open(path);
    else location.assign(path);
  }

  // Whether the deck chat still listens: voice mode can end while the frame is open (the
  // microphone lost, turned off by voice), and 🎧 alone reads replies with 🎤 off; the
  // head must not claim it listens then. 🎤 marks itself `data-voice-hears` while it does.
  function deckMic() {
    var detail = deckDetail();
    return detail && detail.querySelector('form.inject-form [data-voice-mic]');
  }
  function showListening() {
    var who = layer && layer.querySelector('[data-deck-voice-who]');
    if (!who) return;
    var mic = deckMic();
    who.textContent = !document.documentElement.classList.contains('voice-on') ?
      'Deck chat: voice off' : mic && mic.hasAttribute('data-voice-hears') ?
        '🎧 Deck chat listens' : '🎧 Deck chat reads replies, 🎤 off';
  }
  document.addEventListener('agentdeck:voice-state', showListening);
  // 🎤 tapped on or off changes no voice state of its own: watch its mark.
  var micWatched = null;
  var micWatcher = null;
  function watchMic() {
    var mic = deckMic();
    if (micWatcher && micWatched !== mic) { micWatcher.disconnect(); micWatcher = null; }
    micWatched = mic;
    if (mic && !micWatcher && window.MutationObserver) {
      micWatcher = new MutationObserver(showListening);
      micWatcher.observe(mic, { attributes: true, attributeFilter: ['data-voice-hears'] });
    }
  }

  // The deck chat's voice status, shown in the frame's head, since the bubble is under it.
  var watched = null;
  var watcher = null;
  function mirrorStatus() {
    var source = document.querySelector(
      '.session-detail[data-deck-chat] .voice-control .speech-status');
    if (watcher && watched !== source) { watcher.disconnect(); watcher = null; }
    watched = source;
    function copy() {
      var shown = layer && layer.querySelector('[data-deck-voice-status]');
      if (!shown) return;
      shown.textContent = source && !source.hidden ? source.textContent : '';
    }
    copy();
    if (source && !watcher && window.MutationObserver) {
      watcher = new MutationObserver(copy);
      watcher.observe(source, { childList: true, characterData: true, subtree: true, attributes: true });
    }
  }

  // ---- what opens in the frame ---------------------------------------------

  // A page of this deck the click would load: a plain left click on a same-origin link to
  // another page, never a new tab, a download or a place on this page.
  function pageOf(event) {
    if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey ||
        event.shiftKey || event.altKey) return null;
    var link = event.target.closest && event.target.closest('a[href]');
    if (!link || link.hasAttribute('download')) return null;
    var target = link.getAttribute('target');
    if (target && target !== '_self') return null;
    var url;
    try { url = new URL(link.href, location.href); } catch (_) { return null; }
    if (url.origin !== location.origin || url.pathname.indexOf('/static/') === 0) return null;
    if (url.pathname === location.pathname && url.search === location.search) return null;
    return url.pathname + url.search;
  }

  // Captured on the window, ahead of session navigation and every other click handler.
  window.addEventListener('click', function (event) {
    var path;
    if (heldAbove()) {
      // In the frame: the deck chat's own link closes the frame rather than open it twice.
      path = pageOf(event);
      if (path && window.parent.AgentDeckDeckVoiceHold.isDeckPath(path.split('?')[0])) {
        event.preventDefault();
        event.stopImmediatePropagation();
        window.parent.AgentDeckDeckVoiceHold.close();
      }
      return;
    }
    if (!holding()) return;
    path = pageOf(event);
    if (!path || isDeckPath(path.split('?')[0])) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    open(path);
  }, true);

  document.addEventListener('click', function (event) {
    var target = event.target.closest && event.target.closest(
      '[data-deck-voice-close], [data-deck-voice-here], [data-deck-voice-front], ' +
      '[data-deck-voice-hold]');
    if (!target) return;
    event.preventDefault();
    if (target.hasAttribute('data-deck-voice-close')) { close(); return; }
    if (target.hasAttribute('data-deck-voice-here')) { talkHere(); return; }
    if (target.hasAttribute('data-deck-voice-front')) { open('/'); return; }
    event.stopPropagation();
    choose(!chosen());
    showChoice();
    var menu = target.closest('[data-voice-mic-menu]');
    if (menu) menu.hidden = true;
  });

  // The tick on the menu item, on load and after a chat is opened in place.
  function showChoice() {
    var yes = chosen() ? 'true' : 'false';
    document.querySelectorAll('[data-deck-voice-hold]').forEach(function (item) {
      item.setAttribute('aria-checked', yes);
    });
  }

  // In the frame: hide 🎧 and 🎤, the deck chat above has the microphone.
  function markFramed() {
    if (heldAbove()) document.documentElement.classList.add('voice-held-above');
  }

  document.addEventListener('agentdeck:session-navigation', showChoice);
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', function () { showChoice(); markFramed(); });
  } else {
    showChoice();
    markFramed();
  }

  window.AgentDeckDeckVoiceHold = {
    // A jump the deck chat asked for (chat_jump.js): true when the frame took it.
    // While the frame is open, a jump goes there even with voice mode ended meanwhile,
    // never in place under it where it would not be seen.
    take: function (path) {
      if (!(holding() || (layer && window.top === window)) || typeof path !== 'string' || path.charAt(0) !== '/' ||
          path.charAt(1) === '/') return false;
      if (isDeckPath(path.split('?')[0])) close();
      else open(path);
      return true;
    },
    // Whether `win` is the frame's page.
    frameOf: function (win) {
      var frame = layer && layer.querySelector('iframe');
      return !!frame && frame.contentWindow === win;
    },
    heldAbove: heldAbove,
    isDeckPath: isDeckPath,
    close: close,
    claims: claims,
    holding: holding
  };
})();
