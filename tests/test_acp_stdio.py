"""Exercise the ACP launch and permission boundaries with a local stdio peer."""

import json
import sys
from pathlib import Path

import pytest
from acp.schema import RequestPermissionResponse
from starlette.testclient import TestClient

from acpbox.acp_stdio import AcpRunner, get_agent_models, run_single_turn
from acpbox.main import create_app

_PEER = """
import json, os, sys

def send(message):
    print(json.dumps({"jsonrpc": "2.0", **message}), flush=True)

for line in sys.stdin:
    request = json.loads(line)
    method = request["method"]
    rid = request["id"]
    if method == "initialize":
        result = {"protocolVersion": 1, "agentInfo": {"name": "peer"}}
    elif method == "session/new":
        paths = os.getcwd() + "|" + request["params"]["cwd"]
        result = {"sessionId": "s", "modes": {"availableModes": [{"id": paths}]}}
        if os.getenv("OMIT_MODES") == "yes":
            del result["modes"]
    elif method == "session/prompt":
        options = [{"optionId": "always", "name": "Always", "kind": "allow_always"}]
        if os.getenv("OFFER_ONCE") != "no":
            options.append({"optionId": "once-42", "name": "Once", "kind": "allow_once"})
        # JSON-RPC ids are independent in each direction.
        send({"id": rid, "method": "session/request_permission", "params": {
            "sessionId": "other" if os.getenv("OFFER_ONCE") == "other" else "s",
            "toolCall": {"toolCallId": "t"}, "options": options}})
        reply = json.loads(sys.stdin.readline())
        assert reply["id"] == rid
        send({"method": "session/update", "params": {"sessionId": "s", "update": {
            "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": paths}}}})
        result = {"stopReason": "end_turn"}
    send({"id": rid, "result": result})
"""


@pytest.mark.asyncio
async def test_default_spawn_uses_workspace(tmp_path: Path) -> None:
    """Without an override the process still starts inside the resolved workspace."""
    assert await get_agent_models([sys.executable, "-c", _PEER], {}, str(tmp_path)) == [f"{tmp_path}|{tmp_path}"]


def test_worker_can_use_guest_only_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The HTTP worker starts on the host and sends the absent guest path to session/new."""
    guest = tmp_path / "guest"
    monkeypatch.setenv("ACPBOX_ACP_COMMAND", json.dumps([sys.executable, "-c", _PEER]))
    monkeypatch.setenv("ACPBOX_ACP_SPAWN_CWD", str(tmp_path))
    monkeypatch.setenv("ACPBOX_ACP_WORKSPACE", str(guest))
    with TestClient(create_app(str(tmp_path / "config.yaml"))) as client:
        assert client.get("/v1/models").json()["data"][0]["id"] == f"{tmp_path}|{guest}"
    assert not guest.exists()


@pytest.mark.asyncio
async def test_standalone_launch_uses_host_cwd(tmp_path: Path) -> None:
    """One-off calls must not resolve guest symlinks in the host namespace."""
    guest = tmp_path / "guest"
    guest.symlink_to(tmp_path / "missing")
    command = [sys.executable, "-c", _PEER]
    expected = f"{tmp_path}|{guest}"
    assert await get_agent_models(command, {}, str(guest), spawn_cwd=str(tmp_path)) == [expected]
    text, _, _ = await run_single_turn(command, {}, str(guest), [], spawn_cwd=str(tmp_path), request_timeout=3)
    assert text == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("policy,offer", [("cancel", "yes"), ("allow_once", "yes"), ("allow_once", "no"), ("allow_once", "other")])
async def test_permission_response_matches_offered_option(
    tmp_path: Path, stream: bool, policy: str, offer: str,
) -> None:
    """Never grant persistent access or treat an agent request as a prompt response."""
    replies = []

    def record(direction: str, message: dict) -> None:
        if direction == "send" and "result" in message:
            replies.append(RequestPermissionResponse.model_validate(message["result"]).outcome)

    runner = AcpRunner(
        [sys.executable, "-c", _PEER], {"OFFER_ONCE": offer}, str(tmp_path),
        message_hook=record, permission_policy=policy,
    )
    try:
        await runner.start()
        if stream:
            events = [event async for event in runner.run_turn_stream([], request_timeout=3)]
            assert events == [("text", f"{tmp_path}|{tmp_path}"), ("done", "end_turn")]
        else:
            text, _, _ = await runner.run_turn([], request_timeout=3)
            assert text == f"{tmp_path}|{tmp_path}"
    finally:
        await runner.stop()
    outcome, = replies
    if policy == "allow_once" and offer == "yes":
        assert outcome.outcome == "selected" and outcome.option_id == "once-42"
    else:
        assert outcome.outcome == "cancelled"


@pytest.mark.asyncio
async def test_standalone_model_name_fallback(tmp_path: Path) -> None:
    """The one-off helper retains agentInfo.name when a peer omits modes."""
    assert await get_agent_models([sys.executable, "-c", _PEER], {"OMIT_MODES": "yes"}, str(tmp_path)) == ["peer"]
