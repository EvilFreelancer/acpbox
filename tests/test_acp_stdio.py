"""Exercise the ACP launch and permission boundaries with a local stdio peer."""

import asyncio
import json
import sys
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

import anyio
import pytest
from acp.schema import RequestPermissionResponse, TextContentBlock
from starlette.testclient import TestClient

from acpbox import acp_stdio
from acpbox.acp_stdio import AcpRunner, AcpStdioError, get_agent_models, run_single_turn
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


_PROTOCOL_PEER = r'''
import json, os, sys

scenario = json.loads(os.environ['SCENARIO'])
settings = scenario.get('settings', {})

def send(**fields):
    print(json.dumps({'jsonrpc': '2.0', **fields}), flush=True)

def notify(session, kind, **fields):
    send(method='session/update', params={'sessionId': session, 'update': {'sessionUpdate': kind, **fields}})

count = 0
for line in sys.stdin:
    msg = json.loads(line)
    method = msg.get('method')
    rid = msg.get('id')
    if not method:
        continue
    if scenario.get('callbacks'):
        send(method='_unsupported', id=rid)
        send(method='_ignore')
        send(method='session/request_permission', id='perm', params={'sessionId': 's1', 'toolCall': {'toolCallId': 't'},
             'options': [{'optionId': 'yes', 'name': 'Yes', 'kind': 'allow_once'}]})
    if method == 'initialize':
        result = {'protocolVersion': scenario.get('version', 1), 'agentInfo': {'name': 'peer', 'version': '1'},
                  'agentCapabilities': {'sessionCapabilities': scenario.get('caps', {})}}
    elif method == 'session/options':
        result = settings
    elif method == 'session/new':
        count += 1
        session = 's' + str(count)
        result = {'sessionId': session, **settings}
    elif method == 'session/set_config_option':
        result = {'configOptions': [{**x, 'currentValue': msg['params']['value']} for x in settings['configOptions']]}
    elif method == 'session/prompt':
        pending = rid
        if scenario.get('bad') == 'oversized' and count == 1:
            print('x' * 8192, flush=True)
            continue
        if scenario.get('bad') == 'nan':
            notify(session, 'usage_update', used=float('nan'), size=42)
            continue
        if scenario.get('bad') == 'json':
            print('not json', flush=True)
            continue
        if scenario.get('bad') == 'object':
            print('[]', flush=True)
            continue
        if scenario.get('foreign'):
            notify('other', 'agent_message_chunk', content={'type': 'text', 'text': 'leak'})
            notify('other', 'plan', entries=[])
            notify(session, 'agent_message_chunk', content={'type': 'image', 'data': 'YQ==', 'mimeType': 'image/png'})
        if scenario.get('interrupt') and count == 1:
            if scenario['interrupt'] == 'stream':
                notify(session, 'agent_message_chunk', content={'type': 'text', 'text': 'partial'})
            continue
        notify(session, 'agent_message_chunk', content={'type': 'text', 'text': 'answer'})
        result = scenario.get('result', {'stopReason': 'end_turn'})
    elif method == 'session/cancel':
        send(id='late', method='session/request_permission', params={
             'sessionId': session, 'toolCall': {'toolCallId': 't'},
             'options': [{'optionId': 'yes', 'name': 'Yes', 'kind': 'allow_once'}]})
        send(id=pending, result={'stopReason': 'cancelled'})
        continue
    elif method == 'session/close' and scenario.get('close_error'):
        send(id=rid, error={'code': -32002, 'message': 'Session not found'})
        continue
    else:
        result = {}
    send(id=rid, result=result)
'''


def protocol_runner(tmp_path: Path, **scenario: object) -> tuple[AcpRunner, list[dict]]:
    """Record outbound messages on the real worker transport."""
    sent: list[dict] = []

    def record(direction: str, message: dict) -> None:
        if direction == 'send':
            sent.append(message)

    return AcpRunner(
        [sys.executable, '-c', _PROTOCOL_PEER], {'SCENARIO': json.dumps(scenario)}, str(tmp_path),
        permission_policy='allow_once', message_hook=record,
    ), sent


@pytest.mark.asyncio
@pytest.mark.parametrize('version', [2, None, '1', True])
async def test_initialize_rejects_unsupported_versions(tmp_path: Path, version: object) -> None:
    """A v1 worker must never interpret another protocol's prompt lifecycle as v1."""
    runner, sent = protocol_runner(tmp_path, version=version)
    try:
        with pytest.raises(AcpStdioError, match='protocolVersion'):
            await runner.start()
        assert len(sent) == 1
    finally:
        await runner.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize('grouped, discovery', [(False, False), (True, True)])
