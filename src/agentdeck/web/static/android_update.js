// "New app version" in the Android app (#6184). The app's user agent carries its
// version code; the deck knows the newest build's. The page does the asking, not the
// app, so an app installed before this hears of a new version too.
(function () {
  'use strict';

  var app = / AgentDeckApp\b(?:\/(\d+))?/.exec(navigator.userAgent);
  var box = document.getElementById('android-update');
  // A chat shown in a frame leaves it to the page around it.
  if (!app || !box || window.top !== window) return;

  var CHECK_GAP_MS = 10 * 60 * 1000;
  var LATER_KEY = 'agentdeck:android-update-later';
  var installed = Number(app[1] || 0);
  var newest = 0;
  var askedAt = 0;

  function hiddenFor() {
    try { return Number(localStorage.getItem(LATER_KEY) || 0); } catch (_) { return 0; }
  }

  // A build finishes minutes after the deploy that reloaded this page, so asking
  // only on load would miss it: also ask when someone comes back to the app.
  function check() {
    if (document.visibilityState !== 'visible') return;
    if (askedAt && Date.now() - askedAt < CHECK_GAP_MS) return;
    askedAt = Date.now();
    fetch('/android/latest').then(function (answer) {
      if (!answer.ok) throw new Error('HTTP ' + answer.status);
      return answer.json();
    }).then(function (build) {
      newest = build.version_code;
      // An app that tells no version is older only than a build that tells one.
      var older = installed ? newest > installed : build.tells_version;
      box.hidden = !older || hiddenFor() >= newest;
    }).catch(function () { askedAt = 0; /* asked again on the next return */ });
  }

  box.querySelector('[data-android-update-later]').addEventListener('click', function () {
    box.hidden = true;
    try { localStorage.setItem(LATER_KEY, String(newest)); } catch (_) {}
  });
  document.addEventListener('visibilitychange', check);
  check();
})();
