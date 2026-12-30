"""A stand-in for the program that keeps the owner's messages (#6471), with made-up people.

It answers the same reads over a private socket file as the real one. Tests use it in-process;
``python tests/message_program.py <socket> <owner> <issue address>`` runs it for a demo.
"""

from __future__ import annotations

import json
import re
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from socketserver import ThreadingMixIn, UnixStreamServer
from urllib.parse import parse_qs, urlencode, urlsplit

PRIVATE = "Personal Gmail"
MAIL_TO = "gmail-me/to:"  # and an address: a new email, not sent yet


class MessageProgram:
    """Conversations in memory. ``say`` adds a message, ``expire`` drops a place."""

    def __init__(self, socket: Path, owner: str = "owner@example.com") -> None:
        self.socket, self.owner, self.file = socket, owner, "made-up"
        self.places: dict[str, dict] = {}
        self.messages: list[dict] = []
        self.states = {"Google Chat": "ok", "Slack": "ok", "Gmail": "ok"}
        self.asked: list[str] = []
        self.replies: dict[str, dict] = {}  # what was given to send, by id: nothing leaves here
        self.given: list[dict] = []
        self.pressed: list[tuple[str, dict]] = []  # the owner's other presses
        self.lost = ""  # "before" or "after" saving: the answer to a send never comes
        self.seen: dict[str, str] = {}  # up to when, by place
        self.chosen: dict[str, list[str] | None] = {}  # clients, by conversation
        self.pictures: dict[str, list[bytes]] = {}  # by message
        self.faces: dict[str, bytes] = {}  # by person
        self.old = False  # a program from before #6532
        self.known: dict[str, str] = {}  # whom a new email can go to: name by address
        self._server: UnixStreamServer | None = None

    def place(
        self, id: str, title: str, service: str = "Google Chat", kind: str = "SPACE", **extra
    ) -> str:
        parent = "/".join(id.split("/")[:2])
        self.places[id] = {
            "id": id,
            "conversation": parent,
            "service": service,
            "title": title,
            "kind": kind,
            "link": f"https://chat.example/{parent}",
            "open": f"https://inbox.example/#open={parent}&thread={id}&exact=1",
            "client": "example",
            "personal": service == PRIVATE,
            **extra,
        }
        return id

    def say(self, place: str, sender: str, text: str, *, ago: float = 0, **extra) -> None:
        created = (datetime.now(UTC) - timedelta(minutes=ago)).isoformat()
        self.messages.append(
            {
                "id": f"m{len(self.messages) + 1}",
                "sender": sender,
                "mine": sender == "me",
                "bot": False,
                "created": created,
                "edited": False,
                "more": False,
                "text": text,
                "place": place,
                **extra,
            }
        )

    def expire(self, place: str) -> None:
        del self.places[place]

    def answer(self, target: str) -> dict | None:
        self.asked.append(target)
        url = urlsplit(target)
        asked = parse_qs(url.query)
        personal = asked.get("personal") == [self.owner]
        there = {id for id, one in self.places.items() if personal or not one["personal"]}
        head = {
            "owner": self.owner,
            "services": [
                {"name": name, "state": state, "lastGood": None}
                for name, state in self.states.items()
                if name != PRIVATE or personal
            ],
        }
        if url.path == "/v1/sent":
            reply = self.replies.get(asked["id"][0], {})
            if self._hidden(reply, personal):
                reply = {}
            state, place = reply.get("state"), reply.get("place")
            return {**head, "state": state, "reason": reply.get("reason"), "place": place}
        if url.path == "/v1/places":
            ids, words = asked.get("id"), " ".join(asked.get("words", [])).lower().split()
            found = [
                self._about(one) for one in self.places if one in there and (not ids or one in ids)
            ]
            found += [self._about(one) for one in ids or [] if self._empty(one)]
            before, most = asked.get("before", [""])[0], int(asked.get("most", ["30"])[0])
            if not ids:
                found = [
                    p
                    for p in found
                    if all(w in self._text(p["id"]) for w in words)
                    and not (before and p["last"]["created"] > before)
                    and not ("people" in asked and all(m["bot"] for m in self._in(p["id"])))
                ]
            found.sort(key=lambda p: p["last"]["created"], reverse=True)
            return {**head, "places": found if ids else found[:most]}
        if url.path == "/v1/chats":
            words = " ".join(asked.get("words", [])).lower().split()
            all_ = {id: self.places[id] for id in there} | self._spaces()
            chats = [
                {**all_[id], "id": id, "active": ""}
                for id in all_
                if "/threads/" not in id and all_[id]["kind"] != "MAIL"
            ]
            q = " ".join(words)
            people = [a for a, n in self.known.items() if q and q in f"{n} {a}".lower()]
            if re.fullmatch(r"[^\s@,/]+@[^\s@,/]+\.[a-z]{2,}", q) and q not in people:
                people.insert(0, q)
            return {
                **head,
                "people": [
                    {"id": MAIL_TO + a, "address": a, "title": self.known.get(a, a)} for a in people
                ],
                "chats": [c for c in chats if all(w in c["title"].lower() for w in words)],
            }
        if url.path == "/v1/messages":
            place = asked["place"][0]
            known = place in there or self._empty(place)
            return {
                **head,
                **({} if self.old else {"known": ["example", "other"]}),
                "place": self._about(place) if known else None,
                "older": False,
                "messages": [
                    m if self.old else {**m, "face": self._face(m)}
                    for m in (self._in(place) if known else [])
                ],
            }
        if url.path == "/v1/new":
            since = int(asked["since"][0]) if asked.get("file") == [self.file] else 0
            until = time.monotonic() + float(asked.get("wait", ["0"])[0])
            while len(self.messages) <= since and time.monotonic() < until:
                time.sleep(0.05)
            return {
                "file": self.file,
                "next": len(self.messages),
                "messages": [
                    {
                        **m,
                        "service": self.places[m["place"]]["service"],
                        "link": self.places[m["place"]]["link"],
                    }
                    for m in self.messages[since:]
                    if not self.places[m["place"]]["personal"]
                ],
            }
        return None

    def send(self, body: dict) -> tuple[int, dict] | None:
        """As the real one: once for each id, and only when nothing newer came."""
        self.given.append(body)
        if self.lost == "before":
            return None
        if body["id"] not in self.replies:
            if body["place"] not in self.places and not self._empty(body["place"]):
                return 400, {"error": "No such conversation"}
            if MAIL_TO in body["place"] and not body["text"].startswith("Subject: "):
                return 400, {"error": 'Start with a line "Subject: " and the subject'}
            if self._about(body["place"])["last"]["id"] != body["seen"]:
                return 409, {"error": "The conversation changed. Read it again first"}
            self.replies[body["id"]] = {**body, "state": "sending", "reason": None}
        return None if self.lost else (200, self._sent(body))

    def press(self, path: str, body: dict) -> tuple[int, dict] | None:
        """The owner's other presses (#6532), with the checks of the real one."""
        about = self.places.get(body.get("place") or "")
        if about and about["personal"] and body.get("personal") != self.owner:
            return 400, {"error": "No such conversation"}
        if path == "/v1/send":
            return self.send(body)
        self.pressed.append((path, body))
        if self.old:
            return 405, {"error": "Reading only"}
        if path == "/v1/pictures/saved":  # made up: the real one saves files
            n = len(self.pictures.get(body["message"], []))
            missing = "" if n else "Its pictures could NOT be fetched now."
            files = [f"/run/{body['message']}-{i}.png" for i in range(n)]
            return 200, {"files": files, "missing": missing}
        if path == "/v1/seen":
            if about is None:
                return 400, {"error": "No such message"}
            new = self._unread(body["place"])
            self.seen[body["place"]] = next(
                m["created"] for m in self.messages if m["id"] == body["message"]
            )
            return 200, {"owner": self.owner, "unread": bool(new)}
        if path == "/v1/again":
            reply = self.replies.get(body["id"])
            if reply is None or self._hidden(reply, body.get("personal") == self.owner):
                return 404, {"error": "That message is not here to try again"}
            if reply["state"] in ("refused", "unsure"):
                reply |= {"state": "sending", "reason": None}
            return None if self.lost else (200, self._sent(body))
        if path == "/v1/client":
            client, id = body["client"], body["conversation"]
            picked = [client] if isinstance(client, str) and client else client or []
            if not id or not set(picked) <= {"example", "other"}:
                return 400, {"error": "No such client or conversation"}
            self.chosen[id] = None if client is None else picked
            return 200, {"owner": self.owner}
        return 404, {}

    def _hidden(self, reply: dict, personal: bool) -> bool:
        """A reply to private mail is known only to its owner."""
        return self.places.get(reply.get("place"), {}).get("personal", False) and not personal

    def _sent(self, body: dict) -> dict:
        asked = {"id": body["id"], "personal": body.get("personal", "")}
        return self.answer(f"/v1/sent?{urlencode(asked)}")

    def _face(self, message: dict) -> str | None:
        """The message to ask the photo of its writer by: a person in a chat."""
        mail = self.places[message["place"]]["kind"] == "MAIL"
        return None if mail or message["mine"] or message["bot"] else message["id"]

    def _unread(self, place: str) -> int:
        seen = self.seen.get(place, "")
        return sum(not m["mine"] and m["created"] > seen for m in self._in(place))

    def arrive(self, id: str) -> None:
        """The service took the message, and it shows in the conversation."""
        reply = self.replies[id]
        if MAIL_TO in reply["place"]:
            subject, _, reply["text"] = reply["text"].partition("\n\n")
            to = [reply["place"].removeprefix(MAIL_TO)]
            title = subject.removeprefix("Subject: ")
            reply["place"] = self.place(f"gmail-me/{id}", title, "Gmail", "MAIL", to=to, cc=[])
        elif reply["place"] in self._spaces():  # a new topic is a thread of its own now
            about = self._about(reply["place"])
            reply["place"] = self.place(f"{reply['place']}/threads/{id}", about["title"])
        reply["state"] = "sent"
        self.say(self.replies[id]["place"], "me", self.replies[id]["text"])

    def _in(self, place: str) -> list[dict]:
        return sorted((m for m in self.messages if m["place"] == place), key=lambda m: m["created"])

    def _text(self, place: str) -> str:
        said = " ".join(f"{m['sender']} {m['text']}" for m in self._in(place))
        return f"{self.places[place]['title']} {said}".lower()

    def _spaces(self) -> dict[str, dict]:
        """The spaces themselves, each with what its threads say of it."""
        of = {place.split("/threads/")[0]: about for place, about in self.places.items()}
        return {space: about for space, about in of.items() if space not in self.places}

    def _empty(self, place: str) -> bool:
        """Where only a new topic or a new email can go."""
        return place in self._spaces() or place.startswith(MAIL_TO)

    def _about(self, place: str) -> dict:
        if self._empty(place):
            new = {"id": "new-topic", "created": datetime.now(UTC).isoformat(), "mine": True}
            new |= {"sender": "", "text": "", "bot": False, "more": False}
            about = self._spaces().get(place)
            if about is None:
                to = place.removeprefix(MAIL_TO)
                link = "https://mail.example/sent"
                about = {"conversation": place, "service": "Gmail", "title": to, "kind": "MAIL"}
                about |= {"link": link, "open": "https://inbox.example/", "client": "example"}
                about |= {"address": to, "to": [to], "cc": []}
            return {**about, "id": place, "count": 0, "first": new, "last": new}
        said, about = self._in(place), dict(self.places[place])
        if (picked := self.chosen.get(about["conversation"])) is not None:
            about |= {"clients": picked, "client": picked[0] if len(picked) == 1 else None}
        elif not about["personal"]:
            about.setdefault("clients", [about["client"]] if about["client"] else [])
        if not self.old:
            about |= {"unread": self._unread(place), "chosen": picked is not None}
            about["face"] = next(filter(None, map(self._face, reversed(said))), None)
        return {**about, "count": len(said), "first": said[0], "last": said[-1]}

    def __enter__(self) -> MessageProgram:
        program = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                body = program.answer(self.path)
                data = json.dumps(body or {}).encode()
                self.send_response(200 if body else 404)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers["Content-Length"]))
                if self.path == "/v1/pictures" and not program.old:
                    return self.give(program.pictures.get(json.loads(body)["message"]))
                if self.path == "/v1/face" and not program.old:
                    id = json.loads(body)["message"]
                    who = next((m["sender"] for m in program.messages if m["id"] == id), "")
                    return self.photo(program.faces.get(who))
                found = program.press(self.path.rstrip("?"), json.loads(body))
                if found is None:
                    return  # hangs up without an answer
                data = json.dumps(found[1]).encode()
                self.send_response(found[0])
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def photo(self, one: bytes | None) -> None:
                self.send_response(200 if one else 404)
                self.send_header("Content-Type", "image/png" if one else "application/json")
                self.end_headers()
                self.wfile.write(one or b"{}")

            def give(self, pictures: list[bytes] | None) -> None:
                part = b"--cut\r\nContent-Disposition: form-data; name="
                parts = [
                    part + b'"picture"; filename="a.png"\r\nContent-Type: image/png\r\n\r\n' + one
                    for one in pictures or []
                ]
                parts.append(part + b'"complete"\r\n\r\nyes')
                data = b"\r\n".join([*parts, b"--cut--\r\n"])
                self.send_response(200 if pictures else 404)
                self.send_header("Content-Type", "multipart/form-data; boundary=cut")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def address_string(self) -> str:
                return "socket"

            def log_message(self, *args) -> None:
                pass

        class Server(ThreadingMixIn, UnixStreamServer):
            daemon_threads = True

        self.socket.unlink(missing_ok=True)
        self._server = Server(str(self.socket), Handler)
        threading.Thread(
            target=self._server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        ).start()
        return self

    def __exit__(self, *exc) -> None:
        self._server.shutdown()
        self._server.server_close()
        self.socket.unlink(missing_ok=True)


