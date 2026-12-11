import json
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

PY = sys.executable
ROOT = pathlib.Path(__file__).resolve().parent.parent
CLI = str(ROOT / 'commander_cli.py')
GATE = str(ROOT / 'gate_eval.py')


def run_cmd(args):
    p = subprocess.run(args, capture_output=True, text=True, encoding='utf-8')
    return p.returncode, p.stdout.strip(), p.stderr.strip()


def main():
    results = {}

    # 0. Syntax & extension checks
    with tempfile.TemporaryDirectory(dir=ROOT) as cache:
        rc1, _, err1 = run_cmd([PY, '-X', f'pycache_prefix={cache}', '-m', 'py_compile', CLI, GATE])
        assert rc1 == 0, f'py_compile failed: {err1}'
    rc_js, _, err_js = run_cmd(['node', '--check', str(ROOT / 'chrome-extension' / 'content.js')])
    assert rc_js == 0, f'node --check failed: {err_js}'
    manifest = json.loads((ROOT / 'chrome-extension' / 'manifest.json').read_text(encoding='utf-8'))
    assert manifest['version'] == '1.0.17', f'bad version: {manifest["version"]}'
    assert 'webNavigation' in manifest['permissions']
    js_src = (ROOT / 'chrome-extension' / 'content.js').read_text(encoding='utf-8')
    assert 'armedHref' in js_src and 'generateRequestId' in js_src and 'req=' in js_src and '127.0.0.1:18765/web' in js_src and 'WCC_CAPTURE_PROMPT' in js_src and 'mode-a' not in js_src
    viewer = (ROOT / 'runs_viewer.py').read_text(encoding='utf-8')
    assert '<script src="/static/app.js" defer>' in viewer and '<link rel="stylesheet" href="/static/app.css"' in viewer
    assert '<script>' not in viewer and '<style>' not in viewer and ' style=' not in viewer
    results['syntax_and_extension'] = f'OK (v{manifest["version"]})'

    # 1a. Gate v4 PASS + target_snapshot_hash
    rc, out, err = run_cmd([PY, '-B', '-X', 'utf8', GATE, '--target', str(ROOT), '--profile', 'web_commander'])
    d = json.loads(out)
    assert rc == 0 and d['verdict'] == 'PASS' and d.get('target_snapshot_hash'), f'gate pass failed: rc={rc} {out} {err}'
    results['gate_pass'] = f'OK (exit={rc}, hash={d["target_snapshot_hash"][:12]})'

    # 1b. Gate v4 INCOMPLETE (exit 4) when subdir misses required profile files
    rc, out, _ = run_cmd([PY, '-B', '-X', 'utf8', GATE, '--target', str(ROOT / 'chrome-extension'), '--profile', 'web_commander'])
    d = json.loads(out)
    assert rc == 4 and d['verdict'] == 'INCOMPLETE' and d.get('incomplete_reasons'), f'gate incomplete failed: rc={rc} {out}'
    results['gate_incomplete'] = f'OK (exit={rc}, reasons={len(d.get("incomplete_reasons", []))})'

    with tempfile.TemporaryDirectory(dir=ROOT) as td:
        tdp = pathlib.Path(td)

        # 1c. Strict schema validation: string boolean 'false' & empty object {}
        f_bad_bool = tdp / 'bad_bool.json'
        f_bad_bool.write_text(json.dumps({'findings': [{
            'id': 'F1', 'severity': 'P1', 'rule_id': 'NONE', 'file_and_line': 'a.py:1',
            'real_trigger': 'run', 'repro_cmd': '', 'depends_on_unrealistic_tamper': 'false', 'summary': 'bad bool'
        }]}), encoding='utf-8')
        rc, out, _ = run_cmd([PY, '-B', '-X', 'utf8', GATE, '--target', str(ROOT), '--profile', 'web_commander', '--findings-json', str(f_bad_bool)])
        assert rc == 3 and json.loads(out)['verdict'] == 'INPUT_ERROR', f'bad_bool failed: rc={rc} {out}'

        f_empty_obj = tdp / 'empty_obj.json'
        f_empty_obj.write_text(json.dumps({'findings': [{}]}), encoding='utf-8')
        rc, out, _ = run_cmd([PY, '-B', '-X', 'utf8', GATE, '--target', str(ROOT), '--profile', 'web_commander', '--findings-json', str(f_empty_obj)])
        assert rc == 3 and json.loads(out)['verdict'] == 'INPUT_ERROR', f'empty_obj failed: rc={rc} {out}'
        results['gate_schema_strict'] = 'OK (both rejected with exit=3 INPUT_ERROR)'

        # 1d. Model self-reported P1 + known rule_id -> ESCALATE_INTERNAL_ARBITRATION (exit 2), NOT FAIL_FIX_REQUIRED
        f_model_known = tdp / 'model_known.json'
        f_model_known.write_text(json.dumps({'findings': [{
            'id': 'F2', 'severity': 'P1', 'rule_id': 'QUILL_PARAGRAPH_NORM', 'file_and_line': 'chrome-extension/content.js:140',
            'real_trigger': 'user types enter', 'repro_cmd': '', 'depends_on_unrealistic_tamper': False, 'summary': 'model claims quill bug'
        }]}), encoding='utf-8')
        rc, out, _ = run_cmd([PY, '-B', '-X', 'utf8', GATE, '--target', str(ROOT), '--profile', 'web_commander', '--findings-json', str(f_model_known)])
        d = json.loads(out)
        assert rc == 2 and d['verdict'] == 'ESCALATE_INTERNAL_ARBITRATION', f'model_known failed: rc={rc} {out}'
        snapshot = d['target_snapshot_hash']
        results['gate_model_not_trusted_blocker'] = 'OK (exit=2 ESCALATE_INTERNAL_ARBITRATION)'

        # 1e. Session persistence + UNRESOLVED -> HOLD_UNRESOLVED (exit 5)
        sess = tdp / 'session.json'
        rc, out, _ = run_cmd([PY, '-B', '-X', 'utf8', GATE, '--target', str(ROOT), '--profile', 'web_commander', '--findings-json', str(f_model_known), '--session-file', str(sess), '--arbitration-outcome', 'UNRESOLVED', '--arbitration-issue', 'F2', '--arbitration-snapshot', snapshot, '--arbitration-evidence', 'legacy v3 test fixture'])
        d = json.loads(out)
        assert rc == 5 and d['verdict'] == 'HOLD_UNRESOLVED' and sess.is_file(), f'hold_unresolved failed: rc={rc} {out}'
        results['gate_hold_unresolved'] = 'OK (exit=5 HOLD_UNRESOLVED + session persisted)'

        # 1f. Waiver matching strictly by rule_id + scope
        f_waived_ok = tdp / 'waived_ok.json'
        f_waived_ok.write_text(json.dumps({'findings': [{
            'id': 'RANDOM_ID_999', 'severity': 'P1', 'rule_id': 'BYPASS_SANDBOX_WIN_REQUIRED', 'file_and_line': 'commander_cli.py:420',
            'real_trigger': 'win exec', 'repro_cmd': '', 'depends_on_unrealistic_tamper': False, 'summary': 'bypass flag'
        }]}), encoding='utf-8')
        rc, out, _ = run_cmd([PY, '-B', '-X', 'utf8', GATE, '--target', str(ROOT), '--profile', 'web_commander', '--findings-json', str(f_waived_ok)])
        assert rc == 0 and json.loads(out)['verdict'] == 'PASS', f'waived_ok failed: rc={rc} {out}'

        f_waived_wrong_scope = tdp / 'waived_wrong.json'
        f_waived_wrong_scope.write_text(json.dumps({'findings': [{
            'id': 'BYPASS_SANDBOX_WIN_REQUIRED', 'severity': 'P1', 'rule_id': 'BYPASS_SANDBOX_WIN_REQUIRED', 'file_and_line': 'other_file.py:10',
            'real_trigger': 'other exec', 'repro_cmd': '', 'depends_on_unrealistic_tamper': False, 'summary': 'wrong scope'
        }]}), encoding='utf-8')
        rc, out, _ = run_cmd([PY, '-B', '-X', 'utf8', GATE, '--target', str(ROOT), '--profile', 'web_commander', '--findings-json', str(f_waived_wrong_scope)])
        assert rc == 2 and json.loads(out)['verdict'] == 'ESCALATE_INTERNAL_ARBITRATION', f'waived_wrong failed: rc={rc} {out}'
        results['gate_waiver_scope'] = 'OK (rule_id+scope matched; wrong scope escalated)'

    # 2a. CLI protected_ro rejected with isolation_required (exit 2)
    rc, out, _ = run_cmd([PY, '-B', '-X', 'utf8', CLI, 'exec-launch', '--channel', 'win', '--permission-profile', 'protected_ro', '--prompt', 'test'])
    d = json.loads(out)
    assert rc == 2 and d['error']['code'] == 'isolation_required', f'protected_ro failed: rc={rc} {out}'
    results['cli_protected_ro'] = 'OK (exit=2 isolation_required)'

    # 2b. A launch failure is still a receipt and remains deduplicated.
    sys.path.insert(0, str(ROOT))
    import commander_cli as cli

    args = cli.build_parser().parse_args(['exec-launch', '--channel', 'win', '--cwd', str(ROOT),
                                         '--request-id', 'wcc_selftest_req_001', '--prompt', 'test'])
    assert args.deadline == 3600
    with tempfile.TemporaryDirectory(dir=ROOT) as td, patch.object(cli, 'RUNS_DIR', pathlib.Path(td) / 'runs'), \
            patch.object(cli, 'STATE_DB', pathlib.Path(td) / 'commander_state.sqlite3'), \
            patch.object(cli.subprocess, 'Popen', side_effect=OSError('fixture launch blocked')) as spawn, \
            patch.object(cli, 'emit_json') as emit:
        try:
            cli.cmd_exec_launch(args)
        except cli.CliError as exc:
            assert exc.code == 'spawn_failed'
            original_id = exc.details['run_id']
        else:
            raise AssertionError('Expected fixture spawn failure')
        cli.cmd_exec_launch(args)
        receipt = emit.call_args.args[0]
        assert not receipt['launched'] and receipt['deduplicated'] and receipt['run_id'] == original_id
        assert receipt['receipt_status'] == 'failed' and spawn.call_count == 1
    results['cli_request_id_dedup'] = 'OK (deduplicated=True, no second spawn; default deadline=3600)'

    # Keep testing a pre-SQLite terminal run with failed cleanup.
    tmp_run_id = '_selftest_a3_a4_' + str(time.time_ns())
    tmp_run_dir = ROOT / 'runs' / tmp_run_id
    try:
        tmp_run_dir.mkdir(parents=True)
        (tmp_run_dir / 'meta.json').write_text(json.dumps({'run_id': tmp_run_id}), encoding='utf-8')
        (tmp_run_dir / 'status.json').write_text(json.dumps({
            'state': 'timed_out', 'cleanup_state': 'failed', 'run_id': tmp_run_id,
            'worker_pid': 99999999, 'worker_ctime': 1, 'child_pid': 99999998, 'child_ctime': 1
        }), encoding='utf-8')
        rc, out, _ = run_cmd([PY, '-B', '-X', 'utf8', CLI, 'exec-cancel', '--run-id', tmp_run_id])
        d = json.loads(out)
        st_after = json.loads((tmp_run_dir / 'status.json').read_text(encoding='utf-8'))
        assert rc == 0 and d['re_cleaned'] is True and d['cleanup_state'] == 'verified' and st_after['state'] == 'timed_out' and st_after['cleanup_state'] == 'verified', f'recleanup failed: rc={rc} {out} {st_after}'
        results['cli_terminal_recleanup'] = 'OK (re_cleaned=True, state=timed_out preserved, cleanup_state=verified)'
    finally:
        if tmp_run_dir.exists():
            shutil.rmtree(tmp_run_dir)

    print(json.dumps({'ALL_PASSED': True, 'checks': results}, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
