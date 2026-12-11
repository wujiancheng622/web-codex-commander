"""Isolated v4.5 acceptance tests. No real Codex or production viewer is used."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
import uuid
import zlib

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import commander_cli as cli
import runs_viewer as viewer


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    runs = tmp_path / 'runs'
    runs.mkdir()
    monkeypatch.setattr(cli, 'RUNS_DIR', runs)
    monkeypatch.setattr(cli, 'STATE_DB', tmp_path / 'commander_state.sqlite3')
    monkeypatch.setattr(viewer, 'RUNS_DIR', runs)
    monkeypatch.setattr(viewer, 'CAPTURES_DIR', runs / '_user_captures')
    monkeypatch.setattr(viewer, 'PILOT_MANUAL_RUNS_DIR', tmp_path / 'channel-a')
    monkeypatch.setattr(viewer, 'OUTPUT_BASELINES', {})
    return tmp_path


@pytest.fixture
def http(isolated):
    server = ThreadingHTTPServer(('127.0.0.1', 0), viewer.AuditViewerHandler)
    port = server.server_port
    assert port not in (8001, 8003, 18765)
    serve = threading.Thread(target=server.serve_forever, daemon=True)
    serve.start()

    def request(path, method='GET', headers=None, payload=None):
        with closing(HTTPConnection('127.0.0.1', port, timeout=8)) as conn:
            raw = json.dumps(payload, ensure_ascii=False).encode() if payload is not None else None
            conn.request(method, path, body=raw, headers=headers or {})
            response = conn.getresponse()
            body = response.read()
            if response.getheader('Content-Type', '').startswith('application/json'):
                body = json.loads(body)
            return response.status, dict(response.getheaders()), body

    request.host = f'127.0.0.1:{port}'
    request.cancel_headers = {
        'Host': request.host, 'Origin': f'http://{request.host}',
        'Content-Type': 'application/json', 'X-WCC-Cancel-Token': viewer.CANCEL_CSRF_TOKEN,
    }
    try:
        yield request
    finally:
        server.shutdown()
        server.server_close()
        serve.join()


def launch_args(root, *extra, request_id='req', channel='win', cwd=None, prompt='frozen input'):
    default_cwd = str(root if channel == 'win' else '/home/wjc/repo')
    args = ['exec-launch', '--channel', channel, '--cwd', cwd or default_cwd, '--prompt', prompt]
    if request_id is not None:
        args.extend(['--request-id', request_id])
    return cli.build_parser().parse_args([*args, *map(str, extra)])


def launch(args, capsys):
    cli.cmd_exec_launch(args)
    return json.loads(capsys.readouterr().out)


@pytest.fixture
def spawns(isolated, monkeypatch):
    calls = []

    def spawn(command, arg, value):
        calls.append((command, arg, value))
        return SimpleNamespace(pid=os.getpid())

    monkeypatch.setattr(cli, 'spawn_detached', spawn)
    return calls


def set_status(run_id, **changes):
    path = cli.RUNS_DIR / run_id
    with cli.state_transaction() as db:
        _, status = cli.read_run(path, db)
        status.update(changes)
        cli.save_run_status(db, path, status)
    return status


def legacy(run_id, *, channel='win', caller_scope='web_gemini', state='running', **details):
    path = cli.RUNS_DIR / run_id
    path.mkdir()
    meta = {'run_id': run_id, 'created_ts': 1, 'channel': channel, 'caller_scope': caller_scope,
            'cwd': r'D:\repo', 'model': 'fixture', 'effort': 'medium'}
    cli.atomic_write_json(path / 'meta.json', meta)
    cli.atomic_write_json(path / 'status.json', {'state': state, **details})
    return path


def mark_terminal(run_id, state='succeeded'):
    return set_status(run_id, state=state, cleanup_state='not_needed', worker_pid=None, child_pid=None)


@pytest.mark.parametrize('channel', ['win', 'wsl'])
def test_cross_channel_workspace_and_legacy_key(isolated, spawns, capsys, channel):
    assert {cli.workspace_key(name, channel) for name in
            (r'D:\repo', '/mnt/d/repo', r'\\?\D:\repo')} == {r'd:\repo'}
    assert cli.workspace_key('/home/wjc/repo', 'wsl') == '/home/wjc/repo'
    with pytest.raises(cli.CliError, match='UNC'):
        cli.to_wsl_path(r'\\?\D:\repo')
    # Seed a lock as v4 wrote it, before reopening the migrated database.
    owner = launch(launch_args(isolated, channel='wsl'), capsys)
    with closing(cli.open_state(read_only=True)) as db:
        assert db.execute('SELECT workspace_key FROM workspace_locks').fetchone()[0] == '/home/wjc/repo'
    with pytest.raises(cli.CliError) as error:
        launch(launch_args(isolated, channel='wsl', request_id='other'), capsys)
    assert (error.value.code, error.value.exit_code) == ('workspace_locked', 2)
    assert error.value.details['owner_run_id'] == owner['run_id']


@pytest.mark.parametrize('owner_channel', ['win', 'wsl'])
def test_queue_cross_table_dedup_and_frozen_fifo(isolated, spawns, capsys, owner_channel):
    root = str(isolated)
    wsl = cli.to_wsl_path(root)
    other = 'win' if owner_channel == 'wsl' else 'wsl'
    owner_cwd, queued_cwd = (wsl, root) if owner_channel == 'wsl' else (root, wsl)
    owner_args = launch_args(isolated, channel=owner_channel, cwd=owner_cwd)
    owner = launch(owner_args, capsys)
    owner_args.queue_on_lock = True
    assert launch(owner_args, capsys)['run_id'] == owner['run_id']
    with pytest.raises(cli.CliError) as error:
        launch(launch_args(isolated, '--queue-on-lock', request_id=None), capsys)
    assert error.value.code == 'invalid_arguments'
    with pytest.raises(cli.CliError) as error:
        launch(launch_args(isolated, channel=other, cwd=queued_cwd, request_id='locked'), capsys)
    assert (error.value.code, error.value.exit_code) == ('workspace_locked', 2)
    prompt = isolated / 'prompt.txt'
    frozen = '初稿\r\n'.encode()
    prompt.write_bytes(frozen)
    first_args = launch_args(isolated, '--queue-on-lock', '--chain-id', 'rounds',
                             '--prompt-file', prompt, prompt='', request_id='fifo1', channel=other, cwd=queued_cwd)
    first_args.prompt = None
    first = launch(first_args, capsys)
    list_args = cli.build_parser().parse_args(['exec-queue-list', '--caller-scope', 'local_cli'])
    cli.cmd_exec_queue_list(list_args)
    assert json.loads(capsys.readouterr().out)['queued_launches'][0]['queue_id'] == first['queue_id']
    assert first['receipt_status'] == 'queued' and first['depends_on_run_id'] == owner['run_id']
    assert spawns[-1] == ('_queue-waiter', '--queue-id', first['queue_id'])
    first_args.queue_on_lock = False
    assert launch(first_args, capsys)['deduplicated']
    assert len(spawns) == 2
    prompt.write_bytes(b'changed')
    with pytest.raises(cli.CliError) as error:
        launch(first_args, capsys)
    assert error.value.code == 'request_mismatch'
    second_args = launch_args(isolated, '--queue-on-lock', '--caller-scope', 'another',
                              request_id='fifo1', channel=other, cwd=queued_cwd)
    second = launch(second_args, capsys)
    assert first['queue_id'] != second['queue_id']
    mark_terminal(owner['run_id'])
    assert cli.try_claim_queued_launch(second['queue_id']) == (True, None)
    wait, claimed = cli.try_claim_queued_launch(first['queue_id'])
    assert not wait and claimed[2] == frozen
    assert cli.try_claim_queued_launch(second['queue_id']) == (True, None)
    launched = cli.start_claimed_run(*claimed)
    run_dir = Path(launched['run_dir'])
    assert (run_dir / 'prompt.txt').read_bytes() == frozen
    assert json.loads((run_dir / 'meta.json').read_text(encoding='utf-8'))['chain_id'] == 'rounds'
    assert cli.read_run(run_dir)[0]['chain_id'] == 'rounds'
    prompt.write_bytes(frozen)
    assert launch(first_args, capsys)['run_id'] == launched['run_id']
    mark_terminal(launched['run_id'])
    assert cli.try_claim_queued_launch(second['queue_id'])[1][0]['channel'] == other


def test_queue_interloper_failure_and_dead_worker(isolated, spawns, capsys):
    owner = launch(launch_args(isolated), capsys)
    queued = launch(launch_args(isolated, '--queue-on-lock', request_id='next'), capsys)
    set_status(owner['run_id'], state='running', worker_pid=99999999, worker_ctime=1)
    assert cli.try_claim_queued_launch(queued['queue_id']) == (True, None)
    with closing(cli.open_state(read_only=True)) as db:
        assert db.execute('SELECT owner_run_id FROM workspace_locks').fetchone()[0] == owner['run_id']
    mark_terminal(owner['run_id'])
    interloper = launch(launch_args(isolated, request_id='interloper'), capsys)
    mark_terminal(interloper['run_id'], 'failed')
    assert cli.try_claim_queued_launch(queued['queue_id']) == (False, None)
    with closing(cli.open_state(read_only=True)) as db:
        assert cli.get_queued_launch(db, queued['queue_id'])['status'] == 'aborted_dependency_failed'


@pytest.mark.parametrize('first_action', ['claim', 'cancel', 'race'])
def test_queue_cancel_and_claim_are_atomic(isolated, spawns, capsys, first_action):
    owner = launch(launch_args(isolated), capsys)
    queued = launch(launch_args(isolated, '--queue-on-lock', request_id='next'), capsys)
    mark_terminal(owner['run_id'])
    queue_id = queued['queue_id']
    if first_action == 'race':
        barrier = threading.Barrier(2)

        def race(action):
            barrier.wait(timeout=4)
            return action(queue_id)

        with ThreadPoolExecutor(2) as pool:
            claim = pool.submit(race, cli.try_claim_queued_launch)
            cancel = pool.submit(race, cli.cancel_queued_launch)
            (_, result), cancelled = claim.result(), cancel.result()
    elif first_action == 'claim':
        _, result = cli.try_claim_queued_launch(queue_id)
        cancelled = cli.cancel_queued_launch(queue_id)
    else:
        cmd = cli.build_parser().parse_args(['exec-queue-cancel', '--queue-id', queue_id])
        cli.cmd_exec_queue_cancel(cmd)
        cancelled = json.loads(capsys.readouterr().out)
        _, result = cli.try_claim_queued_launch(queue_id)
    if result is None:
        assert cancelled['cancelled'] and not cancelled['launched_run_id']
    else:
        assert cancelled['cleanup_status'] == 'already_launched'
        assert cancelled['launched_run_id'] == result[0]['run_id']
    assert cli.try_claim_queued_launch(queue_id) == (False, None)


def test_web_status_full_counts_composite_cursor_and_origin(http, isolated, spawns, capsys):
    for index in range(32):
        legacy(f'done-{index:02d}', state='succeeded', finished_ts=100, duration_sec=17)
        legacy(f'active-{index:02d}')
    legacy('desktop-active', caller_scope='local_cli')
    owner = launch(launch_args(isolated, '--caller-scope', 'web'), capsys)
    queued = launch(launch_args(isolated, '--caller-scope', 'web', '--queue-on-lock', request_id='next'), capsys)
    # SQLite starting is authoritative even when the export is overwritten.
    cli.atomic_write_json(cli.RUNS_DIR / owner['run_id'] / 'status.json', {'state': 'failed'})
    extension_headers = {'Origin': 'chrome-extension://abcdefghijklmnopqrstuvwxyzabcdef'}
    code, headers, data = http('/api/web-status?since_ts=100&since_id=done-28&origin=all',
                               headers=extension_headers)
    assert code == 200 and headers['Access-Control-Allow-Origin'] == extension_headers['Origin']
    assert data['active'] == {'running': 33, 'starting': 1, 'queued': 1}
    assert [(run['finished_ts'], run['id']) for run in data['completed']] == [
        (100, f'done-{index}') for index in (29, 30, 31)
    ]
    assert data['completed'][0]['duration_sec'] == 17 and isinstance(data['server_ts'], float)
    assert viewer.CANCEL_CSRF_TOKEN not in json.dumps(data)
    _, _, all_completed = http('/api/web-status?origin=web')
    assert all_completed['active'] == {'running': 32, 'starting': 1, 'queued': 1}
    assert len(all_completed['completed']) == 32
    assert http('/api/web-status?since_ts=nan')[0] == 400
    assert http('/api/web-status?since_ts=100&since_id=done-31')[2]['completed'] == []
    desktop = http('/api/web-status?origin=desktop')[2]
    assert desktop['active'] == {'running': 1, 'starting': 0, 'queued': 0}
    assert desktop['completed'] == []
    queue_items = [run for run in http('/api/runs?origin=web')[2]['runs'] if run['source'] == 'queue']
    assert [item['id'] for item in queue_items] == [queued['queue_id']]


def test_silence_baseline_and_cli_observation(http, isolated, capsys, monkeypatch):
    path = legacy('stalled', state='running')
    stdout, stderr = (path / name for name in cli.OUTPUT_LOGS)
    stdout.write_bytes(b'abc')
    stderr.write_bytes(b'defg')
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(viewer, 'time', SimpleNamespace(time=time.time, monotonic=lambda: clock.now))
    detail_url = '/api/run?source=b&id=stalled'
    assert http(detail_url)[2]['last_output_age_sec'] is None
    (path / 'codex_report.md').write_text('ignored')
    clock.now += 599
    row = http('/api/runs')[2]['runs'][0]
    assert row['last_output_age_sec'] == 599 and not row['output_silent']
    clock.now += 1
    assert http(detail_url)[2]['output_silent']
    with stderr.open('ab') as stream:
        stream.write(b'!')
    assert http(detail_url)[2]['last_output_age_sec'] == 0
    assert not http(detail_url)[2]['output_silent']
    cli.cmd_exec_check(SimpleNamespace(run_id='stalled', run_dir=None))
    result = json.loads(capsys.readouterr().out)
    assert result['output_bytes'] == 8
    assert result['last_output_mtime'] == max(stdout.stat().st_mtime, stderr.stat().st_mtime)
    assert result['last_output_age_sec'] is None
    cli.atomic_write_json(path / 'status.json', {'state': 'succeeded', 'duration_sec': 53.25})
    final = http(detail_url)[2]
    assert final['elapsed_sec'] == 53.25 and not final['output_silent']


def test_html_and_cancel_cors_csrf_exact_ids(http):
    legacy('exact-run')
    extension = {'Origin': 'chrome-extension://abcdefghijklmnopqrstuvwxyzabcdef'}
    for route in viewer.HTML_ROUTES:
        code, headers, html = http(route, headers=extension)
        assert code == 200 and viewer.CANCEL_CSRF_TOKEN.encode() in html
        assert 'Access-Control-Allow-Origin' not in headers
        assert headers['Content-Security-Policy'] == viewer.CSP
        assert b'<meta name="wcc-csrf-token"' in html and b'<script src="/static/app.js" defer>' in html
        assert b'<script>' not in html and b'<style>' not in html and b' style=' not in html
        code, headers, html = http(route, headers={'Host': 'attacker.example', **extension})
        assert viewer.CANCEL_CSRF_TOKEN.encode() not in html
        assert headers['Content-Security-Policy'] == viewer.CSP
        code, headers, _ = http(route + '?source=b&run=exact-run',
                                headers={'Host': http.host.replace('127.0.0.1', 'localhost'), **extension})
        assert code == 302 and headers['Location'] == f'http://{http.host}{route}?source=b&run=exact-run'
        assert 'Access-Control-Allow-Origin' not in headers
    assert 'Access-Control-Allow-Origin' not in http('/api/cancel', 'OPTIONS', extension)[1]
    assert http('/api/capture', 'OPTIONS', extension)[1]['Access-Control-Allow-Origin'] == extension['Origin']
    good = http.cancel_headers
    for headers in ({key: value for key, value in good.items() if key != 'X-WCC-Cancel-Token'},
                    {**good, 'X-WCC-Cancel-Token': 'wrong'},
                    {**good, 'Origin': f'http://{http.host}.example'},
                    {**good, 'Origin': extension['Origin']},
                    {**good, 'Host': http.host.replace('127.0.0.1', 'localhost')}):
        code, response_headers, _ = http('/api/cancel', 'POST', headers, {'source': 'b', 'id': 'exact-run'})
        assert code == 403 and 'Access-Control-Allow-Origin' not in response_headers
    for payload, expected in [
        ({'source': 'a', 'id': 'exact-run'}, 403),
        ({'source': 'b', 'id': 'exact'}, 404),
        ({'source': 'queue', 'id': 'exact'}, 404),
        ({'source': 'b', 'id': 'exact-run\n'}, 400),
        (['b', 'exact-run'], 400),
        ({'source': 'b', 'id': 'x' * 4096}, 413),
    ]:
        code, response_headers, _ = http('/api/cancel', 'POST', good, payload)
        assert code == expected and 'Access-Control-Allow-Origin' not in response_headers
    assert not cli.STATE_DB.exists()
    assert cli.read_run(cli.RUNS_DIR / 'exact-run')[1]['state'] == 'running'


def test_web_queue_cancel(http, isolated, spawns, capsys):
    launch(launch_args(isolated), capsys)
    queued = launch(launch_args(isolated, '--queue-on-lock', request_id='next'), capsys)
    qid = queued['queue_id']
    assert http('/api/run?source=queue&id=' + qid)[2]['prompt_text'] == 'frozen input'
    code, headers, result = http('/api/cancel', 'POST', http.cancel_headers, {'source': 'queue', 'id': qid})
    assert code == 200 and result['cancelled'] and 'Access-Control-Allow-Origin' not in headers
    assert cli.try_claim_queued_launch(qid) == (False, None)


@pytest.mark.parametrize('channel,state,cleanup', [
    ('win', 'running', 'not_needed'), ('wsl', 'running', 'not_needed'),
    ('win', 'timed_out', 'pending'), ('wsl', 'failed', 'failed'),
])
def test_cancel_pending_is_observable_without_writer_lock(http, isolated, spawns, capsys, monkeypatch,
                                                          channel, state, cleanup):
    run = launch(launch_args(isolated, channel=channel), capsys)
    run_id = run['run_id']
    old = set_status(run_id, state=state, cleanup_state=cleanup, worker_pid=101, worker_ctime=314,
                     child_pid=102, child_ctime=159, wsl_run_token='test-wsl-marker')
    cleaning, resume = threading.Event(), threading.Event()
    kills = []
    wsl_checks = []
    joined = threading.Event()
    original_result = viewer.Future.result

    def result(future, timeout=None):
        if cleaning.is_set():
            joined.set()
        return original_result(future, timeout=timeout)

    monkeypatch.setattr(viewer.Future, 'result', result)
    monkeypatch.setattr(cli, 'is_pid_alive', lambda pid, ctime: (pid not in kills, 'exited' if pid in kills else 'alive'))

    def kill(pid, ctime):
        assert ctime == {101: 314, 102: 159}[pid]
        cleaning.set()
        assert resume.wait(4)
        kills.append(pid)
        return {'terminated': True}

    def clean_wsl(path, data):
        assert data['wsl_run_token'] == 'test-wsl-marker'
        wsl_checks.append(path)
        with cli.state_transaction() as db:
            assert cli.run_record(db, run_id)['cleanup_state'] == 'pending'
        return {'terminated': True}

    monkeypatch.setattr(cli, 'kill_process_tree', kill)
    monkeypatch.setattr(cli, 'clean_wsl_run', clean_wsl)
    payload = {'source': 'b', 'id': run_id}
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(http, '/api/cancel', 'POST', http.cancel_headers, payload)
        assert cleaning.wait(4)
        second = pool.submit(http, '/api/cancel', 'POST', http.cancel_headers, payload)
        assert joined.wait(4)
        with closing(cli.open_state()) as db:
            db.execute('PRAGMA busy_timeout=0')
            db.execute('BEGIN IMMEDIATE')
            assert cli.run_record(db, run_id)['cleanup_state'] == 'pending'
            db.commit()
        snapshot = http('/api/run?source=b&id=' + run_id)[2]
        assert snapshot['status_detail']['cleanup_state'] == 'pending'
        resume.set()
        responses = [first.result(), second.result()]
    assert responses[0] == responses[1] and kills == [101, 102]
    code, headers, response = responses[0]
    assert code == 200 and 'Access-Control-Allow-Origin' not in headers
    assert response['cleanup_state'] == 'verified'
    assert bool(wsl_checks) == (channel == 'wsl')
    _, final = cli.read_run(cli.RUNS_DIR / run_id)
    assert isinstance(final['finished_ts'], float)
    if state in cli.TERMINAL_STATES:
        assert response['re_cleaned'] and final['state'] == state
        assert final['finished_ts'] == old['finished_ts']
    else:
        assert response['cancelled'] and final['state'] == 'cancelled'
    assert http('/api/cancel', 'POST', http.cancel_headers, payload)[2]['cleanup_status'] == 'already_terminal'


def test_cancel_timeout_rereads_pending_then_finishes(http, isolated, spawns, capsys, monkeypatch):
    run_id = launch(launch_args(isolated), capsys)['run_id']
    set_status(run_id, state='running', worker_pid=101, worker_ctime=314)
    entered, release = threading.Event(), threading.Event()
    monkeypatch.setattr(viewer, 'CANCEL_WAIT_SEC', .2)
    monkeypatch.setattr(cli, 'is_pid_alive', lambda pid, ctime: (not release.is_set(), 'exited' if release.is_set() else 'alive'))

    def slow_kill(*_):
        entered.set()
        assert release.wait(4)
        return {'terminated': True}

    monkeypatch.setattr(cli, 'kill_process_tree', slow_kill)
    payload = {'source': 'b', 'id': run_id}
    try:
        code, _, snapshot = http('/api/cancel', 'POST', http.cancel_headers, payload)
        assert entered.is_set() and code == 202
        assert (snapshot['state'], snapshot['cleanup_state']) == ('running', 'pending')
    finally:
        release.set()
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline and viewer.CANCELLATIONS:
        time.sleep(.01)
    assert http('/api/run?source=b&id=' + run_id)[2]['state'] == 'cancelled'


@pytest.mark.parametrize('channel', ['win', 'wsl'])
def test_os_cleanup_timeouts_fail_closed_and_preserve_lock(isolated, spawns, capsys, monkeypatch, channel):
    run_id = launch(launch_args(isolated, channel=channel), capsys)['run_id']
    run_dir = cli.RUNS_DIR / run_id
    set_status(run_id, state='running', worker_pid=101, worker_ctime=314,
               wsl_run_token='timeout-fixture' if channel == 'wsl' else None)
    timeouts = []

    def timeout(command, *, timeout, **kwargs):
        timeouts.append((command[0], timeout))
        raise subprocess.TimeoutExpired(command, timeout)

    monkeypatch.setattr(cli.subprocess, 'run', timeout)
    monkeypatch.setattr(cli, 'is_pid_alive', lambda pid, ctime: (True, 'alive'))
    result, exit_code = cli.cancel_run(run_dir)
    assert exit_code == 1 and result['cleanup_state'] == 'failed' and not result['cancelled']
    assert timeouts == ([('taskkill', 5), ('wsl.exe', 8)] if channel == 'wsl' else [('taskkill', 5)])
    with closing(cli.open_state(read_only=True)) as db:
        assert db.execute('SELECT owner_run_id FROM workspace_locks').fetchone()[0] == run_id


def test_chain_priority_and_exact_master_scope(http, isolated, spawns, capsys):
    for request_id, scope, chain, workspace in [
        ('core', 'local_cli', None, isolated),
        ('core_r1', 'local_cli', None, isolated),
        ('core_r4', 'local_cli', None, isolated),
        ('core_fix', 'different', None, isolated),
        ('missing_r2', 'local_cli', None, isolated),
        ('core_verify', 'local_cli', None, isolated / 'other'),
        ('pipeline-r1', 'pipeline:pilot', None, isolated),
        ('pipeline-r2', 'pipeline:pilot', 'overrides-pipeline', isolated),
    ]:
        workspace.mkdir(exist_ok=True)
        extra = ['--chain-id', chain] if chain else []
        launch(launch_args(isolated, '--task-mode', 'review', '--caller-scope', scope,
                           *extra, request_id=request_id, cwd=str(workspace)), capsys)
    rows = {r['request_id']: r for r in http('/api/runs')[2]['runs']}
    assert rows['core']['chain_key'] == rows['core_r1']['chain_key'] == 'b:' + rows['core']['id']
    for request_id in ('core_r4', 'core_fix', 'missing_r2', 'core_verify'):
        assert rows[request_id]['chain_key'] == 'b:' + rows[request_id]['id']
    assert rows['pipeline-r1']['chain_key'] == 'pipeline:pilot'
    assert rows['pipeline-r2']['chain_key'] == 'overrides-pipeline'
    same = launch_args(isolated, '--task-mode', 'review', '--caller-scope', 'pipeline:pilot',
                       '--chain-id', 'diff', request_id='pipeline-r2')
    with pytest.raises(cli.CliError) as error:
        launch(same, capsys)
    assert error.value.code == 'request_mismatch'


def test_extension_manifest_png_and_js():
    extension = ROOT / 'chrome-extension'
    manifest = json.loads((extension / 'manifest.json').read_text(encoding='utf-8'))
    assert manifest['version'] == '1.0.17' and manifest['manifest_version'] == 3
    assert manifest['permissions'] == ['storage', 'alarms', 'notifications', 'webNavigation']
    assert manifest['host_permissions'] == ['http://127.0.0.1:18765/*']
    for file in ('background.js', 'content.js'):
        subprocess.run(['node', '--check', str(extension / file)], check=True, timeout=10)
    blob = (extension / 'icon.png').read_bytes()
    assert blob.startswith(b'\x89PNG\r\n\x1a\n') and len(blob) < 4096
    chunks = {}
    offset = 8
    while offset < len(blob):
        size, name = struct.unpack_from('>I4s', blob, offset)
        data = blob[offset + 8:offset + 8 + size]
        assert zlib.crc32(name + data) == struct.unpack_from('>I', blob, offset + 8 + size)[0]
        chunks[name] = data
        offset += 12 + size
    assert list(chunks) == [b'IHDR', b'IDAT', b'IEND'] and offset == len(blob)
    assert struct.unpack('>2I5B', chunks[b'IHDR']) == (32, 32, 8, 6, 0, 0, 0)
    assert len(zlib.decompress(chunks[b'IDAT'])) == 32 * (1 + 32 * 4)


NODE_DOM = r"""
const elements = new Map();
const documentEvents = new Map();
function element() {
  const children = new Map();
  const listeners = new Map();
  return {
    listeners, dataset: {}, style: {}, classList: {toggle() {}, add() {}, remove() {}},
    addEventListener(name, fn) { listeners.set(name, fn); },
    append() {}, add() {}, replaceChildren() {}, contains() { return false; }, focus() {},
    getBoundingClientRect() { return {width: 200, height: 30, bottom: 30}; },
    querySelector(selector) {
      if (!children.has(selector)) children.set(selector, element());
      return children.get(selector);
    },
  };
}
const document = {
  body: element(),
  querySelector: () => element(),
  querySelectorAll: () => [],
  getElementById(id) {
    if (!elements.has(id)) elements.set(id, element());
    return elements.get(id);
  },
  addEventListener(name, fn) { documentEvents.set(name, fn); },
};
"""


def node_test(tmp_path, script, *args):
    path = tmp_path / 'acceptance.cjs'
    path.write_text("const assert = require('node:assert/strict');\n"
                    "const fs = require('node:fs');\nconst vm = require('node:vm');\n"
                    + script, encoding='utf-8')
    result = subprocess.run(['node', str(path), *map(str, args)], cwd=ROOT, capture_output=True,
                            encoding='utf-8', timeout=10)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == 'PASS'


def test_frontend_deep_link_stale_response_duration_and_filtered_groups(http, tmp_path):
    legacy('linked', state='failed', cleanup_state='pending', duration_sec=18)
    status, _, html = http('/web?source=b&run=linked')
    assert status == 200
    status, headers, app = http('/static/app.js')
    assert status == 200 and headers['Cache-Control'] == 'no-store'
    app_path = tmp_path / 'app.js'
    app_path.write_bytes(app)
    node_test(tmp_path, NODE_DOM + r"""
