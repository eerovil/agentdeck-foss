# AgentDeck for Android

The deck's own web UI in an Android WebView (#4860). It differs from the
installed web app (PWA) in two ways:

- A foreground service keeps the app alive while it is open, so reopening it
  shows the page as it was left, with no reload. A quiet notification says it is
  open; its **Close** button shuts the app down.
- Voice mode keeps listening and speaking with the screen off or the app in the
  background, but only while headphones are connected (below). The service holds
  one fixed set of Android foreground types while the app is open: playback, and
  the microphone when mic access is granted and the app's notification can be
  seen (then the notification says "Open · may use the microphone"). Android's
  own microphone indicator shows when the page really records. With the app's
  notifications turned off, the microphone stops in the background. The WebView
  freezes a page hidden for about five minutes, microphone or not, so while voice
  mode may go on hidden the page plays a 30 Hz tone too quiet to hear: on the
  Chromium 130 WebView measured, a page playing sound was not frozen (#4958).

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

## The download link on Settings

Settings shows **Download the Android app**, with its version and build date
(#4908). The deploy timer builds it by itself: on any tick where the commit the live
web runs has a newer `android/` change than the last APK, it starts
`scripts/android_autobuild.py build` in its own systemd unit
(`agentdeck-android-build`, at most one at a time, 30 minutes at most) and goes on
without waiting. The APK, signed with the same key, lands in
`~/.local/share/agentdeck/android-apk/`, and the link serves only the file that
folder's `latest.json` names. Tapping it on the phone downloads it, and Android
offers to install it over the old app.

It builds only on a host that already has the signing key, and only once the app's
address is set, once, by hand:

```sh
python3 scripts/android_autobuild.py set-url https://<your deck host>/
```

**The app says when it is old** (#6184). Its user agent carries its version code
(` AgentDeckApp/<code>`), and `android_update.js` asks the deck for the newest one
(`GET /android/latest`) when a page opens and when you come back to the app, at most
once in 10 minutes. With a newer build, **New app version · Update** shows at the foot
of the page (not in an open chat); it is the same download as on Settings. ✕ hides it until the next version.
An app from before this tells no code and counts as older than any build that does.

A test build by hand never changes that address, and a loopback address is
refused. A failed or unfinished build is tried again after 30 minutes, then after
2 hours, then not until the next `android/` change; Settings says when the newest
one failed, and `journalctl --user -u agentdeck-android-build` shows why.

The address given is the default. To change it, use **Change address** on the app's
notification, or on the screen shown when the deck can't be reached.

Links off the deck open in the phone's browser, only from a tap or a redirect of
the deck's own page. A frame inside the page (agent-written HTML) never opens
another app. A download from the deck's own address (a Download link, or a file
the WebView cannot show) opens in the phone's browser, which saves it to
Downloads (the deck has no login, so no cookies are needed); a download from
another address is dropped. Agent-written frames are sandboxed without
`allow-downloads`, so they cannot start one.

## Deck chat 🎙: straight into talking

One tap opens the deck chat with the voice conversation running (#4978, #5767):
long-press the app icon for **Deck chat 🎙** (drag it out to pin it to the home
screen), or add the **Deck chat 🎙** tile to Quick Settings (on a locked phone the
tile asks to unlock first). Either opens `/meta?voice=on`, which the deck sends on to
the deck chat with the flag. There `voice_mode.js` drops the flag from the address and
starts the conversation once the app has answered. It hears everything from then on,
a car's radio too. Nothing needs a tap: the app lets the page
play sound unasked and grants it the microphone once Android has. With the app already open, the deck chat
loads afresh, and Retry after a failed load (no network yet) opens it with voice on
too. Opening the app the normal way is unchanged, and so is reopening it from recents
after Android closed it. Limit: another app on the phone can open the same page with
the app's open-a-notification intent, as it could any deck page before; only the
owner's own apps are expected there.

## AirPods press: wake voice mode with a press

In the app, whenever voice mode is on, a press of the AirPods (play/pause, next or
previous track, whichever the AirPods are set to send) means "listen to me now, for
one message", in place of "Hey Jarvis" (#5003). While it
waits for the name it listens at once; while a reply is read it stops it and
listens; with 🎤 Off ("press to talk") it opens the microphone for that message
and closes it after. While it listens, a press sends what was said and keeps 🎤's
mode. Once a press was used, voice mode with 🎧 off rests for the next press
rather than ending; Off in 🎤's menu ends it. While the microphone is open the
earbuds are on a call link (SCO) and send no media key; their double press sends
"hang up" (AT+CHUP) instead, measured on the owner's phone. Android then closes the
call link and opens it again for the page within a second, so the app (Android 12+)
takes a drop of the call link that comes back within 2.5 s as a press too, when at
both ends the phone is in call mode and every Bluetooth media output (A2DP, BLE
headset) is earbuds, and call mode ending (the page closing its microphone) forgets
a drop. What Android answers at the drop itself is not enough to say no (#5276): the
mode can read normal for the length of a press, and the earbuds' media output can be
gone while their call link goes on, and each threw real presses away. So call mode
lasts until its end is announced, and with no Bluetooth media output left the last
one seen decides. That one is forgotten when voice mode starts again, or when the
call link comes up without having gone down within the last 2.5 s: another device may
hold it. The call-link (SCO) device itself is not checked: without the Bluetooth
permission Android gives the app no address for it. So a car on hands-free only,
beside earbuds playing media (accepted by the owner) or taking the call link within
2.5 s of their leaving, is not told apart. The page
takes such a press only while its own microphone is open, so another call's drop
never opens it. Not told apart either: another app's call on the earbuds, or a short
drop of the link on its own, while the deck's microphone is open (Android reports
this app's recording stopped on every drop, so that is no guide). A single press while
on the call link sends the phone nothing, on the AirPods or the AirPods Pro: in the
phone's Bluetooth log of 10 Dec the Pro's double presses and volume swipes are there,
and nothing for the single presses the owner tried (#5276). With the microphone open,
double press. In the voice conversation (#6103), whose microphone stays open also while
it rests, a press always opens the listening and never ends it; with 🎧 off altogether
the app is not asked for presses, so none starts it. Not yet these, accepted as they are on
#5003: "stop listening" after a press turns 🎤 on; "cancel" and "stop" keep
listening until silence; its own reading heard back keeps listening until silence;
a question box with several parts reads the next one with the microphone still
open.

Every press leaves a trace in the chat's voice log. The service numbers what it
sees (the media session going on or off and why, a key received, a key dropped
because media no longer plays to earbuds, a key no page took) with Android's audio
mode and media route at that moment, and keeps the newest 50. The page logs what it
did with each press under its number, with the app's records not yet logged.
"Send press log" in 🎤's menu collects them now, under the chat on screen, when no
press came. Each collection carries how things stand now, so
"no key came" reads apart from "nothing was collected". Logcat (`AgentDeckPress`)
has them all.

The page writes `agentdeck-app-presses:1` or `:0` on its console. The activity
keeps that flag for the current page load only (off on a new load, a dead renderer
and close) and gives it to the service again whenever it connects. The service
(`AirPodsPress.kt`) holds a media session that says it plays, only while the flag
is on and media plays to earbuds: a Bluetooth output named AirPods, Buds or Pods
(Android 13+: where media is routed now; before it, every connected headphone
output must be earbuds). A car or speaker beside them keeps its own play/pause.
Each press goes to the page once as `agentdeck-app-press`, never resent; the page
asks for the records with `agentdeck-app-press-log`. While the session is live, the
earbuds' next and previous track belong to it too, so they skip no track anywhere,
even when no page takes the press. Another
music app that starts playing takes the key until the page asks again.

## The newest screenshot

For ten minutes after you take a screenshot, the chat composer's 📋 button shows
with a blue ring ("Attach your screenshot"), and one tap adds that screenshot to
the message, as a copied image does; nothing is sent until you send. A screenshot
taken while the app is open counts at once: the app watches the phone's photos
while it is on screen (#4896). Once attached, or after the ten minutes, 📋 goes
back to reading the clipboard. Each screenshot is attached by 📋 once; a reload
does not bring it back. The app asks for read access to photos once, at its first
start after this was added; turned down, it is not asked again, and Android's app
settings can still allow it. Screenshots are found by their album, `Screenshots`.
On Android 14 with access to only some photos, new screenshots are not seen.

## The page and the app

`composer_speech.js` and `voice_mode.js` run as in a browser, with two exceptions:
the headphone answer below, and the newest screenshot, which the app hands the
page as the DOM event `agentdeck-app-screenshot` (`{id, name, type, data, seconds}`,
the file in base64). `base.html` keeps it for 📋, which adds it to its composer's
attach field (`input[type=file][name=images]`) the way a paste adds one, and
remembers in `localStorage` the newest one it attached. The WebView is never
paused, so their timers, microphone and playback go on with the screen off.

**Headphones only in the background.** The app adds ` AgentDeckApp/<code>` to the
WebView's user agent and tells the page whether voice may go on: yes while the app
is in front, and in the background (Home, a locked screen) only while Android lists
headphones among its outputs: wired, USB, Bluetooth (a car or speaker counts too),
hearing aids. It sends that as the DOM event `agentdeck-app-background-voice`,
`{allowed, seq}`, on every move to or from the background, every headphone change
and every page load. `voice_mode.js` acknowledges each one on its console
(`agentdeck-app-ack:<seq>`), which the app reads; there is no bridge object.

- A `false` pauses voice mode ("Paused · no headphones in background") and closes
  the microphone. A `true`, headphones back, resumes it by itself as a tap would:
  it reads the reply it missed and listens again if 🎤 was on.
- With a `true`, the WebView stopping the page in the background ("freeze") or the
  browser refusing to listen or read hidden is no pause (#4904): voice mode says
  "Background stopped voice · starting again" and goes on by itself, reading again
  a reply it cut off, at once after a freeze and 2 s after the others, the wait
  doubling up to 30 s while stops follow each other with no listener between that
  ran its time. It never pauses for a tap; headphones going meanwhile close its
  microphone, and their return starts it again. The page logs `agentdeck-voice-frozen` and
  `agentdeck-voice-retry:<what>:<n>` on its console, so the app's logcat shows them.
- A new page carries voice mode on only after the app's first answer.
- A `false` with no acknowledgement in 2 s is sent again, three times; then the
  app drops the page, which frees the microphone, and loads a new one. A second
  time within a minute shows the error screen instead.
- A `true` with no acknowledgement is sent again three times 2 s apart, then every
  30 s, until the page acknowledges it or a newer answer replaces it.
- Close on the notification, and swiping the app away, still shut everything down.

## The deck's notifications

While the app is open, it shows the deck's notifications itself (#4900): a chat
that needs you, a Work that finished, the same ones the installed web app gets.
The page's WebView has no web push, so the keep-alive service asks the deck for
them, `GET /push/app/poll`, which the deck holds until there is one or 50 s pass.
They show on the **Needs you** channel; tapping one opens its chat. None shows
while the app is on screen, and opening or reading the Work on any device takes
it off the phone.

- **No repeats with the installed web app.** Asking for what comes after a
  notification tells the deck the app has it. While the app asks, the deck waits
  up to 20 s for that before it web-pushes an Android browser, so a phone with
  both shows each one once. Other browsers (a desktop) get theirs at once.
- The app asks only while Android lets it show a notification. With the app's
  notifications, or its Needs you channel, turned off, it asks nothing and the
  web app gets every one; one that arrives just after they were turned off is
  left unacknowledged, so the web app gets that too.
- An app that does not acknowledge a notification in 20 s (killed, or offline)
  counts as gone until it asks again, so the ones after it are not held.
- **Close** or swiping the app away takes its notifications off the tray; from
  then on the web app, if installed, gets them.
- Each answer names the notifications the deck still has open, and the app
  cancels the rest, so one cleared while it was closed goes too.
- Changing the address drops the old deck's notifications and asks the new one.

Limits: "Android" is every Android browser, not this phone: with the app open on
one phone, the web app on a second Android phone gets nothing. A desktop browser
subscribed before this change gets every notification; an Android one from
before then may show the first one twice, until it has told the deck it runs on
Android (it does at its next page load or push). A notification the app shows
whose next request is held up past 20 s may show in the web app too.