async def test_config_modes_precede_legacy_modes(tmp_path: Path, grouped: bool, discovery: bool) -> None:
    """Discover modes in order and set the advertised config id, not a model or legacy mode."""
    values = [{'value': name, 'name': name.title()} for name in ('ask', 'build')]
    options = [{'group': 'g', 'name': 'Group', 'options': values}] if grouped else values
    selector = {'id': 'workflow', 'type': 'select', 'name': 'Workflow', 'currentValue': 'ask', 'options': options}
    settings = {'configOptions': [{**selector, 'id': 'model', 'category': 'model'}, {**selector, 'category': 'mode'}],
                'modes': {'availableModes': [{'id': 'legacy'}]}}
    caps = {'options': {} if discovery else None, 'close': {}}
    runner, sent = protocol_runner(tmp_path, settings=settings, caps=caps)
    await runner.start()
    try:
        assert await runner.get_agent_models() == ['ask', 'build']
        if discovery:
            assert sent[1]['params'] == {'cwd': str(tmp_path)}
            assert [m['method'] for m in sent] == ['initialize', 'session/options']
        else:
            assert [m['method'] for m in sent] == ['initialize', 'session/new', 'session/close']
        assert (await runner.run_turn([], 'build'))[0] == 'answer'
        assert [m['method'] for m in sent[-4:]] == [
            'session/new', 'session/set_config_option', 'session/prompt', 'session/close',
        ]
        session = sent[-1]['params']['sessionId']
        assert sent[-3]['params'] == {'sessionId': session, 'configId': 'workflow', 'value': 'build'}
        with pytest.raises(AcpStdioError, match='mode'):
            await runner.run_turn([], 'unlisted')
        assert [m['method'] for m in sent[-2:]] == ['session/new', 'session/close']
    finally:
        await runner.stop()


@pytest.mark.asyncio
async def test_fallback_model_is_not_a_mode(tmp_path: Path) -> None:
    """The advertised fallback name round-trips without calling an unsupported setter."""
    runner, sent = protocol_runner(tmp_path, caps={'close': {}}, close_error=True)
    await runner.start()
    try:
        model, = await runner.get_agent_models()
        assert (await runner.run_turn([], model))[0] == 'answer'
        assert [m['method'] for m in sent] == [
            'initialize', 'session/new', 'session/close', 'session/new', 'session/prompt', 'session/close',
        ]
    finally:
        await runner.stop()


@pytest.mark.asyncio
async def test_callbacks_use_independent_ids_and_safe_defaults(tmp_path: Path) -> None:
    """Reply to requests even during setup, ignore notifications and never grant outside a turn."""
    runner, sent = protocol_runner(tmp_path, callbacks=True)
    await runner.start()
    try:
        await runner.run_turn([])
        assert len(sent) == 9
        for i in (0, 3, 6):
            assert sent[i + 1]['id'] == sent[i]['id'] and sent[i + 1]['error']['code'] == -32601
            assert sent[i + 2]['id'] == 'perm'
            assert sent[i + 2]['result']['outcome']['outcome'] == ('selected' if i == 6 else 'cancelled')
    finally:
        await runner.stop()


@pytest.mark.asyncio
async def test_session_isolation_and_wire_aliases(tmp_path: Path) -> None:
    """Only this session's updates survive, including non-text content, and SDK aliases go on the wire."""
    runner, sent = protocol_runner(tmp_path, foreign=True)
    await runner.start()
    try:
        block = TextContentBlock.model_validate({'type': 'text', 'text': 'hi', '_meta': {'a': 1}})
        text, _, updates = await runner.run_turn([block])
        assert text == 'answer'
        assert [u['update']['content']['type'] for u in updates] == ['image']
        assert sent[-1]['params']['prompt'] == [{'type': 'text', 'text': 'hi', '_meta': {'a': 1}}]
        assert sent[0]['params']['clientInfo']['version'] == version('acpbox')
    finally:
        await runner.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize('scenario', [{'bad': 'json'}, {'bad': 'object'}, {'result': {}}, {'result': ['bad']}])
async def test_invalid_agent_output_is_transport_error(tmp_path: Path, scenario: dict) -> None:
    """Bad frames and missing stop reasons cannot be reported as a successful turn."""
    runner, _ = protocol_runner(tmp_path, **scenario)
    await runner.start()
    try:
        with pytest.raises(AcpStdioError):
            await runner.run_turn([], request_timeout=1)
    finally:
        await runner.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize('interrupt', ['stream', 'timeout'])
async def test_cancel_before_reusing_worker(tmp_path: Path, interrupt: str) -> None:
    """Closing a stream or timing out cancels the turn, rejects late grants and never reuses ids."""
    runner, sent = protocol_runner(tmp_path, interrupt=interrupt)
    await runner.start()
    try:
        if interrupt == 'stream':
            stream = runner.run_turn_stream([], request_timeout=1)
            assert await anext(stream) == ('text', 'partial')
            await stream.aclose()
        else:
            with pytest.raises(AcpStdioError, match='Timeout'):
                await runner.run_turn([], request_timeout=0.15)
        assert sent[-2] == {'jsonrpc': '2.0', 'method': 'session/cancel', 'params': {'sessionId': 's1'}}
        assert sent[-1]['id'] == 'late' and sent[-1]['result']['outcome'] == {'outcome': 'cancelled'}
        assert (await runner.run_turn([], request_timeout=1))[0] == 'answer'
        assert [m['id'] for m in sent if 'method' in m and 'id' in m] == list(range(5))
    finally:
        await runner.stop()


