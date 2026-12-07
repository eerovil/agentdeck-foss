"""Web Push (PWA notifications, issue #7).

Sends browser push notifications via VAPID. The keypair is generated once and
persisted in the control store (never in config); the public *application server
key* is handed to the client so its ``PushManager`` subscription is bound to this
server. Subscriptions the push service reports as gone (404/410) are pruned on
send.

This module owns only the backend foundation (issue #11): key management, the
subscription store, and the send path. The service worker + opt-in UI (#12) build
on top; what is sent is the top bar's new Needs you list (``work_view``, #3348).
"""

from __future__ import annotations

import base64
import json
import logging

from cryptography.hazmat.primitives import serialization
from py_vapid import Vapid
from pywebpush import WebPushException, webpush

from .config import PushConfig
from .push_app import AppRelay, note_tag

log = logging.getLogger(__name__)
# A push service that takes the connection and stalls must not hold the needs-you
# sends, which run one at a time, forever (#4900).
PUSH_TIMEOUT_SECONDS = 15


class PushService:
    def __init__(self, config: PushConfig, store) -> None:
        self.config = config
        self.store = store
        self._vapid: Vapid | None = None  # signing key, passed to webpush as-is
        self._public_key: str | None = None  # base64url application server key
        # The Android app's notifications (#4900); it stands in for Android browsers.
        self.app = AppRelay()

    @property
    def enabled(self) -> bool:
        """Configured on *and* a usable keypair is loaded."""
        return bool(self.config.enabled and self._public_key and self._vapid)

    @property
    def public_key(self) -> str | None:
        return self._public_key

    def start(self) -> None:
        """Load the VAPID keypair, generating + persisting one on first run.
        Idempotent and a no-op when push is disabled."""
        if not self.config.enabled:
            return
        try:
            self.app.seed(set(self.store.load_needs_you_showing()))
        except Exception as exc:  # noqa: BLE001 -- an unreadable set: nothing to clear yet
            log.warning("reading the showing notifications failed: %s", exc)
        keys = self.store.load_vapid_keys()
        if keys is None:
            keys = self._generate_keys()
            if keys is not None:
                self.store.save_vapid_keys(*keys)
        if keys is None:
            return
        public_key, private_pem = keys
        # pywebpush's `vapid_private_key=<PEM string>` path routes through
        # Vapid.from_string, which expects a *raw* key, not a PEM — it fails with
        # "could not deserialize key data". Passing a Vapid instance is the
        # supported path, so build it once here.
        try:
            self._vapid = Vapid.from_pem(private_pem.encode())
            self._public_key = public_key
        except Exception as exc:  # noqa: BLE001 -- a bad stored key disables push, never crashes
            log.warning("loading VAPID key failed: %s", exc)
            self._vapid = None

    @staticmethod
    def _generate_keys() -> tuple[str, str] | None:
        """Return (application_server_key_b64url, private_pem) or None on error."""
        try:
            vapid = Vapid()
            vapid.generate_keys()
            private_pem = vapid.private_pem().decode()
            raw = vapid.public_key.public_bytes(
                serialization.Encoding.X962,
                serialization.PublicFormat.UncompressedPoint,
            )
            public_key = base64.urlsafe_b64encode(raw).rstrip(b"=").decode()
            return public_key, private_pem
        except Exception as exc:  # noqa: BLE001 -- a crypto failure disables push, never crashes
            log.warning("VAPID key generation failed: %s", exc)
            return None

    def subscribe(self, subscription: object, platform: str | None = None) -> bool:
        """Persist a browser PushSubscription (as sent by ``PushManager``), with the
        platform its browser runs on (``android`` or ``other``, #4900)."""
        if not isinstance(subscription, dict):
            return False
        endpoint = subscription.get("endpoint")
        keys = subscription.get("keys")
        if not (isinstance(endpoint, str) and endpoint and isinstance(keys, dict)):
            return False
        p256dh, auth = keys.get("p256dh"), keys.get("auth")
        if not (isinstance(p256dh, str) and isinstance(auth, str)):
            return False
        self.store.add_push_subscription(endpoint, p256dh, auth, platform)
        return True

    def unsubscribe(self, endpoint: str) -> None:
        self.store.delete_push_subscription(endpoint)

    def has_subscriptions(self) -> bool:
        """A device would receive a push now: a browser subscription, or the Android app
        polling (#4900)."""
        return self.enabled and (self.app.listening() or bool(self.store.load_push_subscriptions()))

    def send_to_all(self, title: str, body: str = "", url: str = "/", tag: str = "") -> int:
        """Push one notification to every subscription; prune gone ones. Returns
        the number successfully delivered. A device shows one notification per ``tag``
        (else per ``url``): a newer one with the same tag replaces it.

        The Android app (#4900) stands in for Android browsers: while it polls, the note
        waits up to ``ACK_SECONDS`` for it, and an Android browser is pushed only when the
        app did not take it. Other browsers, and rows whose platform is not known yet, are
        pushed at once. Blocks the calling thread for that wait."""
        message = {"title": title, "body": body, "url": url}
        if tag:
            message["tag"] = tag
        if not self.enabled:
            return 0
        entry = self.app.add_note(message)
        android, others = self._split()
        known, unknown = self._split_unknown(others)
        payload = json.dumps(message)
        sent = self._send_many(known, payload)
        # A row with no platform yet may be an Android browser that tells the deck so
        # before this note's clear: its clear must still reach it.
        subject = self.config.subject or "mailto:agentdeck@localhost"
        reached = [
            sub.get("endpoint", "") for sub in unknown if self._send_one(sub, payload, subject)
        ]
        if reached:
            self.app.unknown_pushed(note_tag(message), reached)
        sent += len(reached)
        if self.app.wait_for_app(entry):
            return sent + 1
        delivered = self._send_many(android, payload)
        if delivered:
            self.app.android_pushed(note_tag(message))
        elif not sent:
            self.app.undelivered(entry)
        return sent + delivered

    def clear_all(self, tags: list[str]) -> int:
        """Close the notifications with these tags on every device (#3365). The service
        worker shows nothing for it, so it is sent only for notifications really sent:
        an Android browser hears only of tags it was pushed, since the app (#4900) showed
        the rest; the app hears of every clear."""
        if not tags or not self.enabled:
            return 0
        android_tags, by_endpoint = self.app.add_clear(list(tags))
        android, others = self._split()
        sent = self._send_many(others, json.dumps({"clear": list(tags)}))
        subject = self.config.subject or "mailto:agentdeck@localhost"
        for sub in android:
            # Every tag pushed to Android browsers, and those this one was pushed while
            # its platform was not known yet.
            own = by_endpoint.get(sub.get("endpoint", ""), [])
            told = [tag for tag in tags if tag in android_tags or tag in own]
            if told and self._send_one(sub, json.dumps({"clear": told}), subject):
                sent += 1
        return sent

    def _split(self) -> tuple[list[dict], list[dict]]:
        """Subscriptions on Android browsers, and the rest. A row with no platform yet
        (from before #4900) counts as the rest, so a desktop never misses a note; it learns
        its platform at its next page load or push."""
        platforms = self.store.load_push_platforms()
        android: list[dict] = []
        others: list[dict] = []
        for sub in self.store.load_push_subscriptions():
            if platforms.get(sub.get("endpoint")) == "android":
                android.append(sub)
            else:
                others.append(sub)
        return android, others

    def _split_unknown(self, subs: list[dict]) -> tuple[list[dict], list[dict]]:
        """Rows whose platform is known, and those with none yet (from before #4900)."""
        platforms = self.store.load_push_platforms()
        known = [sub for sub in subs if platforms.get(sub.get("endpoint")) is not None]
        unknown = [sub for sub in subs if platforms.get(sub.get("endpoint")) is None]
        return known, unknown

    def _send_many(self, subs: list[dict], payload: str) -> int:
        subject = self.config.subject or "mailto:agentdeck@localhost"
        return sum(1 for sub in subs if self._send_one(sub, payload, subject))

    def _send_one(self, sub: dict, payload: str, subject: str) -> bool:
        try:
            webpush(
                subscription_info=sub,
                data=payload,
                vapid_private_key=self._vapid,
                vapid_claims={"sub": subject},
                timeout=PUSH_TIMEOUT_SECONDS,
            )
            return True
        except WebPushException as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status in (404, 410):
                self.store.delete_push_subscription(sub.get("endpoint", ""))
                log.info("pruned expired push subscription (%s)", status)
            else:
                log.warning("web push failed (%s): %s", status, exc)
            return False
        except Exception as exc:  # noqa: BLE001 -- one bad endpoint must not stop the rest
            log.warning("web push error: %s", exc)
            return False