def made_up(program: MessageProgram, issue: str) -> MessageProgram:
    """A shop's team talking about one Work. ``issue`` is its web address."""
    late = program.place("spaces/shop/threads/late", "Shop team")
    program.say(
        late,
        "Maija Example",
        "Two customers say the order confirmation came three hours late. Can someone look?",
        ago=1500,
    )
    program.say(late, "me", f"Thanks, I opened {issue} for it.", ago=1490)
    program.say(
        late,
        "Teppo Sample",
        "Same here with a gift card order this morning. The order "
        "itself was fine, only the email was late.",
        ago=95,
    )
    program.say(
        late,
        "Maija Example",
        "Is it enough that the email comes within ten minutes, or must it be instant?",
        ago=12,
        edited=True,
    )
    dm = program.place("dm-teppo", "Teppo Sample", "Slack", "DIRECT_MESSAGE")
    program.say(dm, "Teppo Sample", "Did you get the list of late orders?", ago=300)
    program.say(dm, "me", f"Yes, it is in {issue}", ago=290)
    program.say(dm, "Teppo Sample", "", ago=280, more=True)
    mail = program.place("mail/1", "Order emails: supplier's answer", "Gmail", "MAIL")
    program.say(
        mail,
        "Support Example",
        "Hello, our sending queue was slow on Monday between 9 "
        "and 12. It is fixed now.\n\nBest regards,\nSupport",
        ago=600,
    )
    program.known["sari@tents.example"] = "Sari Supplier"
    lunch = program.place("spaces/shop/threads/lunch", "Shop team")
    program.say(lunch, "Liisa Model", "Lunch at 11:30?", ago=60)
    return program


if __name__ == "__main__":
    with made_up(MessageProgram(Path(sys.argv[1]), sys.argv[2]), sys.argv[3]) as running:
        for line in sys.stdin:  # each line typed is a new message in the first conversation
            running.say("spaces/shop/threads/late", "Maija Example", line.strip())
        threading.Event().wait()