@pytest.mark.asyncio
async def test_source_checkout_without_package_metadata(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Running the module after installing requirements alone does not require dist-info."""
    def missing(name: str) -> str:
        raise PackageNotFoundError(name)

    monkeypatch.setattr(acp_stdio, 'version', missing)
    runner, sent = protocol_runner(tmp_path)
    try:
        await runner.start()
        assert 'clientInfo' not in sent[0]['params']
    finally:
        await runner.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize('bad', ['oversized', 'json', 'nan'])
async def test_bad_frame_does_not_poison_next_call(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad: str) -> None:
    """Discard malformed frames, cancel the pending prompt, then reuse the same pipes."""
    monkeypatch.setattr(acp_stdio, '_MAX_JSON_LINE', 1024)
    runner, sent = protocol_runner(tmp_path, bad=bad)
    await runner.start()
    try:
        with pytest.raises(AcpStdioError):
            await runner.run_turn([], request_timeout=0.5)
        assert await runner.get_agent_models(timeout=0.5) == ['peer']
        assert any(m.get('id') == 'late' and m['result']['outcome']['outcome'] == 'cancelled' for m in sent)
    finally:
        await runner.stop()


@pytest.mark.asyncio
async def test_disconnect_shields_cleanup(tmp_path: Path) -> None:
    """AnyIO level cancellation must not interrupt the permission reply during cancellation."""
    runner, sent = protocol_runner(tmp_path, interrupt='stream', caps={'close': {}})
    await runner.start()
    try:
        stream = runner.run_turn_stream([], request_timeout=0.5)
        assert await anext(stream) == ('text', 'partial')
        with anyio.CancelScope() as scope:
            scope.cancel()
            await anext(stream)
        assert sent[-2].get('id') == 'late'
        assert sent[-1]['method'] == 'session/close'
        assert await runner.get_agent_models(timeout=0.5) == ['peer']
    finally:
        await runner.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize('blocked', ['session/new', 'session/prompt', 'session/cancel', 'session/close'])
async def test_write_deadline_and_cancel_during_drain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, blocked: str,
) -> None:
    """Backpressure cannot hold the worker indefinitely or skip cancelling a queued prompt."""
    runner, sent = protocol_runner(tmp_path, interrupt='timeout', caps={'close': {}})
    await runner.start()
    drain = asyncio.StreamWriter.drain

    async def stalled(writer: asyncio.StreamWriter) -> None:
        if sent[-1].get('method') == blocked:
            await asyncio.Event().wait()
        await drain(writer)

    monkeypatch.setattr(asyncio.StreamWriter, 'drain', stalled)
    try:
        with pytest.raises(AcpStdioError, match='Timeout'):
            await asyncio.wait_for(runner.run_turn([], request_timeout=0.08), timeout=1.0)
        if blocked != 'session/new':
            assert any(m.get('method') == 'session/cancel' for m in sent)
    finally:
        await runner.stop()


@pytest.mark.parametrize('legacy', [True, False])
@pytest.mark.parametrize('endpoint', ['chat', 'stream', 'responses'])
def test_unknown_mode_is_client_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, endpoint: str, legacy: bool,
) -> None:
    """The agent's published mode list is authoritative, including for streaming requests."""
    settings = {'modes': {'availableModes': [{'id': 'build'}]}} if legacy else {'configOptions': [{
        'id': 'mode', 'type': 'select', 'currentValue': 'build', 'options': [{'value': 'build', 'name': 'Build'}],
    }]}
    monkeypatch.setenv('ACPBOX_ACP_WORKSPACE', str(tmp_path))
    monkeypatch.setenv('ACPBOX_ACP_COMMAND', json.dumps([sys.executable, '-c', _PROTOCOL_PEER]))
    monkeypatch.setenv('SCENARIO', json.dumps({'settings': settings}))
    with TestClient(create_app(str(tmp_path / 'config.yaml'))) as client:
        if endpoint == 'responses':
            response = client.post('/v1/responses', json={'model': 'unknown', 'input': 'Hi'})
        else:
            response = client.post('/v1/chat/completions', json={
                'model': 'unknown', 'stream': endpoint == 'stream', 'messages': [{'role': 'user', 'content': 'Hi'}],
            })
        assert response.status_code == 400
        assert response.json()['error']['code'] == 'invalid_input'
