/* The stand-in's page (#6150) follows by itself: it is fetched again on a push and swapped only
   when it changed and nobody is using it. A row opened, a field focused or text typed holds the
   swap, and "New activity" shows until it is let go. */
(function () {
  'use strict';
  var live = document.getElementById('si-live');
  if (!live) return;
  var note = document.getElementById('new-advice');
  var pick = 'all';
  var pristine = live.innerHTML;
  var rest = [];
  var owed = null;
  var asked = 0;
  var timer = 0;

  function all(selector) { return Array.prototype.slice.call(live.querySelectorAll(selector)); }

  function show() {
    all('[data-si]').forEach(function (chip) {
      chip.setAttribute('aria-pressed', String(chip.getAttribute('data-si') === pick));
    });
    var kinds = pick.split(' ');
    all('.si-row').forEach(function (row) {
      row.hidden = pick !== 'all' && kinds.indexOf(row.getAttribute('data-kind')) === -1;
    });
    all('.si-day').forEach(function (day) { day.hidden = !day.querySelector('.si-row:not([hidden])'); });
  }

  // A Work page links to one answer: `/standin#turn-<id>`.
  function target() {
    var row = location.hash.indexOf('#turn-') === 0 && document.getElementById(location.hash.slice(1));
    if (!row) return;
    pick = 'all';
    show();
    row.open = true;
    row.scrollIntoView({block: 'start'});
  }

  function inUse() {
    var field = document.activeElement;
    return live.hasAttribute('data-error')
      || (live.contains(field) && field.matches('textarea, select'))
      || all('textarea').some(function (box) { return box.value !== box.defaultValue; })
      || all('select').some(function (box) {
        return Array.prototype.some.call(box.options, function (o) {
          return o.selected !== o.defaultSelected && (box.multiple || box.querySelector('[selected]'));
        });
      })
      || all('details[open]').some(function (fold) { return rest.indexOf(fold) === -1; });
  }

  function swap() {
    if (owed === null) return;
    note.hidden = !inUse();
    if (!note.hidden) return;
    var strip = live.querySelector('.ch-chips');
    var along = strip ? strip.scrollLeft : 0;
    live.innerHTML = pristine = owed;
    owed = null;
    rest = all('details[open]');
    show();
    if ((strip = live.querySelector('.ch-chips'))) strip.scrollLeft = along;
  }

  function read() {
    timer = 0;
    if (document.visibilityState !== 'visible') { timer = -1; return; }
    var mine = ++asked;
    fetch('/standin', {cache: 'no-store'}).then(function (r) { return r.ok ? r.text() : ''; }).then(function (html) {
      var fresh = html && new DOMParser().parseFromString(html, 'text/html').getElementById('si-live');
      if (!fresh || mine !== asked) return;
      owed = fresh.innerHTML === pristine ? null : fresh.innerHTML;
      if (owed === null) note.hidden = true;
      swap();
    }).catch(function () {});
  }
  function soon() { if (timer <= 0) timer = window.setTimeout(read, 1000); }

  live.addEventListener('click', function (e) {
    var chip = e.target.closest('[data-si]');
    if (chip) { pick = chip.getAttribute('data-si'); show(); }
  });
  live.addEventListener('toggle', swap, true);
  live.addEventListener('focusout', function () { window.setTimeout(swap, 0); });
  window.addEventListener('hashchange', target);
  document.addEventListener('visibilitychange', function () { if (timer === -1) soon(); });

  rest = all('details[open]');
  target();
  var updates = null;
  function connect() {
    updates = new EventSource('/standin/events');
    updates.onmessage = soon;
  }
  connect();
  window.addEventListener('pagehide', function () { updates.close(); });
  window.addEventListener('pageshow', function (e) { if (e.persisted) { connect(); soon(); } });
})();
