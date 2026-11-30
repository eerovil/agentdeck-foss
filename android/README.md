# AgentDeck for Android

The deck's own web UI in an Android WebView (#4860). It differs from the
installed web app (PWA) in two ways:

- A foreground service keeps the app alive while it is open, so reopening it
  shows the page as it was left, with no reload. A quiet notification says it is
  open; its **Close** button shuts the app down.
- Voice mode keeps listening and speaking with the screen off. The service holds
  one fixed set of Android foreground types while the app is open: playback, and
  the microphone when mic access is granted and the app's notification can be
  seen (then the notification says "Open · may use the microphone"). Android's
  own microphone indicator shows when the page really records. With the app's
  notifications turned off, the microphone stops in the background.

All the deck's behaviour stays in the web page: a web deploy shows up in the app
at its next page load, and the app needs rebuilding only when files here change.

## Build and install

```sh
scripts/build-android.sh https://<your deck host>/ --install
```

The first run builds the podman image from `Containerfile` (a few GB) and makes
a signing key in `~/.local/share/agentdeck/android/`. Keep that key: Android
refuses an update signed with another one. `--install` runs `adb install -r` on
the phone plugged in over USB. Without it, copy
`app/build/outputs/apk/release/app-release.apk` to the phone some other way.

The address given is the default. To change it, use **Change address** on the app's
notification, or on the screen shown when the deck can't be reached.

Links off the deck open in the phone's browser, only from a tap or a redirect of
the deck's own page. A frame inside the page (agent-written HTML) never opens
another app. A download from the deck's own address (a Download link, or a file
the WebView cannot show) opens in the phone's browser, which saves it to
Downloads (the deck has no login, so no cookies are needed); a download from
another address is dropped. Agent-written frames are sandboxed without
`allow-downloads`, so they cannot start one.

## The page and the app

The page knows nothing of the app: there is no bridge, and `composer_speech.js` and
`voice_mode.js` run as in a browser. The WebView is never paused, so their timers,
microphone and playback go on with the screen off.
