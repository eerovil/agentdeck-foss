// A phone's Back, and the ← in the top bar, go to the page shown before, whatever it was,
// and on the front page only clear its filters (#6040, #6080; replaces #2878 and, on a phone,
// #3691).
//
// Each entry is numbered with how many deck pages lie beneath it in this window, so ← knows
// whether there is one to go back to. A page of the deck opened with none beneath (a
// notification, a shared link) gets the front page put there. The front page is two entries,
// `base` and `hold`: it shows on `hold`, and Back onto `base` steps forward again. A page in
// the deck chat's frame gets neither: there Back has to close the frame.
(function () {
  'use strict';

  var DEPTH = 'agentdeckDepth';
  var FRONT = 'agentdeckFront';
  var STATE_KEY = 'agentdeckMobileLayer';
  var STORE = 'agentdeck-back-depth';
  // The addresses beneath an entry, nearest last, so a swipe up (#6178, swipe_up.js) can step
  // back to a page already there.
  var TRAIL = 'agentdeckTrail';
  var TRAIL_STORE = 'agentdeck-back-trail';
  var TRAIL_MAX = 30;
  // Not a file's page: a chat opens it in a tab of its own, which Back closes.
  var DECK_PAGE = new RegExp('^/(sessions|chats|works|inbox|meta|settings|' +
    'accounts|pollers|processes|browser)(/|$)');
  var mobile = window.matchMedia('(max-width: 999px)');
  var framed = window.top !== window;

  function depth() {
    var known = history.state && history.state[DEPTH];
    // More pages than the window has entries: the number came from another window.
    return typeof known === 'number' ? Math.min(known, history.length - 1) : 0;
  }

  // The number of the page shown and its trail, for the next page this window loads.
  function note(number) {
    if (framed) return;
    try {
      sessionStorage.setItem(STORE, String(number));
      sessionStorage.setItem(TRAIL_STORE, JSON.stringify(number < 0 ? [] : trailWithHere()));
    } catch (_) { /* unknown: 0 */ }
  }

  function trailWithHere() {
    var trail = (history.state && history.state[TRAIL]) || [];
    return trail.concat(location.pathname).slice(-TRAIL_MAX);
  }

  function notedTrail() {
    try {
      var trail = JSON.parse(sessionStorage.getItem(TRAIL_STORE));
      return Array.isArray(trail) ? trail : [];
    } catch (_) { return []; }
  }

  // Up to `path`: back to it when it lies beneath in this window, else a page of its own.
  function up(path, hash) {
    var trail = (history.state && history.state[TRAIL]) || [];
    var steps = trail.length - trail.lastIndexOf(path);
    if (trail.indexOf(path) !== -1 && steps <= depth()) {
      // A front page passed on the way is two entries, `base` and `hold`.
      var fronts = trail.slice(trail.length - steps + 1).filter(function (p) { return p === '/'; });
      history.go(-steps - fronts.length);
    } else location.assign(path + (hash || ''));
  }

  function noted() {
    try {
      var last = parseInt(sessionStorage.getItem(STORE), 10);
      return isNaN(last) ? null : last;
    } catch (_) { return null; }
  }

  function stamp(state, number, front, trail) {
    var next = Object.assign({}, state || {});
    next[DEPTH] = number;
    if (trail) next[TRAIL] = trail;
    if (front) next[FRONT] = front;
    else delete next[FRONT];
    return next;
  }

  // The front page's two entries, the first in place of the entry shown.
  function holdFront(state, number, path) {
    history.replaceState(stamp(state, number, 'base'), '', path);
    history.pushState(stamp(state, number, 'hold'), '', path);
  }

  // A page opened in place, one deeper than the one shown.
  function push(state, path) {
    var number = depth() + 1;
    state = stamp(state, number, null, trailWithHere());
    history.pushState(state, '', path);
    if (mobile.matches && !framed && new URL(path, location.href).pathname === '/') {
      holdFront(state, number, path);
    }
    note(depth());
  }

  var bouncing = false;
  function leaveBase() {
    // With the front page already showing, the step forward changes nothing on it.
    var detail = document.querySelector('.session-layout > .session-detail');
    bouncing = document.body.classList.contains('front-page') &&
      (!detail || document.body.classList.contains('mobile-list-open'));
    history.forward();
  }

  // Captured, and registered first, so no other script acts on the front page's own steps.
  window.addEventListener('popstate', function (event) {
    var front = event.state && event.state[FRONT];
    var bounced = bouncing;
    bouncing = false;
    if (front === 'base') {
      event.stopImmediatePropagation();
      leaveBase();
      // Back pressed on the front page itself, which has nowhere to go: its filters go (#6080).
      if (bouncing && window.AgentDeckFront) window.AgentDeckFront.clear();
      return;
    }
    // A jump within the page (`#part`) makes an entry of its own, with no state.
    if (!event.state && mobile.matches && !framed) {
      history.replaceState(stamp(null, (noted() || 0) + 1, null, notedTrail()), '', location.href);
    }
    note(depth());
    if (bounced && front === 'hold') {
      event.stopImmediatePropagation();
      // The chip it cleared was noted in this entry (#6545).
      if (window.AgentDeckChats) window.AgentDeckChats.notePlace();
    }
  }, true);
  window.addEventListener('pageshow', function (event) { if (event.persisted) note(depth()); });

  document.addEventListener('click', function (event) {
    var link = event.target.closest && event.target.closest('a.back');
    if (!link || !mobile.matches || event.button !== 0 || event.metaKey || event.ctrlKey ||
        event.shiftKey || event.altKey) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    if (framed || depth() > 0) history.back();
    else {
      note(-1);  // The page opened takes this one's place, so nothing lies beneath it either.
      location.replace(link.href);
    }
  }, true);

  // A phone shows a Work and its chat as one page (#6187): the Work's address goes on to that
  // page, in place of its own entry, with the chat over the whole screen (#6337). `#work` asks
  // for the Work in view above it, and `#page` for the Work on its own; both only by address.
  function goToChat() {
    var work = document.querySelector('body.work-page .work-main[data-open-chat]');
    if (!work || location.hash === '#page') return false;
    var state = history.state;
    // The entry keeps its place among the numbered ones.
    if (state && typeof state[DEPTH] === 'number') {
      try {
        sessionStorage.setItem(STORE, String(state[DEPTH] - 1));
        sessionStorage.setItem(TRAIL_STORE, JSON.stringify(state[TRAIL] || []));
      } catch (_) { /* unknown: 0 */ }
    }
    location.replace(work.dataset.openChat + (location.hash === '#work' ? '#work' : ''));
    return true;
  }

  function start() {
    if (!mobile.matches || framed) return;
    // Loaded over the same Work and chat (#6231): the page beneath shows them.
    if ((window.AgentDeckWorkDock && AgentDeckWorkDock.stepsBack()) || goToChat()) return;
    var here = location.pathname + location.search + location.hash;
    var state = history.state || {};
    if (state[FRONT] === 'base') { leaveBase(); return; }
    // An entry from before the numbers keeps its place, with nothing known beneath it.
    if (typeof state[DEPTH] !== 'number') {
      var last = state[STATE_KEY] ? null : noted();
      var number = last === null ? 0 : Math.min(last + 1, history.length - 1);
      if (!number && !state[STATE_KEY] &&
          DECK_PAGE.test(location.pathname)) {
        var list = {};
        list[STATE_KEY] = 'list';
        list.agentdeckPath = '/';
        holdFront(list, 0, '/');
        history.pushState(stamp(null, 1, null, ['/']), '', here);
      } else {
        history.replaceState(stamp(state, number, null, number ? notedTrail() : []), '', here);
      }
    }
    if (location.pathname === '/' && history.state[FRONT] !== 'hold') {
      holdFront(Object.assign({agentdeckPath: '/'}, history.state), depth(), here);
    }
    note(depth());
  }

  window.AgentDeckPhoneBack = {push: push, depth: depth, up: up};
  start();
})();

