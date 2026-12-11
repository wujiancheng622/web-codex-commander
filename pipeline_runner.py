"""On-demand linear checkpoint runner backed by the commander's SQLite database.

Definition paths are relative to the spec file (or its optional workspace).
Shell stages accept config.argv, cwd and timeout. Codex and gate stages accept
named options matching their CLI flags (underscores in place of hyphens).
Manual MCP stages register config.task_id and config.result_tier. Human stages
accept config.question, choices and an optional cwd.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
import uuid
from contextlib import closing, contextmanager

import commander_cli as cli

KINDS = {'shell', 'codex_exec', 'gate_eval', 'manual_mcp_ref', 'human_gate'}
INFRA_LIMIT = 3
SCHEMA = """
CREATE TABLE IF NOT EXISTS pipelines (
    pipeline_key TEXT PRIMARY KEY, spec_hash TEXT NOT NULL,
    pipeline_definition_version TEXT NOT NULL, workspace TEXT NOT NULL,
    definition_json TEXT NOT NULL, infra_failure_count INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS pipeline_stages (
    pipeline_key TEXT NOT NULL REFERENCES pipelines(pipeline_key),
    position INTEGER NOT NULL, stage_id TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'READY', attempt_id TEXT,
    input_manifest_hash TEXT, output_manifest_hash TEXT,
    input_manifest TEXT, output_manifest TEXT, receipt TEXT,
    runner_pid INTEGER, runner_ctime INTEGER,
    PRIMARY KEY(pipeline_key, stage_id), UNIQUE(pipeline_key, position)
);
CREATE TABLE IF NOT EXISTS pipeline_events (
    event_id INTEGER PRIMARY KEY, pipeline_key TEXT NOT NULL REFERENCES pipelines(pipeline_key),
    stage_id TEXT, event TEXT NOT NULL, created_ts REAL NOT NULL, data TEXT NOT NULL
);
"""
CODEX_OPTIONS = {'channel', 'prompt', 'prompt_file', 'cwd', 'permission_profile', 'model', 'effort',
                 'deadline', 'run_name', 'task_mode'}
GATE_OPTIONS = {'target', 'profile', 'findings_json', 'waiver_file', 'session_file', 'arbitration_file',
                'arbitration_outcome', 'arbitration_issue', 'arbitration_snapshot', 'arbitration_evidence'}
CONFIG_PATHS = {
    'codex_exec': {'prompt_file'},
    'gate_eval': {'target', 'findings_json', 'waiver_file', 'session_file', 'arbitration_file'},
}


def encode(value) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def require_string(value, label: str) -> str:
    if not isinstance(value, str) or not value.strip() or '\0' in value:
        raise cli.CliError('invalid_spec', f'{label} must be a non-empty string without NUL')
    return value


def validate_definition(raw) -> None:
    if not isinstance(raw, dict) or not isinstance(raw.get('stages'), list) or not raw['stages']:
        raise cli.CliError('invalid_spec', 'Definition requires a non-empty stages list')
    version = raw.get('pipeline_definition_version')
    if type(version) is not int:
        require_string(version, 'pipeline_definition_version')
    seen = set()
    for stage in raw['stages']:
        if not isinstance(stage, dict):
            raise cli.CliError('invalid_spec', 'Each stage must be an object')
        stage_id = require_string(stage.get('stage_id'), 'stage_id')
        kind = require_string(stage.get('kind'), f'{stage_id}.kind')
        if stage_id in seen or kind not in KINDS:
            raise cli.CliError('invalid_spec', f'Duplicate stage or unknown kind: {stage_id}, {kind}')
        seen.add(stage_id)
        for key in ('inputs', 'expected_outputs'):
            items = stage.get(key, [])
            if not isinstance(items, list):
                raise cli.CliError('invalid_spec', f'{stage_id}.{key} must be a file list')
            for item in items:
                require_string(item, f'{stage_id}.{key}')
        config = stage.get('config', {})
        if not isinstance(config, dict):
            raise cli.CliError('invalid_spec', f'{stage_id}.config must be an object')
        if 'cwd' in config:
            require_string(config['cwd'], f'{stage_id}.cwd')
        if kind == 'shell':
            argv = config.get('argv', config.get('command'))
            if not isinstance(argv, list) or not argv:
                raise cli.CliError('invalid_spec', f'{stage_id} needs config.argv as a non-empty list')
            require_string(argv[0], f'{stage_id}.argv executable')
            if any(not isinstance(arg, str) or '\0' in arg for arg in argv):
                raise cli.CliError('invalid_spec', f'{stage_id}.argv must contain strings without NUL')
            timeout = config.get('timeout', 60)
            if type(timeout) not in (int, float) or not 0 < timeout < float('inf'):
                raise cli.CliError('invalid_spec', f'{stage_id}.timeout must be positive and finite')
        elif kind in ('codex_exec', 'gate_eval'):
            allowed = CODEX_OPTIONS if kind == 'codex_exec' else GATE_OPTIONS
            if config.keys() - allowed:
                raise cli.CliError('invalid_spec', f'{stage_id} has unsupported options: {sorted(config.keys() - allowed)}')
            for key, value in config.items():
                if key == 'deadline' and type(value) is int and value > 0:
                    continue
                require_string(value, f'{stage_id}.{key}')
            if kind == 'codex_exec' and (
                config.get('channel', 'win') not in ('win', 'wsl')
                or config.get('task_mode', 'default') not in cli.TASK_MODES
                or not (config.get('prompt') or config.get('prompt_file'))
            ):
                raise cli.CliError('invalid_spec', f'{stage_id} requires a prompt, valid channel and task mode')
        elif kind == 'manual_mcp_ref':
            require_string(config.get('task_id'), f'{stage_id}.task_id')
            require_string(config.get('result_tier'), f'{stage_id}.result_tier')
        elif kind == 'human_gate':
            if 'question' in config:
                require_string(config['question'], f'{stage_id}.question')
            if 'choices' in config:
                if not isinstance(config['choices'], list) or not config['choices']:
                    raise cli.CliError('invalid_spec', f'{stage_id}.choices must be a non-empty list')
                for choice in config['choices']:
                    require_string(choice, f'{stage_id}.choice')


@contextmanager
def transaction(*, initialize: bool = False):
    with closing(cli.open_state()) as db, db:
        if initialize:
            db.executescript(SCHEMA)
        db.execute('BEGIN IMMEDIATE')
        yield db


def event(db, key: str, name: str, data: dict, stage_id: str | None = None) -> None:
    db.execute('INSERT INTO pipeline_events(pipeline_key,stage_id,event,created_ts,data) VALUES (?,?,?,?,?)',
               (key, stage_id, name, time.time(), encode(data)))


def get_pipeline(db, key: str):
    exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pipelines'").fetchone()
    if exists:
        pipeline = db.execute('SELECT * FROM pipelines WHERE pipeline_key=?', (key,)).fetchone()
        if pipeline:
            return pipeline
    raise cli.CliError('pipeline_not_found', f'Pipeline does not exist: {key}')


def get_stages(db, key: str) -> list:
    return db.execute('SELECT * FROM pipeline_stages WHERE pipeline_key=? ORDER BY position', (key,)).fetchall()


def update_stage(db, row, **changes) -> None:
    fields = ','.join(f'{name}=?' for name in changes)
    db.execute(f'UPDATE pipeline_stages SET {fields} WHERE pipeline_key=? AND stage_id=?',
               (*changes.values(), row['pipeline_key'], row['stage_id']))


def view(db, key: str) -> dict:
    pipeline = get_pipeline(db, key)
    rows = get_stages(db, key)
    stages = []
    definitions = json.loads(pipeline['definition_json'])['stages']
    for row in rows:
        stage = {field: row[field] for field in
                 ('stage_id', 'state', 'attempt_id', 'input_manifest_hash', 'output_manifest_hash')}
        stage['kind'] = definitions[row['position']]['kind']
        for field in ('input_manifest', 'output_manifest', 'receipt'):
            stage[field] = json.loads(row[field]) if row[field] is not None else None
        stages.append(stage)
    current = next((stage for stage in stages if stage['state'] != 'COMPLETED'), None)
    resets = [json.loads(row['data']) | {'ts': row['created_ts']} for row in db.execute(
        "SELECT data,created_ts FROM pipeline_events WHERE pipeline_key=? AND event='circuit_reset' ORDER BY event_id",
        (key,),
    )]
    return {
        'pipeline_key': key, 'spec_hash': pipeline['spec_hash'],
        'pipeline_definition_version': json.loads(pipeline['pipeline_definition_version']),
        'state': ('READY' if current['state'] == 'INVALIDATED' else current['state']) if current else 'COMPLETED',
        'infra_failure_count': pipeline['infra_failure_count'], 'circuit_reset_history': resets,
        'current_stage': current, 'stages': stages,
    }


def initialize(args) -> dict:
    spec_file = Path(args.spec_file).resolve()
    definition = json.loads(spec_file.read_text(encoding='utf-8'))
    validate_definition(definition)
    root = (spec_file.parent / require_string(definition.get('workspace', '.'), 'workspace')).resolve()
    if not root.is_dir():
        raise cli.CliError('invalid_spec', f'Workspace directory does not exist: {root}')
    spec_hash = cli.canonical_hash(definition)
    with transaction(initialize=True) as db:
        existing = db.execute('SELECT * FROM pipelines WHERE pipeline_key=?', (args.pipeline_key,)).fetchone()
        if existing:
            if existing['spec_hash'] != spec_hash or existing['workspace'] != str(root):
                raise cli.CliError('spec_mismatch', 'Pipeline key is already bound to a different definition or workspace')
        else:
            db.execute('INSERT INTO pipelines VALUES (?,?,?,?,?,0)',
                       (args.pipeline_key, spec_hash, encode(definition['pipeline_definition_version']),
                        str(root), encode(definition)))
            db.executemany('INSERT INTO pipeline_stages(pipeline_key,position,stage_id) VALUES (?,?,?)',
                           [(args.pipeline_key, i, stage['stage_id']) for i, stage in enumerate(definition['stages'])])
            event(db, args.pipeline_key, 'initialized', {'spec_hash': spec_hash})
        return view(db, args.pipeline_key)


def path_at(root: Path, value: str) -> str:
    return str((root / value).resolve())


def manifest(root: Path, paths: list[str]) -> tuple[list[dict], str]:
    entries = []
    for name in sorted(set(paths)):
        path = Path(path_at(root, name))
        digest = hashlib.sha256()
        try:
            with path.open('rb') as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b''):
                    digest.update(block)
        except FileNotFoundError:
            entries.append({'path': name, 'sha256': None})
        except OSError as exc:
            entries.append({'path': name, 'sha256': None, 'error': type(exc).__name__})
        else:
            entries.append({'path': name, 'sha256': digest.hexdigest()})
    return entries, cli.canonical_hash(entries)


def inputs(root: Path, stage: dict) -> tuple[list[dict], str]:
    config = stage.get('config', {})
    implicit = ('prompt_file', 'findings_json', 'waiver_file', 'arbitration_file')
    return manifest(root, [*stage.get('inputs', []), *(config[key] for key in implicit if key in config)])


def invalidate_from(db, key: str, rows: list, start: int, reason: str) -> None:
    for row in rows[start:]:
        event(db, key, 'invalidated', {'reason': reason, 'previous_attempt_id': row['attempt_id']}, row['stage_id'])
    db.execute(
        """UPDATE pipeline_stages SET state='INVALIDATED',attempt_id=NULL,input_manifest_hash=NULL,
           output_manifest_hash=NULL,input_manifest=NULL,output_manifest=NULL,receipt=NULL,
           runner_pid=NULL,runner_ctime=NULL WHERE pipeline_key=? AND position>=?""",
        (key, start),
    )


def stage_workspace(root: Path, stage: dict) -> str:
    import worktree_state as wt
    config = stage.get('config', {})
    channel = config.get('channel', 'win') if stage['kind'] == 'codex_exec' else 'win'
    cwd = config.get('cwd', str(root))
    if channel == 'wsl' and cwd.startswith('/'):
        return wt.enclosing_checkout(cwd, channel)
    return wt.enclosing_checkout(path_at(root, cwd), channel)


def human_blocker(db, root: Path, stages: list, index: int) -> dict | None:
    keys = {cli.workspace_key(str(root)), stage_workspace(root, stages[index])}
    keys.update(stage_workspace(root, stage) for stage in stages[:index] if stage['kind'] in ('codex_exec', 'shell'))
    for key in sorted(keys):
        owner = cli.workspace_blocker(db, key)
        if owner:
            return {'owner_run_id': owner}
    active = db.execute(
        """SELECT p.workspace, p.definition_json, s.pipeline_key, s.position, s.attempt_id
           FROM pipeline_stages s JOIN pipelines p USING(pipeline_key)
           WHERE s.state='RUNNING'"""
    )
    for row in active:
        stage = json.loads(row['definition_json'])['stages'][row['position']]
        can_write = (
            stage['kind'] == 'shell' and stage.get('expected_outputs')
            or stage['kind'] == 'gate_eval' and stage.get('config', {}).get('session_file')
        )
        if can_write and stage_workspace(Path(row['workspace']), stage) in keys:
            return {'owner_pipeline_key': row['pipeline_key'], 'owner_attempt_id': row['attempt_id']}
    return None


def subprocess_receipt(argv: list[str], cwd: Path, *, timeout: float = 60):
    return subprocess.run(argv, cwd=cwd, timeout=timeout, capture_output=True, encoding='utf-8', errors='replace',
                          **cli.hidden_process_options())


def writable_process(argv, cwd, attempt, timeout):
    import tempfile
    import worktree_state as wt
    from windows_job import Job

    workspace = wt.enclosing_checkout(str(cwd), 'win')
    run_id = 'pipeline-shell-' + attempt
    with cli.state_transaction() as db:
        workspace = wt.registered_checkout_key(db, str(cwd), 'win', workspace)
        managed = wt.check_launch(db, workspace, {})
        if cli.workspace_blocker(db, workspace) or cli.queue_head(db, workspace):
            raise cli.CliError('workspace_locked', 'Checkout is occupied or queued')
        now = time.time()
        _, ctime = cli.get_win_process_info(os.getpid())
        data = dict(state='running', cleanup_state='failed', worker_pid=os.getpid(), worker_ctime=ctime)
        meta = dict(internal_pipeline_process=True, run_id=run_id, cwd=str(cwd))
        db.execute('INSERT INTO runs VALUES(?,NULL,?, ?, ?, ?,NULL,?,?,?,?)',
                   (run_id, workspace, 'build', 'running', 'failed', now, now, encode(meta), encode(data)))
        db.execute('INSERT INTO workspace_locks VALUES(?,?,?,?,?,?,?)',
                   (workspace, run_id, os.getpid(), ctime, 'active', now, now))
        if managed:
            db.execute('INSERT INTO worktree_runs VALUES(?,?,?,?,?)',
                       (run_id, managed['worktree_id'], managed['creation_generation'], managed['worktree_path'], now))
    job = None
    verified, code = False, None
    try:
        job = Job()
        with open(os.devnull, 'rb') as stdin, tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
            job.start(argv, cwd, wt.git_env(worker=True) if managed else os.environ, stdin, stdout, stderr)
            if not job.wait_slice(timeout):
                raise subprocess.TimeoutExpired(argv, timeout)
            code = job.returncode
            streams = []
            for stream in (stdout, stderr):
                stream.seek(max(0, stream.seek(0, os.SEEK_END) - 16384))
                streams.append(stream.read().decode('utf-8', 'replace'))
            return subprocess.CompletedProcess(argv, code, *streams)
    finally:
        if job is not None:
            try:
                verified = job.verify_empty()
            finally:
                job.close()
        with cli.state_transaction() as db:
            data.update(state='succeeded' if code == 0 and verified else 'failed',
                        cleanup_state='verified' if verified else 'failed', job_active_processes=0 if verified else None)
            db.execute('UPDATE runs SET state=?,cleanup_state=?,status_json=?,updated_ts=? WHERE run_id=?',
                       (data['state'], data['cleanup_state'], encode(data), time.time(), run_id))
            if verified:
                db.execute('DELETE FROM workspace_locks WHERE owner_run_id=?', (run_id,))
        if not verified:
            raise cli.CliError('worker_cleanup_required', 'Pipeline Job process exit could not be verified', 1)


def decode_receipt(proc):
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def run_stage(root: Path, stage: dict, key: str, attempt: str) -> tuple[str, dict]:
    kind = stage['kind']
    config = stage.get('config', {})
    if kind == 'manual_mcp_ref':
        return 'COMPLETED', {'task_id': config['task_id'], 'result_tier': config['result_tier']}
    if kind == 'shell':
        proc = writable_process(config.get('argv', config.get('command')), Path(path_at(root, config.get('cwd', '.'))),
                                attempt, config.get('timeout', 60))
        receipt = {'exit_code': proc.returncode, 'stdout': proc.stdout[-4000:], 'stderr': proc.stderr[-4000:]}
        return ('COMPLETED' if proc.returncode == 0 else 'HOLD_TECHNICAL'), receipt

    base = [sys.executable, '-B', '-X', 'utf8']
    if kind == 'codex_exec':
        argv = [*base, str(cli.COMMANDER_ROOT / 'commander_cli.py'), 'exec-launch',
                '--caller-scope', f'pipeline:{key}', '--request-id', attempt]
        options = {'channel': 'win', 'cwd': str(root), **config}
        if not (options['channel'] == 'wsl' and options['cwd'].startswith('/')):
            options['cwd'] = path_at(root, options['cwd'])
    else:
        argv = [*base, str(cli.COMMANDER_ROOT / 'gate_eval.py')]
        options = {'target': str(root), **config}
    for option, value in options.items():
        if option in CONFIG_PATHS[kind]:
            value = path_at(root, value)
        argv.extend(('--' + option.replace('_', '-'), str(value)))
    proc = (writable_process(argv, root, attempt, 60) if kind == 'gate_eval' and config.get('session_file')
            else subprocess_receipt(argv, root))
    data = decode_receipt(proc)
    if not data:
        return 'INFRA_FAILURE', {'reason': 'missing_process_receipt', 'exit_code': proc.returncode, 'stderr': proc.stderr[-4000:]}
    if kind == 'codex_exec':
        if proc.returncode == 0 and data.get('run_id'):
            return 'WAITING_RECEIPT', data
        if proc.returncode == 1:
            return 'INFRA_FAILURE', data
        return 'HOLD_TECHNICAL', data
    if data.get('verdict') not in {'PASS', 'FAIL_FIX_REQUIRED', 'ESCALATE_INTERNAL_ARBITRATION',
                                   'INPUT_ERROR', 'INCOMPLETE', 'HOLD_UNRESOLVED'}:
        return 'INFRA_FAILURE', {'reason': 'invalid_gate_receipt', 'receipt': data}
    return ('COMPLETED' if proc.returncode == 0 and data['verdict'] == 'PASS' else 'HOLD_TECHNICAL'), data


def codex_receipt(db, key: str, attempt: str) -> tuple[str, dict]:
    row = db.execute(
        """SELECT r.status_json FROM request_receipts q JOIN runs r ON r.run_id=q.run_id
           WHERE q.caller_scope=? AND q.request_id=?""",
        (f'pipeline:{key}', attempt),
    ).fetchone()
    if not row:
        return 'INFRA_FAILURE', {'reason': 'missing_launch_receipt'}
    data = json.loads(row['status_json'])
    state = data['state']
    if state == 'succeeded' and data.get('cleanup_state') in ('verified', 'not_needed'):
        return 'COMPLETED', data
    if data.get('cleanup_state') in ('failed', 'pending'):
        return 'HOLD_TECHNICAL', data
    if state in cli.TERMINAL_STATES:
        if data.get('failure_kind') == 'infrastructure' or state == 'finished_unverified':
            return 'INFRA_FAILURE', data
        return 'HOLD_TECHNICAL', data
    if state == 'starting' and time.time() - data['started_ts'] <= 15:
        return 'WAITING_RECEIPT', data
    if not all(cli.process_exit_verified(data, role) for role in ('worker', 'child')):
        if state == 'running' and time.time() - data['started_ts'] <= data['deadline'] + 60:
            return 'WAITING_RECEIPT', data
        return 'HOLD_TECHNICAL', {**data, 'reason': 'worker_cleanup_required',
                                  'next_action': f"Verify and clean up run {data['run_id']} with exec-cancel."}
    if data.get('child_pid'):
        return 'HOLD_TECHNICAL', {**data, 'reason': 'worker_cleanup_required',
                                  'next_action': f"Verify and clean up run {data['run_id']} with exec-cancel."}
    data.update(state='failed', cleanup_state='verified', failure_kind='infrastructure',
                reason='worker_exited_without_receipt')
    cli.save_run_status(db, cli.RUNS_DIR / data['run_id'], data)
    db.execute("UPDATE request_receipts SET status='failed',updated_ts=? WHERE run_id=?",
               (time.time(), data['run_id']))
    return 'INFRA_FAILURE', data


def finish_attempt(db, pipeline, row, stage: dict, state: str, receipt: dict) -> str:
    key = pipeline['pipeline_key']
    outputs = output_hash = None
    infra = pipeline['infra_failure_count']
    if state == 'INFRA_FAILURE':
        infra += 1
    elif state != 'WAITING_RECEIPT':
        infra = 0
    if state == 'COMPLETED':
        outputs, output_hash = manifest(Path(pipeline['workspace']), stage.get('expected_outputs', []))
        missing = [entry['path'] for entry in outputs if entry['sha256'] is None]
        if missing:
            state = 'HOLD_TECHNICAL'
            receipt = {**receipt, 'reason': 'expected_outputs_missing', 'missing_outputs': missing}
    if state == 'INFRA_FAILURE':
        state = 'CIRCUIT_BROKEN' if infra >= INFRA_LIMIT else 'READY'
        receipt['next_action'] = ('Restore the channel and use reset-circuit with a reason.' if state == 'CIRCUIT_BROKEN'
                                  else 'Use advance to try a new attempt.')
    if state == 'HOLD_TECHNICAL':
        receipt.setdefault('next_action', 'Inspect the receipt and correct the stage inputs or use a new pipeline definition.')
    db.execute('UPDATE pipelines SET infra_failure_count=? WHERE pipeline_key=?', (infra, key))
    update_stage(db, row, state=state, receipt=encode(receipt), output_manifest=encode(outputs),
                 output_manifest_hash=output_hash, runner_pid=None, runner_ctime=None)
    event(db, key, 'attempt_finished', {'attempt_id': row['attempt_id'], 'state': state, 'receipt': receipt}, row['stage_id'])
    return state


def advance(args) -> dict:
    key = args.pipeline_key
    # Each call can finish a linear chain, but starts a given position at most once.
    started = set()
    while True:
        with transaction() as db:
            pipeline = get_pipeline(db, key)
            definitions = json.loads(pipeline['definition_json'])['stages']
            root = Path(pipeline['workspace'])
            rows = get_stages(db, key)
            active = next((row for row in rows if row['state'] != 'COMPLETED'), None)
            if active and active['state'] == 'RUNNING':
                alive, _ = cli.is_pid_alive(active['runner_pid'], active['runner_ctime'])
                if alive:
                    return view(db, key)
                stage = definitions[active['position']]
                if stage['kind'] == 'codex_exec':
                    state, receipt = codex_receipt(db, key, active['attempt_id'])
                else:
                    state, receipt = 'HOLD_TECHNICAL', {'reason': 'runner_exited_during_attempt',
                                                        'next_action': 'Verify process cleanup before creating a replacement attempt.'}
                if finish_attempt(db, pipeline, active, stage, state, receipt) != 'COMPLETED':
                    return view(db, key)
                continue

            if active and active['state'] == 'WAITING_RECEIPT':
                stage = definitions[active['position']]
                state, receipt = codex_receipt(db, key, active['attempt_id'])
                if state == 'WAITING_RECEIPT':
                    return view(db, key)
                if finish_attempt(db, pipeline, active, stage, state, receipt) != 'COMPLETED':
                    return view(db, key)
                continue

            if active and active['state'] == 'CIRCUIT_BROKEN':
                return view(db, key)
            for row, stage in zip(rows, definitions):
                index = row['position']
                input_files, input_hash = inputs(root, stage)
                if row['state'] == 'COMPLETED':
                    _, output_hash = manifest(root, stage.get('expected_outputs', []))
                    if input_hash == row['input_manifest_hash'] and output_hash == row['output_manifest_hash']:
                        continue
                    invalidate_from(db, key, rows, index, 'completed input or output manifest changed')
                    row = get_stages(db, key)[index]
                break
            else:
                return view(db, key)

            if index in started:
                return view(db, key)
            if row['state'] == 'WAITING_HUMAN':
                if input_hash == row['input_manifest_hash']:
                    return view(db, key)
                invalidate_from(db, key, rows, index, 'human gate input manifest changed')
                row = get_stages(db, key)[index]
            if row['state'] == 'HOLD_TECHNICAL':
                receipt = json.loads(row['receipt'])
                if receipt.get('reason') in ('runner_exited_during_attempt', 'worker_cleanup_required', 'attempt_timeout'):
                    if receipt.get('reason') != 'worker_cleanup_required' or cli.workspace_blocker(db, stage_workspace(root, stage)):
                        return view(db, key)
                    state, new_receipt = codex_receipt(db, key, row['attempt_id'])
                    finish_attempt(db, pipeline, row, stage, state, new_receipt)
                    return view(db, key)
                if receipt.get('reason') == 'active_workspace_writer':
                    if human_blocker(db, root, definitions, index):
                        return view(db, key)
                elif (input_hash == row['input_manifest_hash']
                      and receipt.get('error', {}).get('code') not in ('workspace_locked', 'worktree_busy')):
                    return view(db, key)
                elif receipt.get('error', {}).get('code') == 'workspace_locked':
                    if cli.workspace_blocker(db, stage_workspace(root, stage)):
                        return view(db, key)
                invalidate_from(db, key, rows, index, 'technical hold condition cleared')
                row = get_stages(db, key)[index]

            missing = [entry['path'] for entry in input_files if entry['sha256'] is None]
            if missing:
                update_stage(db, row, state='HOLD_TECHNICAL', input_manifest=encode(input_files),
                             input_manifest_hash=input_hash, receipt=encode({'reason': 'missing_inputs',
                             'paths': missing, 'next_action': 'Restore the input files and use advance.'}))
                return view(db, key)
            if stage['kind'] == 'human_gate':
                owner = human_blocker(db, root, definitions, index)
                config = stage.get('config', {})
                receipt = ({'reason': 'active_workspace_writer', **owner,
                            'next_action': 'Verify writer cleanup and use advance.'} if owner else
                           {'question': config.get('question', stage['stage_id']), 'choices': config.get('choices', []),
                            'expected_spec_hash': pipeline['spec_hash'],
                            'next_action': 'Use resolve-human with the stage ID, decision and expected spec hash.'})
                state = 'HOLD_TECHNICAL' if owner else 'WAITING_HUMAN'
                attempt = uuid.uuid4().hex
                update_stage(db, row, state=state, attempt_id=attempt, input_manifest=encode(input_files),
                             input_manifest_hash=input_hash, receipt=encode(receipt))
                event(db, key, state.lower(), receipt, row['stage_id'])
                return view(db, key)

            attempt = uuid.uuid4().hex
            _, ctime = cli.get_win_process_info(os.getpid())
            update_stage(db, row, state='RUNNING', attempt_id=attempt, input_manifest=encode(input_files),
                         input_manifest_hash=input_hash, output_manifest=None, output_manifest_hash=None,
                         receipt=None, runner_pid=os.getpid(), runner_ctime=ctime)
            event(db, key, 'attempt_started', {'attempt_id': attempt}, row['stage_id'])
        started.add(index)

        try:
            state, receipt = run_stage(root, stage, key, attempt)
        except cli.CliError as exc:
            state, receipt = 'HOLD_TECHNICAL', {'error': {'code': exc.code, 'message': exc.message}}
        except subprocess.TimeoutExpired:
            state, receipt = 'HOLD_TECHNICAL', {'reason': 'attempt_timeout',
                                               'next_action': 'Verify process cleanup before creating a replacement attempt.'}
        except OSError as exc:
            state, receipt = 'INFRA_FAILURE', {'reason': 'process_start_failed', 'detail': str(exc)}
        except KeyboardInterrupt:
            state, receipt = 'HOLD_TECHNICAL', {'reason': 'cancelled',
                                               'next_action': 'Verify process cleanup before creating a replacement attempt.'}
        with transaction() as db:
            pipeline = get_pipeline(db, key)
            row = get_stages(db, key)[index]
            if row['attempt_id'] != attempt or row['state'] != 'RUNNING':
                return view(db, key)
            if finish_attempt(db, pipeline, row, stage, state, receipt) != 'COMPLETED':
                return view(db, key)


def resolve_human(args) -> dict:
    key = args.pipeline_key
    with transaction() as db:
        pipeline = get_pipeline(db, key)
        if pipeline['spec_hash'] != args.expected_spec_hash:
            raise cli.CliError('spec_mismatch', 'Human decision does not match the frozen pipeline spec hash')
        rows = get_stages(db, key)
        current = next((row for row in rows if row['state'] != 'COMPLETED'), None)
        if not current or current['stage_id'] != args.stage_id or current['state'] != 'WAITING_HUMAN':
            raise cli.CliError('not_waiting_human', 'Stage is not the current human gate')
        root = Path(pipeline['workspace'])
        stages = json.loads(pipeline['definition_json'])['stages']
        index = current['position']
        for row, stage in zip(rows[:index + 1], stages):
            if (inputs(root, stage)[1] != row['input_manifest_hash'] or row['position'] < index
                    and manifest(root, stage.get('expected_outputs', []))[1] != row['output_manifest_hash']):
                raise cli.CliError('stale_checkpoint', 'Inputs or upstream outputs changed; use advance before deciding')
        owner = human_blocker(db, root, stages, index)
        if owner:
            raise cli.CliError('workspace_locked', 'Workspace has an active writer', **owner)
        decision = require_string(args.decision, 'decision')
        choices = stages[index].get('config', {}).get('choices')
        if choices and decision not in choices:
            raise cli.CliError('invalid_decision', f'Expected one of: {choices}')
        finish_attempt(db, pipeline, current, stages[index], 'COMPLETED',
                       {'decision': decision, 'note': args.note, 'spec_hash': pipeline['spec_hash']})
        return view(db, key)


def reset_circuit(args) -> dict:
    key = args.pipeline_key
    reason = require_string(args.reason, 'reason')
    with transaction() as db:
        pipeline = get_pipeline(db, key)
        row = next((stage for stage in get_stages(db, key) if stage['state'] == 'CIRCUIT_BROKEN'), None)
        if row is None:
            raise cli.CliError('circuit_not_broken', 'Pipeline has no broken circuit to reset')
        event(db, key, 'circuit_reset', {'reason': reason, 'previous_count': pipeline['infra_failure_count']}, row['stage_id'])
        db.execute('UPDATE pipelines SET infra_failure_count=0 WHERE pipeline_key=?', (key,))
        update_stage(db, row, state='READY')
        return view(db, key)


def status(args) -> dict:
    if not cli.STATE_DB.is_file():
        raise cli.CliError('pipeline_not_found', f'Pipeline does not exist: {args.pipeline_key}')
    with closing(cli.open_state(read_only=True)) as db, db:
        db.execute('BEGIN')
        return view(db, args.pipeline_key)


def main() -> None:
    parser = cli.JsonArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest='command', required=True)
    for name, handler in (('init', initialize), ('advance', advance), ('status', status),
                          ('resolve-human', resolve_human), ('reset-circuit', reset_circuit)):
        sub = commands.add_parser(name)
        sub.add_argument('--pipeline-key', required=True)
        sub.set_defaults(handler=handler)
        if name == 'init':
            sub.add_argument('--spec-file', required=True)
        elif name == 'resolve-human':
            sub.add_argument('--stage-id', required=True)
            sub.add_argument('--decision', required=True)
            sub.add_argument('--expected-spec-hash', required=True)
            sub.add_argument('--note')
        elif name == 'reset-circuit':
            sub.add_argument('--reason', required=True)
    try:
        args = parser.parse_args()
        require_string(args.pipeline_key, 'pipeline-key')
        cli.emit_json(args.handler(args))
    except cli.CliError as exc:
        cli.emit_error(exc.code, exc.message, exc.exit_code, **exc.details)
    except (OSError, ValueError, sqlite3.Error) as exc:
        cli.emit_error('pipeline_state_unavailable', str(exc), 2)


if __name__ == '__main__':
    main()
