// Every composer menu that opens over the transcript shares this dismissal, so two are never
// open at once and a tap elsewhere, or Escape, closes them. The chat box's own script
// (`chat/`) sends the quick phrases (#734).
//
// Everything is delegated off `document`, so a chat opened in-page through
// session_navigation.js needs no re-init hook.
(function () {
  'use strict';

  function closeAll(except) {
    document.querySelectorAll('[data-composer-menu][open]').forEach(function (menu) {
      if (menu !== except) menu.removeAttribute('open');
    });
  }

  document.addEventListener('click', function (event) {
    // A tap on the summary of a second menu too: <details> would otherwise leave both open.
    closeAll(event.target.closest && event.target.closest('[data-composer-menu]'));
  });

  document.addEventListener('keydown', function (event) {
    if (event.key === 'Escape') closeAll();
  });
})();
