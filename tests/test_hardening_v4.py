"""V4 acceptance matrix using workspace-local fixtures and harmless processes."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import commander_cli as cli
import pipeline_runner as pipeline


def write_json(path, data):
    path.write_text(json.dumps(data), encoding='utf-8')
    return path


def command(cwd, script, *args):
    proc = subprocess.run([sys.executable, '-B', '-X', 'utf8', str(script), *map(str, args)],
                          cwd=cwd, capture_output=True, encoding='utf-8', timeout=30)
    try:
        return proc.returncode, json.loads(proc.stdout)
    except ValueError as exc:
        raise AssertionError(f'{proc.args}: exit={proc.returncode}\n{proc.stdout}\n{proc.stderr}') from exc


class HardeningV4(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=ROOT)
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name)
        self.runs = self.work / 'runs'
        self.db_path = self.work / 'commander_state.sqlite3'
        for target, value in (('RUNS_DIR', self.runs), ('STATE_DB', self.db_path)):
            patcher = patch.object(cli, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def launch_args(self, request='req', *extra):
        return cli.build_parser().parse_args(
            ['exec-launch', '--channel', 'win', '--cwd', str(self.work), '--request-id',
             request, '--prompt', 'test', *map(str, extra)],
        )

    def launch(self, args):
        with patch.object(cli, 'emit_json') as emit, patch.object(
            cli.subprocess, 'Popen', return_value=Mock(pid=os.getpid()),
        ) as spawn:
            cli.cmd_exec_launch(args)
        return emit.call_args.args[0], spawn.call_count

    def set_run(self, run_id, **changes):
        path = self.runs / run_id
        with cli.state_transaction() as db:
            _, status = cli.read_run(path, db)
            status.update(changes)
            cli.save_run_status(db, path, status)

    def expect_cli_error(self, code, func, *args):
        with self.assertRaises(cli.CliError) as ctx:
            func(*args)
        self.assertEqual((ctx.exception.code, ctx.exception.exit_code), (code, 2))
        return ctx.exception

    def test_T01_receipt_idempotency_and_payload(self):
        prompt = self.work / 'prompt.txt'
        raw = '  中文\r\n\n'.encode('utf-8')
        prompt.write_bytes(raw)
        args = self.launch_args('req', '--prompt-file', prompt)
        with patch.object(cli.subprocess, 'Popen', return_value=Mock(pid=os.getpid())) as spawn, \
                patch.object(cli, 'emit_json') as emit, ThreadPoolExecutor(2) as pool:
            list(pool.map(cli.cmd_exec_launch, [args, args]))
        receipts = [call.args[0] for call in emit.call_args_list]
        self.assertEqual(spawn.call_count, 1)
        self.assertEqual(sorted(r['deduplicated'] for r in receipts), [False, True])
        run_id = receipts[0]['run_id']
        self.assertEqual({r['run_id'] for r in receipts}, {run_id})
        self.assertEqual((self.runs / run_id / 'prompt.txt').read_bytes(), raw)
        with closing(cli.open_state(read_only=True)) as db:
            row = db.execute('SELECT * FROM request_receipts').fetchone()
            self.assertEqual(db.execute('PRAGMA journal_mode').fetchone()[0], 'wal')
            self.assertEqual(row['payload_hash'], cli.canonical_hash({
                'schema_version': 'v4', 'channel': 'win', 'cwd': os.path.normcase(str(self.work)),
                'model': cli.DEFAULT_MODEL, 'effort': cli.DEFAULT_EFFORT, 'deadline': 3600,
                'caller_scope': 'local_cli', 'permission_profile': 'dev_full', 'task_mode': 'default',
                'prompt_sha256': hashlib.sha256(raw).hexdigest(),
            }))
        alias = str(self.work) + os.sep + '.'
        same, count = self.launch(self.launch_args('req', '--cwd', alias, '--prompt', raw.decode()))
        self.assertEqual((same['run_id'], count), (run_id, 0))
        another = self.work / 'other'
        another.mkdir()
        variants = [('--prompt', 'different'), ('--effort', 'low'), ('--cwd', another)]
        for option, value in variants:
            changed = raw.decode() if option != '--prompt' else value
            with self.subTest(option=option), patch.object(cli.subprocess, 'Popen') as spawn:
                self.expect_cli_error('request_mismatch', cli.cmd_exec_launch,
                                      self.launch_args('req', '--prompt', changed, option, value))
                spawn.assert_not_called()
        prompt.write_text(' \n', encoding='utf-8')
        self.expect_cli_error('empty_input', cli.cmd_exec_launch, args)
        scoped, count = self.launch(self.launch_args('req', '--caller-scope', 'another',
                                                    '--task-mode', 'readonly'))
        self.assertEqual(count, 1)
        self.assertNotEqual(scoped['run_id'], run_id)

    def test_T02_workspace_lock_and_unreadable_pid(self):
        first, _ = self.launch(self.launch_args('writer', '--task-mode', 'build'))
        owner = first['run_id']
        candidate = self.launch_args('next-writer')
        with patch.object(cli.subprocess, 'Popen') as spawn:
            exc = self.expect_cli_error('workspace_locked', cli.cmd_exec_launch, candidate)
            self.assertEqual(exc.details['owner_run_id'], owner)
            self.set_run(owner, state='timed_out', cleanup_state='failed')
            # A manual overwrite of an exported status cannot release the SQLite lock.
            write_json(self.runs / owner / 'status.json', {'state': 'succeeded', 'cleanup_state': 'verified'})
            self.expect_cli_error('workspace_locked', cli.cmd_exec_launch, candidate)
            spawn.assert_not_called()
        reviewer, count = self.launch(self.launch_args('review', '--task-mode', 'review'))
        self.assertEqual(count, 1)
        self.assertNotEqual(reviewer['run_id'], owner)
        self.launch(self.launch_args('read', '--task-mode', 'readonly'))
        with closing(cli.open_state(read_only=True)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM workspace_locks').fetchone()[0], 1)
        if os.name == 'nt':
            api = Mock()
            api.OpenProcess.return_value = 0
            with patch.object(cli.ctypes, 'WinDLL', return_value=api), \
                    patch.object(cli.ctypes, 'get_last_error', return_value=5):
                self.assertEqual(cli.is_pid_alive(42, 123), (True, 'ctime_unreadable'))
                self.set_run(owner, state='failed', cleanup_state='verified', worker_pid=42, worker_ctime=123,
                             child_pid=43, child_ctime=124)
                self.expect_cli_error('workspace_locked', cli.cmd_exec_launch, candidate)
                with patch.object(cli, 'emit_json') as emit:
                    cli.cmd_exec_check(argparse.Namespace(run_id=owner, run_dir=None))
                receipt = emit.call_args.args[0]
                self.assertTrue(receipt['child_pid_alive'])
                self.assertEqual(receipt['child_pid_status'], 'ctime_unreadable')
            with patch.object(cli.ctypes, 'WinDLL', return_value=api), \
                    patch.object(cli.ctypes, 'get_last_error', return_value=87):
                self.assertEqual(cli.is_pid_alive(42, 123), (False, 'exited'))
        self.set_run(owner, state='timed_out', cleanup_state='failed',
                     worker_pid=99999999, worker_ctime=1, child_pid=99999998, child_ctime=1)
        with patch.object(cli, 'emit_json') as emit:
            cli.cmd_exec_cancel(argparse.Namespace(run_id=owner, run_dir=None))
        self.assertTrue(emit.call_args.args[0]['re_cleaned'])
        _, count = self.launch(candidate)
        self.assertEqual(count, 1)

    def test_T03_worker_evidence_required(self):
        for name, body, turn, expected in [
            ('empty', '', True, 'finished_unverified'),
            ('whitespace', ' \n\t ', True, 'finished_unverified'),
            ('null', None, True, 'finished_unverified'),
            ('no_turn', 'real content', False, 'finished_unverified'),
            ('valid', 'real content', True, 'succeeded'),
        ]:
            with self.subTest(name=name):
                launched, _ = self.launch(self.launch_args(name))
                run_dir = Path(launched['run_dir'])

                def fake_child(*args, stdout, **kwargs):
                    events = [{'type': 'item.completed', 'item': {'type': 'agent_message', 'text': body}}]
                    if turn:
                        events.append({'type': 'turn.completed'})
                    for event in events:
                        stdout.write((json.dumps(event) + '\n').encode())
                    return Mock(pid=99999999, returncode=0)

                with patch.object(cli, 'find_win_codex', return_value='fake.exe'), \
                        patch.object(cli.subprocess, 'Popen', side_effect=fake_child):
                    cli.cmd_exec_worker(argparse.Namespace(run_dir=str(run_dir)))
                status = json.loads((run_dir / 'status.json').read_text(encoding='utf-8'))
                self.assertEqual(status['state'], expected)
                with closing(cli.open_state(read_only=True)) as db:
                    self.assertEqual(cli.run_record(db, run_dir.name)['state'], expected)
                    self.assertEqual(db.execute('SELECT count(*) FROM workspace_locks').fetchone()[0], 0)

        # Exercise the actual detached launch and sqlite handoff. Only the
        # external Codex invocation is replaced, in a disposable CLI copy.
        script = self.prepare_pipeline_cli().with_name('commander_cli.py')
        fixture = self.work / 'fake_codex.py'
        fixture.write_text(
            "import json, sys\n"
            "assert sys.stdin.buffer.read() == b'fixture prompt'\n"
            "print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'local fixture'}}))\n"
            "print(json.dumps({'type':'turn.completed'}))\n",
            encoding='utf-8',
        )
        source = script.read_text(encoding='utf-8')
        external = 'cmd = [find_win_codex(), *options]'
        self.assertIn(external, source)
        script.write_text(source.replace(external, f'cmd = [sys.executable, "-B", {str(fixture)!r}]'), encoding='utf-8')
        rc, launched = command(self.work, script, 'exec-launch', '--channel', 'win', '--cwd', self.work,
                               '--request-id', 'detached-fixture', '--prompt', 'fixture prompt')
        self.assertEqual(rc, 0)
        deadline = time.monotonic() + 10
        while True:
            rc, data = command(self.work, script, 'exec-check', '--run-id', launched['run_id'])
            self.assertEqual(rc, 0)
            if data['state'] in cli.TERMINAL_STATES or time.monotonic() >= deadline:
                break
            time.sleep(0.05)
        self.assertEqual(data['state'], 'succeeded', data)
        self.assertEqual(Path(launched['report_file']).read_text(encoding='utf-8'), 'local fixture')

    def gate(self, *args, profile='generic_py'):
        return command(self.work, ROOT / 'gate_eval.py', '--target', self.work, '--profile', profile, *args)

    def finding(self, fid, location='target.py:1', rule='MODEL_FINDING'):
        return {'id': fid, 'severity': 'P1', 'rule_id': rule, 'summary': 'fixture finding',
                'real_trigger': 'fixture invocation', 'file_and_line': location}

    def test_T04_arbitration_issue_snapshot_and_evidence(self):
        (self.work / 'target.py').write_text('value = 1\n', encoding='utf-8')
        rc, data = self.gate()
        self.assertEqual(rc, 0)
        snapshot = data['target_snapshot_hash']
        findings = write_json(self.work / 'findings.json', [self.finding('F1'), self.finding('F2')])
        decision = {'issue_id': 'F1', 'snapshot_hash': snapshot, 'outcome': 'REFUTED', 'evidence': 'target.py:1'}
        decisions = self.work / 'decisions.json'
        write_json(decisions, {'decisions': [decision]})
        prefix = ('--findings-json', findings)
        rc, data = self.gate(*prefix, '--arbitration-file', decisions)
        self.assertEqual((rc, data['verdict']), (2, 'ESCALATE_INTERNAL_ARBITRATION'))
        self.assertEqual([f['id'] for f in data['findings']['needs_internal_arbitration']], ['F2'])
        self.assertEqual([f['id'] for f in data['findings']['arbitrated_refuted']], ['F1'])
        for modified in ({'snapshot_hash': 'stale'}, {'evidence': ' '}):
            write_json(decisions, [decision | modified])
            rc, data = self.gate(*prefix, '--arbitration-file', decisions)
            self.assertEqual(rc, 2)
            self.assertEqual(data['findings_summary']['needs_internal_arbitration_count'], 2)
        rc, data = self.gate(*prefix, '--arbitration-outcome', 'REFUTED')
        self.assertEqual((rc, data['verdict']), (3, 'INPUT_ERROR'))
        for outcome, expected in [('CONFIRMED', (1, 'FAIL_FIX_REQUIRED')), ('UNRESOLVED', (5, 'HOLD_UNRESOLVED'))]:
            rc, data = self.gate(*prefix, '--arbitration-outcome', outcome, '--arbitration-issue', 'F1',
                                 '--arbitration-snapshot', snapshot, '--arbitration-evidence', 'target.py:1')
            self.assertEqual((rc, data['verdict']), expected)

    def test_T05_budget_deduplication_and_profile(self):
        target = self.work / 'target.py'
        session = self.work / 'session.json'
        for value, rounds, expected in [('if:\n', 1, 1), ('if:\n', 1, 1), ('while:\n', 2, 1), ('for:\n', 2, 5)]:
            target.write_text(value, encoding='utf-8')
            rc, data = self.gate('--session-file', session)
            self.assertEqual((rc, data['session']['repair_rounds'], data['budget_blocked']),
                             (expected, rounds, expected == 5))
        before = session.read_bytes()
        rc, data = self.gate('--session-file', session, profile='quant_strategy')
        self.assertEqual((rc, data['error']['code']), (3, 'session_profile_mismatch'))
        self.assertEqual(session.read_bytes(), before)

        target.write_text('value = 1\n', encoding='utf-8')
        rc, data = self.gate(profile='quant_strategy')
        self.assertEqual(rc, 0)
        self.assertIn('result_tier', data['scope_note'])
        snapshot = data['target_snapshot_hash']
        findings = write_json(self.work / 'f.json', [self.finding('F1')])
        decisions = write_json(self.work / 'a.json', [{'issue_id': 'F1', 'snapshot_hash': snapshot,
                                'outcome': 'REFUTED', 'evidence': 'target.py:1', 'action_id': 'action-1'}])
        params = ('--session-file', self.work / 'arbitration.json', '--findings-json', findings)
        for _ in range(2):
            rc, data = self.gate(*params, '--arbitration-file', decisions)
            self.assertEqual((rc, data['session']['arbitration_rounds']), (0, 1))
        write_json(findings, [self.finding('F1'), self.finding('F2')])
        rc, data = self.gate(*params, '--arbitration-file', decisions)
        self.assertEqual((rc, data['verdict'], data['budget_blocked']), (5, 'HOLD_UNRESOLVED', True))
        self.assertEqual(data['session']['arbitration_rounds'], 1)

    def test_T06_strict_waiver_scope(self):
        (self.work / 'commander_cli.py').write_text('value = 1\n', encoding='utf-8')
        for where, expected in [('other_repo/commander_cli.py:10', 2), ('commander_cli.py:10', 0),
                                (f'{self.work / "commander_cli.py"}:10:5', 0), ('../commander_cli.py:10', 2)]:
            with self.subTest(where=where):
                findings = write_json(self.work / 'findings.json',
                                      [self.finding('F1', where, 'BYPASS_SANDBOX_WIN_REQUIRED')])
                rc, data = self.gate('--findings-json', findings)
                self.assertEqual(rc, expected)
                self.assertEqual(data['findings_summary']['waived_count'], int(expected == 0))

    def prepare_pipeline_cli(self):
        tool_root = self.work / 'tools'
        tool_root.mkdir()
        for file in ('commander_cli.py', 'gate_eval.py', 'pipeline_runner.py', 'worktree_state.py', 'windows_job.py',
                     'waivers.json'):
            shutil.copyfile(ROOT / file, tool_root / file)
        return tool_root / 'pipeline_runner.py'

    def pipeline_cmd(self, script, subcommand, *args, key='test'):
        return command(self.work, script, subcommand, '--pipeline-key', key, *args)

    def spec(self, *stages, name='pipeline.json'):
        return write_json(self.work / name, {'pipeline_definition_version': 1, 'stages': stages})

    def shell_stage(self, name, source, out_file):
        code = f"from pathlib import Path; Path({out_file!r}).write_bytes(Path({source!r}).read_bytes() + b'x')"
        return {'stage_id': name, 'kind': 'shell', 'inputs': [source], 'expected_outputs': [out_file],
                'config': {'argv': [sys.executable, '-B', '-c', code]}}

    def test_T07_checkpoint_invalidation(self):
        script = self.prepare_pipeline_cli()
        source = self.work / 'input.txt'
        source.write_bytes(b'a')
        spec = self.spec(self.shell_stage('a', 'input.txt', 'a.txt'),
                         self.shell_stage('b', 'a.txt', 'b.txt'),
                         self.shell_stage('c', 'b.txt', 'c.txt'))
        rc, ready = self.pipeline_cmd(script, 'init', '--spec-file', spec)
        self.assertEqual((rc, ready['state']), (0, 'READY'))
        self.assertEqual(self.pipeline_cmd(script, 'init', '--spec-file', spec), (0, ready))
        rc, first = self.pipeline_cmd(script, 'advance')
        self.assertEqual((rc, first['state']), (0, 'COMPLETED'))
        self.assertEqual((self.work / 'c.txt').read_bytes(), b'axxx')
        self.assertEqual(self.pipeline_cmd(script, 'advance'), (0, first))
        source.write_bytes(b'b')
        rc, second = self.pipeline_cmd(script, 'advance')
        self.assertEqual((rc, second['state']), (0, 'COMPLETED'))
        self.assertEqual((self.work / 'c.txt').read_bytes(), b'bxxx')
        for before, after in zip(first['stages'], second['stages']):
            for field in ('attempt_id', 'input_manifest_hash', 'output_manifest_hash'):
                self.assertNotEqual(before[field], after[field])
        (self.work / 'b.txt').unlink()
        rc, third = self.pipeline_cmd(script, 'advance')
        self.assertEqual((rc, third['state']), (0, 'COMPLETED'))
        self.assertEqual(third['stages'][0], second['stages'][0])
        self.assertNotEqual(third['stages'][2]['attempt_id'], second['stages'][2]['attempt_id'])
        path = script.parent / 'commander_state.sqlite3'
        with closing(pipeline.sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM pipeline_events WHERE event='invalidated'").fetchone()[0], 5)
        before = path.read_bytes()
        self.assertEqual(self.pipeline_cmd(script, 'status'), (0, third))
        self.assertEqual(path.read_bytes(), before)
        altered = self.spec(self.shell_stage('a', 'input.txt', 'z.txt'), name='altered.json')
        rc, data = self.pipeline_cmd(script, 'init', '--spec-file', altered)
        self.assertEqual((rc, data['error']['code']), (2, 'spec_mismatch'))

    def test_T08_circuit_and_human_gate(self):
        script = self.prepare_pipeline_cli()
        bad = self.spec({'stage_id': 'shell', 'kind': 'shell',
                         'config': {'argv': [str(self.work / 'does-not-exist.exe')]}})
        self.assertEqual(self.pipeline_cmd(script, 'init', '--spec-file', bad)[0], 0)
        for count, state in [(1, 'READY'), (2, 'READY'), (3, 'CIRCUIT_BROKEN')]:
            rc, data = self.pipeline_cmd(script, 'advance')
            self.assertEqual((rc, data['infra_failure_count'], data['state']), (0, count, state))
            self.assertEqual(data['current_stage']['receipt']['reason'], 'process_start_failed')
        self.assertEqual(self.pipeline_cmd(script, 'advance'), (0, data))
        rc, data = self.pipeline_cmd(script, 'reset-circuit', '--reason', 'fixture reset')
        self.assertEqual((rc, data['state'], data['infra_failure_count']), (0, 'READY', 0))
        self.assertEqual(data['circuit_reset_history'][0]['previous_count'], 3)

        broken_python = self.work / 'broken.py'
        broken_python.write_text('if:\n', encoding='utf-8')
        gate = self.spec({'stage_id': 'gate', 'kind': 'gate_eval', 'inputs': ['broken.py'],
                          'config': {'profile': 'generic_py'}}, name='gate.json')
        self.assertEqual(self.pipeline_cmd(script, 'init', '--spec-file', gate, key='gate')[0], 0)
        for _ in range(3):
            rc, held = self.pipeline_cmd(script, 'advance', key='gate')
            self.assertEqual((rc, held['state'], held['infra_failure_count']), (0, 'HOLD_TECHNICAL', 0))
            self.assertEqual(held['current_stage']['receipt']['verdict'], 'FAIL_FIX_REQUIRED')
        broken_python.write_text('value = 1\n', encoding='utf-8')
        rc, data = self.pipeline_cmd(script, 'advance', key='gate')
        self.assertEqual((rc, data['state']), (0, 'COMPLETED'))

        # Drive the real runner's waiting/cancelled receipt path with a mocked
        # launch boundary. No Codex, manual MCP service or trading process runs.
        codex_def = self.spec({'stage_id': 'codex', 'kind': 'codex_exec',
                               'config': {'prompt': 'fixture'}}, name='codex.json')
        pipeline.initialize(argparse.Namespace(pipeline_key='cancel', spec_file=codex_def))

        def dispatch(root, stage, key, attempt):
            launched, _ = self.launch(self.launch_args(attempt, '--caller-scope', f'pipeline:{key}'))
            return 'WAITING_RECEIPT', launched

        with patch.object(pipeline, 'run_stage', side_effect=dispatch):
            waiting = pipeline.advance(argparse.Namespace(pipeline_key='cancel'))
        self.assertEqual(waiting['state'], 'WAITING_RECEIPT')
        run_id = waiting['current_stage']['receipt']['run_id']
        human_def = self.spec({'stage_id': 'human', 'kind': 'human_gate',
                               'config': {'question': 'Continue?', 'choices': ['approve']}},
                              {'stage_id': 'ref', 'kind': 'manual_mcp_ref',
                               'config': {'task_id': 'fixture', 'result_tier': 'diagnostic'}}, name='human.json')
        pipeline.initialize(argparse.Namespace(pipeline_key='human', spec_file=human_def))
        key = argparse.Namespace(pipeline_key='human')
        blocked = pipeline.advance(key)
        self.assertEqual(blocked['state'], 'HOLD_TECHNICAL')
        self.assertEqual(blocked['current_stage']['receipt']['owner_run_id'], run_id)
        self.set_run(run_id, state='cancelled', cleanup_state='verified', worker_pid=None)
        cancelled = pipeline.advance(argparse.Namespace(pipeline_key='cancel'))
        self.assertEqual((cancelled['state'], cancelled['infra_failure_count']), ('HOLD_TECHNICAL', 0))
        self.assertEqual(cancelled['current_stage']['receipt']['state'], 'cancelled')

        writing = self.spec(self.shell_stage('writer', 'broken.py', 'shell-output.txt'), name='writing.json')
        pipeline.initialize(argparse.Namespace(pipeline_key='writing', spec_file=writing))
        with pipeline.transaction() as db:
            writer = pipeline.get_stages(db, 'writing')[0]
            pipeline.update_stage(db, writer, state='RUNNING', attempt_id='shell-attempt', runner_pid=os.getpid())
        blocked = pipeline.advance(key)
        self.assertEqual(blocked['state'], 'HOLD_TECHNICAL')
        with pipeline.transaction() as db:
            owner = pipeline.human_blocker(db, self.work, [{'stage_id': 'human', 'kind': 'human_gate'}], 0)
            self.assertEqual(owner, {'owner_pipeline_key': 'writing', 'owner_attempt_id': 'shell-attempt'})
            pipeline.update_stage(db, writer, state='READY', runner_pid=None)
        waiting = pipeline.advance(key)
        self.assertEqual(waiting['state'], 'WAITING_HUMAN')
        self.assertEqual(pipeline.advance(key), waiting)
        args = argparse.Namespace(pipeline_key='human', stage_id='human', decision='approve',
                                  expected_spec_hash='wrong', note='fixture')
        self.expect_cli_error('spec_mismatch', pipeline.resolve_human, args)
        args.expected_spec_hash = waiting['spec_hash']
        self.assertEqual(pipeline.resolve_human(args)['state'], 'READY')
        done = pipeline.advance(key)
        self.assertEqual(done['state'], 'COMPLETED')
        self.assertEqual(done['stages'][1]['receipt'], {'task_id': 'fixture', 'result_tier': 'diagnostic'})


if __name__ == '__main__':
    unittest.main(verbosity=2)
