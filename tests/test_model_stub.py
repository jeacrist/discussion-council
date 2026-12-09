"""Contract tests for the scripted model stub shared by run tests.

The stub replaces the external model server at the agreed seam: it serves
canned OpenAI chat-completion responses per request index and records every
request body so tests can assert what the council was sent. With
``seat_scripts`` it also routes turns per seat (identified from the system
prompt) so parallel seats each get their own script, and it records every
request's arrival time so tests can observe seat overlap.
"""

import json

from model_stub import ModelStub


def _post(base_url, payload):
    """Minimal client: POST a JSON payload, return the parsed response."""
    import urllib.request

    request = urllib.request.Request(
        base_url + "/chat/completions",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        return json.loads(response.read())


def _payload():
    return {"model": "stub-model", "messages": [{"role": "user", "content": "hi"}]}


def test_stub_records_request_bodies_in_order():
    with ModelStub([]) as stub:
        _post(stub.base_url, {"model": "m", "messages": [{"role": "user", "content": "one"}]})
        _post(stub.base_url, {"model": "m", "messages": [{"role": "user", "content": "two"}]})

    assert [body["messages"][0]["content"] for body in stub.requests] == ["one", "two"]


def test_stub_serves_scripted_tool_call_then_content_then_default_stop():
    script = [
        [{"name": "report_finding", "arguments": {"severity": "low"}}],
        {"content": "done thinking", "reasoning_content": "internal"},
    ]
    with ModelStub(script) as stub:
        first = _post(stub.base_url, _payload())
        second = _post(stub.base_url, _payload())
        third = _post(stub.base_url, _payload())  # beyond the script

    message = first["choices"][0]["message"]
    assert first["choices"][0]["finish_reason"] == "tool_calls"
    assert message["content"] is None
    call = message["tool_calls"][0]
    assert call["type"] == "function"
    assert call["function"]["name"] == "report_finding"
    assert json.loads(call["function"]["arguments"]) == {"severity": "low"}

    assert second["choices"][0]["finish_reason"] == "stop"
    assert second["choices"][0]["message"]["content"] == "done thinking"
    assert second["choices"][0]["message"]["reasoning_content"] == "internal"

    assert third["choices"][0]["finish_reason"] == "stop"
    assert third["choices"][0]["message"]["content"] == ""


def test_tool_call_ids_are_unique_across_requests():
    script = [
        [{"name": "finish_analysis", "arguments": {}}],
        [{"name": "finish_analysis", "arguments": {}}],
    ]
    with ModelStub(script) as stub:
        first = _post(stub.base_url, _payload())
        second = _post(stub.base_url, _payload())

    ids = [
        first["choices"][0]["message"]["tool_calls"][0]["id"],
        second["choices"][0]["message"]["tool_calls"][0]["id"],
    ]
    assert len(set(ids)) == 2


def test_stub_tool_call_turn_can_carry_reasoning_and_finish_reason():
    script = [
        {
            "tool_calls": [{"name": "report_finding", "arguments": {"severity": "high"}}],
            "reasoning_content": "reasoning while calling a tool",
        },
        {"content": "truncated", "finish_reason": "length"},
    ]
    with ModelStub(script) as stub:
        first = _post(stub.base_url, _payload())
        second = _post(stub.base_url, _payload())

    message = first["choices"][0]["message"]
    assert first["choices"][0]["finish_reason"] == "tool_calls"
    assert message["reasoning_content"] == "reasoning while calling a tool"
    assert message["tool_calls"][0]["function"]["name"] == "report_finding"

    assert second["choices"][0]["finish_reason"] == "length"


def test_stub_response_shape_is_openai_compatible():
    with ModelStub([None]) as stub:
        response = _post(stub.base_url, _payload())

    assert response["object"] == "chat.completion"
    assert response["model"] == "stub-model"
    assert isinstance(response["id"], str) and response["id"]
    assert response["choices"][0]["index"] == 0
    assert response["choices"][0]["message"]["role"] == "assistant"


def _payload_for(seat_heading):
    """A request whose system prompt carries one seat's specialist heading."""
    return {
        "model": "stub-model",
        "messages": [
            {"role": "system", "content": seat_heading + "\n\nbrief body\n"},
            {"role": "user", "content": "Begin your review"},
        ],
    }


def test_stub_routes_scripted_turns_per_seat_by_system_prompt():
    """With seat_scripts, each seat consumes its own script in its own
    arrival order — parallel seats no longer share one arrival-indexed
    script."""
    seat_scripts = {
        "security": [{"content": "sec-1"}, {"content": "sec-2"}],
        "architecture": [{"content": "arch-1"}],
    }
    with ModelStub(None, seat_scripts=seat_scripts) as stub:
        first = _post(stub.base_url, _payload_for("# Security specialist"))
        second = _post(stub.base_url, _payload_for("# Architecture specialist"))
        third = _post(stub.base_url, _payload_for("# Security specialist"))
        fourth = _post(stub.base_url, _payload_for("# Security specialist"))

    assert first["choices"][0]["message"]["content"] == "sec-1"
    assert second["choices"][0]["message"]["content"] == "arch-1"
    assert third["choices"][0]["message"]["content"] == "sec-2"
    # A seat past the end of its own script gets the default empty stop.
    assert fourth["choices"][0]["message"]["content"] == ""
    assert fourth["choices"][0]["finish_reason"] == "stop"


def test_stub_without_a_seat_match_falls_back_to_the_index_script():
    """Requests whose system prompt matches no configured seat keep the
    existing arrival-index behavior."""
    with ModelStub(
        [{"content": "first"}, {"content": "second"}],
        seat_scripts={"security": [{"content": "sec"}]},
    ) as stub:
        matched = _post(stub.base_url, _payload_for("# Security specialist"))
        unmatched = _post(stub.base_url, _payload_for("# Other specialist"))

    assert matched["choices"][0]["message"]["content"] == "sec"
    # The unmatched request is at index 1 of the arrival-ordered script.
    assert unmatched["choices"][0]["message"]["content"] == "second"


def test_stub_records_arrival_times_alongside_requests():
    with ModelStub([]) as stub:
        _post(stub.base_url, _payload_for("# Security specialist"))
        _post(stub.base_url, _payload_for("# Architecture specialist"))

    assert len(stub.arrival_times) == len(stub.requests) == 2
    # Arrival order is monotonic: times line up with the request list.
    assert stub.arrival_times[0] <= stub.arrival_times[1]


def test_stub_server_stops_when_context_exits():
    import socket
    from urllib.parse import urlparse

    with ModelStub([]) as stub:
        port = urlparse(stub.base_url).port
        _post(stub.base_url, _payload())

    with socket.socket() as probe:
        probe.settimeout(2)
        try:
            probe.connect(("127.0.0.1", port))
        except OSError:
            pass  # expected: the stub is gone
        else:
            raise AssertionError("stub server still accepting connections after exit")