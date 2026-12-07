// Show at once that a tapped link was taken (#4876).
//
// A plain link is a full page load, and on a busy deck the server can take seconds
// to answer, while the old page shows nothing. A tap on a link to another page of
// the deck marks the page as loading straight away: a thin moving bar along the top
// of the screen, and the tapped link dimmed. It needs no change to the page's height
// or layout. The next page clears it by replacing this one; a page restored from the
// back-forward cache, or a link that turned out to be a download, clears it itself.
(function () {
  'use strict';
  // A download, or a server that never answers, must not leave the bar on for good.
  var CLEAR_AFTER_MS = 20000;
  var timer = null;
  var link = null;

  function clear() {
    document.documentElement.classList.remove('nav-pending');
    if (link) link.classList.remove('nav-pending-link');
    link = null;
    if (timer) clearTimeout(timer);
    timer = null;
  }

  function pageLink(event) {
    if (event.defaultPrevented || event.button !== 0) return null;
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return null;
    var a = event.target && event.target.closest && event.target.closest('a[href]');
    if (!a || a.hasAttribute('download')) return null;
    if (a.target && a.target !== '_self') return null;
    // htmx handles its own links in place, without a page load.
    if (a.closest('[hx-boost="true"]') || a.hasAttribute('hx-get')) return null;
    var url;
    try { url = new URL(a.href, location.href); } catch (_) { return null; }
    if (url.origin !== location.origin) return null;
    if (url.protocol !== 'http:' && url.protocol !== 'https:') return null;
    // A jump within this page loads nothing, a bare "#" included (its hash reads "").
    var jump = url.hash || (a.getAttribute('href') || '').slice(-1) === '#';
    if (url.pathname === location.pathname && url.search === location.search && jump) {
      return null;
    }
    return a;
  }

  document.addEventListener('click', function (event) {
    var a = pageLink(event);
    if (!a) return;
    // After every other click handler, so one that keeps the page here wins.
    setTimeout(function () {
      if (event.defaultPrevented) return;
      clear();
      link = a;
      a.classList.add('nav-pending-link');
      document.documentElement.classList.add('nav-pending');
      timer = setTimeout(clear, CLEAR_AFTER_MS);
    }, 0);
  });
  window.addEventListener('pageshow', clear);
})();
