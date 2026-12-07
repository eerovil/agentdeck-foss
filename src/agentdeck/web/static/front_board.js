// The front page as columns on a wide screen (#5131): every group is a column, like a kanban
// board, and each Needs you group (Needs retry, Issue closed, ...) is a column of its own, since
// each is a live part of its own. The page is drawn as the list it has always been; this moves
// the sections, and a Needs you place's parts, into `.front-cols` lanes and back, by element,
// so every part keeps its own live updates, and a narrow screen never sees a change.
//
// The list comes back whenever the front page is not the whole page: below 1000 px, and as the
// left column beside an open Work and chat (`front-columns-page`, #2290), whose script moves
// the page's content into a sidebar. A switch beside the counts (List / Columns) is kept per
// device in localStorage. Columns do not fold: a column's header is no fold toggle, and the
// folds kept for the list (`front_filters.js`) are set aside meanwhile. Recently created loads
// its first rows at once, since its column has no scroll to wait for.
//
// Loaded without `defer` right after the page's last group, so the columns are in place before
// htmx starts; a script run again by the sidebar's mount only lays the page out again.
(function () {
  'use strict';
  if (window.AgentDeckBoard) { window.AgentDeckBoard.refresh(); return; }

  var KEY = 'agentdeck.frontLayout';
  var wide = window.matchMedia('(min-width: 1000px)');
  var current = 'list';
  var loaded = false;  // htmx binds the page's buttons by the load event, not before
  // The choice, read once and kept here, so a switch works where storage is refused too.
  var choice = 'columns';
  try { if (localStorage.getItem(KEY) === 'list') choice = 'list'; } catch (_) { /* private mode */ }

  function chosen() { return choice; }
  function each(list, fn) { Array.prototype.forEach.call(list, fn); }

  function lane(board, key) {
    var el = document.createElement('div');
    el.className = 'front-lane';
    el.setAttribute('data-front-lane', key);
    var body = document.createElement('div');
    body.className = 'front-lane-body';
    el.appendChild(body);
    board.appendChild(el);
    return body;
  }

  // Columns: one lane per section, and one per Needs you group of a place, whose emptied
  // section stays in the board, hidden, as the way back.
  function build(main) {
    var sections = main.querySelectorAll(':scope > .front-sec');
    if (!sections.length) return;
    var board = document.createElement('div');
    board.className = 'front-cols';
    main.insertBefore(board, sections[0]);
    each(sections, function (sec) {
      if (!sec.classList.contains('front-place')) {
        lane(board, sec.id.replace(/^front-/, '')).appendChild(sec);
        return;
      }
      each(sec.querySelectorAll(':scope > .front-rows[data-front-part]'), function (rows) {
        var col = document.createElement('div');
        col.className = 'front-sec front-col';
        col.setAttribute('data-front-place', sec.id);
        col.appendChild(rows);
        lane(board, rows.getAttribute('data-front-part')).appendChild(col);
      });
      sec.hidden = true;
      board.appendChild(sec);
    });
  }

  // The list again: each group's rows back in its place, and everything back in order.
  function unbuild(board) {
    var parent = board.parentNode;
    each(board.querySelectorAll(':scope > .front-lane > .front-lane-body > .front-col'), function (col) {
      var place = board.querySelector(':scope > #' + col.getAttribute('data-front-place'));
      var rows = col.querySelector(':scope > .front-rows');
      if (place && rows) place.appendChild(rows);
    });
    each(Array.prototype.slice.call(board.children), function (child) {
      if (child.classList.contains('front-place')) {
        child.hidden = false;
        parent.insertBefore(child, board);
        return;
      }
      var sec = child.querySelector(':scope > .front-lane-body > .front-sec:not(.front-col)');
      if (sec) parent.insertBefore(sec, board);
    });
    board.remove();
  }

  function refresh() {
    var main = document.querySelector('main');
    var body = document.body;
    var mode = main && wide.matches && chosen() === 'columns' && body.classList.contains('front-page')
      && !body.classList.contains('front-columns-page') ? 'columns' : 'list';
    var board = document.querySelector('.front-cols');
    if (board && (mode === 'list' || board.parentNode !== main)) {
      unbuild(board);
      board = null;
    }
    if (mode === 'columns' && !board) build(main);
    current = mode;
    if (body.getAttribute('data-front-layout') !== mode) body.setAttribute('data-front-layout', mode);
    folds();
    created();
    // Finish all follows the fold that holds: none in columns (`front_filters.js`).
    if (window.AgentDeckFront && window.AgentDeckFront.showFinishAll) window.AgentDeckFront.showFinishAll();
    each(document.querySelectorAll('[data-front-layout-pick]'), function (button) {
      button.setAttribute('aria-pressed', button.getAttribute('data-front-layout-pick') === chosen() ? 'true' : 'false');
    });
  }

  function folds() {
    var style = document.getElementById('front-fold-style');
    var media = current === 'columns' ? 'not all' : '';
    if (style && style.media !== media) style.media = media;
  }

  function created() {
    var more = document.getElementById('front-created-more');
    var rows = document.getElementById('front-created-rows');
    if (!loaded || current !== 'columns' || !more || !rows || rows.children.length || !window.htmx) return;
    if (more.hidden || more.hasAttribute('data-front-board-loaded') || more.classList.contains('htmx-request')) return;
    more.setAttribute('data-front-board-loaded', '');
    window.htmx.trigger(more, 'click');
  }

  ['pointerdown', 'pointerup', 'click'].forEach(function (type) {
    window.addEventListener(type, function (e) {
      if (current !== 'columns' || !e.target || !e.target.closest) return;
      if (e.target.closest('.front-cols [data-front-group]') && !e.target.closest('a, button')) e.stopPropagation();
    }, true);
  });
  document.addEventListener('click', function (e) {
    var button = e.target && e.target.closest ? e.target.closest('[data-front-layout-pick]') : null;
    if (!button) return;
    choice = button.getAttribute('data-front-layout-pick') === 'list' ? 'list' : 'columns';
    try { localStorage.setItem(KEY, choice); } catch (_) { /* private mode */ }
    refresh();
  });
  // A project tab starts Recently created over (`front_filters.js`): load its first rows again,
  // after that reset, since a column hidden while empty never scrolls into view.
  document.addEventListener('agentdeck:front-projects', function () {
    setTimeout(function () {
      var more = document.getElementById('front-created-more');
      if (more && !more.classList.contains('htmx-request')) more.removeAttribute('data-front-board-loaded');
      created();
    }, 0);
  });
  if (wide.addEventListener) wide.addEventListener('change', refresh);
  new MutationObserver(folds).observe(document.head, {childList: true});
  new MutationObserver(refresh).observe(document.body, {attributes: true, attributeFilter: ['class']});
  function ready() { loaded = true; created(); }
  if (document.readyState === 'complete') setTimeout(ready, 0);
  else window.addEventListener('load', ready);

  window.AgentDeckBoard = {refresh: refresh};
  refresh();
})();
