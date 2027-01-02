(function () {
  'use strict';

  // Extra desktop panes are independent documents. Their parent owns pane
  // selection, while ordinary links inside the frame keep normal browser
  // navigation instead of trying to build a sidebar that the compact page omits.
  if (document.body.classList.contains('session-pane-page')) return;

  var mobile = window.matchMedia('(max-width: 999px)');
  var requestGeneration = 0;
  var LIST_STATE = 'list';
  var CHAT_STATE = 'chat';
  var WORK_STATE = 'work';
  var STATE_KEY = 'agentdeckMobileLayer';
  // Whether this document arrived on one of its own history entries (a reload, Back into
  // it) rather than fresh. Read before the load below stamps the entry it arrived on.
  var arrivedOnEntry = Boolean(history.state && history.state[STATE_KEY]);

  function setTitle(title) {
    if (window.AgentDeckWindowTitle) AgentDeckWindowTitle.setBase(title);
    else document.title = title;
  }

  // `besideWork`: the Work a computer shows beside this chat, on the one entry of both (#6231).
  function state(layer, path, besideWork) {
    var next = Object.assign({}, history.state || {});
    next[STATE_KEY] = layer;
    next.agentdeckPath = path;
    delete next.agentdeckBesideWork;
    if (besideWork) next.agentdeckBesideWork = besideWork;
    return next;
  }

  // A page opened in place, on a phone numbered for Back (#6040, mobile_session_stack.js).
  function pushEntry(layer, path) {
    AgentDeckPhoneBack.push(state(layer, path), path);
  }

  function selectedKey(path) {
    var match = path.match(/^\/sessions\/([^/?#]+)/);
    if (match) return decodeURIComponent(match[1]);
    if (!/^\/chats\/[^/?#]+/.test(path)) return null;
    var detail = document.querySelector('.session-detail[data-session-key]');
    if (detail) return detail.dataset.sessionKey;
    var card = Array.from(document.querySelectorAll('#sessions a.session')).find(
      function (candidate) {
        return new URL(candidate.href, location.href).pathname === path;
      }
    );
    return card ? card.dataset.sessionKey : null;
  }

  function syncSelectedRows(path, selectedSessionKey) {
    var key = selectedSessionKey || selectedKey(path);
    document.querySelectorAll('#sessions a.session').forEach(function (row) {
      var selected = row.dataset.sessionKey === key;
      row.classList.toggle('selected', selected);
      var link = row.matches('a') ? row : row.querySelector('a[data-session-key]');
      if (!link) return;
      if (selected) link.setAttribute('aria-current', 'page');
      else link.removeAttribute('aria-current');
    });
  }

  // Where closing a chat goes, and over which stream. A chat page's own sidebar holds no
  // list (#2603) and says `/` (chat_page.html); a page a chat was opened over in-page — the
  // Works, a Work, the chats view — is recorded as it is promoted (#2256).
  function listLayer() {
    var sidebar = document.querySelector('.session-layout > .session-sidebar');
    return {
      path: (sidebar && sidebar.dataset.listPath) || '/',
      stream: (sidebar && sidebar.dataset.listStream) || '/events'
    };
  }

  function dispatchNavigation() {
    document.dispatchEvent(new CustomEvent('agentdeck:session-navigation'));
  }

  function switchStream(url, force) {
    if (!url || (!force && document.body.getAttribute('sse-connect') === url)) return;
    if (window.htmx) htmx.trigger(document.body, 'htmx:beforeCleanupElement');
    document.body.setAttribute('sse-connect', url);
    if (window.htmx && htmx.reconnectSSE) htmx.reconnectSSE(document.body);
  }

  // The deck scrolls the document; a chat page's deck is a sidebar that scrolls
  // itself, and `body.session-page` stops the document scrolling at all. So the
  // two conversions below move the reader's place from one scroller to the
  // other. Measuring an anchor the move carries along, rather than copying the
  // number across, absorbs the sticky topbar and the padding each side adds
  // (#2091).
  function anchorFor(root) {
    return (root && root.querySelector('#sessions')) || null;
  }

  function keepPlace(anchor, top, apply) {
    if (!anchor || top == null || !anchor.isConnected) return;
    apply(anchor.getBoundingClientRect().top - top);
  }

  // Where the deck's place has to be put back once the new page is standing.
  // Set while the document is still the scroller and read after `session-page`
  // has taken that scrolling away, because losing it moves the content again.
  var pendingPlace = null;

  function ensureLayout() {
    var main = document.querySelector('main');
    var layout = main.querySelector('.session-layout');
    if (layout) return layout;
    // Opened from the deck: everything in `main` becomes the sidebar's content,
    // and without this the reader is dropped at the top of a list they had
    // scrolled — the further down the Deckhand panel the row was, the bigger
    // the jump.
    var anchor = anchorFor(main);
    var anchorTop = anchor ? anchor.getBoundingClientRect().top : null;
    layout = document.createElement('div');
    layout.className = 'session-layout';
    var sidebar = document.createElement('aside');
    sidebar.className = 'session-sidebar';
    sidebar.setAttribute('aria-label', 'All sessions');
    sidebar.dataset.listPath = location.pathname + location.search;
    sidebar.dataset.listStream = document.body.getAttribute('sse-connect') || '/events';
    while (main.firstChild) sidebar.appendChild(main.firstChild);
    layout.appendChild(sidebar);
    main.appendChild(layout);
    pendingPlace = {anchor: anchor, top: anchorTop, sidebar: sidebar};
    if (!mobile.matches && document.body.classList.contains('front-page')) {
      frontColumns(layout, sidebar);
    }
    return layout;
  }

  // Desktop: the front page, one Work and one chat side by side (#2290). Opened
  // over the front page, the front page stays live as the left column, a Work
  // takes the middle one and a chat the right one; the diff, when open, is a
  // fourth. The body's stream follows the chat and brings the changes of the
  // chat's own Work too (#6187), as on a phone; the front page keeps a stream of
  // its own, and so does a Work whose chat is not open. Mobile never builds this.
  function frontColumns(layout, sidebar) {
    layout.classList.add('front-columns');
    document.body.classList.add('front-columns-page');
    layout.appendChild(emptyWorkColumn());
    // The front page's live parts were bound to the body's stream when the page
    // loaded. Their own stream binds them again once it opens, and the body's is
    // restarted so the old binding goes with it instead of swapping each push twice.
    ownStream(sidebar, sidebar.dataset.listStream);
    if (window.htmx && htmx.reconnectSSE) htmx.reconnectSSE(document.body, true);
  }

  function ownStream(column, url) {
    column.setAttribute('sse-connect', url);
    if (window.htmx && htmx.reconnectSSE) htmx.reconnectSSE(column);
  }

  function filledWorkColumn(path, title, work) {
    var column = document.createElement('section');
    column.className = 'work-column';
    column.setAttribute('aria-label', 'Selected Work');
    column.dataset.workPath = path;
    column.dataset.workTitle = title || 'agentdeck';
    column.appendChild(work);
    return column;
  }

  // What a stream is told of the Work column: what the page brought, the first time. Later the
  // column has moved on, so it is sent every section, and still which chat is the Work's when
  // the page asked for that (`chat=1`, #5785) and no stream has said it yet.
  function workTail(column) {
    var tail = column.agentdeckTail || (column.getAttribute('sse-connect') || '').split('?')[1] || '';
    if (/(^|&)chat=1/.test(tail)) column.agentdeckAsksChat = true;
    var settled = column.querySelector(':scope > .work-main[data-chat-settled]');
    var first = column.agentdeckTail;
    column.agentdeckTail = null;
    return first || (column.agentdeckAsksChat && !settled ? 'sig=&chat=1' : 'sig=');
  }

  // The Work column on a stream of its own, unless it has one: its chat is not beside it.
  function followAlone(column) {
    if (!column || !column.dataset.workPath || column.hasAttribute('sse-connect')) return;
    ownStream(column, '/events' + column.dataset.workPath + '?' + workTail(column));
  }

  // The stream for the chat just placed. Beside its own Work, one stream brings both.
  function chatStream(layout, detail, url) {
    var column = layout.querySelector(':scope > .work-column');
    if (!column) return AgentDeckWorkDock.streamUrl(url);
    var work = column.querySelector(':scope > .work-main');
    if (!work || work.dataset.workId !== detail.dataset.chatWorkId) {
      followAlone(column);
      return url;
    }
    var tail = workTail(column);
    if (column.hasAttribute('sse-connect')) {
      if (window.htmx) htmx.trigger(column, 'htmx:beforeCleanupElement');
      column.removeAttribute('sse-connect');
    }
    return url + '&' + tail;
  }

  function emptyWorkColumn() {
    var column = document.createElement('section');
    column.className = 'work-column';
    column.setAttribute('aria-label', 'Selected Work');
    var note = document.createElement('p');
    note.className = 'work-column-empty';
    note.textContent = 'Open a Work to see it here.';
    column.appendChild(note);
    return column;
  }

  // `htmx.remove` only detaches the node: it runs none of htmx's cleanup, so a stream
  // the node or anything in it held stays open. A Work's stream sends nothing but
  // comments while the Work is unchanged, so the SSE extension never notices its
  // element is gone, and every Work opened and left kept a stream rebuilding its page
  // on the server until the deck crawled (#2359). Close them first.
  function removeNode(node) {
    if (window.htmx) {
      [node].concat(Array.from(node.querySelectorAll('*'))).forEach(function (element) {
        htmx.trigger(element, 'htmx:beforeCleanupElement');
      });
    }
    node.remove();
  }

  function rowPath(row) {
    var link = row.querySelector('a.fr-body');
    return link ? new URL(link.href, location.href).pathname : null;
  }

  // The open Work's row on the front page, marked the way an open chat's card is.
  function syncOpenWork() {
    var column = document.querySelector('.session-layout > .work-column');
    var work = column && column.querySelector('.work-main[data-work-id]');
    var id = work ? work.dataset.workId : null;
    // A Work still loading (#2422) has no page yet to name it; its row is the one it opens.
    var loading = column && column.dataset.workLoading;
    document.querySelectorAll('.front-columns > .session-sidebar .fr[data-work-id]').forEach(
      function (row) {
        var open = loading ? rowPath(row) === loading : row.dataset.workId === id;
        row.classList.toggle('is-open', open);
        var link = row.querySelector('a.fr-body');
        if (!link) return;
        if (open) link.setAttribute('aria-current', 'page');
        else link.removeAttribute('aria-current');
      }
    );
  }

  // Scripts a fetched page names in its content (the new-chat model picker) are
  // inert once parsed; load any this document does not already have.
  function loadScripts(root) {
    root.querySelectorAll('script[src]').forEach(function (script) {
      var src = script.getAttribute('src');
      var known = Array.from(document.querySelectorAll('script[src]')).some(function (other) {
        return other !== script && other.getAttribute('src') === src;
      });
      if (known) return;
      var fresh = document.createElement('script');
      fresh.src = src;
      document.head.appendChild(fresh);
    });
  }

  function isWorkPath(path) {
    return /^\/works\/[^?#]+$/.test(path) && !/\/(action|message|visibility)$/.test(path);
  }

  // The chat column empties, and the body's stream goes back to the front page's.
  function dropChat() {
    var detail = document.querySelector('.session-layout > .session-detail');
    if (detail) removeNode(detail);
    AgentDeckWorkDock.drop();
    dropDiff();
    document.body.classList.remove('session-stack-page');
  }

  // The chat a Work opens beside itself on a desktop (#2345), named by the Work page.
  function workChat(column) {
    var work = column && column.querySelector('.work-main[data-open-chat]');
    if (!work || mobile.matches) return null;
    var url = new URL(work.dataset.openChat, location.href);
    if (url.origin !== location.origin) return null;
    // The query names this Work for a chat several Works share (#2567).
    return {key: work.dataset.openChatKey, path: url.pathname + url.search};
  }

  // The navigation that left the third column as the deck chose it: its own chat, or none.
  // Opening anything else is a newer navigation, and using the chat clears this.
  var deckChose = -1;

  // A page drawn from the last front-page pass names a chat as old as that pass (#5785). The
  // fresh build says once which chat it is now, and that one opens instead, unless the
  // reader has opened or used a chat since. Later changes never move the chat.
  function settleWorkChat(event) {
    var slot = event.target;
    var fresh = slot && slot.id === 'work-chat-choice' && slot.firstElementChild;
    var work = fresh && slot.closest('.work-main');
    if (!work || work.dataset.chatSettled) return;
    work.dataset.chatSettled = '1';
    var before = work.dataset.openChatKey;
    if (!fresh.dataset.key) {
      var old = workChat(work.closest('.front-columns > .work-column'));
      delete work.dataset.openChatKey;
      delete work.dataset.openChat;
      if (!old || deckChose !== requestGeneration) return;
      // The Work has no chat now: the one the deck chose leaves, or never arrives.
      deckChose = ++requestGeneration;
      dropEarlyChat();
      dropChat();
      followAlone(work.closest('.work-column'));
      switchStream(listLayer().stream);
      dispatchNavigation();
      return;
    }
    work.dataset.openChatKey = fresh.dataset.key;
    work.dataset.openChat = fresh.dataset.href;
    if (fresh.dataset.key === before || deckChose !== requestGeneration) return;
    var chat = workChat(work.closest('.front-columns > .work-column'));
    if (chat) openSession(null, chat.path, false, {beside: true});
  }

  ['pointerdown', 'keydown', 'wheel', 'input'].forEach(function (name) {
    document.addEventListener(name, function (event) {
      if (event.isTrusted && event.target.closest && event.target.closest('.session-detail')) {
        deckChose = -1;
      }
    }, {capture: true, passive: true});
  });

  function shownChatKey() {
    var detail = document.querySelector('.session-layout > .session-detail');
    return detail ? detail.dataset.sessionKey : null;
  }

  // The Work a click is still loading (#2422). Every load takes a new generation and drops
  // the one before, so a second click on the same row threw away the answer about to land,
  // and clicking faster than the Work loads never opened it. A repeat joins the load instead.
  var workLoad = null;

  // The chat a pressed row names (#5785), read alongside its Work and shown as soon as it is
  // there (#6688). Only one is ever on its way: the next press stops it. The Work still says
  // which chat opens; a row that named another one, or a read that failed, leaves the chat to
  // load the usual way.
  var earlyChat = null;

  function dropEarlyChat() {
    if (earlyChat) earlyChat.abort.abort();
    earlyChat = null;
  }

  function chatHeaders() {
    return {'Accept': 'text/html', 'X-AgentDeck-Session-Navigation': 'detail'};
  }

  function startEarlyChat(href) {
    dropEarlyChat();
    if (!href || mobile.matches) return;
    var url = new URL(href, location.href);
    if (url.origin !== location.origin || !/^\/(sessions|chats)\/[^/?#]+$/.test(url.pathname)) return;
    var abort = new AbortController();
    // A chat several Works share names its Work in the query (#2567), so that is kept.
    var path = url.pathname + url.search;
    earlyChat = {
      path: path,
      abort: abort,
      read: fetch(path, {headers: chatHeaders(), signal: abort.signal})
        .then(readChat)
        .catch(function () { return null; })
    };
  }

  // A chat's answer read to its end: one cut off on the way, or with no chat in it, fails.
  async function readChat(response) {
    if (!response.ok) throw new Error('session request failed: ' + response.status);
    var page = new DOMParser().parseFromString(await response.text(), 'text/html');
    var detail = page.querySelector('.session-detail');
    if (!detail) throw new Error('session detail missing from response');
    return {response: response, page: page, detail: detail};
  }

  // The answer already on its way for this chat, handed over once; null when there is none.
  function takeEarlyChat(path) {
    var early = earlyChat;
    if (!early || early.path !== path) {
      dropEarlyChat();
      return null;
    }
    earlyChat = null;
    return early.read;
  }

  function openWork(path, updateHistory, chatHref) {
    if (workLoad && workLoad.path === path && workLoad.generation === requestGeneration) {
      return workLoad.done;
    }
    var load = {path: path, generation: requestGeneration + 1};
    load.done = loadWork(path, updateHistory, chatHref).finally(function () {
      if (workLoad === load) workLoad = null;
    });
    workLoad = load;
    return load.done;
  }

  // The Work column a click fills at once, before the Work has arrived (#2422): the row
  // is marked open and the address moves, so the press is answered however slow the Work.
  function loadingWorkColumn(path, row) {
    var column = document.createElement('section');
    column.className = 'work-column';
    column.setAttribute('aria-label', 'Selected Work');
    column.setAttribute('aria-busy', 'true');
    column.dataset.workLoading = path;
    var title = row && row.querySelector('.fr-title');
    column.appendChild(AgentDeckWorkDock.waiting(title && title.textContent.trim()));
    return column;
  }

  function rowOf(layout, path) {
    return Array.from(layout.querySelectorAll('.session-sidebar .fr[data-work-id]'))
      .find(function (candidate) { return rowPath(candidate) === path; });
  }

  // A Work just read, in the place of `old`: its column that was loading, or another Work's.
  function placeWork(old, path, held) {
    var fresh = filledWorkColumn(path, held.title, held.content);
    fresh.agentdeckTail = held.tail;
    old.parentNode.insertBefore(fresh, old);
    removeNode(old);
    AgentDeckWorkDock.arrived(fresh);
    syncOpenWork();
    return fresh;
  }

  // The chat already open keeps its place; its stream is opened again where it was, to bring
  // the changes of the Work that has just come beside it.
  function joinChat(column) {
    var layout = column.parentNode;
    var detail = layout.querySelector(':scope > .session-detail');
    if (detail) switchStream(chatStream(layout, detail, document.body.getAttribute('sse-connect')));
    else followAlone(column);
  }

  // The Work of a chat that is open already, into the column that says it is loading (#6688).
  // The chat goes on whatever comes of it; a column replaced meanwhile drops the answer.
  async function followWork(loading, path) {
    var held = null;
    try { held = await AgentDeckWorkDock.read(path); } catch (_) { /* said below */ }
    if (!loading.isConnected) return;
    if (held) joinChat(placeWork(loading, path, held));
    else workFailed(loading, path);
  }

  function workFailed(loading, path) {
    loading.removeAttribute('aria-busy');
    loading.replaceChildren(AgentDeckWorkDock.failed(function () {
      loading.replaceChildren(AgentDeckWorkDock.waiting());
      followWork(loading, path);
    }));
  }

  function showWorkLoading(path, updateHistory) {
    var layout = ensureLayout();
    if (!layout.classList.contains('front-columns')) return false;
    var row = rowOf(layout, path);
    var column = layout.querySelector(':scope > .work-column');
    var fresh = loadingWorkColumn(path, row);
    layout.insertBefore(fresh, column);
    if (column) removeNode(column);
    dropChat();
    document.body.classList.add('session-page');
    document.body.classList.remove('session-list-page', 'mobile-list-open');
    settlePlace();
    syncOpenWork();
    if (updateHistory) history.pushState(state(WORK_STATE, path), '', path);
    return true;
  }

  async function loadWork(path, updateHistory, chatHref) {
    var chosen = deckChose === requestGeneration;
    var generation = ++requestGeneration;
    dropEarlyChat();
    var loading = null;
    var pushed = false;
    var from = location.pathname;
    var parent = null;
    var placed = null;
    try {
      var layout = document.querySelector('.session-layout.front-columns');
      var column = layout && layout.querySelector(':scope > .work-column');
      var there = Boolean(column && column.dataset.workPath === path);
      if (!there) {
        startEarlyChat(chatHref);
        if (showWorkLoading(path, updateHistory)) {
          loading = document.querySelector('.front-columns > .work-column[data-work-loading]');
          pushed = updateHistory;
          updateHistory = false;
        }
        var reading = AgentDeckWorkDock.read(path);
        var early = earlyChat;
        if (early && loading) early.read.then(function (chat) {
          if (!chat || generation !== requestGeneration || earlyChat !== early) return;
          // One that names another Work, or none, is placed once the Work has said its chat.
          if (chat.detail.dataset.chatWorkPath !== path) return;
          // The chat is here before its Work: it opens, and the Work's load goes on beside it.
          placed = openSession(null, early.path, false, {beside: true});
          if (workLoad && workLoad.generation === generation) workLoad.generation = requestGeneration;
          generation = requestGeneration;
        });
        var held;
        try { held = await reading; } catch (error) {
          // Its chat may still be on its way: it opens, and the Work's place says what failed.
          if (early && loading) await early.read;
          await placed;
          throw error;
        }
        await placed;
        if (generation !== requestGeneration) return settleLoading(loading);
        var incoming = held.content;
        // Opened from anywhere but its parent, a sub-issue's Work has the parent's beneath it.
        parent = parentPath(incoming);
        if (parent === from || parent === path) parent = null;
        if (parent && pushed) {
          history.replaceState(state(WORK_STATE, parent), '', parent);
          history.pushState(state(WORK_STATE, path), '', path);
        }
        layout = ensureLayout();
        if (!layout.classList.contains('front-columns')) throw new Error('no front columns');
        column = placeWork(layout.querySelector(':scope > .work-column'), path, held);
      } else if (generation !== requestGeneration) {
        return;
      }
      var title = column.dataset.workTitle;
      // Back to a Work whose own chat is still open beside it leaves that chat as it is.
      var chat = workChat(column);
      // One that opened before its Work and is in use stays too, whichever chat the Work names.
      var used = Boolean(placed && shownChatKey() && deckChose !== generation);
      var keep = used || Boolean(chat && chat.key && shownChatKey() === chat.key);
      if (!keep) dropChat();
      document.body.classList.add('session-page');
      document.body.classList.remove('session-list-page', 'mobile-list-open');
      settlePlace();
      if (title) setTitle(title);
      syncSelectedRows(path, keep ? shownChatKey() : undefined);
      syncOpenWork();
      if (updateHistory && parent) history.pushState(state(WORK_STATE, parent), '', parent);
      // Both were on the page already: no step of Back between them (#6231).
      if (updateHistory && there && keep) history.replaceState(state(WORK_STATE, path), '', path);
      else if (updateHistory) history.pushState(state(WORK_STATE, path), '', path);
      if (!keep) switchStream(listLayer().stream);
      // Its chat, about to stand beside it, brings its changes; any other wait is not for it.
      if (!keep && !(chat && earlyChat && earlyChat.path === chat.path)) followAlone(column);
      if (placed && keep) joinChat(column);
      else dispatchNavigation();
      if (chat && !keep) openSession(null, chat.path, false, {beside: true});
      else dropEarlyChat();  // not needed, and stale by the time another press asks for it
      if (!used && (!chat || (keep && chosen))) deckChose = generation;
    } catch (_) {
      if (generation !== requestGeneration) return settleLoading(loading);
      if (placed && loading.isConnected && shownChatKey()) return workFailed(loading, path);
      // The loading column already put the Work's address on the history.
      if (pushed) location.replace(path);
      else location.assign(path);
    }
  }

  // A load a later navigation overtook leaves no spinner behind: a chat opened meanwhile
  // shows beside an empty Work column, and another Work's load has already replaced it.
  function settleLoading(loading) {
    if (!loading || !loading.isConnected) return;
    loading.parentNode.replaceChild(emptyWorkColumn(), loading);
    syncOpenWork();
  }

  // A Work page loaded on its own (a reload, a shared link) gets the front page
  // beside it, and a Back underneath it that returns to the front page in place.
  async function mountFrontBesideWork() {
    var main = document.querySelector('main');
    var work = main && main.querySelector(':scope > .work-main');
    if (!work) return;
    var path = location.pathname;
    var generation = ++requestGeneration;
    try {
      var response = await fetch('/', {headers: {'Accept': 'text/html'}});
      if (!response.ok) throw new Error('front page request failed: ' + response.status);
      var parsed = new DOMParser().parseFromString(await response.text(), 'text/html');
      var front = parsed.querySelector('main');
      var frontStream = parsed.body.getAttribute('sse-connect') || '/events?view=works';
      if (!front || generation !== requestGeneration || !work.isConnected) return;
      var layout = document.createElement('div');
      layout.className = 'session-layout front-columns';
      var sidebar = document.createElement('aside');
      sidebar.className = 'session-sidebar';
      sidebar.setAttribute('aria-label', 'Works');
      sidebar.dataset.listPath = '/';
      sidebar.dataset.listStream = frontStream;
      sidebar.setAttribute('sse-connect', frontStream);
      while (front.firstChild) sidebar.appendChild(front.firstChild);
      var column = filledWorkColumn(path, document.title, work);
      var workStream = document.body.getAttribute('sse-connect');
      layout.appendChild(sidebar);
      layout.appendChild(column);
      main.appendChild(layout);
      document.body.classList.remove('work-page');
      document.body.classList.add('session-page', 'front-page', 'front-columns-page');
      if (window.htmx) htmx.process(sidebar);
      // The Work's parts are bound to the body's stream; its own binds them again.
      if (workStream) ownStream(column, workStream);
      switchStream(frontStream);
      loadScripts(sidebar);
      syncOpenWork();
      if (!(history.state && history.state[STATE_KEY] === WORK_STATE)) {
        var parent = parentPath(work);
        if (parent && cameFrom(parent)) {
          // Straight from its parent's Work, that page's own entry is already beneath it.
          history.replaceState(state(WORK_STATE, path), '', location.href);
        } else if (parent && cameFrom('/')) {
          // From the front page, its own entry is beneath: the parent's takes this one.
          history.replaceState(state(WORK_STATE, parent), '', parent);
          history.pushState(state(WORK_STATE, path), '', path);
        } else {
          history.replaceState(state(LIST_STATE, '/'), '', '/');
          if (parent) history.pushState(state(WORK_STATE, parent), '', parent);
          history.pushState(state(WORK_STATE, path), '', path);
        }
      }
      dispatchNavigation();
      var chat = workChat(column);
      if (chat) openSession(null, chat.path, false, {beside: true});
      else deckChose = generation;
    } catch (_) {
      // The Work page alone is still the whole Work.
    }
  }

  // The matter a chat's page carries, in place before htmx binds the page, so the page's one
  // stream has its changes from the start. Shown once the front page is beside it.
  function placeChatsWork() {
    var detail = document.querySelector('.session-layout > .session-sidebar ~ .session-detail');
    var held = AgentDeckWorkDock.take(detail);
    if (!held) return;
    var column = filledWorkColumn(
      held.path, held.title, held.content.querySelector('main.work-main'));
    column.hidden = true;
    detail.parentElement.insertBefore(column, detail);
    document.body.setAttribute(
      'sse-connect', document.body.getAttribute('sse-connect') + '&' + held.tail);
  }

  // A chat page loaded on its own (a reload, a notification, a shared link) is laid out
  // the way opening it from the front page lays it out (#2346): the front page on the
  // left, the Work that owns the chat in the middle, and the chat on the right, with Back
  // stepping to the front page: the Work is on the page already (#6231). The page's own chats sidebar gives way to the front
  // page; if that read fails the chat page stays exactly as it loaded. A Work that cannot be
  // read says so in its own column (#6688).
  async function mountFrontBesideChat() {
    var layout = document.querySelector('main > .session-layout');
    var sidebar = layout && layout.querySelector(':scope > .session-sidebar');
    var detail = layout && layout.querySelector(':scope > .session-detail');
    if (!sidebar || !detail || layout.classList.contains('front-columns')) return;
    var workPath = sidebar.dataset.workPath || '';
    // A matter without a ticket came with the chat; a Work is read once the columns stand (#6688).
    var column = layout.querySelector(':scope > .work-column');
    var chatPath = location.pathname + location.search + location.hash;
    var generation = ++requestGeneration;
    try {
      var response = await fetch('/', {headers: {'Accept': 'text/html'}});
      if (!response.ok) throw new Error('front page request failed: ' + response.status);
      var parsed = new DOMParser().parseFromString(await response.text(), 'text/html');
      var front = parsed.querySelector('main');
      var frontStream = parsed.body.getAttribute('sse-connect') || '/events?view=works';
      if (!front) throw new Error('page missing');
      if (generation !== requestGeneration || !detail.isConnected) return;
      // The chats list goes, with the live bindings it held on the chat's stream.
      if (window.htmx) htmx.trigger(sidebar, 'htmx:beforeCleanupElement');
      while (sidebar.firstChild) sidebar.removeChild(sidebar.firstChild);
      while (front.firstChild) sidebar.appendChild(front.firstChild);
      sidebar.setAttribute('aria-label', 'Works');
      sidebar.dataset.listPath = '/';
      sidebar.dataset.listStream = frontStream;
      delete sidebar.dataset.listEmpty;
      delete sidebar.dataset.workPath;
      sidebar.setAttribute('sse-connect', frontStream);
      if (column) column.hidden = false;
      else {
        column = workPath ? loadingWorkColumn(workPath, rowOf(layout, workPath)) : emptyWorkColumn();
        layout.insertBefore(column, sidebar.nextSibling);
        if (workPath) followWork(column, workPath);
      }
      layout.classList.add('front-columns');
      document.body.classList.add('front-page', 'front-columns-page');
      if (window.htmx) htmx.process(sidebar);
      loadScripts(sidebar);
      syncOpenWork();
      if (!arrivedOnEntry) {
        history.replaceState(state(LIST_STATE, '/'), '', '/');
        history.pushState(state(CHAT_STATE, chatPath, workPath), '', chatPath);
      }
      dispatchNavigation();
    } catch (_) {
      // The chat page alone is still the whole chat.
    }
  }

  function settlePlace() {
    var place = pendingPlace;
    pendingPlace = null;
    if (!place) return;
    keepPlace(place.anchor, place.top, function (drift) {
      place.sidebar.scrollTop += drift;
    });
  }

  // The diff pane and its topbar control sit outside the chat pane, so a chat
  // opened in-page has to bring them along. Without this the pane is not on the
  // page at all for every chat reached by tapping a card — the usual way — and
  // neither the edge gesture nor the control has anything to open, which reads
  // as a chat that simply has no diff (#1219).
  function adoptDiff(parsed, layout) {
    if (!layout.querySelector('.session-diff')) {
      var pane = parsed.querySelector('.session-diff');
      if (pane) layout.appendChild(pane);
    }
    var row = document.querySelector('.topbar-row');
    if (!row || row.querySelector('[data-session-diff-open]')) return;
    var toggle = parsed.querySelector('[data-session-diff-open]');
    if (!toggle) return;
    var brand = row.querySelector('.brand');
    if (brand) row.insertBefore(toggle, brand); else row.appendChild(toggle);
  }

  function dropDiff() {
    // The pane itself goes with the layout; the control is in the topbar, which
    // survives, and a control left behind would open a chat that is gone.
    var toggle = document.querySelector('[data-session-diff-open]');
    if (toggle) toggle.remove();
    document.body.classList.remove('diff-open', 'diff-dragging');
  }

  // Both ways of closing a chat assume the deck is already on the page: the
  // mobile one slides the chat aside to reveal the list mounted beneath it, and
  // the desktop one unwraps that list back into `main`. A chat document served
  // for in-page navigation carries no sidebar at all, and on one of those the
  // close reveals nothing — an empty `main` under a live topbar, with the arrow
  // hidden and a second press doing the same thing again (#2047). A chat page loaded
  // on its own has only the empty slot the desktop columns fill (#2603). When the list
  // is not there to reveal, load the deck for real instead.
  function listMounted() {
    return Boolean(
      document.querySelector('.session-layout > .session-sidebar:not([data-list-empty])')
    );
  }

  function closeSession(updateHistory) {
    requestGeneration += 1;
    if (document.body.classList.contains('session-page') && !listMounted()) {
      location.assign('/');
      return;
    }
    var list = listLayer();
    var layout = document.querySelector('.session-layout');
    var sidebar = layout && layout.querySelector('.session-sidebar');
    var detail = layout && layout.querySelector('.session-detail');
    if (mobile.matches && detail) {
      AgentDeckMobileSessionStack.showLayer('list');
      setTitle('agentdeck');
      syncSelectedRows(list.path);
      if (updateHistory) pushEntry(LIST_STATE, list.path);
      // The list it reveals is live again: a phone's front-page row opens a chat over the
      // front page (#2512), and on the chat's stream its Works would stand still. Going
      // forward to the chat reloads it and its stream.
      followAlone(layout.querySelector(':scope > .work-column'));
      switchStream(list.stream);
      dispatchNavigation();
      return;
    }
    if (detail) removeNode(detail);
    AgentDeckWorkDock.drop();
    dropDiff();
    var columns = Boolean(layout && layout.classList.contains('front-columns'));
    if (layout && sidebar) {
      // The other half of the same move: the sidebar's content goes back to a
      // document that scrolls, so the place it was read at has to go with it —
      // otherwise the deck comes back at the top however far down it was.
      var anchor = anchorFor(sidebar);
      var anchorTop = anchor ? anchor.getBoundingClientRect().top : null;
      var main = layout.parentElement;
      var work = layout.querySelector(':scope > .work-column');
      if (work) removeNode(work);
      while (sidebar.firstChild) main.insertBefore(sidebar.firstChild, layout);
      // The front page's own stream closes with its column; the body's is
      // restarted below so the front page is bound to it again.
      if (columns && window.htmx) htmx.trigger(sidebar, 'htmx:beforeCleanupElement');
      layout.remove();
    }
    document.body.classList.remove(
      'session-page', 'session-stack-page', 'mobile-list-open',
      'mobile-session-stack-ready', 'front-columns-page'
    );
    document.body.classList.add('session-list-page');
    // Once `session-page` is off the document scrolls again, so this is the
    // first moment the deck's place can be put back.
    keepPlace(anchor, anchorTop, function (drift) {
      window.scrollBy(0, drift);
    });
    setTitle('agentdeck');
    switchStream(list.stream, columns);
    syncSelectedRows(list.path);
    if (updateHistory) history.pushState(state(LIST_STATE, list.path), '', list.path);
    dispatchNavigation();
  }

  // The house is the front page, not the list beneath the chat (#2266). It closes
  // the chat in place only while the chat covers the front page itself; over the
  // chats view or a Work, or once a phone already shows the list, it is a plain
  // link to `/`, and swallowing it there left a tap that did nothing.
  function brandClosesInPlace() {
    if (document.body.classList.contains('mobile-list-open')) return false;
    return new URL(listLayer().path, location.href).pathname === '/';
  }

  function isPlainClick(event, link) {
    return event.button === 0 && !event.metaKey && !event.ctrlKey && !event.shiftKey &&
      !event.altKey && (!link.target || link.target === '_self');
  }

  // Whether the entry this page was loaded over is the front page's own. A tab opened on
  // its own has nothing beneath it, whatever its referrer says.
  function cameFrom(path) {
    if (history.length < 2 || !document.referrer) return false;
    var from = new URL(document.referrer, location.href);
    return from.origin === location.origin && from.pathname === path;
  }

  // A sub-issue's Work names its parent's (#3691): on a desktop, Back from it is the
  // parent's Work, whatever led here, and then the front page beneath that.
  function parentPath(work) {
    var href = work && work.dataset.parentWork;
    return href ? new URL(href, location.href).pathname : null;
  }

  // Whether the chat asked for is on the page already, beside or over its Work: it is shown
  // there, with no step of Back between the two (#6231).
  function alreadyThere(link, path, size) {
    var key = shownChatKey();
    if (!key || document.body.classList.contains('mobile-list-open')) return false;
    var named = link && link.dataset.sessionKey === key;
    if (mobile.matches) {
      if (!AgentDeckWorkDock.shows(key) || !(named || path === location.pathname + location.search)) return false;
      requestGeneration += 1;  // the last press wins over a chat still on its way
      if (link) link.removeAttribute('aria-busy');
      AgentDeckWorkDock.resize(size || 'full');
      return true;
    }
    var column = document.querySelector('.front-columns > .work-column');
    var chat = workChat(column);
    if (!chat || chat.key !== key || !(named || path === chat.path)) return false;
    requestGeneration += 1;
    deckChose = -1;  // the reader's own choice now
    history.replaceState(state(CHAT_STATE, path, column.dataset.workPath), '', path);
    syncSelectedRows(path.split('?')[0], key);
    return true;
  }

  // `beside`: the chat a Work opened next to itself (#2345). The address and the title stay
  // the Work's, and a chat that fails to load leaves the Work showing instead of loading it.
  // `size`: how much of a phone's screen the chat takes over its Work (#6187); all of it unless
  // said, and Back or Forward to a chat finds the size it was left at.
  async function openSession(link, path, updateHistory, options) {
    // A phone's Work with no chat of its own is a whole page, not a list to open over.
    if (mobile.matches && document.body.classList.contains('work-page')) return location.assign(path);
    if (updateHistory && alreadyThere(link, path, options && options.size)) return;
    var beside = Boolean(options && options.beside);
    var generation = ++requestGeneration;
    if (beside) deckChose = generation;
    var early = takeEarlyChat(path);
    try {
      var headers = chatHeaders();
      if (window.AgentDeckActionTiming && link) {
        Object.assign(headers, AgentDeckActionTiming.navigationHeaders(link));
      }
      var read = await early;
      if (generation !== requestGeneration) return;
      if (!read) read = await readChat(await fetch(path, {headers: headers}));
      if (generation !== requestGeneration) return;
      var response = read.response;
      var parsed = read.page;
      var incoming = read.detail;

      var layout = ensureLayout();
      var current = layout.querySelector('.session-detail');
      if (current) removeNode(current);
      adoptDiff(parsed, layout);
      layout.appendChild(incoming);
      AgentDeckWorkDock.mount(incoming, updateHistory ? (options && options.size) || 'full' : null);
      document.body.classList.add('session-page', 'session-stack-page');
      document.body.classList.remove('session-list-page', 'mobile-list-open');
      settlePlace();
      if (!beside) setTitle(parsed.title || 'agentdeck');
      syncSelectedRows(path.split('?')[0], incoming.dataset.sessionKey);
      if (updateHistory) pushEntry(CHAT_STATE, path);
      AgentDeckWorkDock.keep();
      if (window.htmx) {
        htmx.process(incoming);
        layout.querySelectorAll(':scope > .phone-work').forEach(function (work) { htmx.process(work); });
      }
      switchStream(chatStream(layout, incoming, parsed.body.getAttribute('sse-connect')));
      if (window.AgentDeckSessionBottomFollow) AgentDeckSessionBottomFollow.init();
      if (window.AgentDeckLastUserJump) AgentDeckLastUserJump.init();
      if (window.AgentDeckMessagePins) AgentDeckMessagePins.init();
      dispatchNavigation();
      if (window.AgentDeckActionTiming) {
        AgentDeckActionTiming.finishNavigation(
          link, response.status, true, response.headers.get('Server-Timing') || ''
        );
      }
    } catch (_) {
      if (generation !== requestGeneration) return;
      if (window.AgentDeckActionTiming) AgentDeckActionTiming.finishNavigation(link, 0, false);
      if (beside) followAlone(document.querySelector('.front-columns > .work-column'));
      else location.assign(path);
    }
  }

  // Another script opening a chat in place, as a click on its card would: a chat's jump
  // to another chat and back (#3816, chat_jump.js).
  window.AgentDeckSessionNavigation = {
    open: function (path) { return openSession(null, path, true); },
    // A front-page row swiped to the right on a phone (#4625): its Work in view, with the chat
    // docked on it at half its size (#6187). A tap opens the chat over it all (#6337).
    openRowWork: function (link) {
      var chat = rowChatPath(link);
      if (chat) openSession(link, chat, true, {size: 'half'});
      else if (startPageLoad(link)) location.assign(link.href);
    }
  };

  // A phone opens a front-page row's chat over the front page the way an All chats card does,
  // and Back closes it to the front page (#2512). It opens over the whole screen (#6337),
  // with its Work behind it (#6187). A row with no chat yet still opens its Work.
  function rowChatPath(link) {
    if (!link.dataset.chatHref) return null;
    var url = new URL(link.dataset.chatHref, location.href);
    if (url.origin !== location.origin || !/^\/(sessions|chats)\/[^/?#]+$/.test(url.pathname)) {
      return null;
    }
    // A chat several Works share names the row's Work in its address (#2567).
    return url.pathname + url.search;
  }

  function rowChat(event) {
    if (!mobile.matches) return null;
    var link = event.target.closest('.fr a[data-chat-href], .phone-work :is(.wd-epic, .wd-parts) a[data-chat-href]');
    if (!link || !isPlainClick(event, link) || !link.closest('main')) return null;
    var path = rowChatPath(link);
    return path && {link: link, path: path};
  }

  document.addEventListener('click', function (event) {
    // The list of an epic's parts is done with once one is picked: Back finds it shut.
    var part = event.target.closest('.wd-epic li > a');
    if (part && isPlainClick(event, part)) part.closest('details').querySelector('summary').click();
    var chat = rowChat(event);
    if (chat) {
      event.preventDefault();
      // From one part of an epic to another the chat keeps its size.
      var fromPart = chat.link.matches('.wd-epic-only, .wd-parts li > a');
      if (fromPart) chat.link.setAttribute('aria-busy', 'true');
      openSession(chat.link, chat.path, true, {size: fromPart ? AgentDeckWorkDock.size() : 'full'});
      return;
    }
    var workLink = event.target.closest('a[href^="/works/"]');
    // The Work behind the chat on this same page (#6231).
    if (workLink && isPlainClick(event, workLink) && !workLink.hash &&
        !document.body.classList.contains('mobile-list-open') &&
        new URL(workLink.href, location.href).pathname === AgentDeckWorkDock.workPath()) {
      event.preventDefault();
      requestGeneration += 1;
      if (AgentDeckWorkDock.size() === 'full') AgentDeckWorkDock.resize('half');
      return;
    }
    if (workLink && !mobile.matches && isPlainClick(event, workLink) &&
        (workLink.closest('.front-columns > .session-sidebar, .front-columns > .work-column :is(.wd-epic, .wd-parts)') ||
         (document.body.classList.contains('front-page') &&
          !document.querySelector('.session-layout') && workLink.closest('main')))) {
      var workUrl = new URL(workLink.href, location.href);
      if (workUrl.origin === location.origin && !workUrl.search && isWorkPath(workUrl.pathname)) {
        event.preventDefault();
        openWork(workUrl.pathname, true, workLink.dataset.chatHref);
        return;
      }
    }
    var card = event.target.closest(
      'a[data-session-key][href^="/sessions/"], a[data-session-key][href^="/chats/"]'
    );
    if (card && !event.target.closest('.session-actions [role="button"]') &&
        isPlainClick(event, card)) {
      event.preventDefault();
      if (AgentDeckWorkDock.shows(card.dataset.sessionKey) && card.closest('.phone-work')) {
        AgentDeckWorkDock.resize('full');
        return;
      }
      // A Work's Answer, with its chat already open beside it: the reader is put in the
      // chat's message box, and what is open there stays as it is (#5785).
      var box = document.getElementById('inject-message');
      if (box && !mobile.matches && card.matches('.work-column a.fr-action') &&
          shownChatKey() === card.dataset.sessionKey) {
        box.focus();
        return;
      }
      var cardUrl = new URL(card.href, location.href);
      openSession(card, cardUrl.pathname + cardUrl.search, true);
      return;
    }
    var close = event.target.closest(
      'body.session-page a.back[href="/"], body.session-page a.brand[href="/"], ' +
      '.session-sidebar-head a[href="/"]'
    );
    if (close && isPlainClick(event, close)) {
      if (close.matches('a.brand') && !brandClosesInPlace()) return;
      // A phone already showing the list has no chat to close: the arrow left on a Work's
      // page is its own link to `/` (#2281).
      if (document.body.classList.contains('mobile-list-open')) return;
      event.preventDefault();
      closeSession(true);
    }
  });

  // A Work link that loads a page (a phone, a Work opened from elsewhere) restarts that load
  // on every click, so the same repeat press never lets it finish either (#2422). Listening
  // on the window runs after every document handler, so a click one of them took over in
  // place never counts. A stopped load leaves no event, hence the time limit.
  var pageLoad = null;
  // Marks the load of a Work page as started; false when that same load is already under way.
  function startPageLoad(link) {
    var href = new URL(link.href, location.href).href;
    var now = Date.now();
    if (pageLoad && pageLoad.href === href && now - pageLoad.at < 20000) return false;
    pageLoad = {href: href, at: now};
    // The page can take seconds to come: the row says it is on its way.
    var row = link.closest('.fr');
    if (row) row.classList.add('fr-opening');
    link.setAttribute('aria-busy', 'true');
    return true;
  }
  window.addEventListener('click', function (event) {
    var link = event.target.closest && event.target.closest('a[href^="/works/"]');
    if (event.defaultPrevented || !link || !isPlainClick(event, link)) return;
    var url = new URL(link.href, location.href);
    if (url.origin !== location.origin || !isWorkPath(url.pathname)) return;
    if (url.pathname === location.pathname) return;  // a place on this page: nothing loads
    if (!startPageLoad(link)) event.preventDefault();
  });
  window.addEventListener('pageshow', function () {
    pageLoad = null;
    document.querySelectorAll('.fr-opening').forEach(function (row) {
      row.classList.remove('fr-opening');
    });
    document.querySelectorAll('a.fr-body[aria-busy]').forEach(function (link) {
      link.removeAttribute('aria-busy');
    });
  });

  // Closing in place reveals the list this document already holds. When that list is not
  // the page at the address Back landed on — the Work a chat was opened over, once a reload
  // has made the chat a page of its own, or an old `/` entry — revealing it put one page
  // under another's address (#2281), so load the address for real. Reload keeps the entry
  // and the forward history; `replace` of the same URL would only scroll for a `#fragment`.
  // A page on a phone that holds no front page at all (a Work, the Inbox) loads it too, for
  // the front page's entry put beneath it (#6040).
  function closeOrLoad() {
    var stack = window.AgentDeckMobileSessionStack;
    var sidebar = document.querySelector('.session-layout > .session-sidebar');
    if ((!sidebar && !document.body.classList.contains('front-page')) ||
        (stack && !stack.listIsHere(sidebar))) location.reload();
    else closeSession(false);
  }

  window.addEventListener('popstate', function (event) {
    // Back out of a page open over the deck chat (#4959): the deck chat stays as it is.
    var hold = window.AgentDeckDeckVoiceHold;
    if (hold && hold.claims(event)) return;
    var path = location.pathname;
    if (/^\/(sessions|chats)\//.test(path)) {
      var work = !mobile.matches && event.state && event.state.agentdeckBesideWork;
      var column = document.querySelector('.front-columns > .work-column');
      // The entry of a chat and its Work, with that Work gone from the page: both load again.
      if (work && !(column && column.dataset.workPath === work)) location.reload();
      else openSession(null, path + location.search, false);
    }
    else if (path === '/') closeOrLoad();
    // Back from a chat to the Work beside it, or between Works (#2290). A phone has no
    // Work column: it loads the Work page at that entry (#2854).
    else if (event.state && event.state[STATE_KEY] === WORK_STATE && isWorkPath(path)) {
      if (mobile.matches) closeOrLoad();
      else openWork(path, false);
    }
    // The list layer's own entry at its own address (#2256). Only while a chat is
    // actually open over it: a list page's own history, an in-page anchor say, lands
    // on the same kind of entry and must not be "closed" into anything.
    else if (event.state && event.state[STATE_KEY] === LIST_STATE &&
             document.querySelector('.session-layout > .session-detail')) {
      closeOrLoad();
    }
  });

  // The Deckhand rows and the open Work's row are swapped by their own streams;
  // re-mark the current ones from the open detail after either changes.
  function resyncSelection() {
    syncSelectedRows(location.pathname);
    syncOpenWork();
  }

  document.body.addEventListener('htmx:afterSwap', resyncSelection);
  // The SSE extension wraps its direct DOM swap in its own lifecycle rather than
  // emitting htmx:afterSwap.
  document.body.addEventListener('htmx:sseMessage', resyncSelection);
  document.body.addEventListener('htmx:sseMessage', settleWorkChat);

  if (!(history.state && history.state[STATE_KEY])) {
    var layer = selectedKey(location.pathname) ? CHAT_STATE : LIST_STATE;
    if (mobile.matches && isWorkPath(location.pathname)) layer = WORK_STATE;
    history.replaceState(state(layer, location.pathname), '', location.href);
  }
  syncSelectedRows(location.pathname);

  // After htmx has bound the page it loaded, which it does on DOMContentLoaded: the
  // columns rebind what it bound. A deferred script runs before that event, while the
  // document already reads `interactive`, so the state alone cannot say it has passed.
  var mountColumns = null;
  if (!mobile.matches && document.body.classList.contains('work-page')) {
    mountColumns = mountFrontBesideWork;
  } else if (!mobile.matches && document.body.classList.contains('session-page')) {
    placeChatsWork();
    mountColumns = mountFrontBesideChat;
  }
  if (mountColumns) {
    var mounted = false;
    var mountOnce = function () {
      if (mounted) return;
      mounted = true;
      mountColumns();
    };
    if (document.readyState === 'complete') mountOnce();
    else {
      document.addEventListener('DOMContentLoaded', mountOnce);
      window.addEventListener('load', mountOnce);
    }
  }
})();