const code = fs.readFileSync(process.argv[2], 'utf8');
const originalQuery = document.querySelector;
document.querySelector = selector => selector.startsWith('meta') ? {content: process.argv[3]} : originalQuery(selector);
const calls = [];
const pending = new Map();
const payloads = [];
const rows = [
  {source: 'b', id: 'kept', chain_key: 'chain', preview: 'needle'},
  {source: 'b', id: 'filtered-by-query', chain_key: 'chain', preview: 'haystack'},
  {source: 'a', id: 'filtered-by-source', chain_key: 'chain', preview: 'needle'},
];
const detail = (id, cleanup_state = 'not_needed') => ({
  id, source: 'b', state: 'failed', elapsed_sec: null, status_detail: {cleanup_state, duration_sec: 18},
});
const response = data => ({ok: true, json: async () => data});
const location = {pathname: '/web', search: '?source=b&run=linked'};
let confirmation;
const ctx = vm.createContext({
  document, location, URLSearchParams, setInterval() {}, setTimeout() {}, clearTimeout() {},
  window: {addEventListener() {}, confirm(text) { confirmation = text; return true; }},
  fetch(url, options) {
    calls.push(url);
    if (url.startsWith('/api/runs')) return Promise.resolve(response({runs: rows}));
    if (url === '/api/cancel') {
      payloads.push(JSON.parse(options.body));
      assert.ok(options.headers['X-WCC-Cancel-Token']);
      return Promise.resolve(response({cleanup_status: 'terminated_verified'}));
    }
    const id = new URLSearchParams(url.split('?')[1]).get('id');
    if (id === 'linked' || id === 'new') return Promise.resolve(response(detail(id, 'pending')));
    return new Promise(resolve => pending.set(id, resolve));
  },
});
vm.runInContext(code, ctx);
(async () => {
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(calls[0], '/api/run?source=b&id=linked');
  assert.match(elements.get('detail-sub').innerHTML, /18s/);
  assert.equal(elements.get('btn-cancel').hidden, false);
  assert.equal(elements.get('btn-cancel').textContent, '重试清理');
  assert.doesNotMatch(elements.get('run-list').innerHTML, /chain-heading/);
  vm.runInContext("state.filterSource = 'b'; state.query = 'needle'", ctx);
  elements.get('chain-view').listeners.get('change')({target: {value: 'chain'}});
  const html = elements.get('run-list').innerHTML;
  assert.equal((html.match(/class="chain-heading"/g) || []).length, 1);
  assert.match(html, /b:kept/);
  assert.doesNotMatch(html, /filtered-by-query|filtered-by-source/);
  const old = vm.runInContext("loadDetail('b', 'old')", ctx);
  assert.equal(elements.get('btn-cancel').hidden, true);
  await vm.runInContext("loadDetail('b', 'new')", ctx);
  pending.get('old')(response(detail('old')));
  await old;
  assert.match(elements.get('detail-title').innerHTML, /new/);
  await elements.get('btn-cancel').listeners.get('click')();
  assert.match(confirmation, /b:new/);
  assert.deepEqual(payloads, [{source: 'b', id: 'new'}]);
  console.log('PASS');
})().catch(error => { console.error(error); process.exitCode = 1; });
""", app_path, viewer.CANCEL_CSRF_TOKEN)


def test_mv3_polling_storage_dedup_and_notification_click(tmp_path):
    node_test(tmp_path, r"""
