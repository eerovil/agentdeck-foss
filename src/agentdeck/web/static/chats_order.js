// The chats front page keeps its order while someone looks at it (#6063). The list is newest
// first, so a Work that said something used to jump to the top and put another row under the
// thumb. While the list is on screen a push now only redraws rows where they stand: a new row
// waits unseen, one that left stays faded, and none appears, goes or changes height. A button in
// the pinned line brings the push's order, as does whatever changes the list anyway (a chip, a
// project, the search) and coming back to the list.
//
// `work_list.js` asks during its keyed swap: `keep` (null when the push's order stands), and
// `settle` once the rows are in. Applies to a list marked `data-hold-order`; one marked `strip`
// (the starred faces) takes a new face last and lets one go at once: only the person stars.
(function () {
  'use strict';
  if (window.AgentDeckOrder) return;

  // A list just come back to may still take the first push its reopened stream brings, within
  // 0.1 s as a rule: too soon for anyone to have picked a row and reached it. The next one, up to
  // a second later, is held (#6114). A touch ends it too.
  var CATCH_UP_MS = 600;
  var OWN_MS = 30000;  // how long rows the person marked read all at once may leave by themselves
  var looked = false;
  var openUntil = 0;
  var own = {};

  function lists() { return Array.prototype.slice.call(document.querySelectorAll('[data-hold-order]')); }
  function idOf(row) { return row.getAttribute('data-work-id'); }
  function rowsOf(list) {
    return Array.prototype.filter.call(list.children, function (row) { return idOf(row); });
  }
  function drawn(row) { return row.getClientRects().length > 0; }

  // On screen: not in the background, and not under the chat a phone opens over it.
  function look() {
    var list = document.getElementById('works-chats');
    var now = !!list && !document.hidden && !list.closest('[inert]');
    if (now && !looked) {
      letGo();
      openUntil = Date.now() + CATCH_UP_MS;
    }
    looked = now;
    return now;
  }

  function isOwn(row) {
    return own[idOf(row)] > Date.now() || row.hasAttribute('data-work-finishing');
  }

  function clear(row) {
    row.removeAttribute('data-order-held');
    row.removeAttribute('data-order-pin');
    row.removeAttribute('data-order-tight');
    row.style.minHeight = '';
  }

  // The order to show for a push of `desired`, with how each row stood before it.
  function keep(list, desired) {
    var before = rowsOf(list);
    list._orderPush = desired.map(idOf);
    var catchUp = look() && Date.now() < openUntil;
    if (list.id === 'works-chats') openUntil = 0;
    if (!looked || catchUp || !before.some(drawn)) {
      desired.forEach(function (row) { if (idOf(row)) { clear(row); row.removeAttribute('data-order-gone'); } });
      return null;
    }
    var strip = list.getAttribute('data-hold-order') === 'strip';
    var pushed = new Map();
    desired.forEach(function (row) { pushed.set(idOf(row), row); });
    var stood = new Map();
    var order = [];
    before.forEach(function (row) {
      var next = pushed.get(idOf(row));
      var shown = drawn(row);
      stood.set(idOf(row), {shown: shown, height: row.offsetHeight});
      if (next) next.removeAttribute('data-order-gone');
      else if (strip || !shown || isOwn(row)) return;
      else { row.setAttribute('data-order-gone', ''); next = row; }
      if (row.hasAttribute('data-order-held')) next.setAttribute('data-order-held', '');
      order.push(next);
    });
    desired.forEach(function (row, i) {
      if (order.indexOf(row) !== -1) return;
      if (!strip) row.setAttribute('data-order-held', '');
      var at = strip ? order.length : order.indexOf(desired[i - 1]) + 1;
      order.splice(at, 0, row);
    });
    return {rows: order, stood: stood};
  }

  // The new rows are in: each is shown, or not, and as tall, as the one it stands for.
  function settle(list, kept) {
    var rows = rowsOf(list).filter(function (row) {
      return kept.stood.has(idOf(row)) && !row.hasAttribute('data-order-held');
    });
    rows.forEach(clear);
    rows.forEach(function (row) {
      var was = kept.stood.get(idOf(row));
      if (isOwn(row)) return;
      if (drawn(row) !== was.shown) row.setAttribute('data-order-pin', was.shown ? 'show' : 'hide');
      if (!was.shown) return;
      if (row.offsetHeight > was.height) row.setAttribute('data-order-tight', '');
      if (row.offsetHeight < was.height) row.style.minHeight = was.height + 'px';
    });
    button();
    if (window.AgentDeckChats) window.AgentDeckChats.apply();  // whether the list looks empty
  }

  // The push's order, and every row as it says.
  function release(list) {
    var rows = rowsOf(list);
    var push = list._orderPush;
    if (!push) return;
    rows.forEach(function (row) {
      if (row.hasAttribute('data-order-gone')) row.remove(); else clear(row);
    });
    var sorted = rowsOf(list).sort(function (a, b) { return push.indexOf(idOf(a)) - push.indexOf(idOf(b)); });
    if (sorted.some(function (row, i) { return row !== rowsOf(list)[i]; })) {
      sorted.forEach(function (row) { list.appendChild(row); });
    }
  }
  function releaseAll() {
    lists().forEach(release);
    button();
  }

  // The same, and what was counted while rows were held is counted again: whether the list looks
  // empty, Mark all read, the search's own count.
  function letGo() {
    releaseAll();
    if (window.AgentDeckChats) window.AgentDeckChats.apply();
    if (window.AgentDeckFront) window.AgentDeckFront.resort();
  }

  // What the button would change: the rows shown now against those shown after it. The marks are
  // lifted only to measure, within one frame, so nothing is painted in between.
  function waiting(list) {
    var rows = rowsOf(list);
    var push = list._orderPush;
    if (!push) return null;
    var now = rows.filter(drawn).map(idOf);
    var marks = ['data-order-held', 'data-order-pin'];
    var had = rows.map(function (row) {
      return marks.map(function (mark) {
        var value = row.getAttribute(mark);
        row.removeAttribute(mark);
        return value;
      });
    });
    var then = rows.filter(function (row) {
      return !row.hasAttribute('data-order-gone') && drawn(row);
    }).map(idOf).sort(function (a, b) { return push.indexOf(a) - push.indexOf(b); });
    rows.forEach(function (row, i) {
      marks.forEach(function (mark, j) { if (had[i][j] !== null) row.setAttribute(mark, had[i][j]); });
    });
    if (now.join(' ') === then.join(' ')) return null;
    return then.filter(function (id) { return now.indexOf(id) === -1; }).length;
  }

  function button() {
    var press = document.querySelector('[data-order-show]');
    var list = document.getElementById('works-chats');
    if (!press || !list) return;
    var fresh = waiting(list);
    var words = fresh ? '↑ ' + fresh : '↑';  // small, as it stands over the chips (#6336)
    press.hidden = fresh === null;
    if (press.textContent !== words) press.textContent = words;
    press.setAttribute('aria-label', fresh ? 'Update the order, ' + fresh + ' new' : 'Update the order');
  }

  // An epic's folder shut by hand (#6122) leaves no gap where its sub-issues stood.
  document.addEventListener('click', function (e) {
    var folder = e.target.closest && e.target.closest('.ch-open');
    if (folder) folder.closest('.ch-row').style.minHeight = '';
  });
  document.addEventListener('click', function (e) {
    if (!e.target.closest || !e.target.closest('[data-order-show]')) return;
    letGo();
    // Under the pinned lines, whatever their height.
    window.AgentDeckFront.landAt(document.getElementById('front-chats'));
  });
  ['agentdeck:front-projects', 'agentdeck:front-search'].forEach(function (name) {
    document.addEventListener(name, letGo);
  });
  // Once a push's rows are in, also when they came in its own order.
  document.addEventListener('agentdeck:works-reconciled', button);
  document.addEventListener('pointerdown', function () { openUntil = 0; }, true);
  document.addEventListener('visibilitychange', look);
  // The phone's layers change around this event, so it is read after them too.
  document.addEventListener('agentdeck:session-navigation', function () { look(); setTimeout(look, 0); });
  look();

  window.AgentDeckOrder = {
    keep: keep,
    settle: settle,
    release: releaseAll,
    // The person pressed Mark all read on these Works, so their rows may leave at once.
    mine: function (ids) { ids.forEach(function (id) { own[id] = Date.now() + OWN_MS; }); }
  };
})();
