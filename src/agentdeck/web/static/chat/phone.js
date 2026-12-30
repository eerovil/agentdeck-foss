// A phone's Back on the chat page (#6735).
//
// The browser and the app skip a page that nobody has touched when Back is pressed, so a chat
// opened from a notification would close the app and not show the list beneath it. The app asks
// `agentDeckBack()` first; a browser with CloseWatcher gives the press to the page.
(function () {
  'use strict';

  var ns = window.AgentDeckChat = window.AgentDeckChat || {};
  var phone = window.matchMedia('(max-width: 999px)');

  function shown() {
    return document.querySelector('.session-detail.chat-page') &&
      !document.body.classList.contains('mobile-list-open');
  }

  function menu() { return document.querySelector('.chat-page [data-composer-menu][open]'); }

  function back() {
    if (!shown()) return false;
    var open = document.querySelector(':popover-open');
    if (open) { open.hidePopover(); return true; }
    if (menu()) { menu().open = false; return true; }
    if (!phone.matches || !((history.state && history.state.agentdeckDepth) > 0)) return false;
    history.back();
    return true;
  }
  // True: the page did something with it.
  window.agentDeckBack = back;

  // The press is the page's for as long as the chat is shown, also after a touch: the list
  // beneath may itself be one that nobody touched, and that one stays skipped.
  ns.watchBack = function (signal) {
    if (!window.CloseWatcher || !phone.matches) return;
    var watcher = null;
    // The browser gives Escape to the watcher too, but it closes what is open and never leaves
    // the chat (#6799). A popover or a form over the page takes the key itself.
    document.addEventListener('keydown', function (event) {
      if (event.key !== 'Escape' || !watcher || event.isComposing) return;
      if (menu()) menu().open = false;
      if (!document.querySelector(':popover-open, dialog:modal')) event.preventDefault();
    }, {signal: signal, capture: true});
    function drop() { if (watcher) watcher.destroy(); watcher = null; }
    function watch() {
      if (!shown()) { drop(); return; }
      if (watcher || !((history.state && history.state.agentdeckDepth) > 0)) return;
      watcher = new CloseWatcher();
      watcher.onclose = function () { watcher = null; if (!back()) history.back(); setTimeout(watch, 0); };
    }
    watch();
    document.addEventListener('pointerup', watch, {signal: signal});
    // After the layers have moved.
    window.addEventListener('popstate', function () { setTimeout(watch, 0); }, {signal: signal});
    signal.addEventListener('abort', drop);
  };
})();
