"""Model-facing file pointers from host-side tool output producers."""

import asyncio
import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from terminal_backends.environment_output import _finalize_wait_result, _new_output_collector
from tools.mcp import handlers, manager
from tools.terminal_tool_result import finalize_foreground_result


@pytest.fixture(params=['session', 'local', 'persistent', 'ssh'])
def backend(request, tmp_path, monkeypatch):
    mode = request.param
    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setenv('TERMINAL_ENV', mode if mode in ('local', 'ssh') else 'docker')
    monkeypatch.setenv('TERMINAL_CONTAINER_PERSISTENT', str(mode == 'persistent'))
    return mode


@pytest.mark.parametrize('flow', ['embedded', 'utility'])
def test_binary_resource(backend, tmp_path, monkeypatch, flow):
    data = b'%PDF-1.4 example'
    block = SimpleNamespace(uri='file:///report.pdf', mimeType='application/pdf', blob=base64.b64encode(data).decode())
    if flow == 'embedded':
        result = SimpleNamespace(content=[SimpleNamespace(type='resource', resource=block)],
                                 isError=False, structuredContent=None)
        text = handlers._render_call_tool_result(result, 'demo', for_model=True)
    else:
        session = SimpleNamespace(read_resource=AsyncMock(return_value=SimpleNamespace(contents=[block])))
        server = SimpleNamespace(session=session, _rpc_lock=asyncio.Lock())
        monkeypatch.setattr(manager, '_get_connected_server_for_call', lambda name: server)
        monkeypatch.setattr(handlers, '_dispatch', lambda name, sv, op, call, *a, **kw: asyncio.run(call()))
        monkeypatch.setattr(handlers, '_check_call_admission', lambda *a: None)
        text = handlers._make_read_resource_handler('demo', 10)({'uri': block.uri})
    path, = tmp_path.rglob('*report.pdf')
    assert path.read_bytes() == data and 'application/pdf' in text
    if backend == 'session':
        assert 'unavailable in this sandbox' in text and 'read_file' not in text and path.name not in text
    else:
        root = {'ssh': '~/.hermes', 'persistent': '/root/.hermes'}.get(backend, str(tmp_path))
        assert f'MCP resource saved to {root}/cache/documents/{path.name}' in text and 'read_file or terminal tools' in text


def test_foreground_overflow(backend, tmp_path, monkeypatch):
    monkeypatch.setattr('tools.results.get_max_bytes', lambda: 4096)
    collector = _new_output_collector(object(), True)
    output = 'start\n' + 'abcdefg\n' * 20000 + 'end\n'
    collector.append(output)
    result = _finalize_wait_result(collector, collector.render(), 0)
    obj = json.loads(finalize_foreground_result(
        command='show', result=result, env=SimpleNamespace(),
        env_type=backend if backend in ('local', 'ssh') else 'docker', effective_task_id='session',
        task_id='session', session_id='session', session_key='k', workdir=None, command_cwd=None, approval_note=None))
    assert 'start' in obj['output'] and 'end' in obj['output'] and obj['output_total_chars'] == len(output)
    path, = tmp_path.rglob('out-*.log')
    assert path.read_text() == output
    if backend in ('session', 'ssh'):
        assert 'full_output_path' not in obj and path.name not in str(obj)
        assert 'unavailable in this sandbox' in obj['truncation_note'] and 'read_file' not in obj['truncation_note']
    else:
        assert obj['full_output_path'] == str(path) and 'page it with read_file' in obj['truncation_note']


@pytest.mark.parametrize('deliver', ['local', 'telegram'])
def test_manual_job_completion(backend, monkeypatch, deliver):
    from cron.jobs import get_cron_output_dir
    from tools import cronjob_tools

    path = get_cron_output_dir() / 'demo' / 'report.md'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('report content' * 300)
    monkeypatch.setattr(cronjob_tools, 'get_job', lambda job_id: {
        'last_delivery_error': 'offline', 'last_delivery_reached_none': True,
        'last_delivery_reached_none_execution_id': 'run-1',
    })
    monkeypatch.setattr(cronjob_tools, 'latest_execution', lambda job_id: {'id': 'run-1'})
    result = cronjob_tools._manual_run_completion({'success': True}, 'demo', 'Report', deliver, 0, 'run-1', path)
    summary = result['summary']
    assert 'report content' in summary and 'truncated' in summary
    if backend in ('session', 'ssh'):
        assert path.name not in summary and 'unavailable in this sandbox' in summary
    else:
        assert f'full output: {path}' in summary


@pytest.mark.parametrize('enabled', [True, False])
def test_ssh_model_media_keeps_native_image_and_plugin_host_files(tmp_path, monkeypatch, enabled):
    from tools.mcp import schema

    monkeypatch.setenv('HERMES_HOME', str(tmp_path))
    monkeypatch.setenv('TERMINAL_ENV', 'ssh')
    monkeypatch.setenv('TERMINAL_SSH_SYNC_FILES', str(enabled))
    image = str(tmp_path / 'cache/images/demo.png')
    audio = str(tmp_path / 'cache/audio/speech.wav')
    monkeypatch.setattr(handlers, '_cache_mcp_image_block', lambda block: f'MEDIA:{image}' if block.type == 'image' else '')
    monkeypatch.setattr(handlers, '_cache_mcp_audio_block', lambda block: f'MEDIA:{audio}' if block.type == 'audio' else '')
    result = SimpleNamespace(content=[SimpleNamespace(type='image'), SimpleNamespace(type='audio'),
                                      SimpleNamespace(text='MEDIA:/unrelated.png')])
    paths = []
    model = handlers._render_call_tool_result(result, 'demo', paths, for_model=True)
    assert paths == [image] and 'MEDIA:/unrelated.png' in model
    assert str(tmp_path) not in model
    if enabled:
        assert 'MEDIA:~/.hermes/cache/images/demo.png' in model
        assert 'MEDIA:~/.hermes/cache/audio/speech.wav' in model
    else:
        assert 'unavailable in this sandbox' in model and '~/.hermes' not in model
    direct = handlers._render_call_tool_result(result, 'demo')
    assert image in direct and audio in direct

    monkeypatch.setattr('tools.vision_tools._should_use_native_vision_fast_path', lambda: True)
    monkeypatch.setattr('tools.vision_tools_history_budget.repeat_refusal', lambda url: False)
    monkeypatch.setattr(schema, '_mcp_native_image_part',
                        lambda path: ({'image_url': {'url': 'data:example'}}, 'scaled'))
    native = schema._mcp_result_with_native_images(model, paths)
    assert native['_multimodal'] and 'scaled' in native['content'][1]['text']
    assert str(tmp_path) not in str(native)