const code = fs.readFileSync('chrome-extension/background.js', 'utf8');
const listeners = {};
const on = key => ({addListener(fn) { listeners[key] = fn; }});
const notices = [];
const requests = [];
const opened = [];
const alarms = [];
let summary;
let fetchImpl;
const chrome = {
  storage: {local: {
    async get() { return {wccWebStatus: summary}; },
    async set(value) { summary = value.wccWebStatus; },
  }},
  alarms: {
    onAlarm: on('alarm'),
    async get() { return alarms[0]; },
    async create(name, options) { alarms.push([name, options.periodInMinutes]); },
  },
  runtime: {onInstalled: on('installed'), onStartup: on('startup'), onMessage: on('message')},
  webNavigation: {onHistoryStateUpdated: on('navigate')},
  notifications: {
    onClicked: on('notification'),
    async create(id, options) {
      assert.ok(summary.notifiedIds.includes(id.slice('wcc-done-'.length)));
      notices.push([id, options]);
    },
  },
  tabs: {create(options) { opened.push(options.url); }},
};
const wake = () => {
  const ctx = vm.createContext({
    chrome, URLSearchParams, AbortSignal, console, crypto: require('node:crypto').webcrypto,
    fetch(url) { requests.push(new URL(url)); return fetchImpl(); },
  });
  vm.runInContext(code, ctx);
  return ctx;
};
const tick = () => new Promise(resolve => setImmediate(resolve));
const terminal = (id, finished_ts) => ({
  id, finished_ts, source: 'b', channel: 'wsl', model: 'fixture', effort: 'medium',
  state: 'succeeded', duration_sec: 2.5,
});
const response = completed => ({
  ok: true, json: async () => ({active: {running: 2, starting: 1, queued: 1}, server_ts: 100, completed}),
});
(async () => {
  const first = wake();
  await tick();
  assert.deepEqual(alarms, [['wcc-web-status', 1]]);
  assert.ok(listeners.alarm && listeners.startup && listeners.installed && listeners.notification);
  fetchImpl = async () => response([terminal('prev', 10)]);
  listeners.alarm({name: 'wcc-web-status'});
  await tick();
  assert.equal(summary.lastCursorTs, 10);
  assert.equal(summary.lastCursorId, 'prev');
  assert.equal(notices.length, 0);
  let release;
  fetchImpl = () => new Promise(resolve => { release = resolve; });
  const single = vm.runInContext('pollStatus()', first);
  await tick();
  listeners.alarm({name: 'wcc-web-status'});
  await tick();
  assert.equal(requests.length, 2);
  assert.equal(requests[1].searchParams.get('since_id'), 'prev');
  release(response([terminal('succ', 10)]));
  await single;
  assert.equal(summary.lastCursorId, 'succ');
  assert.equal(notices[0][0], 'wcc-done-succ');
  assert.equal(notices[0][1].iconUrl, 'icon.png');
  assert.match(notices[0][1].message, /wsl.*fixture\/medium.*2.5s/);
  listeners.notification('wcc-done-succ');
  assert.equal(opened[0], 'http://127.0.0.1:18765/web?source=b&run=succ');
  const resumed = wake();
  fetchImpl = async () => response([terminal('succ', 10), terminal('new', 11)]);
  await vm.runInContext('pollStatus()', resumed);
  assert.equal(requests.at(-1).searchParams.get('since_id'), 'succ');
  assert.deepEqual(notices.map(n => n[0]), ['wcc-done-succ', 'wcc-done-new']);
  fetchImpl = async () => response(Array.from({length: 130}, (_, i) => terminal('more' + i, 12 + i)));
  // Check bounded state with a large batch while recording each new ID before notification.
  await vm.runInContext('pollStatus()', resumed);
  assert.equal(summary.notifiedIds.length, 128);
  assert.equal(summary.active.running, 2);
  console.log('PASS');
})().catch(error => { console.error(error); process.exitCode = 1; });
""")


def test_extension_status_dot_and_fill_keeps_drafts_without_sending(tmp_path):
    node_test(tmp_path, NODE_DOM + r"""
