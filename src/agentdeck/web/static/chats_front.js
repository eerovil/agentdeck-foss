// The chats front page (#5763, `chats_front.html`): its filter chips, its clock and what has been
// read. Which rows there are and what each says is the server's; a project tab, the search, Show
// older and opening a row are `front_filters.js` and `session_navigation.js`.
//
// A chip only sets `data-ch-show` on the list: the stylesheet hides the rest, so a pushed row is
// right at once and the choice holds. It lasts until the page is loaded again, but for Messages:
// a conversation is a page of its own on a phone, so Back loads the list anew (#6545).
(function () {
  if (window.AgentDeckChats) { window.AgentDeckChats.apply(); return; }

  var PROJECT_KEY = 'agentdeck-front-hidden-projects';  // front_filters.js
  var OPENED_KEY = 'agentdeck-chats-opened';
  var SWIPED_KEY = 'agentdeck-chats-swiped';
  var MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
  var DAYS = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];
  // A link to one group (`/#front-group-<key>`, the Inbox's counts, #5349) and its chip; one
  // to a group that is gone shows the whole list.
  var GROUPS = {working: 'run', needs_answer: 'ask', ready_for_merge: 'ask',
    release_blocked: 'ask', work_error: 'ask', waiting: 'wait', parked: 'park', finished: 'done'};
  // Chips of their own only while a link to the group holds the list. They list the group
  // itself (`data-ch-group`), so the link's count and the list agree.
  var LINKED = ['wait', 'park', 'done'];
  var show = 'all';
  var quietOpen = false;  // the quiet rows (#6047) are shown, until the page is loaded again

  function each(selector, run) { Array.prototype.forEach.call(document.querySelectorAll(selector), run); }

  function hiddenProjects() {
    try {
      var parsed = JSON.parse(localStorage.getItem(PROJECT_KEY) || '{}');
      return parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed : {};
    } catch (_) { return {}; }
  }

  // The list changes by the person's own hand, so rows held in place let go (`chats_order.js`).
  function release() { if (window.AgentDeckOrder) window.AgentDeckOrder.release(); }

  function matches(row, key) {
    var state = row.getAttribute('data-ch-state');
    if (key === 'all') return true;
    // The Work open beside the list is being read, so it is not counted as unread.
    if (key === 'unread') return row.hasAttribute('data-ch-unread') && !row.classList.contains('is-open');
    if (LINKED.indexOf(key) !== -1) return row.getAttribute('data-ch-group') === key;
    return key === 'ask' ? state === 'ask' || state === 'stuck' : state === key;
  }

  // What the stylesheet leaves in the list; the open Work stays under Unread while it is read.
  function listed(row) {
    if (row.hasAttribute('data-order-held')) return false;
    var pin = row.getAttribute('data-order-pin');  // kept as it stood (`chats_order.js`)
    if (pin) return pin === 'show';
    return matches(row, show) || (show === 'unread' && row.hasAttribute('data-ch-unread'));
  }

  function left(selector) {  // the rows the project tabs and the search leave
    var hidden = hiddenProjects();
    return Array.prototype.filter.call(document.querySelectorAll(selector), function (row) {
      return !hidden[row.getAttribute('data-work-project')] && (!window.AgentDeckFront || AgentDeckFront.found(row));
    });
  }
  function unreadRows() {
    // Not one that waits out of sight (`chats_order.js`): nobody has seen what it says.
    return left('#works-chats > .ch-row:not([data-order-held], [data-order-gone], [data-order-pin="hide"])')
      .filter(function (row) { return matches(row, 'unread'); });
  }

  // What each project has (#6336), whatever the chips and the search leave out: how many Works ask
  // for the person or have something unread, and whether any is working.
  function projects() {
    var rows = Array.prototype.slice.call(document.querySelectorAll('#works-chats > .ch-row:not([data-order-gone])'));
    each('#front-tabs [data-project-tab]', function (tab) {
      var name = tab.getAttribute('data-project-tab');
      var mine = rows.filter(function (row) { return !name || row.getAttribute('data-work-project') === name; });
      var look = mine.filter(function (row) { return matches(row, 'ask') || matches(row, 'unread'); }).length;
      var run = mine.filter(function (row) { return matches(row, 'run'); }).length;
      if (look) tab.setAttribute('data-ch-look', look); else tab.removeAttribute('data-ch-look');
      tab.toggleAttribute('data-ch-run', run > 0);
      if (!tab.hasAttribute('data-ch-short')) {
        // Two letters and a colour of its own, the same on every page and load.
        var parts = name.split(/[^\p{L}\p{N}]+/u).filter(Boolean);
        tab.setAttribute('data-ch-short', !name ? 'All' : parts.length > 1 ? parts[0][0] + parts[1][0] : name.slice(0, 2));
        var hue = 0;
        for (var i = 0; i < name.length; i += 1) hue = (hue * 31 + name.charCodeAt(i)) % 360;
        tab.style.setProperty('--ch-hue', hue);
      }
      tab.setAttribute('aria-label', (name || 'All projects') + (look ? ', ' + look + ' to look at' : '') + (run ? ', ' + run + ' working' : ''));
    });
  }

  function apply() {
    var list = document.getElementById('front-chats');
    if (!list) return;
    projects();
    var rows = left('#works-chats > .ch-row:not([data-order-gone])');
    list.setAttribute('data-ch-show', show);
    // The Messages tab (#6480) takes the list's place, and is read only while it is there.
    var messages = document.getElementById('front-messages');
    if (messages) {
      // A page opened straight on a conversation starts with the tab it is in.
      if (!picked && document.querySelector('.ms-page')) { picked = true; show = 'messages'; }
      var shown = show === 'messages';
      list.hidden = shown;
      if (shown === messages.hidden) {
        messages.hidden = !shown;
        if (shown && window.htmx) htmx.trigger(messages, 'messages-shown');
      }
    }
    each('[data-ch-pick]', function (chip) {
      var key = chip.getAttribute('data-ch-pick');
      chip.setAttribute('aria-pressed', key === show ? 'true' : 'false');
      if (LINKED.indexOf(key) !== -1) chip.hidden = key !== show;
      var count = chip.querySelector('[data-ch-count]');
      if (!count) return;
      count.textContent = rows.filter(function (row) { return matches(row, key); }).length || '';
      chip.setAttribute('data-ch-some', count.textContent);
    });
    var read = document.getElementById('chats-read');
    if (read) {
      // With nothing left to mark, its line stays over the rows still shown, so they do not move up.
      read.hidden = show !== 'unread' || !left('#works-chats > .ch-row').some(listed);
      read.style.visibility = unreadRows().length ? '' : 'hidden';
    }
    // The search says itself when it finds nothing, unless a chip leaves out what it found.
    var bar = document.getElementById('front-bar');
    // Quiet rows fold only in the whole list: a chip and the search look among them too.
    var whole = show === 'all' && !(bar && bar.classList.contains('finding'));
    list.toggleAttribute('data-ch-quiet-fold', whole && !quietOpen);
    var fold = document.getElementById('chats-quiet');
    if (fold) {
      var quiet = rows.filter(function (row) { return row.hasAttribute('data-ch-quiet'); }).length;
      var words = (quietOpen ? 'Hide ' : 'Show ') + quiet + (quiet === 1 ? ' quiet chat' : ' quiet chats');
      fold.hidden = !whole || !quiet;
      fold.setAttribute('aria-expanded', quietOpen ? 'true' : 'false');
      if (fold.textContent !== words) fold.textContent = words;
    }
    var none = document.getElementById('chats-none');
    if (none) {
      none.hidden = (show === 'all' && bar && bar.classList.contains('finding')) || !!document.querySelector('[data-ch-loading]')
        || rows.concat(left('#front-older-rows > .ch-row'), left('#front-found-rows > .ch-row')).some(listed);
    }
    times();
  }

  var picked = false;
  function pick(key) {
    picked = true;
    show = key;
    refresh();
  }
  function refresh() {
    release();
    apply();
    if (window.AgentDeckFront) AgentDeckFront.apply();  // the search's own count follows the chip
  }

  // `render.list_time`, said again as the day changes.
  function wording(at, now) {
    var day = function (d) { return new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime(); };
    var days = Math.round((day(now) - day(at)) / 864e5);
    var two = function (n) { return (n < 10 ? '0' : '') + n; };
    if (days <= 0) return two(at.getHours()) + ':' + two(at.getMinutes());
    if (days === 1) return 'Yesterday';
    return days < 7 ? DAYS[at.getDay()] : MONTHS[at.getMonth()] + ' ' + at.getDate();
  }
  function times() {
    var now = new Date();
    each('time[data-list-time]', function (time) {
      var at = new Date(time.getAttribute('datetime'));
      if (isNaN(at)) return;
      var said = wording(at, now);
      if (time.textContent !== said) time.textContent = said;
    });
  }

  // Opening a Work reads it, which the server notes itself. What the agent answered while it was
  // open is read too, once its end was on screen: `look` keeps the newest such message, and the server
  // gets it when the person leaves the Work: the list is back, or another row is opened beside it.
  function opened() {
    try { return JSON.parse(sessionStorage.getItem(OPENED_KEY)) || {}; } catch (_) { return {}; }
  }
  function remember(work) { try { sessionStorage.setItem(OPENED_KEY, JSON.stringify(work)); } catch (_) {} }
  function look() {
    var id = opened().id;
    if (!id || location.pathname === '/' || document.visibilityState !== 'visible') return;
    var said = document.querySelectorAll('.transcript-stage > .transcript .ev.assistant:not(.sub):not(.failed)');
    for (var i = said.length - 1; i >= 0; i -= 1) {
      var box = said[i].getBoundingClientRect();
      if (box.height && box.bottom < 0) return;  // above the screen, as are the ones before it
      if (ended(said[i], box)) break;
    }
    var time = i >= 0 && said[i].querySelector('time.ev-time');
    if (!time) return;
    var work = opened();
    var chat = said[i].getAttribute('data-event-session-key');
    var shown = time.getAttribute('datetime');
    if (work.chat && work.chat !== chat) tell(work);  // moved on to another chat by a link
    // Scrolled back up, what was seen below stays seen.
    else if (work.shown && new Date(work.shown) > new Date(shown)) shown = work.shown;
    remember({id: id, chat: chat, shown: shown, at: Date.now()});
  }
  // The last lines of an answer are on screen, and nothing lies over them: not its edge alone,
  // not under the message box, and not only how a long one starts.
  function ended(message, box) {
    return [4, Math.min(box.height - 4, 40)].every(function (up) {
      var top = document.elementFromPoint(box.left + Math.min(24, box.width / 2), box.bottom - up);
      return !!top && message.contains(top);
    });
  }
  function leave(next) {
    var work = opened();
    if (!work.id || work.id === next) return;
    try { sessionStorage.removeItem(OPENED_KEY); } catch (_) {}
    if (work.shown) tell(work);
  }
  function tell(work) {
    var form = new FormData();
    form.append('work_id', work.id);
    form.append('session_key', work.chat);
    form.append('shown', work.shown);
    form.append('ago', Date.now() - work.at);
    fetch('/works/seen', {method: 'POST', body: form, credentials: 'same-origin', keepalive: true})
      .catch(function () { /* it stays unread, which the next opening mends */ });
  }

  // "Mark all read": the Works the Unread chip counts, each up to the newest thing its row showed,
  // so a reply that came since the row was drawn stays unread.
  function readAll(button) {
    var rows = unreadRows();
    if (!rows.length) return;
    button.disabled = true;
    button.textContent = 'Marking…';
    // The whole list goes, with the rows read before that still stand in it.
    if (window.AgentDeckOrder) {
      window.AgentDeckOrder.mine(left('#works-chats > .ch-row').filter(listed).map(function (row) { return markOf(row).id; }));
    }
    save(rows.map(markOf)).then(function () {
      button.textContent = 'Mark all read';  // the server draws what is read now
    }).catch(function () {
      button.textContent = 'Not marked, try again';
    }).then(function () {
      button.disabled = false;
    });
  }
  function markOf(row) {
    return {id: row.getAttribute('data-work-id'), at: row.getAttribute('data-ch-unread') || '',
      finish: row.getAttribute('data-ch-finish')};
  }
  function save(marks, leaving) {
    var form = new FormData();
    marks.forEach(function (mark) { form.append('work_id', mark.id); form.append('up_to', mark.at); });
    return fetch('/works/seen', {method: 'POST', body: form, credentials: 'same-origin', keepalive: !!leaving})
      .then(function (answer) { if (!answer.ok) throw new Error(answer.status); });
  }
  // Finishes the Works that wait for nothing else, and reads them. Resolves to the marks the
  // server left as they were: it checks each one again.
  function finish(marks) {
    var form = new FormData();
    marks.forEach(function (mark) {
      form.append('work', mark.finish); form.append('row', mark.id); form.append('up_to', mark.at);
    });
    return fetch('/works/finish-all', {method: 'POST', body: form, credentials: 'same-origin', keepalive: true})
      .then(function (answer) { return answer.ok ? answer.text() : ''; })
      .then(function (text) {
        var holder = document.createElement('template');
        holder.innerHTML = text;
        var note = holder.content.querySelector('[data-finished-works]');
        var done = note ? JSON.parse(note.getAttribute('data-finished-works')) : [];
        return marks.filter(function (mark) { return done.indexOf(mark.finish) === -1; });
      });
  }

  // A row swiped to the left (`front_filters.js`) is read the same way, or finished when that is
  // all it waits for. Each save rebuilds the server's list, so rows swiped while one is on its
  // way go together in the next. The row stays where it is, read, until the order is updated: the
  // next one is swiped a second later, and must still be under the thumb (#6114).
  var swiped = [];
  var saving = false;
  var gone = false;
  function swipeRow(row) {
    var mark = markOf(row);
    if (row.getAttribute('data-ch-mark') !== 'saving') return take(mark);
    keep([mark]);
  }
  function take(mark) {
    keep([mark]);
    say([mark], 'saving');
    swiped.push(mark);
    if (!saving) saveSwiped();
  }
  // By the Work: a push may have drawn the swiped row again since.
  function say(marks, word) {
    var ids = marks.map(function (mark) { return mark.id; });
    each('#works-chats > .ch-row', function (row) {
      if (ids.indexOf(row.getAttribute('data-work-id')) === -1) return;
      if (word) row.setAttribute('data-ch-mark', word); else row.removeAttribute('data-ch-mark');
    });
  }
  function saveSwiped() {
    var marks = swiped.splice(0);
    saving = marks.length > 0;
    if (!saving) return;
    Promise.all(sendSwiped(marks)).then(saveSwiped);
  }
  function sendSwiped(marks) {
    return [[finish, true], [save, false]].map(function (way) {
      var mine = marks.filter(function (mark) { return Boolean(mark.finish) === way[1]; });
      if (!mine.length) return null;
      return way[0](mine, true).catch(function () { return mine; }).then(function (failed) {
        failed = failed || [];
        var done = mine.filter(function (mark) { return failed.indexOf(mark) === -1; });
        forget(done);
        forget(failed, gone);
        say(failed, 'failed');
        // The server draws the row again. One it keeps unread, for a newer reply, shows so.
        setTimeout(function () { say(done, ''); }, 2000);
      });
    });
  }
  // What a page that was left could not say: coming back loads the list anew (`base.html` does so
  // even for a page the browser kept), so each swipe is kept until its row has said how it went.
  // One whose row still shows the same thing as unread is marked read again then, and says it as
  // usual. One known to have failed says so too when a newer reply has come, which stays unread. A
  // finish is not asked again unseen: a row that still waits for it says that it did not go through.
  function kept() {
    try { return JSON.parse(sessionStorage.getItem(SWIPED_KEY)) || {}; } catch (_) { return {}; }
  }
  function store(all) { try { sessionStorage.setItem(SWIPED_KEY, JSON.stringify(all)); } catch (_) {} }
  function keep(marks) {
    var all = kept();
    marks.forEach(function (mark) { all[mark.id] = {id: mark.id, at: mark.at, finish: mark.finish}; });
    store(all);
  }
  // A later swipe of the same row, up to a newer reply, is not this one's to drop.
  function forget(marks, unsaid) {
    var all = kept();
    marks.forEach(function (mark) {
      var one = all[mark.id];
      if (!one || one.at !== mark.at || one.finish !== mark.finish) return;
      if (unsaid) one.failed = true; else delete all[mark.id];
    });
    store(all);
  }
  // Once, when the page has its list: one opened just after a start gets it from its stream.
  var owed = true;
  function saveKept(pushed) {
    var list = document.getElementById('works-chats');
    if (!owed || !list) return;
    if (pushed ? pushed.target !== list : document.querySelector('[data-ch-loading]')) return;
    owed = false;
    var all = kept();
    store({});
    each('#works-chats > .ch-row', function (row) {
      var now = markOf(row);
      var mark = all[now.id];
      if (!mark) return;
      if (mark.finish) { if (mark.finish === now.finish) say([now], 'failed'); return; }
      // The swipe that was made, though the row may wait only for Finish by now.
      if (now.at && mark.at === now.at) take({id: mark.id, at: mark.at, finish: mark.finish});
      else if (now.at && mark.failed) say([now], 'failed');
    });
  }
  // What still waits goes as the page does.
  window.addEventListener('pagehide', function () {
    gone = true;
    var marks = swiped.splice(0);
    if (marks.length) sendSwiped(marks);
  });

  function back() {
    if (location.pathname === '/') leave(null);
    if (!unlinked()) apply();
    saveKept();
  }

  function linkedGroup() { return /^#front-group-([a-z_]+)$/.exec(location.hash); }
  // The address no longer names a group, so a chip that was there only for its link goes.
  function unlinked() {
    if (location.pathname !== '/' || linkedGroup() || LINKED.indexOf(show) === -1) return false;
    show = 'all';
    refresh();
    return true;
  }
  // Where the Messages tab was left (#6545): kept in the front page's own history entry, so Back
  // finds it and a front page opened anew does not. `false` once another chip is picked, which
  // then goes before a `#messages` still in the address. Noted at each press, as one leaves by it.
  function notePlace(row) {
    if (location.pathname !== '/') return;
    var list = document.getElementById('front-messages');
    if (!list) return;
    var place = false;
    if (show === 'messages') {
      var value = function (name) { return (list.querySelector('input[type=hidden][name=' + name + ']') || {}).value || ''; };
      place = {words: document.getElementById('ms-words').value, box: value('box'), pages: value('pages'),
        top: list.getBoundingClientRect().top};
      if (row) { place.row = row.getAttribute('data-work-id'); place.rowTop = row.getBoundingClientRect().top; }
    }
    history.replaceState(Object.assign({}, history.state, {agentdeckMessages: place}), '');
  }
  function notedPlace() {
    return location.pathname === '/' && document.getElementById('front-messages') && history.state
      ? history.state.agentdeckMessages : undefined;
  }
  // Before the tab is read, so that it is read once, with the same search, box and pages.
  function returnTo(place) {
    var list = document.getElementById('front-messages');
    document.getElementById('ms-words').value = place.words;
    ['box', 'pages'].forEach(function (name) {
      if (!place[name]) return;
      var input = document.createElement('input');
      input.type = 'hidden';
      input.name = name;
      input.value = place[name];
      list.appendChild(input);
    });
    // Once its rows are there, unless the person has begun to do something else.
    var begun = ['pointerdown', 'wheel', 'keydown'];
    function stop() {
      list.removeEventListener('htmx:afterSettle', scroll);
      begun.forEach(function (name) { window.removeEventListener(name, stop, true); });
    }
    function scroll() {
      stop();
      var row = place.row && Array.prototype.find.call(list.querySelectorAll('.ch-row'), function (one) {
        return one.getAttribute('data-work-id') === place.row;
      });
      window.scrollBy(0, row ? row.getBoundingClientRect().top - place.rowTop : list.getBoundingClientRect().top - place.top);
    }
    list.addEventListener('htmx:afterSettle', scroll);
    begun.forEach(function (name) { window.addEventListener(name, stop, true); });
  }

  function landLinked() {
    var place = notedPlace();
    if (place || (place === undefined && location.hash === '#messages' && document.getElementById('front-messages'))) {
      pick('messages');
      return;
    }
    var hit = linkedGroup();
    if (!hit) { unlinked(); return; }
    if (!document.getElementById('front-chats')) return;
    pick(GROUPS[hit[1]] || 'all');
    var chip = document.querySelector('[data-ch-pick="' + show + '"]');
    if (chip) chip.scrollIntoView({block: 'nearest', inline: 'nearest'});
  }

  ['pointerdown', 'click'].forEach(function (name) {
    document.addEventListener(name, function (e) {
      notePlace(e.target.closest && e.target.closest('#front-messages .ch-row'));
    }, true);
  });
  document.addEventListener('click', function (e) {
    var chip = e.target.closest && e.target.closest('[data-ch-pick]');
    if (chip) { pick(chip.getAttribute('data-ch-pick')); notePlace(); return; }
    if (e.target.closest && e.target.closest('[data-ch-fold]')) { quietOpen = !quietOpen; release(); apply(); return; }
    var read = e.target.closest && e.target.closest('[data-ch-read]');
    if (read) { readAll(read); return; }
    var finishing = e.target.closest && e.target.closest('[data-ch-finish-press]');
    if (finishing) { swipeRow(finishing.closest('.ch-row')); return; }
    var link = e.target.closest && e.target.closest('.fr:is(.ch-row, .ch-star) :is(a.fr-body, a.ch-part)');
    if (!link || e.ctrlKey || e.metaKey || e.shiftKey) return;
    // A part in an epic's folder is a Work of its own (#6122).
    var id = link.getAttribute('data-ch-part') || link.closest('.fr').getAttribute('data-work-id');
    leave(id);
    if (opened().id !== id) remember({id: id});
  }, true);
  ['agentdeck:works-reconciled', 'agentdeck:front-projects', 'agentdeck:front-search', 'htmx:afterSwap'].forEach(function (name) {
    document.addEventListener(name, apply);
  });
  document.addEventListener('agentdeck:works-reconciled', saveKept);
  document.addEventListener('agentdeck:session-navigation', back);
  window.addEventListener('pageshow', back);
  window.addEventListener('hashchange', landLinked);
  setInterval(times, 60000);
  setInterval(look, 1000);

  window.AgentDeckChats = {
    apply: apply,
    projects: projects,
    notePlace: notePlace,
    // Back to the All chip (#6080); the project tabs are `front_filters.js`'s own.
    clear: function () {
      if (show === 'all') return false;
      show = 'all';
      refresh();
      return true;
    },
    // Whether a swipe to the left does anything on this row, and that.
    swipes: function (row) {
      return row.classList.contains('ch-row') && !row.hasAttribute('data-order-gone') && (matches(row, 'unread') || row.hasAttribute('data-ch-finish'));
    },
    swipe: swipeRow,
    listed: function (row) { return row.classList.contains('ch-star') || listed(row); }
  };
  if (notedPlace()) returnTo(notedPlace());
  landLinked();
  apply();
  saveKept();
})();
