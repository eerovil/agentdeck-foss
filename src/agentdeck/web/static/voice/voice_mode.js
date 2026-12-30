// The voice's handshake with the Android app (#6440). The app looks on the console for these
// lines from a script named `voice_mode.js`, and loads the page anew when an answer of its is
// not acknowledged in two seconds. So the name stays until every installed app knows another.
// It loads after voice.js, which has obeyed the answer by the time it is acknowledged here.
(function () {
  'use strict';
  if (!/ AgentDeckApp\b/.test(navigator.userAgent)) return;
  var on = false;
  document.addEventListener('agentdeck-app-background-voice', function (event) {
    console.log('agentdeck-app-ack:' + event.detail.seq);
  });
  // The app takes the headset's button only while the page wants it.
  document.addEventListener('agentdeck:voice-state', function (event) {
    if (on === (event.detail.mode !== 'off')) return;
    on = !on;
    console.log('agentdeck-app-presses:' + (on ? 1 : 0));
  });
  console.log('agentdeck-app-voice-ready');
})();
