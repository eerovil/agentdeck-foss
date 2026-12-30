"""A stand-in for the model behind a trial copy's agents (``trial_copy.py --core``, #6692).

The real Claude and Codex programs run, but their questions come here and never leave the
computer. It answers at once with the words it was given; "work 20" in a message makes it answer
after 20 seconds. "ask pick" makes it ask two questions with choices, "ask later" the same but
without waiting for the answer (Claude only), and "ask password" one whose answer is private (Codex
only); then it answers with what the program told it (#6738).
"""

from __future__ import annotations

import json
import re
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LONGEST_S = 600


def _question(id: str, header: str, words: str, *labels: str, **also) -> dict:
    options = [{"label": label, "description": f"Take {label.lower()}"} for label in labels]
    return {"id": id, "header": header, "question": words, "options": options} | also


PICK = [
    _question("colour", "Colour", "Which colour should the button have?", "Red", "Green"),
    _question("sizes", "Sizes", "Which sizes are needed?", "Small", "Large", multiSelect=True),
]
# Codex refuses a question without choices.
PASSWORD_WORDS = "What is the test password? Type it."
PASSWORD = [_question("password", "Password", PASSWORD_WORDS, "Skip it", isSecret=True)]


def asks(said: list[str], codex: bool) -> list[dict]:
    """The questions these words tell it to ask."""
    if any(re.search(r"\bask (pick|later)\b", words) for words in said):
        return PICK
    return PASSWORD if codex and any("ask password" in words for words in said) else []


def last_words(request: dict) -> list[str]:
    """What the person wrote since the last answer, without what the program adds itself."""
    said: list[str] = []
    for message in request.get("messages") or request.get("input", []):  # Claude's, or Codex's
        if message.get("role") == "assistant" or message.get("type") == "function_call":
            said = []
        if message.get("type") == "function_call_output":
            said.append(f"(answer) {message['output']}")
        if message.get("role") != "user":  # what the program tells the model itself is "system"
            continue
        content = message["content"]
        blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content
        said += [block["text"] for block in blocks if block.get("type") in ("text", "input_text")]
        said += [f"(answer) {b.get('content')}" for b in blocks if b.get("type") == "tool_result"]
    own = re.compile(
        r"<(system-reminder|environment_context|user_instructions)>.*?(</\1>|$)", re.DOTALL
    )
    return [words for text in said if (words := own.sub("", text).strip())]


def answer(said: list[str]) -> str:
    return "This is the stand-in model. I read:\n\n" + "\n".join(f"- {words}" for words in said)


def seconds(said: list[str]) -> int:
    asked = [int(found) for words in said for found in re.findall(r"\bwork (\d{1,4})\b", words)]
    return min(max(asked, default=0), LONGEST_S)


class Model(BaseHTTPRequestHandler):
    def log_message(self, *args) -> None:
        pass

    def do_HEAD(self) -> None:
        self._reply("text/plain", b"")

    do_GET = do_HEAD

    def _reply(self, kind: str, body: bytes) -> None:
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _event(self, name: str, **data) -> None:
        self.wfile.write(f"event: {name}\ndata: {json.dumps({'type': name} | data)}\n\n".encode())
        self.wfile.flush()

    def _think(self, how_long: int, sign: str, **data) -> None:
        until = time.monotonic() + how_long
        while (left := until - time.monotonic()) > 0:
            self._event(sign, **data)
            time.sleep(min(left, 2))

    def _codex(self, text: str, how_long: int, questions: list[dict]) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        response = {"id": f"resp_{time.time_ns()}"}
        self._event("response.created", response=response)
        self._think(how_long, "response.in_progress", response=response)
        said = {"type": "output_text", "text": text, "annotations": []}
        item = {"type": "message", "id": "msg_1", "role": "assistant", "content": [said]}
        if questions:
            asked = json.dumps({"questions": questions})
            item = {"type": "function_call", "call_id": f"call_{time.time_ns()}"}
            item |= {"name": "request_user_input", "arguments": asked}
        self._event("response.output_item.done", output_index=0, item=item)
        used = {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2}
        self._event("response.completed", response=response | {"usage": used})

    def do_POST(self) -> None:
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if "count_tokens" in self.path:
            return self._reply("application/json", b'{"input_tokens": 1}')
        said = last_words(request)
        text = answer(said)
        questions = asks(said, self.path.endswith("/responses"))
        if self.path.endswith("/responses"):
            return self._codex(text, seconds(said), questions)
        message = {
            "id": f"msg_{time.time_ns()}",
            "type": "message",
            "role": "assistant",
            "model": request["model"],
            "content": [],
            "stop_reason": None,
            "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }
        if not request.get("stream"):
            message |= {"content": [{"type": "text", "text": text}], "stop_reason": "end_turn"}
            return self._reply("application/json", json.dumps(message).encode())
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        self._event("message_start", message=message)
        self._think(seconds(said), "ping")
        block, delta = {"type": "text", "text": ""}, {"type": "text_delta", "text": text}
        if questions:
            block = {"type": "tool_use", "id": f"toolu_{time.time_ns()}", "input": {}}
            block |= {"name": "AskUserQuestion"}
            asked = [{k: v for k, v in q.items() if k != "id"} for q in questions]
            given: dict = {"questions": asked}
            if any("ask later" in words for words in said):
                given["metadata"] = {"source": "keep-working"}
            delta = {"type": "input_json_delta", "partial_json": json.dumps(given)}
        self._event("content_block_start", index=0, content_block=block)
        self._event("content_block_delta", index=0, delta=delta)
        self._event("content_block_stop", index=0)
        ended = {"stop_reason": "tool_use" if questions else "end_turn", "stop_sequence": None}
        self._event("message_delta", delta=ended, usage={"output_tokens": 1})
        self._event("message_stop")


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), Model).serve_forever()