const raw = fs.readFileSync('chrome-extension/content.js', 'utf8');
const code = raw.replace('  loadPrefs(() => {', '  globalThis.testState = state;\n  loadPrefs(() => {');
let toggle, root, onStorage, editor;
let writes = 0;
document.getElementById = () => null;
document.createElement = () => element();
document.querySelectorAll = () => editor ? [editor] : [];
document.body.append = (button, panel) => { toggle = button; root = panel; };
const chrome = {
  storage: {
    local: {get(keys, callback) { callback({}); }},
    onChanged: {addListener(fn) { onStorage = fn; }},
  },
  runtime: {onMessage: {addListener() {}}, sendMessage(msg, done) {
    assert.equal(msg.type, 'WCC_WORKTREE_PICKER');
    done({ok: true, items: []});
  }},
};
const ctx = vm.createContext({
  chrome, document, Option: function () {}, Event: function(type) { this.type = type; },
  crypto: require('node:crypto').webcrypto, location: {pathname: '/app'}, window: {addEventListener() {}},
});
vm.runInContext(code, ctx);
const fill = root.querySelector('#wcc-fill-progress').listeners.get('click');
const update = newValue => onStorage({wccWebStatus: {newValue}}, 'local');
update({active: {starting: 1}});
assert.equal(toggle.dataset.runStatus, 'running');
update({active: {}, lastState: 'succeeded'});
assert.equal(toggle.dataset.runStatus, 'done');
update({active: {}, lastState: 'failed'});
assert.equal(toggle.dataset.runStatus, 'failed');
fill();
assert.match(root.querySelector('#wcc-footer').textContent, /未找到/);
editor = {
  ...element(), tagName: 'TEXTAREA', value: '草稿',
  closest: () => null,
  dispatchEvent(event) { assert.equal(event.type, 'input'); writes++; },
};
fill();
assert.equal(editor.value, '草稿');
assert.equal(writes, 0);
editor.value = '';
ctx.testState.injecting = true;
fill();
assert.equal(editor.value, '');
ctx.testState.injecting = false;
fill();
assert.equal(editor.value, '查进度');
assert.equal(writes, 1);
console.log('PASS');
""")


@pytest.fixture
def detached_fixture(tmp_path):
    assert os.name == 'nt' and shutil.which('wsl.exe'), 'Windows and the configured WSL distro are required'
    tools = tmp_path / 'tools'
    tools.mkdir()
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    fixture = tmp_path / 'codex_fixture.py'
    fixture.write_text(
        '''import json, os, subprocess, sys, time
from pathlib import Path
root = Path(sys.argv[1])
name = sys.stdin.read().strip()
if name == 'cancel-tree':
    program = "from pathlib import Path; import os,time; Path('descendant').write_text(str(os.getpid())); time.sleep(40); Path('escaped').touch()"
    proc = subprocess.Popen([sys.executable, '-B', '-c', program], cwd=root)
    proc.wait(timeout=41)
else:
    (root / name).touch()
    if name == 'owner':
        until = time.monotonic() + 20
        while not (root / 'release').exists():
            if time.monotonic() > until:
                sys.exit(1)
            time.sleep(.05)
print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':name}}))
print(json.dumps({'type':'turn.completed'}))
''', encoding='utf-8',
    )
    script = tools / 'commander_cli.py'
    for helper in ('worktree_state.py', 'windows_job.py'):
        shutil.copyfile(ROOT / helper, tools / helper)
    source = (ROOT / script.name).read_text(encoding='utf-8')
    win = f'cmd = [sys.executable, "-B", {str(fixture)!r}, meta["cwd"]]'
    linux = f'"/usr/bin/python3", "-B", {cli.to_wsl_path(str(fixture))!r}, meta["cwd"]'
    script.write_text(source.replace('cmd = [find_win_codex(), *options]', win)
                      .replace('WSL_CODEX_BIN, *options]', linux + ']'), encoding='utf-8')

    def command(*args, expected=0):
        proc = subprocess.run([sys.executable, '-B', '-X', 'utf8', str(script), *map(str, args)],
                              cwd=workspace, capture_output=True, encoding='utf-8', timeout=30)
        assert proc.returncode == expected, (args, proc.stdout, proc.stderr)
        return json.loads(proc.stdout)

    def submit(channel, name, *options):
        return command('exec-launch', '--channel', channel, '--cwd', workspace, '--prompt', name,
                       '--request-id', name, '--deadline', '50', *options)

    def await_check(run_id, state='succeeded'):
        stop = time.monotonic() + 14
        while True:
            result = command('exec-check', '--run-id', run_id)
            if result['state'] == state:
                return result
            assert result['state'] not in cli.TERMINAL_STATES and time.monotonic() < stop, result
            time.sleep(.1)

    return SimpleNamespace(command=command, submit=submit, workspace=workspace,
                           await_check=await_check, tools=tools)


def wait_file(path):
    stop = time.monotonic() + 12
    while not path.is_file() and time.monotonic() < stop:
        time.sleep(.05)
    assert path.is_file(), path


@pytest.mark.parametrize('first_channel,second_channel', [('win', 'wsl'), ('wsl', 'win')])
def test_real_detached_queue_handoff(detached_fixture, first_channel, second_channel):
    fixture = detached_fixture
    owner = fixture.submit(first_channel, 'owner')
    try:
        wait_file(fixture.workspace / 'owner')
        queued = fixture.submit(second_channel, 'next', '--queue-on-lock')
        assert queued['receipt_status'] == 'queued' and queued['depends_on_run_id'] == owner['run_id']
        assert not (fixture.workspace / 'next').exists()
    finally:
        (fixture.workspace / 'release').touch()
    assert isinstance(fixture.await_check(owner['run_id'])['finished_ts'], float)
    stop = time.monotonic() + 14
    while True:
        receipt = fixture.command('exec-queue-list')['queued_launches'][0]
        if receipt['state'] == 'launched':
            break
        assert receipt['state'] == 'queued' and time.monotonic() < stop, receipt
        time.sleep(.1)
    final = fixture.await_check(receipt['launched_run_id'])
    assert final['channel'] == second_channel and isinstance(final['finished_ts'], float)
    assert (fixture.workspace / 'next').exists()


@pytest.mark.parametrize('channel', ['win', 'wsl'])
def test_real_detached_cancel_confirms_descendant_exit(detached_fixture, channel):
    fixture = detached_fixture
    run = fixture.submit(channel, 'cancel-tree')
    marker = fixture.workspace / 'descendant'
    try:
        wait_file(marker)
        descendant = int(marker.read_text())
    finally:
        result = fixture.command('exec-cancel', '--run-id', run['run_id'])
    assert result['cancelled'] and result['cleanup_state'] == 'verified'
    if channel == 'wsl':
        assert result['wsl_detail']['terminated']
        # Reaching the Linux kernel via WSL also verifies the descendant exited.
        probe = subprocess.run(
            ['wsl.exe', '-d', cli.WSL_DISTRO, '--', '/bin/cat', f'/proc/{descendant}/stat'],
            timeout=8, capture_output=True,
        )
        assert probe.returncode == 1 or probe.stdout.rsplit(b')', 1)[1].split()[0] == b'Z', probe.stdout
    else:
        assert not cli.get_win_process_info(descendant)[0]
    assert not (fixture.workspace / 'escaped').exists()
    assert fixture.await_check(run['run_id'], 'cancelled')['finished_ts']


def test_real_wsl_guard_blocks_late_start(tmp_path):
    marker = uuid.uuid4().hex
    result = cli.clean_wsl_run(tmp_path, {'wsl_run_token': marker})
    assert result['terminated']
    ignored = tmp_path / 'must-not-start'
    start = cli.wsl_guard_command('start', tmp_path, marker)
    proc = subprocess.run([*start, '/usr/bin/touch', cli.to_wsl_path(str(ignored))],
                          timeout=8, capture_output=True)
    assert proc.returncode == 125 and not ignored.exists(), proc.stderr
