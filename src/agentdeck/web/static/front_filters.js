// The front page's folds and project tabs (#2283, #2311, #3226), split from work_list.js (#3108).
//
// Loaded without `defer` in every page's head (base.html), so the generated stylesheets are in place
// before the body is parsed: deferred, the page was painted with every project's rows, and then
// they disappeared -- the pop on every reload. The page calls `AgentDeckFront.apply()` once
// more right after its last list, so the tabs and Other activity's fold are right before the
// parser goes on.
//
// 1. Other activity and Other decks fold (#2283). Each is a `<details data-front-collapse>`,
//    open by default, or shut by default when marked `data-front-shut` (Other decks, #3834);
//    what differs from that persists in localStorage under `agentdeck-front-collapsed`.
// 2. The project tabs (#3226). Each Work row names its project (`data-work-project`); a line
//    of tabs, pinned under the top bar, has one tab per project on the page, the one with the
//    newest activity first (#3399), and All last (`chats_front.js` adds what each has). The
//    order holds while the page is open: it is sorted again only on a load, or when a project
//    comes onto the page or leaves it, so a push never moves a tab under a finger. A tap shows
//    only that project, a hold adds or removes it. The hidden projects persist in localStorage
//    under `agentdeck-front-hidden-projects` as `{project: true}`. It is a generated
//    stylesheet, so a pushed row is hidden before it paints, and the All Works links
//    (`data-all-works`) open the list on the one project shown alone (#3873).
// 3. The search (#4624): the icon before the tabs opens a field over them. A row shows when
//    every word is in its title, project or repo#number, within
//    the projects the tabs show. A pushed row is filtered in the swap that
//    brings it, before it paints. Finished Works that left the page come from
//    `/works/finished`, asked by the field itself.
// 4. The deck chat can switch the tabs on every open page (#3814, `view_commands.py`): its
//    command arrives as a `view` event in the top bar's hidden slot.
(function () {
  'use strict';

  var FOLD_KEY = 'agentdeck-front-collapsed';
  var FOLD_NAME = /^[a-z0-9_-]+$/;

  function folded() {
    try {
      var parsed = JSON.parse(localStorage.getItem(FOLD_KEY) || '{}');
      return parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed : {};
    } catch (_) { return {}; }
  }

  // Whether a group is shut: its stored fold, else its default.
  function isShut(fold, key) {
    if (Object.prototype.hasOwnProperty.call(fold, key)) return Boolean(fold[key]);
    var details = document.querySelector('details[data-front-collapse="' + key + '"]');
    return Boolean(details && details.hasAttribute('data-front-shut'));
  }

  function applyFolds() {
    var fold = folded();
    Array.prototype.forEach.call(document.querySelectorAll('details[data-front-collapse]'), function (details) {
      var open = !isShut(fold, details.getAttribute('data-front-collapse'));
      if (details.open !== open) details.open = open;
    });
  }

  function setFold(key, shut) {
    if (!FOLD_NAME.test(key)) return;
    var fold = folded();
    var details = document.querySelector('details[data-front-collapse="' + key + '"]');
    if (details && details.hasAttribute('data-front-shut')) fold[key] = Boolean(shut);
    else if (shut) fold[key] = true;
    else delete fold[key];
    try { localStorage.setItem(FOLD_KEY, JSON.stringify(fold)); } catch (_) {}
    applyFolds();
  }

  document.addEventListener('toggle', function (e) {
    var details = e.target;
    if (!details || !details.matches || !details.matches('details[data-front-collapse]')) return;
    var key = details.getAttribute('data-front-collapse');
    if (isShut(folded(), key) !== !details.open) setFold(key, !details.open);
  }, true);

  var PROJECT_KEY = 'agentdeck-front-hidden-projects';

  function hiddenProjects() {
    try {
      var parsed = JSON.parse(localStorage.getItem(PROJECT_KEY) || '{}');
      return parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed : {};
    } catch (_) { return {}; }
  }

  function quoted(value) {
    return '"' + String(value).replace(/["\\]/g, '\\$&') + '"';
  }

  // Show older's rows (#4289) are hidden by project like the rest, but name no tab: an old
  // project with nothing current must not get one by being scrolled past.
  function projectRows() {
    return Array.prototype.slice.call(document.querySelectorAll(
      '.front-page [data-work-project]:not([data-front-in="older"])'));
  }

  function query() {
    var box = document.getElementById('front-find-input');
    return box && !box.form.hidden ? box.value.trim().toLowerCase() : '';
  }

  // The same rule as the server's finished search (`routes_works._matches`).
  function found(row) {
    var words = query();
    if (!words) return true;
    var title = row.querySelector('.fr-title');
    var text = [title ? title.textContent : '', row.getAttribute('data-work-id'),
      row.getAttribute('data-work-project') || ''].join(' ').toLowerCase();
    return words.split(/\s+/).every(function (word) { return text.indexOf(word) !== -1; });
  }

  var announced = '';  // the search `agentdeck:front-search` last told of
  var stood = {};  // when each row this search has shown last moved, as it was first seen

  // The chats list draws what a search finds in three places: its own rows, the current Works
  // past its limit and the finished ones. The stylesheet makes them one list, and these rules
  // put it newest first (#6079). A row keeps its place until the search changes or
  // `chats_order.js` lets the list sort (`resort`), so a push moves nothing under a finger.
  function newestFirst() {
    Array.prototype.forEach.call(document.querySelectorAll('#front-chats .ch-row'), function (row) {
      var id = row.getAttribute('data-work-id');
      var time = row.querySelector('time[data-list-time]');
      if (!(id in stood)) stood[id] = (time && Date.parse(time.getAttribute('datetime'))) || 0;
    });
    return Object.keys(stood).sort(function (a, b) { return stood[b] - stood[a]; }).map(function (id, at) {
      return '#front-chats .ch-row[data-work-id=' + quoted(id) + ']{order:' + (at + 1) + '}';
    });
  }

  function applySearch(hidden) {
    var bar = document.getElementById('front-bar');
    var note = document.getElementById('front-find-note');
    var style = document.getElementById('front-find-style');
    var finding = query();
    if (!style && finding) {
      style = document.createElement('style');
      style.id = 'front-find-style';
      document.head.appendChild(style);
    }
    if (bar) bar.classList.toggle('finding', !!finding);
    if (finding !== announced) {
      announced = finding;
      stood = {};
      smartFind();
      document.dispatchEvent(new CustomEvent('agentdeck:front-search'));
    }
    var rules = [];
    var here = 0;
    var elsewhere = 0;
    var chats = document.getElementById('front-chats') && window.AgentDeckChats;
    var counted = {};  // a starred Work is a face above the list and a row in it (#4745)
    if (finding) {
      Array.prototype.forEach.call(document.querySelectorAll(
        '.front-page .front-sec article[data-work-id]:not([data-front-in="older"])'
      ), function (row) {
        var id = row.getAttribute('data-work-id');
        if (!found(row)) {
          rules.push('.front-sec article[data-work-id=' + quoted(id) +
            ']:not([data-front-in="older"]){display:none !important}');
          return;
        }
        if (counted[id]) return;
        counted[id] = true;
        if (chats && !chats.listed(row)) return;  // left out by the chip, in any project
        if (hidden[row.getAttribute('data-work-project')]) elsewhere += 1;
        else here += 1;
      });
    }
    if (finding && chats) rules = rules.concat(newestFirst());
    if (style) style.textContent = rules.join('\n');
    if (!note) return;
    // Redrawn only when it changed: it is read out, and its button may hold the focus.
    var said = finding ? here + (here === 1 ? ' current Work' : ' current Works') : '';
    var more = !finding || !Object.keys(hidden).length ? ''
      : elsewhere ? elsewhere + ' more in other projects' : 'Search every project';
    if (note.getAttribute('data-said') === said + '|' + more) return;
    note.setAttribute('data-said', said + '|' + more);
    note.hidden = !said;
    note.textContent = said + (more ? ' · ' : '');
    if (!more) return;
    var all = document.createElement('button');
    all.type = 'button';
    all.setAttribute('data-find-all', '');
    all.textContent = more;
    note.appendChild(all);
  }

  // The Works a description may mean (#6179): asked of a model once the typing pauses, not for a
  // bare number. Another search drops the last answer, and stops the one still on its way.
  var SMART_PAUSE = 1200;
  var smartTimer = null;
  var smartCall = null;  // the request on its way, or answered, for the words in the box

  function smartFind() {
    clearTimeout(smartTimer);
    if (smartCall) smartCall.abort();
    smartCall = null;
    var smart = document.getElementById('front-smart');
    if (!smart) return;
    var asks = query().replace(/[^\p{L}]/gu, '').length > 2;
    smart.hidden = !asks;
    smart.textContent = '';
    if (!asks) return;
    // Its line is there from the first letter, so the answer moves no row under a finger.
    var line = document.createElement('p');
    line.className = 'smart-find-line';
    line.textContent = '✨ Looking for what you mean…';
    smart.appendChild(line);
    smartTimer = setTimeout(askSmart, SMART_PAUSE);
  }

  function askSmart() {
    var smart = document.getElementById('front-smart');
    if (!smart || smart.hidden || smartCall) return;
    clearTimeout(smartTimer);
    var call = smartCall = new AbortController();
    fetch('/works/find', {method: 'POST', body: new URLSearchParams({q: query()}), signal: call.signal})
      .then(function (answer) { return answer.ok ? answer.text() : ''; }, function () { return ''; })
      .then(function (html) {
        if (call !== smartCall) return;
        smart.innerHTML = html;
        smart.hidden = !html.trim();
        // Open when no title matches; folded under rows that do, so they stay where they are.
        var rows = Array.prototype.some.call(document.querySelectorAll('.front-page article[data-work-id]'),
          function (row) { return row.offsetParent; });
        var fold = smart.querySelector('details');
        if (fold) fold.open = !rows;
      });
  }

  // The search's current Works past the page's limit (#5885) go with the search.
  function clearFound() {
    var found = document.getElementById('front-found-rows');
    if (found) found.textContent = '';
  }

  // Show older's button knows no query: it is away until the search's answer brings its own.
  // The rows it loaded go at the first letter, not when the answer comes.
  var searching = false;
  function holdOlder() {
    var rows = document.getElementById('front-older-rows');
    var more = document.getElementById('front-older-more');
    if (query() && more) more.hidden = true;
    if (query() && !searching && rows) rows.textContent = '';
    if (query() && !searching) clearFound();
    searching = !!query();
  }

  var unsent = false;  // typed or emptied, and not sent yet
  var narrowed = null;  // the tabs' choice before "more in other projects", put back on close

  function openSearch() {
    var form = document.getElementById('front-find');
    var button = document.querySelector('[data-find-open]');
    if (!form || !button) return;
    var box = document.getElementById('front-find-input');
    box.value = '';  // a reload may have put back what was typed
    form.hidden = false;
    button.setAttribute('aria-expanded', 'true');
    box.focus();
  }

  function closeSearch() {
    var form = document.getElementById('front-find');
    var button = document.querySelector('[data-find-open]');
    var box = document.getElementById('front-find-input');
    if (!form || !button || !box) return;
    var searched = query() || unsent;
    box.value = '';
    form.hidden = true;
    searching = false;
    button.setAttribute('aria-expanded', 'false');
    button.focus();
    // htmx hears that the box is empty too: else the same words typed again are "unchanged" to
    // it and never sent.
    if (searched) box.dispatchEvent(new Event('input', {bubbles: true}));
    unsent = false;
    apply();
    // Emptied, the finished rows it brought go too; a closed empty field leaves Show older's.
    if (searched) resetOlder();
    var back = narrowed;
    narrowed = null;
    if (back && !Object.keys(hiddenProjects()).length) saveHidden(back);
  }

  // A phone's Back on the front page (#6080, `mobile_session_stack.js`): the search, the chip and
  // the project tabs all go. With none of them on, the list is left exactly as it is.
  function clear() {
    var form = document.getElementById('front-find');
    var projects = Object.keys(hiddenProjects()).length > 0;
    narrowed = null;  // not the tabs' choice from before the search either
    if (form && !form.hidden) closeSearch();
    var chip = window.AgentDeckChats && window.AgentDeckChats.clear();
    if (projects) saveHidden({});
    if (!projects && !chip) return;
    // All, now chosen, comes first on both lines.
    Array.prototype.forEach.call(document.querySelectorAll('#front-bar .ch-chips, .ch-projects .front-tabs-row'),
      function (line) { line.scrollLeft = 0; });
  }

  document.addEventListener('input', function (e) {
    if (e.target && e.target.id === 'front-find-input') { unsent = true; apply(); holdOlder(); }
  });
  // What the box still had to send when the search closed: its answer would replace the rows Show
  // older has loaded since (#6038). Stopped here, before `hx-sync` aborts a Show older on its way.
  document.addEventListener('htmx:confirm', function (e) {
    if (!e.target || e.target.id !== 'front-find-input') return;
    // Opened again before then, an empty box nobody has emptied has nothing to send either.
    if (e.target.form.hidden || (!unsent && !query())) e.preventDefault(); else unsent = false;
  });
  document.addEventListener('keydown', function (e) {
    if (!e.target || e.target.id !== 'front-find-input') return;
    // Enter puts the phone's keyboard away, the list is filtered already, and asks for the Work
    // the words mean without waiting for the pause (#6179).
    if (e.key === 'Enter' && !e.isComposing) { e.preventDefault(); e.target.blur(); askSmart(); }
  });
  // Escape closes the search from anywhere on the list, and from the body, where focus lands
  // when a push or the note takes the focused control away. Anything else it would close (a
  // menu, a dialog, the diff) goes first, so this looks before those handlers run.
  document.addEventListener('keydown', function (e) {
    if (e.key !== 'Escape' || e.isComposing) return;
    var form = document.getElementById('front-find');
    var t = e.target;
    if (!form || form.hidden || form.closest('[inert]') || !t || !t.closest) return;
    if (t !== document.body && !form.closest('.session-sidebar, main').contains(t)) return;
    if (t.id !== 'front-find-input' && t.closest('input, textarea, select')) return;
    if (document.querySelector('dialog[open], .needs-you-menu[open], [data-composer-menu][open], .diff-open')) return;
    e.preventDefault();
    closeSearch();
  }, true);
  document.addEventListener('click', function (e) {
    var t = e.target && e.target.closest ? e.target : null;
    if (!t) return;
    if (t.closest('[data-find-open]')) openSearch();
    else if (t.closest('[data-find-close]')) closeSearch();
    else if (t.closest('[data-find-all]')) { narrowed = hiddenProjects(); saveHidden({}); }
  });

  // The order last sorted, kept for one tab line (a load, or a desktop Work page mounting the
  // list, brings a new one) until the projects with rows, or the tabs, change.
  var keptOrder = null;
  var keptFor = null;
  var keptKey = '';

  // The project whose newest row activity (the time its age shows) is the most recent first,
  // then the ones with none by name; All is the last tab.
  function tabOrder(hidden) {
    var names = {};
    var latest = {};
    projectRows().forEach(function (row) {
      var name = row.getAttribute('data-work-project');
      names[name] = true;
      var at = Date.parse(row.getAttribute('data-work-active') || '');
      if (!isNaN(at) && !(latest[name] >= at)) latest[name] = at;
    });
    // A hidden project whose last row left keeps its tab but moves, so the projects with rows
    // are part of the key as well as every tab's.
    var withRows = Object.keys(names).sort();
    Object.keys(hidden).forEach(function (name) { names[name] = true; });
    var key = JSON.stringify([withRows, Object.keys(names).sort()]);
    var bar = document.getElementById('front-tabs');
    if (!keptOrder || keptFor !== bar || keptKey !== key) {
      keptOrder = Object.keys(names).sort(function (a, b) {
        return (latest[b] || 0) - (latest[a] || 0) || (a < b ? -1 : a > b ? 1 : 0);
      });
      keptFor = bar;
      keptKey = key;
    }
    return keptOrder.slice();
  }

  // Keep the tabs under the top bar while the page scrolls; where the list scrolls in a box
  // of its own (a desktop Work page's side column), at the top of that box.
  function stickTabs() {
    var bar = document.getElementById('front-bar');
    if (!bar) return;
    var top = 0;
    var box = bar.parentElement;
    while (box && box !== document.body && !/(auto|scroll)/.test(getComputedStyle(box).overflowY)) {
      box = box.parentElement;
    }
    if (!box || box === document.body) {
      var topbar = document.querySelector('.topbar');
      if (topbar && getComputedStyle(topbar).position === 'sticky') top = topbar.offsetHeight;
    }
    bar.style.setProperty('--front-tabs-top', top + 'px');
  }

  function projectTabs(hidden) {
    var bar = document.getElementById('front-tabs');
    if (!bar) return;
    stickTabs();
    var names = tabOrder(hidden);
    var off = Object.keys(hidden).length;
    // One project is nothing to filter, unless a hidden one has to be brought back.
    bar.hidden = names.length < 2 && off === 0;
    if (bar.hidden) return;
    var shown = names.filter(function (name) { return !hidden[name]; });
    var signature = JSON.stringify([names, off ? shown : null]);
    if (bar.getAttribute('data-tabs') === signature) return;
    bar.setAttribute('data-tabs', signature);
    var row = bar.querySelector('.front-tabs-row');
    var scroll = row ? row.scrollLeft : 0;
    bar.textContent = '';
    row = document.createElement('div');
    row.className = 'front-tabs-row';
    bar.appendChild(row);
    names.concat(['']).forEach(function (name) {
      var tab = document.createElement('button');
      tab.type = 'button';
      tab.className = 'front-tab';
      tab.setAttribute('data-project-tab', name);
      tab.textContent = name || 'All';
      var on = name ? off > 0 && !hidden[name] : off === 0;
      tab.classList.toggle('on', on);
      tab.setAttribute('aria-pressed', on ? 'true' : 'false');
      tab.title = name ? 'Show only ' + name + '; hold to add or remove it' : 'Show every project';
      row.appendChild(tab);
    });
    row.scrollLeft = scroll;
    // New buttons say what their projects have at once (#6336).
    if (window.AgentDeckChats && document.getElementById('front-chats')) window.AgentDeckChats.projects();
  }

  function applyProjects() {
    var hidden = hiddenProjects();
    var rules = Object.keys(hidden).filter(function (name) { return hidden[name]; }).map(function (name) {
      return '.front-sec [data-work-project=' + quoted(name) + ']{display:none !important}';
    });
    var style = document.getElementById('front-project-style');
    if (!style && rules.length) {
      style = document.createElement('style');
      style.id = 'front-project-style';
      document.head.appendChild(style);
    }
    if (style) style.textContent = rules.join('\n');
    // In the head there is no body yet: the stylesheet alone is what keeps the rows unpainted.
    if (!document.body || !document.body.classList.contains('front-page')) return;
    applySearch(hidden);
    projectTabs(hidden);
    allWorksLinks();
  }

  // The All Works links open the list on the project the tabs show alone (#3873); All, or
  // several projects held together, open it whole. The count-bearing "more active" and
  // "quiet" links count every project, so they stay whole.
  function allWorksLinks() {
    if (!document.body || !document.body.classList.contains('front-page')) return;
    var project = onlyProject();
    var href = project ? '/works?project=' + encodeURIComponent(project) : '/works';
    Array.prototype.forEach.call(document.querySelectorAll('.front-page a[data-all-works]'), function (link) {
      if (link.getAttribute('href') !== href) link.setAttribute('href', href);
    });
  }


  function saveHidden(hidden) {
    try { localStorage.setItem(PROJECT_KEY, JSON.stringify(hidden)); } catch (_) {}
    applyProjects();
    document.dispatchEvent(new CustomEvent('agentdeck:front-projects'));
  }

  // The one project the tabs show alone, else "" — All, or several held together (#3253).
  function onlyProject() {
    var hidden = hiddenProjects();
    if (!Object.keys(hidden).length) return '';
    var shown = tabOrder(hidden).filter(function (name) { return !hidden[name]; });
    return shown.length === 1 ? shown[0] : '';
  }

  // A tap shows only that project; tapping the one already shown alone, or All, shows every
  // project again.
  function showOnly(name) {
    var hidden = hiddenProjects();
    var names = tabOrder(hidden);
    var next = {};
    var alone = names.every(function (other) { return other === name ? !hidden[other] : hidden[other]; });
    if (name && !alone) names.forEach(function (other) { if (other !== name) next[other] = true; });
    saveHidden(next);
  }

  // A hold adds that project to what is shown, or takes it away; never down to nothing.
  function toggleProject(name) {
    var hidden = hiddenProjects();
    var names = tabOrder(hidden);
    if (hidden[name]) {
      delete hidden[name];
    } else {
      hidden[name] = true;
    }
    if (names.every(function (other) { return hidden[other]; })) hidden = {};
    saveHidden(hidden);
  }

  var HOLD_MS = 450;
  var holdTimer = null;
  var held = null;

  document.addEventListener('pointerdown', function (e) {
    var tab = e.target && e.target.closest ? e.target.closest('[data-project-tab]') : null;
    clearTimeout(holdTimer);
    held = null;
    if (!tab || !tab.getAttribute('data-project-tab')) return;
    holdTimer = setTimeout(function () {
      // By name: the hold rebuilds the tabs, so the tap that ends it lands on a new button.
      held = tab.getAttribute('data-project-tab');
      if (navigator.vibrate) navigator.vibrate(15);
      toggleProject(tab.getAttribute('data-project-tab'));
    }, HOLD_MS);
  });
  ['pointerup', 'pointercancel'].forEach(function (type) {
    document.addEventListener(type, function () { clearTimeout(holdTimer); });
  });
  // Scrolling the tab line is not a hold.
  document.addEventListener('scroll', function () { clearTimeout(holdTimer); }, true);
  document.addEventListener('contextmenu', function (e) {
    if (e.target && e.target.closest && e.target.closest('[data-project-tab]')) e.preventDefault();
  });

  document.addEventListener('click', function (e) {
    var tab = e.target && e.target.closest ? e.target.closest('[data-project-tab]') : null;
    if (!tab) return;
    var wasHeld = held !== null && held === tab.getAttribute('data-project-tab');
    held = null;
    if (!wasHeld) showOnly(tab.getAttribute('data-project-tab'));
  });

  // On a phone a row's tap opens its chat, so swiping the row to the right opens its Work page
  // (#4625): the row follows the finger and uncovers a "Work" label, which lights up once
  // letting go will open it. A swipe to the left marks an unread row read, or finishes a Work
  // that waits for nothing else (#5763). A swipe that starts at the screen's edge is left to the
  // browser's own back gesture.
  var EDGE_PX = 24;
  var SWIPE_PX = 70;
  var swipe = null;
  var LOCK_PX = 10;
  var ROW_PX = 90;
  var BACK_PX = 24;
  var phone = window.matchMedia('(max-width: 999px)');

  function swipeRow(target) {
    if (target.closest('.ch-parts')) return null;  // an epic's sub-issue is not its row (#6122)
    var row = phone.matches ? target.closest('main .fr:not(.ch-star)') : null;
    return row && row.querySelector('a.fr-body[href^="/works/"]') ? row : null;
  }

  // A finger that has gone back this far from its furthest point has
  // changed its mind: letting go there does nothing, unless it goes out again (#5763).
  function turnedBack(s, dx) {
    var far = s.way === 'left' ? -dx : dx;
    s.furthest = Math.max(s.furthest || 0, far);
    return Boolean(s.way && s.furthest - far >= BACK_PX);
  }

  function dropSwipe() {
    var row = swipe && swipe.row;
    swipe = null;
    if (!row) return;
    row.classList.remove('fr-swiping', 'fr-swipe-ready');
    row.style.removeProperty('--swipe-x');
    if (window.AgentDeckRows) window.AgentDeckRows.settle(row);
  }

  document.addEventListener('touchstart', function (e) {
    dropSwipe();
    if (e.touches.length !== 1) return;
    var t = e.target && e.target.closest ? e.target : null;
    if (!t || !t.closest('.front-page main') || t.closest('#front-bar, input, textarea, select, [data-fr-panel]')) return;
    var x = e.touches[0].clientX;
    if (x < EDGE_PX || x > window.innerWidth - EDGE_PX) return;
    var row = swipeRow(t);
    if (!row) return;
    var left = Boolean(window.AgentDeckChats && window.AgentDeckChats.swipes(row));
    swipe = {x: x, y: e.touches[0].clientY, row: row, left: left, way: ''};
  }, {passive: true});

  document.addEventListener('touchmove', function (e) {
    if (!swipe) return;
    if (e.touches.length !== 1) { dropSwipe(); return; }
    var dx = e.touches[0].clientX - swipe.x;
    var dy = Math.abs(e.touches[0].clientY - swipe.y);
    if (!swipe.way) {
      if (Math.max(Math.abs(dx), dy) < LOCK_PX) return;
      swipe.way = dx > dy ? 'row' : swipe.left && -dx > dy ? 'left' : 'other';
    }
    if (swipe.way === 'other') return;
    var sign = swipe.way === 'left' ? -1 : 1;  // the row moves only the way the swipe began
    var far = dx * sign;
    swipe.row.classList.add('fr-swiping');
    var back = turnedBack(swipe, dx);
    swipe.row.classList.toggle('fr-swipe-ready', far >= SWIPE_PX && dy * 2 < far && !back);
    swipe.row.style.setProperty('--swipe-x', sign * Math.max(0, Math.min(far, ROW_PX)) + 'px');
  }, {passive: true});

  document.addEventListener('touchend', function (e) {
    if (!swipe) return;
    var done = swipe;
    var dx = e.changedTouches[0].clientX - done.x;
    var dy = e.changedTouches[0].clientY - done.y;
    var link = done.row.querySelector('a.fr-body');
    dropSwipe();
    if (turnedBack(done, dx)) return;
    var far = Math.abs(dx) >= SWIPE_PX;
    var flat = Math.abs(dy) * 2 < Math.abs(dx);
    if (done.left && dx < 0 && far && flat && (done.way === 'left' || !done.way)) {
      if (navigator.vibrate) navigator.vibrate(15);
      window.AgentDeckChats.swipe(done.row);
      return;
    }
    if (done.way === 'row' || dx > 0) {
      // A fast swipe can be sampled as only a start and an end, so one that never chose a
      // way is judged by where it ended. One that started off the row's way opens nothing.
      var nav = window.AgentDeckSessionNavigation;
      if ((done.way === 'row' || !done.way) && dx > 0 && far && flat && nav) {
        if (navigator.vibrate) navigator.vibrate(15);
        nav.openRowWork(link);
      }
    }
  }, {passive: true});
  document.addEventListener('touchcancel', dropSwipe, {passive: true});

  // The deck chat's view change (#3814): every open page shows one project, or All, as a tap
  // on its tab would, but setting rather than toggling, so the same command twice is the same
  // view. `projects` is every project the deck knows, so a page whose list is not mounted
  // still hides the others.
  var lastCommand = '';

  document.addEventListener('htmx:sseMessage', function (e) {
    var slot = e.target;
    if (!slot || slot.id !== 'view-command-slot') return;
    var el = slot.querySelector('[data-view-command]');
    var command;
    try { command = el ? JSON.parse(el.getAttribute('data-view-command')) : null; } catch (_) { command = null; }
    if (!command || !command.id || command.id === lastCommand) return;
    lastCommand = command.id;
    var name = String(command.project || '');
    var next = {};
    if (name) {
      tabOrder(hiddenProjects()).concat(command.projects || []).forEach(function (other) {
        if (other !== name) next[other] = true;
      });
    }
    saveHidden(next);
    var tab = document.querySelector('#front-tabs .front-tab.on');
    if (tab && tab.scrollIntoView) tab.scrollIntoView({block: 'nearest', inline: 'center'});
  });

  function apply() {
    applyFolds();
    applyProjects();
  }

  // Show older (#4289) and the search (#4624) ask for the one project the tabs show alone, so a page
  // is ten rows of that project; with several held together the rows of the others are
  // hidden like any row. A tab change empties what was loaded and starts the button over.
  document.addEventListener('htmx:configRequest', function (e) {
    var el = e.detail && e.detail.elt;
    if (!el || !el.closest || !el.closest('[data-front-older]')) return;
    var project = onlyProject();
    if (project) e.detail.parameters.project = project;
    else delete e.detail.parameters.project;
  });

  function resetOlder() {
    var rows = document.getElementById('front-older-rows');
    var more = document.getElementById('front-older-more');
    if (!rows || !more) return;
    rows.textContent = '';
    clearFound();
    more.hidden = false;
    more.setAttribute('hx-get', '/works/finished');
    more.setAttribute('hx-target', '#front-older-rows');
    more.setAttribute('hx-swap', 'beforeend');
    if (window.htmx) window.htmx.process(more);
    // Supersedes a search still waiting or on its way, and asks again in the new tab.
    var box = document.getElementById('front-find-input');
    if (window.htmx && box) {
      window.htmx.trigger('#front-bar', 'htmx:abort');
      holdOlder();
      if (query()) window.htmx.trigger(box, 'search');
    }
  }
  document.addEventListener('agentdeck:front-projects', resetOlder);

  // Run where this file loads, in the head: its stylesheets exist before the first row is
  // parsed, so a hidden project is never painted first and hidden after.
  apply();
  // Scrolled to just under the pinned bars, whose height is read, not assumed.
  function landAt(target) {
    var bar = document.getElementById('front-bar');
    var top = bar ? (parseFloat(bar.style.getPropertyValue('--front-tabs-top')) || 0) + bar.offsetHeight : 0;
    target.style.scrollMarginTop = (top + 6) + 'px';
    target.scrollIntoView({block: 'start'});
  }

  window.AgentDeckFront = {
    landAt: landAt,
    apply: apply, clear: clear, resort: function () { stood = {}; apply(); }, found: found, onlyProject: onlyProject
  };
  // A live push redraws the links with a plain `/works`, so each one is set again as it is
  // reached for, by press, keyboard or a long-press's open in new tab, as well as after a swap.
  ['pointerdown', 'focusin', 'click'].forEach(function (type) {
    document.addEventListener(type, function (e) {
      if (e.target && e.target.closest && e.target.closest('a[data-all-works]')) allWorksLinks();
    }, true);
  });
  document.addEventListener('htmx:sseMessage', allWorksLinks);
  document.addEventListener('DOMContentLoaded', apply);
  document.addEventListener('htmx:afterSwap', apply);
  // A desktop Work or chat page mounts the front page beside itself after loading (#3114).
  document.addEventListener('agentdeck:session-navigation', apply);
})();
