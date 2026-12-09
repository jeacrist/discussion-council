"""A scripted, OpenAI-compatible model server for the test seam.

The stub replaces the external model server: it serves canned chat
completions per request index and records every request body so tests can
assert what the council was actually sent. It is deliberately dumb — the
script decides each response, and anything past the end of the script is an
empty ``stop`` turn so a runaway seat loop cannot hang a test.

Script format: a list of turns, one per request index, in arrival order.

For parallel seats, ``seat_scripts`` maps a seat name to its own script; a
request is routed to that seat when its system prompt's first line (the
specialist heading) contains the seat name. Each seat consumes its own
script in its own arrival order, and a request matching no configured seat
falls back to the arrival-indexed ``script``. ``arrival_times`` records
every request's ``time.monotonic()`` arrival, parallel to ``requests``.

- ``None`` or end-of-script: an empty assistant message, finish_reason
  ``stop`` (the default past the script).
- ``{"content": str, "reasoning_content": str | absent}``: a plain assistant
  turn; ``reasoning_content`` is included in the response so the council's
  handling of it can be observed.
- ``list`` of ``{"name": str, "arguments": dict | str}``: a tool-call turn.
  The response carries one native tool call per entry with a unique id, and
  ``arguments`` serialized as a JSON string exactly like a real endpoint —
  unless ``arguments`` is already a ``str``, which is sent verbatim so a
  test can script malformed JSON.
- ``{"tool_calls": [...], "reasoning_content": str | absent,
  "finish_reason": str | absent}``: a tool-call turn in dict form, so a
  tool-call turn can also carry reasoning (the first non-None
  ``reasoning_content`` is attached to the message) or an explicit
  ``finish_reason`` such as ``"length"``.
- ``{"http_error": int}``: the request is recorded, then answered with that
  HTTP status and a JSON error body instead of a completion.
- ``{"delay": float}`` (combined with any dict turn above): the stub sleeps
  that many seconds before answering, so tests can run past a deadline.
"""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class ModelStub:
    """Context-managed stub server. While active, ``base_url`` is the
    OpenAI-compatible endpoint (``http://127.0.0.1:<port>/v1``) and
    ``requests`` holds every parsed request body, in arrival order."""

    def __init__(self, script=None, seat_scripts=None):
        self.script = list(script) if script else []
        self.seat_scripts = {
            name: list(turns) for name, turns in (seat_scripts or {}).items()
        }
        self.requests = []
        # Parallel to ``requests``: the monotonic time each request arrived.
        self.arrival_times = []
        self._lock = threading.Lock()
        self._call_seq = 0
        self._seat_turns = {name: 0 for name in self.seat_scripts}
        self._server = None
        self._thread = None

    # -- public surface ----------------------------------------------------

    @property
    def base_url(self):
        host, port = self._server.server_address[:2]
        return "http://%s:%d/v1" % (host, port)

    def __enter__(self):
        handler = _make_handler(self)
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever, name="model-stub", daemon=True
        )
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=10)
        return False

    # -- internals ---------------------------------------------------------

    def _record_and_turn(self, body):
        """Record the request and return the turn scripted for it, atomically."""
        with self._lock:
            index = len(self.requests)
            self.requests.append(body)
            self.arrival_times.append(time.monotonic())
            seat = self._identify_seat(body)
            if seat is not None:
                position = self._seat_turns[seat]
                self._seat_turns[seat] += 1
                script = self.seat_scripts[seat]
            else:
                position = index
                script = self.script
        if position >= len(script):
            return None
        return script[position]

    def _identify_seat(self, body):
        """The configured seat whose system prompt this request carries.

        A seat is identified by its name appearing in the first line of the
        system prompt — the specialist file's heading (e.g. "# Security
        specialist"). Requests matching no configured seat return None and
        fall back to the arrival-indexed script.
        """
        messages = body.get("messages") if isinstance(body, dict) else None
        if not isinstance(messages, list):
            return None
        for message in messages:
            if not isinstance(message, dict) or message.get("role") != "system":
                continue
            content = message.get("content")
            if not isinstance(content, str) or not content.strip():
                continue
            heading = content.lstrip().splitlines()[0].lower()
            for seat in self.seat_scripts:
                if seat.lower() in heading:
                    return seat
            return None
        return None

    def _next_call_id(self):
        with self._lock:
            self._call_seq += 1
            return "call_%d" % (self._call_seq - 1)


def _make_handler(stub):
    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):  # noqa: N802 (http.server API)
            # Reachability preflight only; a GET is not a scripted turn and is
            # not recorded in stub.requests.
            if self.path.rstrip("/") in ("/v1/models", "/models"):
                payload = json.dumps(
                    {
                        "object": "list",
                        "data": [{"id": "stub-model", "object": "model"}],
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            self.send_error(404)

        def do_POST(self):  # noqa: N802 (http.server API)
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length)
            try:
                body = json.loads(raw)
            except ValueError:
                body = {"_unparsed": raw.decode("utf-8", "replace")}
            turn = stub._record_and_turn(body)
            if isinstance(turn, dict) and "delay" in turn:
                time.sleep(turn["delay"])
            if isinstance(turn, dict) and "http_error" in turn:
                code = turn["http_error"]
                payload = json.dumps(
                    {
                        "error": {
                            "message": "stub server error %d" % code,
                            "type": "server_error",
                            "code": code,
                        }
                    }
                ).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            response = _response_for(stub, turn, body.get("model"))
            payload = json.dumps(response).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, fmt, *args):
            pass  # keep test output clean

    return _Handler


def _tool_calls(stub, entries):
    def arguments(entry):
        raw = entry.get("arguments", {})
        # A str is sent verbatim, so a test can script malformed JSON.
        return raw if isinstance(raw, str) else json.dumps(raw)

    return [
        {
            "id": stub._next_call_id(),
            "type": "function",
            "function": {
                "name": entry["name"],
                "arguments": arguments(entry),
            },
        }
        for entry in entries
    ]


def _response_for(stub, turn, model):
    if turn is None:
        message = {"role": "assistant", "content": ""}
        finish = "stop"
    elif isinstance(turn, list):
        message = {"role": "assistant", "content": None, "tool_calls": _tool_calls(stub, turn)}
        finish = "tool_calls"
    elif isinstance(turn, dict) and "tool_calls" in turn:
        message = {
            "role": "assistant",
            "content": None,
            "tool_calls": _tool_calls(stub, turn["tool_calls"]),
        }
        finish = turn.get("finish_reason", "tool_calls")
    else:
        message = {"role": "assistant", "content": turn.get("content", "")}
        finish = turn.get("finish_reason", "stop")
    if isinstance(turn, dict) and "reasoning_content" in turn:
        message["reasoning_content"] = turn["reasoning_content"]
    return {
        "id": "chatcmpl-stub",
        "object": "chat.completion",
        "model": model or "stub-model",
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }