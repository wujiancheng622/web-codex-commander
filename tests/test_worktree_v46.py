"""Isolated native Git, detached worker, and loopback API acceptance tests."""
from contextlib import closing
import http.client
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import uuid

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import commander_cli as cli
import pipeline_runner
import runs_viewer as viewer
import worktree_state as wt


class Isolated:
    def __init__(self, tmp, monkeypatch):
        assert os.environ.get('WCC_DISABLE_AUTO_VIEWER') == '1'
        assert Path(os.environ['WCC_WORKTREES_ROOT']).resolve().is_relative_to(Path(os.environ['TEMP']).resolve())
        self.tmp = tmp
        self.repo = tmp / 'repo'
        self.tools = tmp / 'tools'
        self.repo.mkdir()
        self.tools.mkdir()
        self.git(self.repo, 'init', '-b', 'main')
        self.git(self.repo, 'config', 'user.name', 'WCC fixture')
        self.git(self.repo, 'config', 'user.email', 'fixture@example.invalid')
        (self.repo / 'base.txt').write_text('base\n')
        self.git(self.repo, 'add', 'base.txt')
        self.git(self.repo, 'commit', '-m', 'fixture')
        for file in ('commander_cli.py', 'worktree_state.py', 'windows_job.py'):
            shutil.copyfile(ROOT / file, self.tools / file)
        self.db = self.tools / 'commander_state.sqlite3'
        self.runs = self.tools / 'runs'
        monkeypatch.setattr(cli, 'STATE_DB', self.db)
        monkeypatch.setattr(cli, 'RUNS_DIR', self.runs)
        monkeypatch.setattr(viewer, 'RUNS_DIR', self.runs)
        monkeypatch.setattr(viewer, 'CAPTURES_DIR', self.runs / '_user_captures')
        monkeypatch.setattr(viewer, 'PILOT_MANUAL_RUNS_DIR', tmp / 'manual-runs')
        monkeypatch.setenv('WCC_WORKTREE_ALLOWED_ROOTS', str(self.repo))
        monkeypatch.setenv('WCC_WORKTREES_ROOT', str(tmp / 'managed'))
        self.worker = tmp / 'fixture_worker.py'
        self.worker.write_text(
            "import json,os,subprocess,sys,time\n"
            "from pathlib import Path\n"
            "mode=sys.stdin.read()\n"
            "if mode.startswith('child'):\n"
            " p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'])\n"
            " (Path(os.environ['WCC_TEST_MARKERS'])/(Path.cwd().name+'.pid')).write_text(str(p.pid))\n"
            " if mode.endswith('fail'): sys.exit(7)\n"
            " time.sleep(3)\n"
            "print(json.dumps(dict(type='item.completed',item=dict(type='agent_message',text='fixture'))))\n"
            "print(json.dumps(dict(type='turn.completed')))\n",
            encoding='utf-8',
        )
        monkeypatch.setenv('WCC_TEST_WORKER_CMD', json.dumps([sys.executable, '-B', str(self.worker)]))
        monkeypatch.setenv('WCC_TEST_MARKERS', str(tmp))

    @staticmethod
    def git(cwd, *args):
        env = wt.git_env()
        env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull)
        done = subprocess.run(['git.exe', *args], cwd=cwd, env=env, capture_output=True,
                              text=True, encoding='utf-8', timeout=12, **cli.hidden_process_options())
        assert done.returncode == 0, (args, done.stdout, done.stderr)
        return done.stdout.strip()

    def command(self, *args, expected=0):
        proc = subprocess.run([sys.executable, '-B', '-X', 'utf8', str(self.tools / 'commander_cli.py'), *map(str, args)],
                              cwd=self.tmp, capture_output=True, encoding='utf-8', timeout=30)
        assert proc.returncode == expected, (args, proc.stdout, proc.stderr)
        return json.loads(proc.stdout)

    def route(self, name='aaa', target='new', scope='web_skill', expected=0, extra=(), repo=None, channel='auto'):
        return self.command('worktree-route', '--repo', repo or self.repo, '--caller-scope', scope,
                            '--directive-header', f'[CODEX_ROUTE_DIRECTIVE channel={channel} req=wcc_wt_abc_{name} wt={target}]',
                            *extra, expected=expected)

    def launch(self, row, name, text='success', *args, expected=0):
        return self.command('exec-launch', '--channel', 'win', '--caller-scope', 'web_skill', '--request-id',
                            'wcc_wt_abc_' + name, '--worktree-id', row['worktree_id'], '--prompt', text,
                            *args, expected=expected)

    def snapshot(self, row, operation_id=None):
        with wt.Git() as git:
            return {**wt.snapshot(row, git), 'operation_id': operation_id or uuid.uuid4().hex}

    def status(self, receipt):
        with closing(cli.open_state(read_only=True)) as db:
            row = cli.run_record(db, receipt['run_id'])
            return json.loads(row['status_json'])

    def wait_for(self, predicate, timeout=16):
        stop = time.monotonic() + timeout
        while time.monotonic() < stop:
            if value := predicate():
                return value
            time.sleep(.05)
        raise AssertionError('Fixture did not reach the expected state')

    def terminal(self, receipt):
        return self.wait_for(lambda: (s if (s := self.status(receipt))['state'] in cli.TERMINAL_STATES else None))


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    return Isolated(tmp_path, monkeypatch)


def test_old_schema_without_mutation_and_phase2(isolated):
    with sqlite3.connect(isolated.db) as db:
        db.executescript(cli.STATE_SCHEMA)
        schemas = {table: db.execute(f'PRAGMA table_info({table})').fetchall() for table in ('runs', 'queued_launches')}
    assert isolated.command('worktree-list') == {'initialized': False, 'items': []}
    assert isolated.command('worktree-create', '--repo', '/home/fixture', expected=2)['error']['code'] == 'wsl_worktree_not_enabled_v46'
    denied = isolated.command('exec-launch', '--channel', 'win', '--strict-push-sandbox', expected=2)
    assert denied['error']['code'] == 'strict_push_sandbox_unavailable'
    row = isolated.route()
    snapshot = isolated.snapshot(row)
    flags = [value for key, val in snapshot.items() for value in ('--' + key.replace('_', '-'), str(val))]
    for command, flag, code in [('merge', ['--mode', 'squash'], 'unsupported_merge_mode_v46'),
                                ('remove', ['--delete-branch'], 'delete_branch_not_enabled_v46')]:
        assert isolated.command('worktree-' + command, *flags, *flag, expected=2)['error']['code'] == code
    with sqlite3.connect(isolated.db) as db:
        assert db.execute('SELECT version FROM schema_migrations').fetchall() == [(46,)]
        assert all(db.execute(f'PRAGMA table_info({table})').fetchall() == before for table, before in schemas.items())


def test_capsule_route_and_launch_gate(isolated):
    first = isolated.route(target='new:fixture')
    assert first['slug'] == 'fixture' and first['status'] == 'active'
    alias = cli.to_wsl_path(str(isolated.repo))
    assert isolated.route(target='new:fixture', repo=alias)['deduplicated']
    assert isolated.route(target='new:changed', expected=2)['error']['code'] == 'request_id_conflict'
    assert isolated.route('bad', 'new', expected=2, channel='manual_mcp')['error']['code'] == 'incompatible_channel_for_worktree'
    assert isolated.route('bbb', first['worktree_id'])['worktree_id'] == first['worktree_id']
    assert isolated.route('bbb', first['worktree_id'], scope='desktop_skill')['worktree_id'] == first['worktree_id']
    for extra, code in [([], 'worktree_required_for_wt_request'),
                        (['--worktree-id', first['worktree_id']], 'worktree_route_mismatch'),
                        (['--worktree-id', first['worktree_id'], '--cwd', isolated.repo], 'mutually_exclusive_cwd_and_worktree'),
                        (['--worktree-id', 'wt_' + '0' * 32, '--caller-scope', 'web_skill'], 'worktree_route_mismatch')]:
        result = isolated.command('exec-launch', '--channel', 'win', '--request-id', 'wcc_wt_abc_aaa',
                                  '--prompt', 'fixture', *extra, expected=2)
        assert result['error']['code'] == code
    for invalid in ('wt=new', 'req=wcc_wt_abc_a', 'req=wcc_abc_a wt=new',
                    'req=wcc_wt_abc_a wt=new wt=new', 'req=wcc_wt_abc_a wt=',
                    'req=wcc_wt_abc_a\nwt=new', 'req=wcc_wt_abc_a wt=new:' + 'a' * 33):
        with pytest.raises(cli.CliError, match='routing|Worktree'):
            wt.parse_directive('[CODEX_ROUTE_DIRECTIVE ' + invalid + ']')
    receipt = isolated.launch(first, 'aaa')
    names = ('worktree_id', 'creation_generation', 'worktree_path')
    assert all(receipt[key] == first[key] for key in names)
    assert isolated.launch(first, 'aaa')['deduplicated']
    assert isolated.terminal(receipt)['cleanup_state'] == 'verified'


def test_fast_forward_snapshot_remove_and_replay(isolated):
    row = isolated.route()
    path = Path(row['worktree_path'])
    (path / 'feature.txt').write_text('feature\n')
    isolated.git(path, 'add', 'feature.txt')
    isolated.git(path, 'commit', '-m', 'feature')
    snap = isolated.snapshot(row)
    bad = {**snap, 'expected_revision': row['revision'] + 1}
    with pytest.raises(cli.CliError) as error:
        wt.lifecycle('merge', bad)
    assert error.value.details['http_status'] == 409
    merge = wt.lifecycle('merge', snap)
    assert merge['status'] == 'merged' and merge['merged_result_oid'] == snap['expected_source_oid']
    remove = isolated.snapshot(merge)
    result = wt.lifecycle('remove', remove)
    assert result['status'] == 'removed'
    assert not path.exists() and not Path(row['git_admin_dir']).exists()
    assert isolated.git(isolated.repo, 'rev-parse', row['branch_ref']) == snap['expected_source_oid']
    assert wt.lifecycle('merge', snap)['deduplicated'] and wt.lifecycle('remove', remove)['deduplicated']
    with pytest.raises(cli.CliError) as error:
        wt.lifecycle('merge', bad)
    assert error.value.code == 'operation_id_conflict'


def test_gitlinks_in_requested_base_and_external_filter(isolated):
    oid = isolated.git(isolated.repo, 'rev-parse', 'HEAD')
    isolated.git(isolated.repo, 'checkout', '-b', 'with-link')
    isolated.git(isolated.repo, 'update-index', '--add', '--cacheinfo', f'160000,{oid},sub')
    isolated.git(isolated.repo, 'commit', '-m', 'submodule entry')
    isolated.git(isolated.repo, 'checkout', 'main')
    assert isolated.route(extra=('--base', 'with-link'), expected=2)['error']['code'] == 'submodule_unsupported'
    isolated.git(isolated.repo, 'config', 'filter.fixture.process', 'never-run-fixture')
    assert isolated.route(expected=2)['error']['code'] == 'unsafe_git_config'
    env = wt.git_env(worker=True)
    assert all(env[key] == val for key, val in [('GIT_ALLOW_PROTOCOL', ''), ('GIT_TERMINAL_PROMPT', '0'), ('GIT_SSH_COMMAND', 'false')])
    # Local transport only. The destination is inside this disposable fixture.
    rejected = subprocess.run(['git.exe', 'push', str(isolated.tmp / 'never-created'), 'HEAD'],
                              cwd=isolated.repo, env=env, capture_output=True, timeout=5)
    assert rejected.returncode and b"transport 'file' not allowed" in rejected.stderr


@pytest.mark.parametrize('kind,checkpoint', [('merge', 'preparing'), ('merge', 'unchanged'), ('merge', 'landed'),
                                               ('remove', 'landed'), ('remove', 'checkout_missing'),
                                               ('remove', 'admin_missing'), ('remove', 'recreated_admin')])
def test_recover_frozen_operation(isolated, kind, checkpoint):
    row = isolated.route()
    path, admin = Path(row['worktree_path']), Path(row['git_admin_dir'])
    if kind == 'merge':
        (path / 'feature').write_text('feature')
        isolated.git(path, 'add', 'feature')
        isolated.git(path, 'commit', '-m', 'feature')
    snap = isolated.snapshot(row)
    operation_id = snap['operation_id']
    with cli.state_transaction() as db:
        wt.write_operation(db, row, snap, kind, 'fixture')
        db.execute('UPDATE worktree_operations SET phase=?,owner_pid=99999999,owner_ctime=1 WHERE operation_id=?',
                   ('preparing' if checkpoint == 'preparing' else 'landing', operation_id))
    if kind == 'merge' and checkpoint == 'landed':
        isolated.git(isolated.repo, 'merge', '--ff-only', snap['expected_source_oid'])
    if kind == 'remove' and checkpoint == 'landed':
        isolated.git(isolated.repo, 'worktree', 'remove', str(path))
    if checkpoint in ('checkout_missing', 'recreated_admin'):
        shutil.rmtree(path)
    if checkpoint == 'admin_missing':
        shutil.rmtree(admin)
    if checkpoint == 'recreated_admin':
        saved = admin.with_name('saved-admin')
        admin.rename(saved)
        shutil.copytree(saved, admin)
    result = wt.recover(operation_id)
    expected = 'failed' if checkpoint in ('preparing', 'unchanged') else 'needs_recovery' if checkpoint == 'recreated_admin' else 'succeeded'
    assert result['phase'] == expected, result
    if expected == 'succeeded':
        assert wt.recover(operation_id)['deduplicated']


def test_same_path_recreation_rejected(isolated):
    row = isolated.route()
    path = Path(row['worktree_path'])
    original = path.with_name(path.name + '-original')
    path.rename(original)
    shutil.copytree(original, path)
    result = isolated.launch(row, 'aaa', expected=2)
    assert result['error']['code'] == 'worktree_identity_mismatch'


def test_fifo_concurrency_legacy_subdirectory_and_lifecycle_barrier(isolated):
    first, second = isolated.route('aaa'), isolated.route('bbb')
    for name in ('ccc', 'ddd', 'eee'):
        isolated.route(name, first['worktree_id'])
    active = isolated.launch(first, 'aaa', 'child', '--task-mode', 'readonly')
    other = isolated.launch(second, 'bbb', 'child', '--task-mode', 'review')
    isolated.wait_for(lambda: all(isolated.status(run).get('child_pid') for run in (active, other)))
    assert all(isolated.status(run)['state'] == 'running' for run in (active, other))
    one = isolated.launch(first, 'ccc', 'success', '--queue-on-lock')
    two = isolated.launch(first, 'ddd', 'success', '--queue-on-lock')
    assert one['state'] == two['state'] == 'queued'
    assert isolated.launch(first, 'eee', expected=2)['error']['code'] == 'workspace_busy'
    subdir = Path(first['worktree_path']) / 'subdir'
    subdir.mkdir()
    denied = isolated.command('exec-launch', '--channel', 'win', '--cwd', subdir, '--task-mode', 'review',
                              '--prompt', 'fixture', expected=2)
    assert denied['error']['code'] == 'workspace_busy'
    assert isolated.route('fff', expected=2)['error']['code'] == 'worktree_busy'
    with pytest.raises(cli.CliError) as error:
        pipeline_runner.writable_process([sys.executable, '-c', 'pass'], subdir, 'fixture', 5)
    assert error.value.code == 'workspace_locked'
    isolated.terminal(other)
    def queue_results():
        with closing(cli.open_state(read_only=True)) as db:
            rows = [cli.get_queued_launch(db, job['queue_id']) for job in (one, two)]
            if all(row['status'] == 'launched' for row in rows):
                return [cli.run_record(db, row['launched_run_id']) for row in rows]
    rows = isolated.wait_for(queue_results)
    assert rows[0]['created_ts'] < rows[1]['created_ts']
    for row in rows:
        assert isolated.terminal(dict(run_id=row['run_id']))['cleanup_state'] == 'verified'


@pytest.mark.parametrize('mode,expected', [('childfail', 'failed'), ('child', 'timed_out'), ('cancel', 'cancelled')])
def test_detached_job_proves_descendants_exited(isolated, mode, expected):
    row = isolated.route()
    launched = isolated.launch(row, 'aaa', 'child' if mode == 'cancel' else mode,
                               '--deadline', '1' if mode == 'child' else '15')
    marker = isolated.tmp / (row['worktree_id'] + '.pid')
    isolated.wait_for(marker.exists)
    child = int(marker.read_text())
    if mode == 'cancel':
        cancelled = isolated.command('exec-cancel', '--run-id', launched['run_id'])
        assert cancelled['cancelled']
    result = isolated.terminal(launched)
    assert result['state'] == expected and result['cleanup_state'] == 'verified' and result['job_active_processes'] == 0
    assert not cli.get_win_process_info(child)[0]


def test_pipeline_job_reaps_descendant_and_releases_workspace(isolated):
    row = isolated.route()
    cwd = Path(row['worktree_path'])
    program = ("import subprocess,sys; p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']); "
               "print(p.pid); sys.exit(7)")
    result = pipeline_runner.writable_process([sys.executable, '-c', program], cwd, 'fixture', 10)
    assert result.returncode == 7 and not cli.get_win_process_info(int(result.stdout))[0]
    with closing(cli.open_state(read_only=True)) as db:
        assert cli.workspace_blocker(db, cli.workspace_key(str(cwd))) is None
        saved = cli.run_record(db, 'pipeline-shell-fixture')
        assert saved['cleanup_state'] == 'verified'


def test_worker_exception_after_spawn_still_verifies_accounting(isolated, monkeypatch):
    row = isolated.route()
    def spawn(*_):
        return type('FixtureLauncher', (), {'pid': os.getpid()})()
    monkeypatch.setattr(cli, 'spawn_detached', spawn)
    receipts = []
    monkeypatch.setattr(cli, 'emit_json', receipts.append)
    args = cli.build_parser().parse_args(['exec-launch', '--channel', 'win', '--caller-scope', 'web_skill',
        '--request-id', 'wcc_wt_abc_aaa', '--worktree-id', row['worktree_id'], '--prompt', 'childfail'])
    cli.cmd_exec_launch(args)
    receipt = receipts[0]
    def fail_decode(_):
        raise RuntimeError('fixture after child start')
    monkeypatch.setattr(cli, 'decode_codex_jsonl', fail_decode)
    cli.cmd_exec_worker(cli.build_parser().parse_args(['exec-worker', '--run-dir', receipt['run_dir']]))
    marker = isolated.tmp / (row['worktree_id'] + '.pid')
    assert not cli.get_win_process_info(int(marker.read_text()))[0]
    result = isolated.status(receipt)
    assert result['state'] == 'failed' and result['cleanup_state'] == 'verified'
    assert 'fixture after child start' in result['error']


def test_abnormal_worker_exit_keeps_checkout_locked(isolated):
    row = isolated.route()
    isolated.route('bbb', row['worktree_id'])
    receipt = isolated.launch(row, 'aaa', 'child')
    marker = isolated.tmp / (row['worktree_id'] + '.pid')
    isolated.wait_for(marker.exists)
    status = isolated.status(receipt)
    assert status['worker_pid'] != os.getpid() and cli.is_pid_alive(status['worker_pid'], status['worker_ctime'])[0]
    os.kill(status['worker_pid'], signal.SIGTERM)
    isolated.wait_for(lambda: not cli.get_win_process_info(int(marker.read_text()))[0])
    assert isolated.status(receipt)['cleanup_state'] == 'failed'
    assert isolated.launch(row, 'bbb', expected=2)['error']['code'] == 'workspace_busy'
    assert isolated.route('ccc', expected=2)['error']['code'] == 'worktree_busy'


def test_rounds_group_by_worktree_and_chain():
    rows = [{'id': key, 'worktree_id': tree, 'chain_id': 'shared', 'source': 'b', 'created_ts': stamp}
            for key, tree, stamp in [('x', 'one', 1), ('y', 'two', 2), ('z', 'one', 3)]]
    viewer.assign_chain_keys(rows)
    assert [row['split_index'] for row in rows] == [1, 1, 2]
    assert rows[0]['chain_key'] == rows[2]['chain_key'] != rows[1]['chain_key']


@pytest.fixture
def service(isolated):
    with ThreadingHTTPServer(('127.0.0.1', 0), viewer.AuditViewerHandler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        host = f'127.0.0.1:{server.server_port}'
        auth = {'X-WCC-Cancel-Token': viewer.CANCEL_CSRF_TOKEN}
        def call(path, *, headers=None, method='GET', data=None):
            conn = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=18)
            try:
                conn.request(method, path, headers=headers or {}, body=json.dumps(data) if data is not None else None)
                result = conn.getresponse()
                body = result.read()
                return result.status, dict(result.getheaders()), json.loads(body) if 'json' in result.getheader('Content-Type', '') else body
            finally:
                conn.close()
        yield call, host, auth
        server.shutdown()
        thread.join()


def test_api_auth_pagination_bounded_diff_and_durable_post(isolated, service, monkeypatch):
    call, host, auth = service
    row = isolated.route('aaa')
    other = isolated.route('bbb')
    ident = row['worktree_id']
    paths = ('/api/runs', '/api/run', '/api/worktrees', f'/api/worktree-diff?id={ident}', '/api/worktree-ops')
    for path in paths:
        assert call(path, headers={'Host': 'attacker.invalid', **auth})[0] == 403
    for path in paths[2:]:
        assert call(path)[0] == 403
        assert call(path, headers={**auth, 'Origin': 'http://not-local.invalid'})[0] == 403
    picker = '/api/worktrees?view=picker&status=active'
    extension = 'chrome-extension://' + 'a' * 32
    code, headers, first = call(picker + '&limit=1', headers={'Origin': extension})
    assert code == 200 and len(first['items']) == 1 and first['next_offset'] == 1
    assert all('path' not in key and 'run' not in key for key in first['items'][0])
    assert 'Access-Control-Allow-Origin' not in headers
    monkeypatch.setenv('WCC_EXTENSION_ORIGIN', extension)
    assert call(picker + '&id=' + ident, headers={'Origin': extension})[1]['Access-Control-Allow-Origin'] == extension
    assert call(picker + '&id=' + ident)[2]['items'][0]['worktree_id'] == ident
    wt_path = Path(row['worktree_path'])
    (wt_path / 'a.bin').write_bytes(b'\0' * 100)
    (wt_path / 'b.txt').write_text('x' * (140 * 1024))
    isolated.git(wt_path, 'add', '.')
    isolated.git(wt_path, 'commit', '-m', 'fixture')
    diff = call(f'/api/worktree-diff?id={ident}', headers=auth)
    assert diff[0] == 200 and diff[2]['truncated'] and len(diff[2]['diff'].encode('utf-8')) <= 128 * 1024
    assert any('a.bin' in summary for summary in diff[2]['binary_files'])
    full = call('/api/worktrees?view=full', headers=auth)
    assert full[0] == 200 and all(item['verification'] == 'verified' for item in full[2]['items'])
    snapshot = isolated.snapshot(row)
    post = {**auth, 'Origin': 'http://' + host, 'Content-Type': 'application/json'}
    assert call('/api/worktree-merge', headers=post, method='POST', data={**snapshot, 'force': True})[0] == 400
    assert call('/api/worktree-merge', headers=post, method='POST', data={**snapshot, 'expected_revision': 99})[0] == 409
    code, _, receipt = call('/api/worktree-merge', headers=post, method='POST', data=snapshot)
    assert code == 202 and receipt['operation_id'] == snapshot['operation_id']
    def settled():
        result = call('/api/worktree-ops?operation_id=' + snapshot['operation_id'], headers=auth)
        assert result[0] == 200
        return result[2] if result[2]['phase'] in wt.TERMINAL else None
    assert isolated.wait_for(settled)['phase'] == 'succeeded'
    assert call(picker + '&id=' + other['worktree_id'])[2]['items']


def test_git_timeout_seals_job_and_full_probe_unknown(isolated, service, monkeypatch):
    row = isolated.route()
    original = wt.Git.run
    monkeypatch.setattr(wt.Git, 'run', lambda *args, **kwargs: wt.fail('git_probe_timeout', 'fixture', 1))
    call, _, auth = service
    code, _, result = call('/api/worktrees?view=full', headers=auth)
    assert code == 200 and result['items'][0]['verification'] == 'unknown'
    assert result['items'][0]['dirty_files'] is None and result['items'][0]['observed_ts'] > 0
    monkeypatch.setattr(wt.Git, 'run', original)
    with wt.Git(budget=0) as git, pytest.raises(cli.CliError) as failure:
        git.run(Path(row['worktree_path']), 'status')
    assert failure.value.code == 'git_probe_timeout'


def test_git_probe_budget_reaps_a_real_timed_out_process(isolated, monkeypatch):
    start = wt.Job.start
    pids = []
    def slow(job, argv, cwd, env, *streams):
        assert env['GIT_OPTIONAL_LOCKS'] == '0' and env['GIT_ALLOW_PROTOCOL'] == ''
        start(job, [sys.executable, '-c', 'import time; time.sleep(20)'], cwd, env, *streams)
        pids.append(job.pid)
    monkeypatch.setattr(wt.Job, 'start', slow)
    before = time.monotonic()
    with wt.Git(budget=1.2) as git, pytest.raises(cli.CliError) as failure:
        git.run(isolated.repo, 'status')
    assert failure.value.code == 'git_probe_timeout'
    assert time.monotonic() - before < 2.5 and pids
    assert not cli.get_win_process_info(pids[0])[0]


def test_headless_edge_csp_and_drawer(isolated, service):
    edge = Path(os.environ.get('ProgramFiles(x86)', r'C:\Program Files (x86)')) / 'Microsoft/Edge/Application/msedge.exe'
    if not edge.is_file():
        pytest.skip('Native Edge unavailable')
    row = isolated.route()
    slug = '<img src=x onerror="globalThis.wccXss = true">'
    with cli.state_transaction() as db:
        db.execute('UPDATE worktrees SET slug=? WHERE worktree_id=?', (slug, row['worktree_id']))
    _, host, _ = service
    result = subprocess.run(['node', str(ROOT / 'tests/check_viewer_edge_v46.mjs'), str(edge),
                             str(isolated.tmp / 'browser-profile'), 'http://' + host + '/web', slug],
                            capture_output=True, text=True, encoding='utf-8', timeout=35, **cli.hidden_process_options())
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'CSP: PASS (0 errors)' in result.stdout
