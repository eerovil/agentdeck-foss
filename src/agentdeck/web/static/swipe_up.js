// On a phone a swipe to the right goes up a level (#6178): a Work or a chat to the front page.
// A chat docked on its Work is one page with it (#6187), so there is no step between the two
// (#6231); only a chat that came without its Work follows its Work link first (#6242). The
// phone's own Back and ← stay the page before (#6040).
// From the edge of the screen too: a phone that puts its Back swipe there takes the finger
// away and this lets go, and on one that does not, nothing else would answer. A label follows
// the finger, names where letting go leads, and lights up once it will.
(function () {
  'use strict';

  var LOCK_PX = 24;
  var SWIPE_PX = 90;
  var BACK_PX = 24;
  var EDGE_PX = 28;  // Chrome's own Back starts within 24 px of the edge
  var LOAD_MS = 20000;
  var IN_APP = / AgentDeckApp\b/.test(navigator.userAgent);
  var phone = window.matchMedia('(max-width: 999px)');
  var swipe = null;
  var leaving = 0;
  var label = null;

  // Where up leads from the page under the finger, or null when it has nothing above it here.
  function above(target) {
    var chat = document.querySelector('body.session-page:not(.mobile-list-open) .session-layout > .session-detail');
    if (chat) {
      var size = window.AgentDeckWorkDock.size();
      // A chat and its Work are one page, its top bar too: all of it counts.
      if (!size && !chat.contains(target)) return null;
      var work = !size && chat.querySelector('.session-work-link');
      if (!work) return {path: '/', name: 'Front page'};
      var url = new URL(work.href);
      return {path: url.pathname, hash: url.hash, name: 'Work'};
    }
    // Anywhere on the page: a short Work leaves most of the screen, and every Work a margin at
    // its sides, outside its own box.
    return document.querySelector('body.work-page main.work-main[data-work-id]') ? {path: '/', name: 'Front page'} : null;
  }

  // Something under the finger has its own use for a sideways move: a wide table, a map.
  function ownsSideways(target) {
    if (target.closest('input, textarea, select, [contenteditable]')) return true;
    for (var el = target; el && el !== document.body; el = el.parentElement) {
      var style = getComputedStyle(el);
      if (style.touchAction === 'none') return true;
      if (/auto|scroll/.test(style.overflowX) && el.scrollWidth > el.clientWidth + 1 &&
          !el.matches('.session-detail')) return true;
    }
    return false;
  }

  function busy() {
    var selected = window.getSelection();
    return document.body.classList.contains('diff-open') ||
      Boolean(selected && !selected.isCollapsed) ||
      document.querySelector(':popover-open, dialog[open], .topbar details[open]') !== null;
  }

  function hide() {
    swipe = null;
    if (label) label.remove();
    label = null;
  }

  function draw(dx, ready) {
    if (!label) {
      label = document.createElement('div');
      label.className = 'swipe-up';
      label.setAttribute('aria-hidden', 'true');
      label.textContent = '↑ ' + swipe.up.name;
      document.body.appendChild(label);
    }
    label.classList.toggle('ready', ready);
    label.style.setProperty('--swipe-x', Math.max(0, Math.min(dx, SWIPE_PX)) + 'px');
  }

  function ready(dx, dy) {
    swipe.furthest = Math.max(swipe.furthest, dx);
    return dx >= SWIPE_PX && dy * 2 < dx && swipe.furthest - dx < BACK_PX;
  }

  document.addEventListener('touchstart', function (e) {
    if (Date.now() - leaving < LOAD_MS) return;
    hide();
    var t = e.target;
    if (!phone.matches || window.top !== window || e.touches.length !== 1 || !t || !t.closest) return;
    var up = above(t);
    if (!up || busy() || ownsSideways(t)) return;
    swipe = {x: e.touches[0].clientX, y: e.touches[0].clientY, up: up, furthest: 0, locked: false};
  }, {passive: true});

  document.addEventListener('touchmove', function (e) {
    if (!swipe) return;
    if (e.touches.length !== 1) { hide(); return; }
    var dx = e.touches[0].clientX - swipe.x;
    var dy = Math.abs(e.touches[0].clientY - swipe.y);
    if (!swipe.locked) {
      if (Math.max(Math.abs(dx), dy) < LOCK_PX) return;
      if (dx <= dy * 1.2) { hide(); return; }  // reading, or the diff's swipe to the left
      swipe.locked = true;
    }
    draw(dx, ready(dx, dy));
  }, {passive: true});

  document.addEventListener('touchend', function (e) {
    if (!swipe) return;
    var touch = e.changedTouches[0];
    var dx = touch.clientX - swipe.x;
    // A fast swipe can be sampled as only a start and an end: it is judged by its end.
    if (busy() || !ready(dx, Math.abs(touch.clientY - swipe.y))) { hide(); return; }
    draw(dx, true);
    var up = swipe.up;
    if (navigator.vibrate) navigator.vibrate(15);
    swipe = null;
    leaving = Date.now();
    window.AgentDeckPhoneBack.up(up.path, up.hash);
  }, {passive: true});

  // The phone or the browser took the finger for its own Back. Chrome says so only with
  // `pointercancel` and still sends the `touchend`. It sends the same for any pan it starts,
  // also on a code block that has nothing to scroll, so only a swipe from the edge lets go.
  // The Android app has no such Back, so there it never does.
  document.addEventListener('touchcancel', hide, {passive: true});
  document.addEventListener('pointercancel', function () {
    if (swipe && !IN_APP && swipe.x < EDGE_PX) hide();
  }, {passive: true});

  // The label stays lit until the page it leads to shows.
  function arrived() { leaving = 0; hide(); }
  window.addEventListener('pageshow', arrived);
  window.addEventListener('popstate', arrived);
  document.addEventListener('agentdeck:session-navigation', arrived);
})();