(function () {
  'use strict';

  var activeController = null;
  var STATE_KEY = 'agentdeckMobileLayer';

  // Whether the list mounted beneath the chat is the page at the current address. Back can
  // land on a list entry this document cannot show — the Work a chat was opened over,
  // before a reload made the chat its own page — and showing the chats view there put one
  // page's list under another's address (#2281). session_navigation.js loads it instead.
  // The query counts too: a filtered chats view is a different state of the same page.
  // A chat page loaded on its own holds no list at all (#2603), so nothing is here.
  function listIsHere(sidebar) {
    if (sidebar && sidebar.hasAttribute('data-list-empty')) return false;
    var path = (sidebar && sidebar.dataset.listPath) || '/';
    var list = new URL(path, location.href);
    var here = new URL(location.href);
    list.searchParams.sort();
    here.searchParams.sort();
    return list.pathname === here.pathname && list.search === here.search;
  }

  // The one place that puts the list or the chat on top. The layer beneath is `inert`: it takes
  // no taps. Every way to the list comes through here, or the list shows and answers nothing
  // (#6199).
  function showLayer(layer) {
    var showList = layer === 'list';
    var sidebar = document.querySelector('.session-layout > .session-sidebar');
    var detail = document.querySelector('.session-layout > .session-detail');
    var back = document.querySelector('a.back');
    document.body.classList.toggle('mobile-list-open', showList);
    detail.inert = showList;
    detail.setAttribute('aria-hidden', showList ? 'true' : 'false');
    sidebar.inert = !showList;
    AgentDeckWorkDock.sync();
    sidebar.setAttribute('aria-hidden', showList ? 'false' : 'true');
    // A Work's own arrow stays on its page when the chat over it closes (#2281).
    if (back) {
      back.setAttribute('aria-hidden',
        getComputedStyle(back).visibility === 'hidden' ? 'true' : 'false');
    }
    // A box left open would cover the list and take every tap. The screenshot viewer sits on the
    // page itself, not in the chat; closing the New work form keeps its draft.
    if (showList) document.querySelectorAll('dialog[open]').forEach(function (box) { box.close(); });
  }

  function init() {
    var mobile = window.matchMedia('(max-width: 999px)');
    var body = document.body;
    var layout = document.querySelector('.session-layout');
    var sidebar = document.querySelector('.session-sidebar');
    var detail = document.querySelector('.session-detail');
    // A sub-issue's Work points its arrow at its parent's (#3691).
    var back = document.querySelector('a.back');
    if (!body.classList.contains('session-page') || !layout || !sidebar || !detail || !back ||
        detail.dataset.mobileStackReady) return;
    if (activeController) activeController.abort();
    activeController = new AbortController();
    var signal = activeController.signal;
    detail.dataset.mobileStackReady = 'true';

  var initialized = false;

  function initialize() {
    if (initialized || !mobile.matches) return;
    initialized = true;
    // Session navigation tells a chat's entry from a list's by this mark.
    if (!(history.state && history.state[STATE_KEY])) {
      var chatState = Object.assign({}, history.state || {});
      chatState[STATE_KEY] = 'chat';
      history.replaceState(chatState, '', location.href);
    }
    back.removeAttribute('data-agentdeck-action');
    body.classList.add('mobile-session-stack-ready');
    showLayer('chat');
  }

  window.addEventListener('popstate', function (event) {
    var layer = event.state && event.state[STATE_KEY];
    // A Work's entry is a list too: session_navigation.js loads it when it is not here.
    if (layer && layer !== 'chat' && !listIsHere(sidebar)) return;
    if (layer && mobile.matches) showLayer(layer === 'chat' ? 'chat' : 'list');
  }, {signal: signal});

  // The ⋯ panel is drawn over the chat but sits inside it, so a swipe on the panel
  // must not scroll the chat behind it (#6054).
  function panelOpen() { return detail.querySelector(':popover-open') !== null; }

  // A quick swipe toward earlier messages should not require repeating the
  // gesture through a long transcript. The finger moves down while the
  // transcript moves toward its top. Keep the threshold intentionally strict
  // so ordinary reading, horizontal Back swipes, and slow repositioning retain
  // their native behavior.
  var topSwipe = null;
  var TOP_SWIPE_MIN_DISTANCE_PX = 220;
  var TOP_SWIPE_MIN_VELOCITY_PX_MS = 1.25;
  var TOP_SWIPE_VERTICAL_RATIO = 1.5;

  detail.addEventListener('touchstart', function (event) {
    if (!initialized || !mobile.matches || event.touches.length !== 1 ||
        body.classList.contains('mobile-list-open') || panelOpen() ||
        event.target.closest('input, textarea, select, button, a, [contenteditable]')) {
      topSwipe = null;
      return;
    }
    var touch = event.touches[0];
    topSwipe = {
      id: touch.identifier,
      startX: touch.clientX,
      startY: touch.clientY,
      startedAt: event.timeStamp,
    };
  }, {passive: true, signal: signal});

  detail.addEventListener('touchend', function (event) {
    if (!topSwipe) return;
    var touch = Array.from(event.changedTouches).find(function (candidate) {
      return candidate.identifier === topSwipe.id;
    });
    if (!touch) return;

    var dx = Math.abs(touch.clientX - topSwipe.startX);
    var dy = touch.clientY - topSwipe.startY;
    var elapsed = Math.max(1, event.timeStamp - topSwipe.startedAt);
    topSwipe = null;
    if (detail.scrollTop <= detail.clientHeight * 2 ||
        dy < TOP_SWIPE_MIN_DISTANCE_PX ||
        dy < dx * TOP_SWIPE_VERTICAL_RATIO ||
        dy / elapsed < TOP_SWIPE_MIN_VELOCITY_PX_MS) return;

    detail.scrollTo({
      top: 0,
      behavior: window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth',
    });
  }, {passive: true, signal: signal});

  detail.addEventListener('touchcancel', function () {
    topSwipe = null;
  }, {passive: true, signal: signal});

  // Keep the chat's usable height equal to the *visual* viewport so the sticky
  // composer — and its Send/Stop buttons — sits above the on-screen keyboard
  // instead of behind it. `dvh` doesn't shrink for the keyboard on iOS, so a
  // bottom-anchored composer otherwise falls under it (issue #17). One observer,
  // no timeouts, per the mobile-keyboard contract in AGENTS.md.
  var viewport = window.visualViewport;
  if (viewport) {
    var applyHeight = function () {
      if (mobile.matches) {
        document.documentElement.style.setProperty(
          '--app-height', Math.round(viewport.height) + 'px'
        );
      } else {
        document.documentElement.style.removeProperty('--app-height');
      }
    };
    viewport.addEventListener('resize', applyHeight, {signal: signal});
    viewport.addEventListener('scroll', applyHeight, {signal: signal});
    if (mobile.addEventListener) {
      mobile.addEventListener('change', applyHeight, {signal: signal});
    }
    applyHeight();
  }

  // While the phone keyboard is up, the chat's pills and the Work's buttons step out so the
  // space left above it shows the chat (#3810). The keyboard is up when the message box has
  // focus and the visible screen is clearly shorter than the tallest seen at this width.
  // Focus alone is not enough: Android's back or down key closes the keyboard and keeps
  // focus. The page's own height is no yardstick either: the installed app shrinks it with
  // the keyboard.
  var KEYBOARD_PX = 150;
  var tallest = 0;
  var tallestWidth = 0;
  function checkKeyboard() {
    var turned = window.innerWidth !== tallestWidth;
    if (turned) { tallestWidth = window.innerWidth; tallest = 0; }
    var height = viewport ? viewport.height * viewport.scale : window.innerHeight;
    if (height > tallest) tallest = height;
    var box = document.getElementById('inject-message');
    var focused = !!(box && document.activeElement === box);
    // Typing in the docked chat's Work (#6187): the chat steps aside for as long.
    layout.classList.toggle('work-typing', mobile.matches && height < tallest - KEYBOARD_PX &&
      !!(document.activeElement && document.activeElement.closest('.phone-work')));
    var up = !!(mobile.matches && focused && height < tallest - KEYBOARD_PX);
    if (up === detail.classList.contains('keyboard-up')) return;
    detail.classList.toggle('keyboard-up', up);
    // Back closed the keyboard and left the box focused (#4313): let go of the box, so the
    // next tap on it opens the keyboard again instead of doing nothing.
    if (!up && focused && !turned && mobile.matches) box.blur();
    // The chat pane is the scroll box on a phone: keep its newest message in view as the
    // pills leave or come back.
    requestAnimationFrame(function () { detail.scrollTop = detail.scrollHeight; });
  }
  if (viewport) viewport.addEventListener('resize', checkKeyboard, {signal: signal});
  window.addEventListener('resize', checkKeyboard, {signal: signal});
  document.addEventListener('focusin', checkKeyboard, {signal: signal});
  document.addEventListener('focusout', checkKeyboard, {signal: signal});
  if (mobile.addEventListener) {
    mobile.addEventListener('change', checkKeyboard, {signal: signal});
  }
  checkKeyboard();

  initialize();
  if (mobile.addEventListener) {
    mobile.addEventListener('change', initialize, {signal: signal});
  }
  }

  window.AgentDeckMobileSessionStack = {
    init: init,
    showLayer: showLayer,
    listIsHere: listIsHere
  };
  document.addEventListener('agentdeck:session-navigation', init);
  init();
})();
