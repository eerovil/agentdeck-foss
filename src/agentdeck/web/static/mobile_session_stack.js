// A phone's Back, and the ← in the top bar, go to the page shown before, whatever it was,
// and do nothing on the front page (#6040; replaces #2878 and, on a phone, #3691).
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
  // Not a file's page: a chat opens it in a tab of its own, which Back closes.
  var DECK_PAGE = new RegExp('^/(sessions|chats|works|inbox|meta|chat-board|settings|' +
    'accounts|pollers|processes|browser)(/|$)');
  var mobile = window.matchMedia('(max-width: 999px)');
  var framed = window.top !== window;

  function depth() {
    var known = history.state && history.state[DEPTH];
    // More pages than the window has entries: the number came from another window.
    return typeof known === 'number' ? Math.min(known, history.length - 1) : 0;
  }

  // The number of the page shown, for the next page this window loads.
  function note(number) {
    if (framed) return;
    try { sessionStorage.setItem(STORE, String(number)); } catch (_) { /* unknown: 0 */ }
  }

  function noted() {
    try {
      var last = parseInt(sessionStorage.getItem(STORE), 10);
      return isNaN(last) ? null : last;
    } catch (_) { return null; }
  }

  function stamp(state, number, front) {
    var next = Object.assign({}, state || {});
    next[DEPTH] = number;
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
    history.pushState(stamp(state, number), '', path);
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
      return;
    }
    // A jump within the page (`#part`) makes an entry of its own, with no state.
    if (!event.state && mobile.matches && !framed) {
      history.replaceState(stamp(null, (noted() || 0) + 1), '', location.href);
    }
    note(depth());
    if (bounced && front === 'hold') event.stopImmediatePropagation();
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

  function start() {
    if (!mobile.matches || framed) return;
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
        history.pushState(stamp(null, 1), '', here);
      } else {
        history.replaceState(stamp(state, number), '', here);
      }
    }
    if (location.pathname === '/' && history.state[FRONT] !== 'hold') {
      holdFront(Object.assign({agentdeckPath: '/'}, history.state), depth(), here);
    }
    note(depth());
  }

  window.AgentDeckPhoneBack = {push: push, depth: depth};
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

  function setAccessibleLayer(showList) {
    detail.inert = showList;
    detail.setAttribute('aria-hidden', showList ? 'true' : 'false');
    sidebar.inert = !showList;
    sidebar.setAttribute('aria-hidden', showList ? 'false' : 'true');
    // A Work's own arrow stays on its page when the chat over it closes (#2281).
    back.setAttribute('aria-hidden',
      getComputedStyle(back).visibility === 'hidden' ? 'true' : 'false');
  }

  function showLayer(layer) {
    var showList = layer === 'list';
    body.classList.toggle('mobile-list-open', showList);
    body.classList.remove('mobile-stack-dragging');
    detail.style.removeProperty('--mobile-chat-x');
    setAccessibleLayer(showList);
  }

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

  function openList() {
    if (!initialized || !mobile.matches || body.classList.contains('mobile-list-open')) return;
    history.back();
  }

  window.addEventListener('popstate', function (event) {
    var layer = event.state && event.state[STATE_KEY];
    // A Work's entry is a list too: session_navigation.js loads it when it is not here.
    if (layer && layer !== 'chat' && !listIsHere(sidebar)) return;
    if (layer && mobile.matches) showLayer(layer === 'chat' ? 'chat' : 'list');
  }, {signal: signal});

  // A deliberate swipe starting at the left edge drags the chat layer with the
  // finger. Vertical transcript scrolling wins unless horizontal movement is
  // clearly dominant, so ordinary reading never accidentally changes views.
  var drag = null;
  var EDGE_PX = 28;
  var COMMIT_RATIO = 0.28;
  var DIRECTION_LOCK_PX = 8;
  var VERTICAL_CANCEL_RATIO = 1.5;

  function resetDrag() {
    if (drag) {
      try { detail.releasePointerCapture(drag.id); } catch (_) {}
    }
    drag = null;
    body.classList.remove('mobile-stack-dragging');
    detail.style.removeProperty('--mobile-chat-x');
  }

  detail.addEventListener('pointerdown', function (event) {
    if (!initialized || !mobile.matches || body.classList.contains('mobile-list-open') ||
        !event.isPrimary || event.clientX > EDGE_PX ||
        event.target.closest('input, textarea, select, button, a, [contenteditable]')) return;
    drag = {
      id: event.pointerId,
      startX: event.clientX,
      startY: event.clientY,
      horizontal: false,
    };
    // Keep receiving the gesture even when a fast move leaves its initial
    // target. This does not block vertical scrolling; touch-action still lets
    // the browser cancel a native pan-y gesture.
    try { detail.setPointerCapture(event.pointerId); } catch (_) {}
  }, {signal: signal});

  detail.addEventListener('pointermove', function (event) {
    if (!drag || event.pointerId !== drag.id) return;
    var dx = Math.max(0, event.clientX - drag.startX);
    var dy = Math.abs(event.clientY - drag.startY);
    if (!drag.horizontal) {
      if (dy > 10 && dy > dx * VERTICAL_CANCEL_RATIO) { resetDrag(); return; }
      if (dx < DIRECTION_LOCK_PX || dx <= dy) return;
      drag.horizontal = true;
      body.classList.add('mobile-stack-dragging');
    }
    event.preventDefault();
    detail.style.setProperty('--mobile-chat-x', Math.min(dx, detail.clientWidth) + 'px');
  }, {passive: false, signal: signal});

  function finishDrag(event) {
    if (!drag || event.pointerId !== drag.id) return;
    var dx = Math.max(0, event.clientX - drag.startX);
    var dy = Math.abs(event.clientY - drag.startY);
    var horizontal = drag.horizontal || (dx >= DIRECTION_LOCK_PX && dx > dy);
    var shouldOpen = horizontal && dx >= detail.clientWidth * COMMIT_RATIO;
    if (shouldOpen) {
      drag = null;
      openList();
      return;
    }
    resetDrag();
  }
  detail.addEventListener('pointerup', finishDrag, {signal: signal});
  detail.addEventListener('pointercancel', resetDrag, {signal: signal});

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
        body.classList.contains('mobile-list-open') ||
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
    listIsHere: listIsHere
  };
  document.addEventListener('agentdeck:session-navigation', init);
  init();
})();
