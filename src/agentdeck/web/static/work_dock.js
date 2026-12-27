// On a phone a chat and its Work are one page (#6187): the Work behind, the chat docked over
// it from the bottom edge at one of three sizes. Its handle or header drags it, a tap on the
// handle switches between full and half, a swipe up on it opens it full and one down the Work
// (#6227). The Work comes inside the chat's own page and its changes on the chat's own stream,
// so opening a chat still costs one page and one connection.
// With no Work in the page the chat is what it was, with its Work link.
(function () {
  'use strict';

  var phone = window.matchMedia('(max-width: 999px)');
  var STATE = 'agentdeckDock';
  var SHOWN = 'agentdeck-docked';
  var WISH = 'agentdeck-dock-wish';
  var LOCK_PX = 10;
  var END_PX = 80;
  var PULL_PX = 40;
  var SWIPE_PX_MS = .4;
  var dock = null;

  function stored(name, value) {
    try {
      if (value !== undefined) sessionStorage.setItem(name, value);
      return sessionStorage.getItem(name);
    } catch (_) { return null; }
  }

  // The chat and Work this window showed last, before this page says its own.
  var before = stored(SHOWN);

  // Said each time what the page shows changes, and when Back brings a kept page: a chat without
  // its Work says so too. A page in a frame shares this window's store and says nothing.
  function say() {
    if (window.top === window) stored(SHOWN, layoutOf() ? dock.shown : '');
  }

  // The size a page that stepped back to this one asked for, once.
  function wish() {
    var size = stored(WISH);
    try { sessionStorage.removeItem(WISH); } catch (_) { /* none */ }
    return size;
  }

  // Back never steps between a Work and its chat (#6231). A page loaded right over the same two
  // (a notification, a link in a message) goes back to them, at the size it would have had.
  function stepsBack() {
    var move = window.navigation && window.navigation.activation;
    var from = move && move.navigationType === 'push' && move.from && move.from.url;
    if (!before || !from || !/^\/(sessions|chats)\//.test(new URL(from).pathname)) return false;
    var work = document.querySelector('body.work-page .work-main[data-open-chat]');
    if (work ? location.hash === '#page' : !dock) return false;
    var here = work ? work.dataset.openChatKey + ' ' + location.pathname : dock.shown;
    if (here !== before) return false;
    stored(WISH, location.hash === '#work' ? 'half' : 'full');
    history.back();
    return true;
  }
  window.addEventListener('pageshow', function (event) {
    if (!event.persisted) return;
    say();
    var size = wish();
    if (size) resize(size);
  });

  function layoutOf() { return dock && dock.layout.isConnected ? dock.layout : null; }

  // The Work's part is out of reach while the chat covers it, or the list covers both.
  function sync() {
    if (!layoutOf()) return;
    dock.work.inert = dock.size === 'full' || document.body.classList.contains('mobile-list-open');
  }

  function show(size) {
    dock.size = size;
    dock.layout.dataset.dock = size;
    dock.handle.setAttribute('aria-expanded', String(size === 'full'));
    sync();
  }

  // The size stays with the page's own history entry, so a reload and Back find it again.
  function keep() {
    if (!layoutOf()) return;
    var state = Object.assign({}, history.state || {});
    state[STATE] = dock.size;
    history.replaceState(state, '', location.href);
  }

  function resize(size) {
    if (!layoutOf()) return;
    show(size);
    keep();
  }

  function drags(bar) {
    var from = null;
    var top = null;
    bar.addEventListener('touchstart', function (event) {
      var touch = event.touches[0];
      from = event.touches.length === 1 && !event.target.closest('[popover]')
        ? {x: touch.clientX, y: touch.clientY, at: dock.detail.offsetTop, since: event.timeStamp} : null;
      top = null;
    }, {passive: true});
    bar.addEventListener('touchmove', function (event) {
      if (!from) return;
      var by = event.touches[0].clientY - from.y;
      var aside = Math.abs(event.touches[0].clientX - from.x);
      if (top === null) {
        if (Math.max(Math.abs(by), aside) < LOCK_PX) return;
        if (aside >= Math.abs(by)) { from = null; return; }  // a swipe to the side is not this
      }
      event.preventDefault();
      // The keyboard gives the chat the whole room: a pull down puts the keyboard away.
      if (dock.detail.classList.contains('keyboard-up')) {
        if (by > 30) { document.activeElement.blur(); from = null; }
        return;
      }
      var room = dock.layout.clientHeight;
      top = Math.max(0, Math.min(room - lowHeight(), from.at + by));
      dock.layout.classList.add('dock-dragging');
      dock.detail.style.top = top + 'px';
    }, {passive: false});
    // Where a pull leads, or null when the chat stays where it is let go. From half there is one
    // size each way: full above, low below. From full or low a quick pull goes all the way, and
    // a slow one stays put. A fast swipe can come as only a start and an end.
    function leads(event) {
      if (event.type !== 'touchend' || !from || dock.detail.classList.contains('keyboard-up')) return null;
      var touch = event.changedTouches[0];
      var by = touch.clientY - from.y;
      var far = Math.abs(by);
      if (far < PULL_PX || (top === null && Math.abs(touch.clientX - from.x) >= far)) return null;
      var quick = far / Math.max(1, event.timeStamp - from.since) >= SWIPE_PX_MS;
      return dock.size === 'half' || quick ? (by < 0 ? 'full' : 'low') : null;
    }
    function drop(event) {
      var end = leads(event);
      from = null;
      if (top === null && !end) return;
      event.stopPropagation();  // not also the chat's quick swipe to its first message
      if (event.cancelable) event.preventDefault();
      var share = top / dock.layout.clientHeight;
      top = null;
      dock.layout.classList.remove('dock-dragging');
      dock.detail.style.top = '';
      if (event.type === 'touchend') resize(end || (share < .25 ? 'full' : share > .62 ? 'low' : 'half'));
    }
    bar.addEventListener('touchend', drop);
    bar.addEventListener('touchcancel', drop);
  }

  // At its lowest the chat still shows its handle, header and message box.
  function lowHeight() {
    var form = dock.detail.querySelector('.inject-form');
    var need = dock.handle.offsetHeight + dock.head.offsetHeight + (form ? form.offsetHeight + 20 : 24);
    return Math.min(need, dock.layout.clientHeight * .6);
  }

  // A chat at its newest message stays there when its room changes, a keyboard's too.
  function watch() {
    var detail = dock.detail;
    var atEnd = true;
    var seen = 0;
    var layout = dock.layout;
    detail.addEventListener('scroll', function () {
      // Between two steps of a change of size it says nothing about where the reader was.
      if (detail.clientHeight !== seen) return;
      atEnd = detail.scrollHeight - detail.scrollTop - detail.clientHeight < END_PX;
    }, {passive: true});
    var observer = new ResizeObserver(function () {
      layout.style.setProperty('--dock-low', Math.round(lowHeight()) + 'px');
      if (atEnd) detail.scrollTop = detail.scrollHeight;
      seen = detail.clientHeight;
    });
    observer.observe(detail);
    var form = detail.querySelector('.inject-form');
    if (form) observer.observe(form);
    return observer;
  }

  // The Work a chat's page carries, taken out of it once, for either layout. `tail` tells the
  // chat's stream to bring the Work's changes too, and what the page shows already.
  function take(detail) {
    var held = detail && detail.querySelector(':scope > template[data-chat-work]');
    if (!held) return null;
    held.remove();
    return {
      path: held.dataset.path, title: held.dataset.title,
      tail: new URL(held.dataset.stream, location.href).search.slice(1),
      content: document.importNode(held.content, true),
    };
  }

  function drop() {
    if (!dock) return;
    dock.observer.disconnect();
    if (window.htmx) htmx.trigger(dock.work, 'htmx:beforeCleanupElement');
    dock.work.remove();
    dock.layout.removeAttribute('data-dock');
    dock = null;
  }

  // Puts the chat just placed on the page over its Work. `size` is what the reader asked for;
  // without one the history entry says it, then the address. Before htmx binds the chat.
  function mount(detail, size) {
    drop();
    say();
    var layout = detail && detail.parentElement;
    if (!detail || !phone.matches || layout.classList.contains('front-columns')) return;
    var held = take(detail);
    // A chat that came without its Work, once: its link tries both again, by the Work's own
    // address (#6242), and `#work` has the Work in view then (#6337). Without it that time too
    // the link asks for the Work alone, which would else lead back here. An in-place open names
    // a size, and the address is not yet its own.
    var link = !held && detail.querySelector('.session-work-link');
    if (link) link.hash = !size && location.hash === '#work' ? 'page' : 'work';
    if (!held) return;
    var work = document.createElement('section');
    work.className = 'phone-work';
    work.setAttribute('aria-label', 'Work');
    // Its button to the chat already on the page goes; live updates bring it back, so by rule.
    var rule = document.createElement('style');
    rule.textContent = '.phone-work .wd-open-chat[data-session-key="' +
      CSS.escape(detail.dataset.sessionKey) + '"] { display: none; }';
    work.append(rule, held.content);
    var handle = document.createElement('button');
    handle.type = 'button';
    handle.className = 'dock-handle';
    handle.setAttribute('aria-label', 'Chat over the whole screen');
    handle.addEventListener('click', function () { resize(dock.size === 'full' ? 'half' : 'full'); });
    layout.insertBefore(work, detail);
    detail.prepend(handle);
    dock = {
      layout: layout, detail: detail, work: work, handle: handle, tail: held.tail,
      head: detail.querySelector('.session-detail-head'),
      path: held.path, shown: detail.dataset.sessionKey + ' ' + held.path,
    };
    say();
    var wished = wish();
    show(size || wished || (history.state && history.state[STATE]) || (location.hash === '#work' ? 'half' : 'full'));
    dock.observer = watch();
    drags(handle);
    drags(dock.head);
  }

  // The chat's stream, bringing the docked Work's changes too.
  function streamUrl(url) { return layoutOf() && url ? url + '&' + dock.tail : url; }

  // One opened again after a break names none of the Work's sections: what the page shows has
  // moved on since, so it is sent them all.
  document.addEventListener('htmx:sseOpen', function (event) {
    if (event.target !== document.body) return;
    var url = new URL(document.body.getAttribute('sse-connect') || '', location.href);
    if (!url.searchParams.get('work') || !url.searchParams.get('sig')) return;
    url.searchParams.set('sig', '');
    url.searchParams.delete('chat');
    document.body.setAttribute('sse-connect', url.pathname + url.search);
  });

  window.AgentDeckWorkDock = {
    take: take,
    mount: mount,
    drop: drop,
    keep: keep,
    resize: resize,
    sync: sync,
    streamUrl: streamUrl,
    // The size, or null on a page with no docked chat.
    size: function () { return layoutOf() && phone.matches ? dock.size : null; },
    stepsBack: stepsBack,
    // The Work on the page beside its chat, by its address.
    workPath: function () { return layoutOf() && phone.matches ? dock.path : null; },
    shows: function (key) { return Boolean(layoutOf() && phone.matches && dock.detail.dataset.sessionKey === key); },
  };

  // Deferred, so this runs before htmx binds the page and opens its stream.
  if (document.body.classList.contains('session-stack-page')) {
    mount(document.querySelector('.session-layout > .session-detail'));
    if (dock) document.body.setAttribute('sse-connect', streamUrl(document.body.getAttribute('sse-connect')));
  }
})();
