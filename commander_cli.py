"""Unified local CLI bridge for Web Gemini -> Local Codex Commander (v3.3).

Provides two channels without modifying any existing production repository:
1. Quant Manual Research channel: directly invokes ManualService from
   D:\\CodexTasks\\quant-manual-mcp\\strategy_research_pipeline\\manual_mcp
   (lookup, list-tasks, get-task, review, sandbox, cancel-task).
2. Direct Codex CLI async channel: launches detached Windows (native codex.exe)
   or WSL2 `codex exec --dangerously-bypass-approvals-and-sandbox` jobs, tracks
   unique-tmp atomic status.json with pre-spawn 'starting' registration, strict
   Win32 PID+creation-time identity verification, read-only exec-check, verified
   process-tree exec-cancel/timeout cleanup, and unified JSON error envelopes.
"""
from __future__ import annotations

import argparse
import ctypes
from contextlib import closing, contextmanager, nullcontext
from ctypes import wintypes
import hashlib
import json
import ntpath
import os
from pathlib import Path
import posixpath
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid

COMMANDER_ROOT = Path(__file__).resolve().parent
RUNS_DIR = COMMANDER_ROOT / 'runs'
STATE_DB = COMMANDER_ROOT / 'commander_state.sqlite3'
MANUAL_MCP_PIPELINE_DIR = Path(r'D:\CodexTasks\quant-manual-mcp\strategy_research_pipeline')
DEFAULT_PROJECT_ROOT = r'D:\src\new_policy_test'
DEFAULT_MODEL = 'gpt-6.2-sol'
DEFAULT_EFFORT = 'high'
WSL_CODEX_BIN = '/home/wjc/.local/bin/codex'
WSL_DISTRO = 'Ubuntu-24.04'

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
STILL_ACTIVE = 259
ERROR_INVALID_PARAMETER = 87
TASK_MODES = ('default', 'build', 'review', 'readonly')
WRITE_MODES = frozenset({'default', 'build'})
TERMINAL_STATES = frozenset({'succeeded', 'failed', 'timed_out', 'cancelled', 'finished_unverified'})
OUTPUT_LOGS = ('codex_stdout.jsonl', 'codex_stderr.log')
QUEUE_POLL_SEC = 1


class CliError(Exception):
    def __init__(self, code: str, message: str, exit_code: int = 2, **details) -> None:
        super().__init__(message)
        self.details = details
        self.code = code
        self.message = message
        self.exit_code = exit_code


class JsonArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise CliError('invalid_arguments', message, exit_code=2)


def emit_json(payload: object) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def emit_error(code: str, message: str, exit_code: int = 2, **details) -> None:
    emit_json({'error': {'code': code, 'message': message, **details}})
    sys.exit(exit_code)


def atomic_write_json(path: Path, payload: dict) -> None:
    atomic_write_bytes(path, json.dumps(payload, ensure_ascii=False, indent=2).encode('utf-8'))


def atomic_write_bytes(path: Path, content: bytes) -> None:
    tmp = path.parent / f'.{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp'
    try:
        tmp.write_bytes(content)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass



STATE_SCHEMA = """
CREATE TABLE IF NOT EXISTS request_receipts (
    caller_scope TEXT NOT NULL, request_id TEXT NOT NULL, operation TEXT NOT NULL,
    payload_hash TEXT NOT NULL, run_id TEXT NOT NULL, status TEXT NOT NULL,
    created_ts REAL NOT NULL, updated_ts REAL NOT NULL,
    UNIQUE(caller_scope, request_id)
);
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY, request_id TEXT, workspace_key TEXT NOT NULL,
    task_mode TEXT NOT NULL, state TEXT NOT NULL, cleanup_state TEXT NOT NULL,
    session_id TEXT, created_ts REAL NOT NULL, updated_ts REAL NOT NULL,
    meta_json TEXT NOT NULL, status_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS workspace_locks (
    workspace_key TEXT PRIMARY KEY, owner_run_id TEXT NOT NULL REFERENCES runs(run_id),
    owner_pid INTEGER, owner_ctime INTEGER, state TEXT NOT NULL,
    acquired_ts REAL NOT NULL, updated_ts REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS queued_launches (
    queue_id TEXT PRIMARY KEY, caller_scope TEXT NOT NULL, request_id TEXT NOT NULL,
    workspace_key TEXT NOT NULL, depends_on_run_id TEXT NOT NULL REFERENCES runs(run_id),
    payload_hash TEXT NOT NULL, launch_json TEXT NOT NULL, prompt BLOB NOT NULL,
    user_prompt BLOB, status TEXT NOT NULL, launched_run_id TEXT REFERENCES runs(run_id),
    created_ts REAL NOT NULL, updated_ts REAL NOT NULL,
    UNIQUE(caller_scope, request_id)
);
CREATE INDEX IF NOT EXISTS queued_launches_fifo
ON queued_launches(workspace_key, created_ts, queue_id) WHERE status='queued';
CREATE INDEX IF NOT EXISTS runs_workspace_created
ON runs(workspace_key, created_ts DESC, run_id DESC);
"""


def canonical_hash(payload: object) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(encoded.encode('utf-8')).hexdigest()


def enable_wal(conn: sqlite3.Connection) -> None:
    # Simultaneous first opens can get SQLITE_BUSY from journal mode promotion
    # before the connection's busy handler runs.
    deadline = time.monotonic() + 5
    while True:
        try:
            mode = conn.execute('PRAGMA journal_mode').fetchone()[0]
            if mode != 'wal':
                mode = conn.execute('PRAGMA journal_mode=WAL').fetchone()[0]
            if mode == 'wal':
                return
        except sqlite3.OperationalError as exc:
            if (exc.sqlite_errorcode & 0xff) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise
        if time.monotonic() >= deadline:
            raise sqlite3.OperationalError('Could not enable WAL within the SQLite busy timeout')
        time.sleep(0.025)


def open_state(*, read_only: bool = False) -> sqlite3.Connection:
    uri = STATE_DB.resolve().as_uri() + '?mode=ro' if read_only else str(STATE_DB)
    conn = sqlite3.connect(uri, uri=read_only, timeout=5)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA busy_timeout=5000')
        conn.execute('PRAGMA foreign_keys=ON')
        if not read_only:
            enable_wal(conn)
            import worktree_state
            if not worktree_state.initialized(conn):
                conn.executescript('BEGIN IMMEDIATE;\n' + STATE_SCHEMA + worktree_state.SCHEMA + '\nCOMMIT;')
    except BaseException:
        conn.close()
        raise
    return conn


@contextmanager
def state_transaction():
    with closing(open_state()) as conn:
        try:
            with conn:
                conn.execute('BEGIN IMMEDIATE')
                yield conn
        except CliError as exc:
            if observation := getattr(exc, 'identity_observation', None):
                import worktree_state as wt
                with conn:
                    conn.execute('BEGIN IMMEDIATE')
                    wt.note_identity(conn, *observation)
            raise


def workspace_key(cwd: str, channel: str = 'win') -> str:
    path = cwd.strip() if channel == 'wsl' else cwd
    if re.match(r'^\\\\\?\\[A-Za-z]:[\\/]', path):
        path = path[4:]
    if re.match(r'^[A-Za-z]:[\\/]', path):
        return ntpath.normcase(ntpath.normpath(path))
    drive = re.fullmatch(r'/mnt/([a-zA-Z])(/.*)?', posixpath.normpath(path))
    if drive:
        return ntpath.normcase(ntpath.normpath(f'{drive[1]}:{drive[2] or "/"}'))
    if channel == 'wsl':
        return posixpath.normpath(to_wsl_path(path))
    return os.path.normcase(os.path.abspath(cwd))


def run_record(conn, run_id: str):
    return conn.execute('SELECT * FROM runs WHERE run_id=?', (run_id,)).fetchone()


def read_run(run_dir: Path, conn=None) -> tuple[dict, dict | None]:
    if conn is not None:
        row = run_record(conn, run_dir.name)
    elif STATE_DB.is_file():
        with closing(open_state(read_only=True)) as reader:
            row = run_record(reader, run_dir.name)
    else:
        row = None
    if row:
        return json.loads(row['meta_json']), json.loads(row['status_json'])
    meta = read_json_file(run_dir / 'meta.json')
    status_path = run_dir / 'status.json'
    return meta, read_json_file(status_path) if status_path.is_file() else None


def export_status(run_dir: Path, status: dict) -> None:
    try:
        atomic_write_json(run_dir / 'status.json', status)
    except OSError:
        # The export can be stale if an external reader locks the file.
        pass


def process_exit_verified(data: dict, role: str) -> bool:
    pid = data.get(f'{role}_pid')
    ctime = data.get(f'{role}_ctime')
    if not pid:
        return True
    alive, reason = is_pid_alive(pid, ctime)
    return not alive and reason in ('exited', 'pid_reused')


def workspace_blocker(conn, key: str) -> str | None:
    row = conn.execute(
        'SELECT * FROM workspace_locks JOIN runs ON owner_run_id=run_id WHERE workspace_locks.workspace_key=?',
        (key,),
    ).fetchone()
    if row:
        status = json.loads(row['status_json'])
        if (status['state'] not in TERMINAL_STATES
                or status['cleanup_state'] not in ('verified', 'not_needed')
                or not all(process_exit_verified(status, role) for role in ('worker', 'child'))):
            return row['owner_run_id']
    return None


def save_run_status(conn, run_dir: Path, status: dict, *, finalizing_worker: bool = False) -> None:
    if status['state'] in TERMINAL_STATES and status.get('finished_ts') is None:
        status['finished_ts'] = time.time()
    if conn is not None and run_record(conn, run_dir.name):
        now = time.time()
        conn.execute(
            'UPDATE runs SET state=?,cleanup_state=?,session_id=?,updated_ts=?,status_json=? WHERE run_id=?',
            (status['state'], status['cleanup_state'], status.get('session_id'),
             now, json.dumps(status, ensure_ascii=False), run_dir.name),
        )
        conn.execute(
            'UPDATE workspace_locks SET owner_pid=?,owner_ctime=?,state=?,updated_ts=? WHERE owner_run_id=?',
            (status.get('worker_pid'), status.get('worker_ctime'),
             'cleanup_pending' if status['cleanup_state'] in ('pending', 'failed') else 'active',
             now, run_dir.name),
        )
        if (status['state'] in TERMINAL_STATES and status['cleanup_state'] in ('verified', 'not_needed')
                and (status.get('job_active_processes') == 0 or process_exit_verified(status, 'child'))
                and (finalizing_worker or process_exit_verified(status, 'worker'))):
            conn.execute('DELETE FROM workspace_locks WHERE owner_run_id=?', (run_dir.name,))
    export_status(run_dir, status)



def read_json_file(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise CliError('local_state_unavailable', f'无法读取本地状态文件 {path.name}: {type(exc).__name__}', exit_code=1) from exc
    if not isinstance(data, dict):
        raise CliError('local_state_unavailable', f'本地状态文件格式异常: {path.name}', exit_code=1)
    return data


def to_wsl_path(raw: str) -> str:
    s = raw.strip()
    if not s:
        raise CliError('invalid_path', 'Working directory path cannot be empty.')
    if s.startswith('\\\\') or s.startswith('//'):
        raise CliError('invalid_path', f'UNC path is not supported for WSL channel: {s}')
    if s.startswith('/'):
        return s
    if not re.match(r'^[A-Za-z]:[\\/]', s):
        raise CliError('invalid_path', f'Expected absolute Windows drive path or Linux path, got: {s}')
    p = Path(s).resolve()
    drive = p.drive.rstrip(':').lower()
    if not drive:
        raise CliError('invalid_path', f'Could not resolve drive letter for path: {s}')
    rest = p.as_posix().split(':', 1)[1]
    return f'/mnt/{drive}{rest}'


def get_win_process_info(pid: int | None) -> tuple[bool, int | None]:
    """Return (is_alive, creation_filetime_100ns) using Win32 APIs (immune to tasklist substring/PID reuse)."""
    if not pid or pid <= 0:
        return False, None
    if os.name != 'nt':
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False, None
        except PermissionError:
            pass
        return True, None
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    kernel32.GetProcessTimes.argtypes = (wintypes.HANDLE,) + (ctypes.POINTER(wintypes.FILETIME),) * 4
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        # Access denied (5) and other query failures do not prove exit.
        return ctypes.get_last_error() != ERROR_INVALID_PARAMETER, None
    try:
        exit_code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return True, None
        alive = (exit_code.value == STILL_ACTIVE)
        ct, et, kt, ut = wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME()
        ctime = None
        if kernel32.GetProcessTimes(handle, ctypes.byref(ct), ctypes.byref(et), ctypes.byref(kt), ctypes.byref(ut)):
            ctime = (ct.dwHighDateTime << 32) | ct.dwLowDateTime
        return alive, ctime
    finally:
        kernel32.CloseHandle(handle)


def is_pid_alive(pid: int | None, expected_ctime: int | None = None) -> tuple[bool, str]:
    """Check whether PID is alive and strictly matches expected creation timestamp."""
    if not pid or pid <= 0:
        return False, 'missing_pid'
    alive, ctime = get_win_process_info(pid)
    if not alive:
        return False, 'exited'
    if ctime is None:
        return True, 'ctime_unreadable'
    if expected_ctime is not None and ctime != expected_ctime:
        return False, 'pid_reused'
    return True, 'alive'


def kill_process_tree(pid: int, expected_ctime: int | None = None) -> dict:
    """Terminate a verified Windows process tree; require taskkill exit_code==0 AND confirmed exit."""
    alive, reason = is_pid_alive(pid, expected_ctime)
    if reason == 'ctime_unreadable':
        return {'terminated': False, 'already_exited': False, 'reason': 'ctime_unreadable', 'exit_code': -1}
    if reason == 'pid_reused':
        return {'terminated': False, 'already_exited': False, 'reason': 'pid_identity_mismatch', 'exit_code': -1}
    if not alive:
        return {'terminated': True, 'already_exited': True, 'reason': reason, 'exit_code': 0}
    if expected_ctime is None:
        return {'terminated': False, 'already_exited': False, 'reason': 'missing_process_identity', 'exit_code': -1}

    try:
        proc = subprocess.run(
            ['taskkill', '/F', '/T', '/PID', str(pid)],
            capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=5,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {'terminated': False, 'already_exited': False, 'reason': type(exc).__name__, 'exit_code': -1}
    deadline = time.monotonic() + 2.5
    still_alive = True
    final_reason = 'alive'
    while time.monotonic() < deadline:
        still_alive, final_reason = is_pid_alive(pid, expected_ctime)
        if not still_alive:
            break
        time.sleep(0.15)

    # Only mark verified when taskkill itself succeeded (rc==0) AND root process is confirmed gone
    verified = (proc.returncode == 0) and (not still_alive)
    return {
        'terminated': verified,
        'already_exited': False,
        'exit_code': proc.returncode,
        'root_exited': not still_alive,
        'final_state': final_reason,
        'stderr': (proc.stderr or proc.stdout or '').strip()[-400:],
    }


def load_manual_service():
    os.environ.setdefault('MANUAL_MCP_PROJECT_ROOT', DEFAULT_PROJECT_ROOT)
    pipeline_str = str(MANUAL_MCP_PIPELINE_DIR)
    if pipeline_str not in sys.path:
        sys.path.insert(0, pipeline_str)
    from manual_mcp.paths import ContractError, Settings
    from manual_mcp.tasks import ManualService
    try:
        return ManualService(Settings.from_env()), ContractError
    except ContractError as exc:
        raise CliError(exc.code, str(exc), exit_code=2) from exc
    except (OSError, ValueError, UnicodeDecodeError, sqlite3.Error) as exc:
        raise CliError('local_state_unavailable', f'本机工件或任务状态暂不可读: {type(exc).__name__}', exit_code=1) from exc


def run_manual_op(fn) -> None:
    service, contract_err = load_manual_service()
    try:
        emit_json(fn(service))
    except contract_err as exc:
        raise CliError(exc.code, str(exc), exit_code=2) from exc
    except (OSError, ValueError, UnicodeDecodeError, sqlite3.Error) as exc:
        raise CliError('local_state_unavailable', f'本机工件或任务状态暂不可读: {type(exc).__name__}', exit_code=1) from exc


def read_text_arg(text: str | None, file_path: str | None, label: str) -> str:
    if file_path:
        p = Path(file_path)
        if not p.is_file():
            raise CliError('missing_input_file', f'Missing {label} file: {p}', exit_code=2)
        try:
            content = p.read_bytes().decode('utf-8')
        except (OSError, UnicodeDecodeError) as exc:
            raise CliError('local_state_unavailable', f'Cannot read {label} file {p}: {type(exc).__name__}', exit_code=1) from exc
        if not content.strip():
            raise CliError('empty_input', f'Input {label} file is empty: {p}', exit_code=2)
        return content
    if text is not None and text.strip():
        return text
    raise CliError('missing_argument', f'Must provide --{label} or --{label}-file', exit_code=2)


def cmd_lookup(args: argparse.Namespace) -> None:
    run_manual_op(lambda s: s.lookup_candidate(args.query, args.limit, args.status))


def cmd_list_tasks(args: argparse.Namespace) -> None:
    run_manual_op(lambda s: s.list_tasks(args.query, args.task_type, args.status, args.limit))


def cmd_get_task(args: argparse.Namespace) -> None:
    run_manual_op(lambda s: s.get_task(args.task_id))


def cmd_cancel_task(args: argparse.Namespace) -> None:
    run_manual_op(lambda s: s.cancel_task(args.task_id, args.reason))


def cmd_review(args: argparse.Namespace) -> None:
    question = read_text_arg(args.question, args.question_file, 'question')
    run_manual_op(lambda s: s.request_review(
        args.candidate_id,
        question,
        args.focus_path or None,
        parent_task_id=args.parent_task_id,
        target_paths=args.target_path or None,
        model=args.model,
        reasoning_effort=args.effort,
    ))


def cmd_sandbox(args: argparse.Namespace) -> None:
    brief = read_text_arg(args.study_brief, args.study_brief_file, 'study-brief')
    run_manual_op(lambda s: s.request_sandbox_experiment(
        args.candidate_id,
        args.user_intent,
        brief,
        args.experiment_name,
        parent_task_id=args.parent_task_id,
        reference_paths=args.reference_path or None,
        model=args.model,
        reasoning_effort=args.effort,
    ))


def find_win_codex() -> str:
    """Prefer native codex.exe over codex.cmd to avoid cmd.exe %VAR% expansion on valid paths."""
    found_exe = shutil.which('codex.exe')
    if found_exe and Path(found_exe).is_file():
        return found_exe
    appdata = Path(os.environ.get('APPDATA', r'C:\Users\Administrator\AppData\Roaming'))
    direct_vendor = appdata / 'npm' / 'node_modules' / '@openai' / 'codex' / 'node_modules' / '@openai' / 'codex-win32-x64' / 'vendor' / 'x86_64-pc-windows-msvc' / 'bin' / 'codex.exe'
    if direct_vendor.is_file():
        return str(direct_vendor)
    npm_openai = appdata / 'npm' / 'node_modules' / '@openai' / 'codex' / 'node_modules' / '@openai'
    if npm_openai.is_dir():
        for cand in sorted(npm_openai.glob('codex-win32-*/vendor/*/bin/codex.exe')):
            if cand.is_file():
                return str(cand)
    raise CliError('codex_binary_not_found', 'Native Windows codex.exe not found (refusing unsafe .cmd shim).', exit_code=1)


def decode_codex_jsonl(raw: str) -> tuple[str | None, str | None, bool]:
    session_id = None
    messages: list[str] = []
    turn_completed = False
    for line in raw.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        ev_type = ev.get('type')
        if ev_type == 'thread.started':
            session_id = ev.get('thread_id')
        elif ev_type == 'turn.completed':
            turn_completed = True
        elif (
            ev_type == 'item.completed'
            and isinstance(ev.get('item'), dict)
            and ev['item'].get('type') == 'agent_message'
        ):
            body = ev['item'].get('text')
            messages.append(body if isinstance(body, str) else '')
    return session_id, (messages[-1] if messages else None), turn_completed


def resolve_run_dir(run_id: str | None, run_dir: str | None) -> Path:
    runs_root = RUNS_DIR.resolve()
    if not (run_dir or run_id):
        raise CliError('missing_argument', 'Must provide --run-id or --run-dir', exit_code=2)
    with closing(open_state(read_only=True)) if STATE_DB.is_file() else nullcontext() as conn:
        cand = (Path(run_dir) if run_dir else runs_root / run_id).resolve()
        if cand.parent != runs_root:
            raise CliError('unmanaged_run_dir', f'Run directory must be a direct child of {runs_root}')
        if not run_dir and not cand.is_dir() and not (conn is not None and run_record(conn, cand.name)):
            indexed_ids = [] if conn is None else [
                row[0] for row in conn.execute('SELECT run_id FROM runs WHERE instr(run_id, ?) > 0', (run_id,))
            ]
            matches = set(indexed_ids)
            if runs_root.is_dir():
                matches.update(d.name for d in runs_root.iterdir() if run_id in d.name and d.is_dir()
                               and d.resolve().parent == runs_root and (d / 'meta.json').is_file())
            if not matches:
                raise CliError('run_not_found', f'Run not found for run_id={run_id}')
            if len(matches) > 1:
                raise CliError('ambiguous_run_id', f'Multiple runs matched run_id={run_id}')
            cand = (runs_root / matches.pop()).resolve()
            if cand.parent != runs_root:
                raise CliError('unmanaged_run_dir', f'Run directory must be a direct child of {runs_root}')
        indexed = conn is not None and run_record(conn, cand.name) is not None
    if not indexed and not (cand / 'meta.json').is_file():
        raise CliError('unmanaged_run_dir', f'Directory is not a registered commander run (missing meta.json): {cand}', exit_code=2)
    return cand


def cmd_exec_launch(args: argparse.Namespace) -> None:
    import worktree_state as wt
    if getattr(args, 'strict_push_sandbox', False):
        raise CliError('strict_push_sandbox_unavailable', 'OS-level push sandboxing is unavailable in v4.6')
    if args.deadline <= 0:
        raise CliError('invalid_deadline', '--deadline must be a positive integer')
    if args.permission_profile == 'protected_ro':
        raise CliError('isolation_required', 'protected_ro requires the Channel A sandbox. A Git worktree does not provide OS isolation.')
    request_id = (args.request_id or '').strip() or None
    explicit_worktree = getattr(args, 'worktree_id', None)
    worktree = None
    if explicit_worktree is not None or (request_id and request_id.startswith('wcc_wt_')):
        with state_transaction() as conn:
            worktree = wt.route_for_launch(conn, args, request_id)
    queue_on_lock = getattr(args, 'queue_on_lock', False)
    if queue_on_lock and not request_id:
        raise CliError('invalid_arguments', '--queue-on-lock requires an explicit --request-id')
    prompt_bytes = read_text_arg(args.prompt, args.prompt_file, 'prompt').encode('utf-8')
    user_prompt_bytes: bytes | None = None
    if getattr(args, 'user_prompt', None) is not None or getattr(args, 'user_prompt_file', None) is not None:
        user_prompt_bytes = read_text_arg(args.user_prompt, args.user_prompt_file, 'user-prompt').encode('utf-8')
    cwd = worktree['worktree_path'] if worktree else (args.cwd or (DEFAULT_PROJECT_ROOT if args.channel == 'win' else '/home/wjc'))
    scope_arg = 'local_cli' if args.caller_scope is None else args.caller_scope
    if any(not value.strip() or '\0' in value for value in (cwd, args.model, args.effort, scope_arg)):
        raise CliError('invalid_arguments', 'cwd, model, effort and caller scope must be non-empty and contain no NUL')
    if args.channel == 'win':
        hash_cwd = os.path.normcase(os.path.abspath(cwd))
        cwd = str(wt.native_path(cwd)) if re.fullmatch(r'/mnt/[A-Za-z](?:/.*)?', cwd) else os.path.abspath(cwd)
        if not explicit_worktree and not Path(cwd).is_dir():
            raise CliError('invalid_cwd', f'Windows working directory does not exist: {cwd}')
    else:
        cwd = hash_cwd = posixpath.normpath(to_wsl_path(cwd))
    key = wt.enclosing_checkout(cwd, args.channel)
    scope = scope_arg.strip()
    chain_id = getattr(args, 'chain_id', None)
    if chain_id is not None and (not chain_id.strip() or '\0' in chain_id):
        raise CliError('invalid_arguments', '--chain-id must be non-empty and contain no NUL')
    payload = {
        'schema_version': 'v4', 'channel': args.channel, 'cwd': hash_cwd,
        'model': args.model, 'effort': args.effort, 'deadline': args.deadline,
        'permission_profile': args.permission_profile, 'task_mode': args.task_mode,
        'caller_scope': scope, 'prompt_sha256': hashlib.sha256(prompt_bytes).hexdigest(),
    }
    if chain_id is not None:
        payload['chain_id'] = chain_id.strip()
    if worktree:
        payload.update(worktree_id=worktree['worktree_id'], creation_generation=worktree['creation_generation'],
                       worktree_path=worktree['worktree_path'])
    payload_hash = canonical_hash(payload)
    launch = {**payload, 'cwd': cwd, 'request_id': request_id}
    slug = re.sub(r'[^0-9A-Za-z_\-\u4e00-\u9fff]+', '_', args.run_name.strip()).strip('_')[:32]

    with state_transaction() as conn:
        key = wt.registered_checkout_key(conn, cwd, args.channel, key)
        receipt = conn.execute(
            'SELECT * FROM request_receipts WHERE caller_scope=? AND request_id=?', (scope, request_id),
        ).fetchone()
        if receipt:
            if receipt['payload_hash'] != payload_hash:
                raise CliError('request_mismatch', 'Request ID was already used with different parameters')
            row = run_record(conn, receipt['run_id'])
            emit_json(launch_response(json.loads(row['meta_json']), row['state'], receipt['status'], True))
            return

        queued = conn.execute(
            'SELECT * FROM queued_launches WHERE caller_scope=? AND request_id=?', (scope, request_id),
        ).fetchone()
        if queued:
            if queued['payload_hash'] != payload_hash:
                raise CliError('request_mismatch', 'Request ID was already used with different parameters')
            emit_json(queue_response(queued, deduplicated=True))
            return

        managed = wt.check_launch(conn, key, launch)
        git_checkout = os.name == 'nt' and bool(ntpath.splitdrive(key)[0]) and os.path.lexists(Path(key) / '.git')
        if managed:
            if args.channel != 'win':
                raise CliError('wsl_worktree_not_enabled_v46', 'Managed checkout workers use Windows')
            launch.update(worktree_id=managed['worktree_id'], creation_generation=managed['creation_generation'],
                          worktree_path=managed['worktree_path'])
        if (managed or git_checkout) and args.channel == 'win':
            launch['job_guard'] = True
        if git_checkout and args.channel == 'wsl':
            launch['verify_wsl_checkout_exit'] = True
        if args.task_mode in WRITE_MODES or managed:
            owner = workspace_blocker(conn, key)
            head = queue_head(conn, key) if queue_on_lock or managed else None
            if (owner or head) and not queue_on_lock:
                raise CliError('workspace_busy' if managed else 'workspace_locked',
                               'Workspace is occupied or has a queued request', owner_run_id=owner)
            if owner or head:
                # Freeze the resolved launch and its input before starting the waiter.
                dependency = owner or head['depends_on_run_id']
                queue_id = uuid.uuid4().hex
                now = time.time()
                conn.execute(
                    "INSERT INTO queued_launches VALUES (?,?,?,?,?,?,?,?,?,'queued',NULL,?,?)",
                    (queue_id, scope, request_id, key, dependency, payload_hash,
                     json.dumps({**launch, 'slug': slug}), prompt_bytes, user_prompt_bytes, now, now),
                )
                if managed:
                    conn.execute('INSERT INTO worktree_queue VALUES(?,?,?,?,?)',
                                 (queue_id, managed['worktree_id'], managed['creation_generation'],
                                  managed['worktree_path'], now))
                try:
                    spawn_detached('_queue-waiter', '--queue-id', queue_id)
                except OSError as exc:
                    raise CliError('spawn_failed', f'Failed to launch queue waiter: {exc}', 1) from exc
                queued = get_queued_launch(conn, queue_id)
            else:
                meta, status = claim_launch(conn, launch, slug, key, payload_hash)
        else:
            meta, status = claim_launch(conn, launch, slug, key, payload_hash)

    if queued is not None:
        emit_json(queue_response(queued))
    else:
        emit_json(start_claimed_run(meta, status, prompt_bytes, user_prompt_bytes))


def claim_launch(conn, launch: dict, slug: str, key: str, payload_hash: str) -> tuple[dict, dict]:
    now = time.time()
    run_id = f'{time.strftime("%Y%m%d_%H%M%S")}_{uuid.uuid4().hex[:8]}'
    if slug:
        run_id += f'_{slug}'
    meta = {**launch, 'run_id': run_id, 'workspace_key': key, 'created_ts': now}
    status = {**meta, 'state': 'starting', 'cleanup_state': 'not_needed', 'started_ts': now}
    request_id = meta['request_id']
    if request_id:
        conn.execute(
            'INSERT INTO request_receipts VALUES (?,?,?,?,?,?,?,?)',
            (meta['caller_scope'], request_id, 'exec-launch', payload_hash, run_id, 'claimed', now, now),
        )
    conn.execute(
        'INSERT INTO runs VALUES (?,?,?,?,?,?,?,?,?,?,?)',
        (run_id, request_id, key, meta['task_mode'], 'starting', 'not_needed', None,
         now, now, json.dumps(meta), json.dumps(status)),
    )
    if meta['task_mode'] in WRITE_MODES or meta.get('worktree_id'):
        conn.execute('INSERT OR REPLACE INTO workspace_locks VALUES (?,?,?,?,?,?,?)',
                     (key, run_id, None, None, 'active', now, now))
    if meta.get('worktree_id'):
        conn.execute('INSERT INTO worktree_runs VALUES(?,?,?,?,?)',
                     (run_id, meta['worktree_id'], meta['creation_generation'], meta['worktree_path'], now))
    return meta, status


def spawn_detached(command: str, arg: str, value: str):
    python = Path(sys.executable)
    pythonw = python.with_name('pythonw.exe')
    cmd = [str(pythonw if pythonw.is_file() else python), '-B', '-X', 'utf8',
           str(Path(__file__).resolve()), command, arg, value]
    return subprocess.Popen(cmd, close_fds=True, **hidden_process_options())


def start_claimed_run(meta: dict, status: dict, prompt_bytes: bytes, user_prompt_bytes: bytes | None) -> dict:
    run_id, request_id = meta['run_id'], meta['request_id']
    run_dir = RUNS_DIR / run_id
    spawn_error = None
    with state_transaction() as conn:
        row = run_record(conn, run_id)
        if row['state'] != 'starting' or row['cleanup_state'] != 'not_needed':
            return launch_response(meta, row['state'], 'failed', True)
        try:
            run_dir.mkdir(parents=True, exist_ok=False)
            (run_dir / 'prompt.txt').write_bytes(prompt_bytes)
            if user_prompt_bytes is not None:
                (run_dir / 'user_prompt.txt').write_bytes(user_prompt_bytes)
            if request_id and re.match(r'^wcc_[A-Za-z0-9_\-]{4,64}$', request_id):
                cap_file = RUNS_DIR / '_user_captures' / f'{request_id}.json'
                if cap_file.is_file():
                    try:
                        cap = json.loads(cap_file.read_text(encoding='utf-8', errors='replace'))
                        raw_u = cap.get('raw_prompt')
                        if isinstance(raw_u, str) and raw_u.strip():
                            (run_dir / 'user_prompt_browser.txt').write_text(raw_u, encoding='utf-8')
                    except Exception:
                        pass
            atomic_write_json(run_dir / 'meta.json', meta)
            export_status(run_dir, status)
            proc = spawn_detached('exec-worker', '--run-dir', str(run_dir))
        except OSError as exc:
            spawn_error = exc
            status.update(state='failed', error=f'spawn_failed: {exc}', failure_kind='infrastructure')
        else:
            _, ctime = get_win_process_info(proc.pid)
            status.update(worker_pid=proc.pid, worker_ctime=ctime)
        save_run_status(conn, run_dir, status)
        receipt_status = 'failed' if spawn_error else 'launched'
        conn.execute('UPDATE request_receipts SET status=?, updated_ts=? WHERE run_id=?',
                     (receipt_status, time.time(), run_id))
    if spawn_error:
        raise CliError('spawn_failed', f'Failed to launch worker process: {spawn_error}', 1, run_id=run_id)
    ensure_audit_viewer_best_effort()
    return {**launch_response(meta, status['state'], receipt_status, False), 'launcher_pid': proc.pid}


def queue_head(conn, key: str):
    return conn.execute(
        """SELECT queue_id, depends_on_run_id FROM queued_launches
           WHERE workspace_key=? AND status='queued' ORDER BY rowid LIMIT 1""",
        (key,),
    ).fetchone()


def get_queued_launch(conn, queue_id: str):
    return conn.execute('SELECT * FROM queued_launches WHERE queue_id=?', (queue_id,)).fetchone()


def queue_response(row, *, deduplicated: bool = False) -> dict:
    launch = json.loads(row['launch_json'])
    return {
        **{key: row[key] for key in ('queue_id', 'caller_scope', 'request_id', 'workspace_key',
                                    'depends_on_run_id', 'launched_run_id', 'created_ts', 'updated_ts')},
        **{key: launch.get(key) for key in ('channel', 'model', 'effort', 'cwd', 'task_mode', 'chain_id')},
        **{key: launch[key] for key in ('worktree_id', 'creation_generation', 'worktree_path') if key in launch},
        'state': row['status'], 'receipt_status': row['status'], 'deduplicated': deduplicated,
    }


def has_queue_table(conn) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='queued_launches'").fetchone() is not None


def read_queue(conn, caller_scope: str | None = None) -> list:
    if not has_queue_table(conn):
        return []
    if caller_scope is None:
        return conn.execute('SELECT * FROM queued_launches ORDER BY created_ts, queue_id').fetchall()
    return conn.execute(
        'SELECT * FROM queued_launches WHERE caller_scope=? ORDER BY created_ts, queue_id', (caller_scope,),
    ).fetchall()


def try_claim_queued_launch(queue_id: str) -> tuple[bool, tuple | None]:
    """Return whether to keep waiting, or the committed launch with frozen inputs."""
    with state_transaction() as conn:
        row = get_queued_launch(conn, queue_id)
        if row is None or row['status'] != 'queued':
            return False, None
        key = row['workspace_key']
        if queue_head(conn, key)['queue_id'] != queue_id:
            return True, None
        launch = json.loads(row['launch_json'])
        import worktree_state as wt
        try:
            managed = wt.check_launch(conn, key, launch)
        except CliError as exc:
            if exc.code == 'worktree_busy':
                return True, None
            conn.execute("UPDATE queued_launches SET status='aborted_workspace_invalid', updated_ts=? WHERE queue_id=?",
                         (time.time(), queue_id))
            conn.execute('DELETE FROM worktree_queue WHERE queue_id=?', (queue_id,))
            return False, None
        predecessor = run_record(conn, row['depends_on_run_id'])
        if not managed and predecessor['state'] in TERMINAL_STATES and predecessor['state'] != 'succeeded':
            conn.execute("UPDATE queued_launches SET status='aborted_dependency_failed', updated_ts=? WHERE queue_id=?",
                         (time.time(), queue_id))
            return False, None
        if workspace_blocker(conn, key):
            # An unreconciled exit is still a blocking lock, regardless of PID liveness.
            return True, None
        latest = conn.execute(
            """SELECT state, cleanup_state FROM runs WHERE workspace_key=?
               AND task_mode IN ('default','build')
               AND state IN ('succeeded','failed','timed_out','cancelled','finished_unverified')
               ORDER BY created_ts DESC, run_id DESC LIMIT 1""",
            (key,),
        ).fetchone()
        if not managed and any(dep is None or dep['state'] != 'succeeded'
               or dep['cleanup_state'] not in ('verified', 'not_needed') for dep in (predecessor, latest)):
            conn.execute("UPDATE queued_launches SET status='aborted_dependency_failed', updated_ts=? WHERE queue_id=?",
                         (time.time(), queue_id))
            return False, None
        slug = launch.pop('slug')
        meta, status = claim_launch(conn, launch, slug, key, row['payload_hash'])
        conn.execute("UPDATE queued_launches SET status='launched', launched_run_id=?, updated_ts=? WHERE queue_id=?",
                     (meta['run_id'], time.time(), queue_id))
        conn.execute('DELETE FROM worktree_queue WHERE queue_id=?', (queue_id,))
        return False, (meta, status, row['prompt'], row['user_prompt'])


def cmd_queue_waiter(args: argparse.Namespace) -> None:
    while True:
        wait, launch = try_claim_queued_launch(args.queue_id)
        if launch:
            start_claimed_run(*launch)
        if not wait:
            return
        time.sleep(QUEUE_POLL_SEC)


def cmd_exec_queue_list(args: argparse.Namespace) -> None:
    items = []
    if STATE_DB.is_file():
        with closing(open_state(read_only=True)) as conn:
            items = [queue_response(row) for row in read_queue(conn, args.caller_scope)]
    emit_json({'queued_launches': items})


def cancel_queued_launch(queue_id: str) -> dict | None:
    if not STATE_DB.is_file():
        return None
    with state_transaction() as conn:
        conn.execute(
            "UPDATE queued_launches SET status='cancelled', updated_ts=? WHERE queue_id=? AND status='queued'",
            (time.time(), queue_id),
        )
        row = get_queued_launch(conn, queue_id)
        if row is None:
            return None
        if row['status'] == 'cancelled':
            conn.execute('DELETE FROM worktree_queue WHERE queue_id=?', (queue_id,))
        result = queue_response(row)
        result['cancelled'] = row['status'] == 'cancelled'
        result['cleanup_status'] = 'already_launched' if row['status'] == 'launched' else row['status']
        return result


def cmd_exec_queue_cancel(args: argparse.Namespace) -> None:
    result = cancel_queued_launch(args.queue_id)
    if result is None:
        raise CliError('queue_not_found', 'Queue ID not found')
    emit_json(result)


def ensure_audit_viewer_best_effort() -> None:
    if os.environ.get('WCC_DISABLE_AUTO_VIEWER') == '1' or RUNS_DIR != COMMANDER_ROOT / 'runs':
        return
    try:
        import runs_viewer
        runs_viewer.ensure_running()
    except Exception:
        pass


def cmd_viewer_start(args: argparse.Namespace) -> None:
    import runs_viewer
    res = runs_viewer.ensure_running(port=args.port)
    emit_json(res)
    if not res.get('running'):
        sys.exit(1)


def hidden_process_options() -> dict:
    if os.name != 'nt':
        return {}
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0
    return {'startupinfo': si, 'creationflags': subprocess.CREATE_NO_WINDOW}


def launch_response(meta: dict, state: str, receipt_status: str, deduplicated: bool) -> dict:
    run_dir = RUNS_DIR / meta['run_id']
    return {
        **meta, 'launched': not deduplicated, 'deduplicated': deduplicated,
        'receipt_status': receipt_status, 'state': state, 'run_dir': str(run_dir),
        'status_file': str(run_dir / 'status.json'), 'report_file': str(run_dir / 'codex_report.md'),
    }


# A per-run guard serializes Linux startup with cancellation, including cancellation
# before wsl.exe has entered the distro. Only processes carrying this run's marker
# are signalled, and pidfds keep the signal bound to the observed process identity.
WSL_RUN_GUARD = r"""
import fcntl, os, signal, subprocess, sys, time
from pathlib import Path

mode, directory, token, *command = sys.argv[1:]
marker = b'WCC_RUN_TOKEN=' + token.encode('ascii')
root = Path(directory)
cancelled = root / '.wsl-cancelled'
with (root / '.wsl-guard').open('ab') as guard:
    fcntl.flock(guard, fcntl.LOCK_EX)
    if mode == 'start':
        if cancelled.exists():
            sys.exit(125)
        child = subprocess.Popen(command, env={**os.environ, 'WCC_RUN_TOKEN': token})
    else:
        cancelled.touch()

if mode == 'start':
    code = child.wait()
    sys.exit(code if code >= 0 else 128 - code)

deadline = time.monotonic() + 4
while time.monotonic() < deadline:
    active = False
    for proc in Path('/proc').iterdir():
        if not proc.name.isdecimal():
            continue
        try:
            fd = os.pidfd_open(int(proc.name))
        except ProcessLookupError:
            continue
        try:
            if marker in (proc / 'environ').read_bytes().split(b'\0'):
                signal.pidfd_send_signal(fd, signal.SIGKILL)
                active = True
        except (FileNotFoundError, PermissionError, ProcessLookupError):
            pass
        finally:
            os.close(fd)
    if not active:
        sys.exit(0)
    time.sleep(.1)
sys.exit(1)
"""


def wsl_guard_command(mode: str, run_dir: Path, token: str) -> list[str]:
    return ['wsl.exe', '-d', WSL_DISTRO, '--', '/usr/bin/python3', '-c', WSL_RUN_GUARD,
            mode, to_wsl_path(str(run_dir)), token]


def clean_wsl_run(run_dir: Path, status: dict) -> dict:
    token = status.get('wsl_run_token')
    if not token:
        return {'terminated': False, 'reason': 'missing_wsl_process_identity'}
    try:
        proc = subprocess.run(wsl_guard_command('cancel', run_dir, token), timeout=8, capture_output=True,
                              creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    except (CliError, OSError, subprocess.TimeoutExpired) as exc:
        return {'terminated': False, 'reason': type(exc).__name__}
    return {'terminated': proc.returncode == 0, 'exit_code': proc.returncode}


def cmd_exec_worker(args: argparse.Namespace) -> None:
    run_dir = resolve_run_dir(None, args.run_dir)
    stdout_path = run_dir / 'codex_stdout.jsonl'
    stderr_path = run_dir / 'codex_stderr.log'
    report_path = run_dir / 'codex_report.md'
    t0 = time.time()
    my_pid = os.getpid()
    _, my_ctime = get_win_process_info(my_pid)

    with state_transaction() as conn:
        row = run_record(conn, run_dir.name)
        if not row:
            raise CliError('unmanaged_worker', 'Workers require a registered SQLite run')
        meta, status = read_run(run_dir, conn)
        # A Windows virtualenv's pythonw.exe launcher and interpreter have
        # different PIDs. Replace the registered launcher with the worker under
        # the same transaction that prevents a second worker from claiming it.
        if (status['state'] != 'starting' or status['cleanup_state'] != 'not_needed'
                or not status.get('worker_pid')):
            raise CliError('worker_already_claimed', 'Run is already claimed by another worker')
        status.update(state='running', started_ts=t0, worker_pid=my_pid, worker_ctime=my_ctime)
        if meta.get('worktree_id') or meta.get('job_guard'):
            # A supervisor dying without a Job accounting receipt must leave a blocking state.
            status.update(cleanup_state='failed', job_verification='pending')
        if meta['channel'] == 'wsl':
            status['wsl_run_token'] = uuid.uuid4().hex
        save_run_status(conn, run_dir, status)

    if meta.get('worktree_id') or meta.get('job_guard'):
        exec_job_worker(run_dir, meta, status)
        return

    deadline = meta['deadline']
    proc = None
    try:
        prompt_bytes = (run_dir / 'prompt.txt').read_bytes()
        if hashlib.sha256(prompt_bytes).hexdigest() != meta['prompt_sha256']:
            raise CliError('prompt_hash_mismatch', 'Stored prompt differs from the launch receipt')
        options = [
            'exec', '--dangerously-bypass-approvals-and-sandbox', '--skip-git-repo-check',
            '-m', meta['model'], '-c', 'model_reasoning_effort=' + json.dumps(meta['effort']),
            '--json', '-C', meta['cwd'], '-',
        ]
        if meta['channel'] == 'win':
            cmd = [find_win_codex(), *options]
        else:
            cmd = [*wsl_guard_command('start', run_dir, status['wsl_run_token']),
                   '/usr/bin/timeout', '-k', '10s', f'{deadline}s', WSL_CODEX_BIN, *options]
        if os.environ.get('WCC_TEST_WORKER_CMD'):
            cmd = test_worker_command()

        cleanup_info = None
        timed_out = False
        with stdout_path.open('wb') as fo, stderr_path.open('wb') as fe:
            # Serialize child creation with cancel so cancel always has the child identity.
            with state_transaction() as conn:
                _, fresh = read_run(run_dir, conn)
                if fresh['state'] != 'running' or fresh['cleanup_state'] != 'not_needed':
                    return
                proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=fo, stderr=fe,
                                        **hidden_process_options())
                _, ctime = get_win_process_info(proc.pid)
                status.update(child_pid=proc.pid, child_ctime=ctime)
                save_run_status(conn, run_dir, status)
            try:
                proc.communicate(input=prompt_bytes, timeout=deadline)
            except subprocess.TimeoutExpired:
                timed_out = True
                cleanup_info = kill_process_tree(proc.pid, status['child_ctime'])
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    pass
            if meta['channel'] == 'wsl' and (timed_out or proc.returncode in (124, 137)):
                timed_out = True
                wsl_cleanup = clean_wsl_run(run_dir, status)
                cleanup_info = {'windows': cleanup_info, 'wsl': wsl_cleanup,
                                'terminated': wsl_cleanup['terminated']
                                and (cleanup_info is None or cleanup_info['terminated'])}

        if timed_out:
            cleanup_ok = cleanup_info['terminated']
            status.update(state='timed_out', cleanup_state='verified' if cleanup_ok else 'failed',
                          cleanup_verified=cleanup_ok, cleanup_detail=cleanup_info)
        else:
            session_id, final_msg, turn_completed = decode_codex_jsonl(
                stdout_path.read_text(encoding='utf-8', errors='replace'),
            )
            has_body = bool(final_msg and final_msg.strip())
            if has_body:
                atomic_write_bytes(report_path, final_msg.encode('utf-8'))
            state = 'failed'
            if proc.returncode == 0:
                state = 'succeeded' if turn_completed and has_body else 'finished_unverified'
            status.update(state=state, exit_code=proc.returncode, session_id=session_id,
                          turn_completed=turn_completed, report_file=str(report_path) if has_body else None)
            if meta.get('verify_wsl_checkout_exit'):
                cleanup_info = clean_wsl_run(run_dir, status)
                cleanup_ok = cleanup_info['terminated']
                status.update(cleanup_state='verified' if cleanup_ok else 'failed',
                              cleanup_verified=cleanup_ok, cleanup_detail=cleanup_info)
            if state == 'failed' and not session_id and not turn_completed:
                status['failure_kind'] = 'infrastructure'
    except Exception as exc:
        status.update(state='failed', cleanup_state='pending' if proc is not None else 'not_needed',
                      exit_code=-1, error=f'{type(exc).__name__}: {exc}', failure_kind='infrastructure')
    status['duration_sec'] = round(time.time() - t0, 2)
    try:
        status['stderr_tail'] = stderr_path.read_text(encoding='utf-8', errors='replace')[-600:]
    except OSError:
        status['stderr_tail'] = ''
    with state_transaction() as conn:
        _, fresh = read_run(run_dir, conn)
        if fresh['state'] == 'running' and not fresh.get('cancel_attempt'):
            if fresh['cleanup_state'] in ('failed', 'pending'):
                status['cleanup_state'] = fresh['cleanup_state']
            # The process has no remaining work after publishing its terminal receipt.
            save_run_status(conn, run_dir, status, finalizing_worker=True)


def test_worker_command():
    # The override is available only with explicit isolated test settings.
    root = Path(os.environ.get('WCC_WORKTREES_ROOT', '')).resolve()
    if (os.environ.get('WCC_DISABLE_AUTO_VIEWER') != '1' or not os.environ.get('WCC_WORKTREES_ROOT')
            or not root.is_relative_to(Path(tempfile.gettempdir()).resolve())
            or not COMMANDER_ROOT.is_relative_to(Path(tempfile.gettempdir()).resolve())):
        raise CliError('test_worker_not_isolated', 'Test worker requires a temporary Commander copy and worktree root')
    argv = json.loads(os.environ['WCC_TEST_WORKER_CMD'])
    if not isinstance(argv, list) or not argv or not all(isinstance(arg, str) and arg for arg in argv):
        raise CliError('invalid_test_worker', 'Test worker must be a JSON argv')
    return argv


def exec_job_worker(run_dir, meta, status):
    from windows_job import Job
    import worktree_state as wt

    job = None
    result = {'state': 'failed', 'failure_kind': 'infrastructure'}
    verification_failed = False
    try:
        with state_transaction() as conn:
            wt.check_launch(conn, meta['workspace_key'], meta)
        prompt = run_dir / 'prompt.txt'
        if hashlib.sha256(prompt.read_bytes()).hexdigest() != meta['prompt_sha256']:
            raise CliError('prompt_hash_mismatch', 'Stored prompt differs from launch receipt')
        if os.environ.get('WCC_TEST_WORKER_CMD'):
            cmd = test_worker_command()
        else:
            cmd = [find_win_codex(), 'exec', '--dangerously-bypass-approvals-and-sandbox', '--skip-git-repo-check',
                   '-m', meta['model'], '-c', 'model_reasoning_effort=' + json.dumps(meta['effort']),
                   '--json', '-C', meta['cwd'], '-']
        job = Job()
        with (prompt.open('rb') as stdin, (run_dir / OUTPUT_LOGS[0]).open('wb') as stdout,
              (run_dir / OUTPUT_LOGS[1]).open('wb') as stderr):
            with state_transaction() as conn:
                _, fresh = read_run(run_dir, conn)
                if not fresh.get('cancel_requested'):
                    env = wt.git_env(worker=True) if meta.get('worktree_id') else os.environ
                    job.start(cmd, meta['cwd'], env, stdin, stdout, stderr)
                    _, ctime = get_win_process_info(job.pid)
                    fresh.update(child_pid=job.pid, child_ctime=ctime)
                    save_run_status(conn, run_dir, fresh)
            if job.pid:
                deadline = time.monotonic() + meta['deadline']
                while True:
                    _, fresh = read_run(run_dir)
                    left = deadline - time.monotonic()
                    if fresh.get('cancel_requested'):
                        result = {'state': 'cancelled', 'cancelled_ts': time.time()}
                        break
                    if left <= 0:
                        result = {'state': 'timed_out'}
                        break
                    if job.wait_slice(min(left, 0.2)):
                        if not job.verify_empty():
                            raise OSError('Job contains processes after child exit')
                        session, body, complete = decode_codex_jsonl(
                            (run_dir / OUTPUT_LOGS[0]).read_text(encoding='utf-8', errors='replace'))
                        report = run_dir / 'codex_report.md'
                        if body and body.strip():
                            atomic_write_bytes(report, body.encode('utf-8'))
                        state = 'failed' if job.returncode else ('succeeded' if complete and body else 'finished_unverified')
                        result = dict(state=state, exit_code=job.returncode, session_id=session, turn_completed=complete,
                                      report_file=str(report) if report.is_file() else None)
                        if state == 'failed' and not session and not complete:
                            result['failure_kind'] = 'infrastructure'
                        break
            else:
                result = {'state': 'cancelled', 'cancelled_ts': time.time()}
    except BaseException as exc:
        result.update(state='failed', error=f'{type(exc).__name__}: {exc}', exit_code=-1)
    finally:
        if job is not None:
            try:
                verification_failed = not job.verify_empty()
            finally:
                job.close()
        with state_transaction() as conn:
            _, fresh = read_run(run_dir, conn)
            if fresh.get('cancel_requested') and result['state'] != 'timed_out':
                result.update(state='cancelled', cancelled_ts=time.time())
            fresh.update(result, cleanup_state='failed' if verification_failed else 'verified',
                         cleanup_verified=not verification_failed, job_active_processes=None if verification_failed else 0,
                         job_verification='unknown' if verification_failed else 'verified',
                         duration_sec=round(time.time() - status['started_ts'], 2))
            save_run_status(conn, run_dir, fresh, finalizing_worker=True)


def sample_output(run_dir: Path) -> dict[str, tuple[int, float]]:
    result = {}
    for name in OUTPUT_LOGS:
        try:
            with (run_dir / name).open('rb') as stream:
                result[name] = (stream.seek(0, 2), os.fstat(stream.fileno()).st_mtime)
        except OSError:
            pass
    return result


def cmd_exec_check(args: argparse.Namespace) -> None:
    """Strictly read-only status inspection, with a fallback for pre-v3.3 runs."""
    run_dir = resolve_run_dir(args.run_id, args.run_dir)
    meta, data = read_run(run_dir)
    samples = sample_output(run_dir).values()
    output = {'output_bytes': sum(size for size, _ in samples), 'last_output_age_sec': None,
              'last_output_mtime': max((mtime for _, mtime in samples), default=None)}
    if data is None:
        elapsed = round(time.time() - float(meta.get('created_ts', time.time())), 2)
        emit_json({
            'state': 'failed' if elapsed > 15 else 'starting',
            'run_id': meta.get('run_id'), 'elapsed_sec': elapsed,
            'liveness_note': 'status_missing_after_startup_grace' if elapsed > 15 else 'awaiting_worker_start',
            **output,
        })
        return
    if data.get('child_pid'):
        data['child_pid_alive'], data['child_pid_status'] = is_pid_alive(
            data['child_pid'], data.get('child_ctime'),
        )
    if data['state'] in ('starting', 'running'):
        elapsed = round(time.time() - float(data.get('started_ts', meta.get('created_ts', time.time()))), 2)
        data['elapsed_sec'] = elapsed
        alive, reason = is_pid_alive(data.get('worker_pid'), data.get('worker_ctime'))
        data.update(pid_alive=alive, pid_status=reason)
        if (data['state'] == 'starting' and elapsed > 15 and not alive
                or data['state'] == 'running' and not alive and elapsed > 5):
            data.update(effective_state='failed', liveness_note=f'worker_not_alive ({reason})')
        elif elapsed > int(data.get('deadline', 3600)) + 60:
            data['liveness_note'] = 'worker_past_deadline'
    emit_json({**data, **output})


def cmd_exec_list(args: argparse.Namespace) -> None:
    with closing(open_state(read_only=True)) if STATE_DB.is_file() else nullcontext() as conn:
        ids = set() if conn is None else {row[0] for row in conn.execute('SELECT run_id FROM runs')}
        if RUNS_DIR.is_dir():
            ids.update(d.name for d in RUNS_DIR.iterdir() if d.is_dir() and (d / 'meta.json').is_file())
        items = []
        for run_id in sorted(ids, reverse=True)[:max(0, args.limit)]:
            try:
                _, st = read_run(RUNS_DIR / run_id, conn)
                st = st or {'state': 'starting'}
            except CliError:
                st = {'state': 'corrupt'}
            items.append({'run_id': run_id, **{key: st.get(key) for key in (
                'state', 'channel', 'model', 'effort', 'duration_sec', 'report_file',
            )}})
    emit_json({'runs': items})


def cmd_exec_cancel(args: argparse.Namespace) -> None:
    run_dir = resolve_run_dir(args.run_id, args.run_dir)
    response, exit_code = cancel_run(run_dir)
    emit_json(response)
    if exit_code:
        sys.exit(exit_code)


def cancel_run(run_dir: Path) -> tuple[dict, int]:
    meta, _ = read_run(run_dir)
    if meta.get('worktree_id') or meta.get('job_guard'):
        return cancel_job_run(run_dir)
    run_id = run_dir.name
    with state_transaction() as conn:
        meta, data = read_run(run_dir, conn)
        if data is None:
            return {'cancelled': False, 'cleanup_status': 'status_missing', 'run_id': run_id}, 0
        state = data.get('state')
        terminal = state in TERMINAL_STATES
        cleanup_state = data.get('cleanup_state', 'not_needed')
        current = {'cancelled': False, 'cleanup_state': cleanup_state, 'state': state, 'run_id': run_id}
        if terminal and cleanup_state not in ('pending', 'failed'):
            return {**current, 'cleanup_status': 'already_terminal'}, 0
        if data.get('cancel_attempt') and time.time() - data.get('cancel_started_ts', 0) < 45:
            return {**current, 'cleanup_status': 'cleanup_in_progress'}, 0
        if not (data.get('worker_pid') or data.get('child_pid') or data.get('wsl_run_token')):
            if state != 'starting':
                return {**current, 'cleanup_status': 'missing_process_identity'}, 1
            if time.time() - data.get('started_ts', time.time()) <= 15:
                return {**current, 'cleanup_status': 'awaiting_worker_start'}, 1
        attempt = uuid.uuid4().hex
        data.update(cleanup_state='pending', cancel_attempt=attempt, cancel_started_ts=time.time())
        save_run_status(conn, run_dir, data)

    results = {}
    for role in ('worker', 'child'):
        pid, ctime = data.get(f'{role}_pid'), data.get(f'{role}_ctime')
        if not pid:
            continue
        alive, reason = is_pid_alive(pid, ctime)
        if not alive and (reason != 'pid_reused' or terminal or role == 'child'):
            results[role] = {'terminated': True, 'already_exited': True, 'reason': reason}
        elif ctime is None or reason in ('ctime_unreadable', 'pid_reused'):
            results[role] = {'terminated': False, 'reason': reason if ctime is not None else 'ctime_unreadable'}
        else:
            results[role] = kill_process_tree(pid, ctime)

    if (meta.get('channel') or data.get('channel')) == 'wsl' and (
        data.get('child_pid') or data.get('wsl_run_token')
    ):
        results['wsl'] = clean_wsl_run(run_dir, data)

    success = all(result['terminated'] for result in results.values())
    with state_transaction() as conn:
        _, fresh = read_run(run_dir, conn)
        if fresh.get('cancel_attempt') != attempt:
            return {'cancelled': False, 'cleanup_status': 'state_changed', 'run_id': run_id,
                    'state': fresh['state'], 'cleanup_state': fresh['cleanup_state']}, 0
        terminal = fresh['state'] in TERMINAL_STATES
        fresh.pop('cancel_attempt')
        fresh.pop('cancel_started_ts', None)
        fresh.update(cleanup_state='verified' if success else 'failed', cleanup_verified=success)
        if success:
            now = time.time()
            if terminal:
                fresh['recleanup_ts'] = now
            else:
                fresh.update(state='cancelled', cancelled_ts=now)
                if fresh.get('started_ts') is not None:
                    fresh['duration_sec'] = round(max(0, now - fresh['started_ts']), 2)
                conn.execute(
                    "UPDATE request_receipts SET status='failed', updated_ts=? WHERE run_id=? AND status='claimed'",
                    (now, run_id),
                )
        save_run_status(conn, run_dir, fresh)
    return {
        'cancelled': success and not terminal, 're_cleaned': success and terminal,
        'cleanup_status': 'terminated_verified' if success else 'terminate_failed',
        'cleanup_state': fresh['cleanup_state'], 'run_id': run_id, 'state': fresh['state'],
        'pid': fresh.get('worker_pid'), 'child_pid': fresh.get('child_pid'),
        'already_exited': bool(results.get('worker', {}).get('already_exited', False)),
        'detail': results.get('worker'), 'child_detail': results.get('child'), 'wsl_detail': results.get('wsl'),
    }, int(not success)


def cancel_job_run(run_dir):
    run_id = run_dir.name
    with state_transaction() as conn:
        _, status = read_run(run_dir, conn)
        if status['state'] in TERMINAL_STATES:
            return dict(run_id=run_id, cancelled=False, cleanup_status='already_terminal',
                        cleanup_state=status['cleanup_state'], state=status['state']), int(status['cleanup_state'] == 'failed')
        if not status.get('worker_pid'):
            return dict(run_id=run_id, cancelled=False, cleanup_status='awaiting_worker_start'), 1
        status['cancel_requested'] = True
        save_run_status(conn, run_dir, status)
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        _, status = read_run(run_dir)
        if status['state'] in TERMINAL_STATES:
            success = status['cleanup_state'] == 'verified'
            return dict(run_id=run_id, cancelled=success and status['state'] == 'cancelled',
                        cleanup_status='terminated_verified' if success else 'terminate_failed',
                        cleanup_state=status['cleanup_state'], state=status['state']), int(not success)
        alive, reason = is_pid_alive(status.get('worker_pid'), status.get('worker_ctime'))
        if not alive and reason in ('exited', 'pid_reused') and status['state'] != 'starting':
            with state_transaction() as conn:
                _, status = read_run(run_dir, conn)
                if status['state'] not in TERMINAL_STATES:
                    status.update(state='finished_unverified', cleanup_state='failed', cleanup_verified=False)
                    save_run_status(conn, run_dir, status)
            return dict(run_id=run_id, cancelled=False, cleanup_status='job_verification_unavailable',
                        cleanup_state=status['cleanup_state'], state=status['state']), 1
        time.sleep(0.1)
    return dict(run_id=run_id, cancelled=False, cleanup_status='cleanup_in_progress'), 1


def build_parser() -> argparse.ArgumentParser:
    p = JsonArgumentParser(description='Web Gemini -> Local Codex Commander CLI')
    sub = p.add_subparsers(dest='cmd', required=True)
    import worktree_state
    worktree_state.add_commands(sub)

    sp = sub.add_parser('lookup')
    sp.add_argument('--query', default='')
    sp.add_argument('--limit', type=int, default=10)
    sp.add_argument('--status', default='all', choices=('all', 'passed', 'v1_fail', 'pending', 'diagnostic'))
    sp.set_defaults(func=cmd_lookup)

    sp = sub.add_parser('list-tasks')
    sp.add_argument('--query', default='')
    sp.add_argument('--task-type', default='all', choices=('all', 'review', 'sandbox_experiment'))
    sp.add_argument('--status', default='all')
    sp.add_argument('--limit', type=int, default=10)
    sp.set_defaults(func=cmd_list_tasks)

    sp = sub.add_parser('get-task')
    sp.add_argument('--task-id', required=True)
    sp.set_defaults(func=cmd_get_task)

    sp = sub.add_parser('cancel-task')
    sp.add_argument('--task-id', required=True)
    sp.add_argument('--reason', default=None)
    sp.set_defaults(func=cmd_cancel_task)

    sp = sub.add_parser('review')
    sp.add_argument('--question', default=None)
    sp.add_argument('--question-file', default=None)
    sp.add_argument('--candidate-id', default=None)
    sp.add_argument('--focus-path', action='append', default=[])
    sp.add_argument('--parent-task-id', default=None)
    sp.add_argument('--target-path', action='append', default=[])
    sp.add_argument('--model', default=None)
    sp.add_argument('--effort', default=None)
    sp.set_defaults(func=cmd_review)

    sp = sub.add_parser('sandbox')
    sp.add_argument('--user-intent', required=True)
    sp.add_argument('--study-brief', default=None)
    sp.add_argument('--study-brief-file', default=None)
    sp.add_argument('--candidate-id', default=None)
    sp.add_argument('--experiment-name', default=None)
    sp.add_argument('--parent-task-id', default=None)
    sp.add_argument('--reference-path', action='append', default=[])
    sp.add_argument('--model', default=None)
    sp.add_argument('--effort', default=None)
    sp.set_defaults(func=cmd_sandbox)

    sp = sub.add_parser('exec-launch')
    sp.add_argument('--channel', required=True, choices=('win', 'wsl'))
    sp.add_argument('--permission-profile', default='dev_full', choices=('dev_full', 'protected_ro'))
    sp.add_argument('--request-id', default=None)
    sp.add_argument('--caller-scope')
    sp.add_argument('--task-mode', choices=TASK_MODES, default='default')
    sp.add_argument('--prompt', default=None)
    sp.add_argument('--prompt-file', default=None)
    sp.add_argument('--user-prompt', default=None)
    sp.add_argument('--user-prompt-file', default=None)
    sp.add_argument('--cwd', default=None)
    sp.add_argument('--worktree-id')
    sp.add_argument('--strict-push-sandbox', action='store_true')
    sp.add_argument('--model', default=DEFAULT_MODEL)
    sp.add_argument('--effort', default=DEFAULT_EFFORT)
    sp.add_argument('--deadline', type=int, default=3600)
    sp.add_argument('--run-name', default='')
    sp.add_argument('--chain-id', default=None)
    sp.add_argument('--queue-on-lock', action='store_true')
    sp.set_defaults(func=cmd_exec_launch)

    sp = sub.add_parser('exec-worker')
    sp.add_argument('--run-dir', required=True)
    sp.set_defaults(func=cmd_exec_worker)

    sp = sub.add_parser('exec-check')
    sp.add_argument('--run-id', default=None)
    sp.add_argument('--run-dir', default=None)
    sp.set_defaults(func=cmd_exec_check)

    sp = sub.add_parser('exec-list')
    sp.add_argument('--limit', type=int, default=10)
    sp.set_defaults(func=cmd_exec_list)

    sp = sub.add_parser('exec-cancel')
    sp.add_argument('--run-id', default=None)
    sp.add_argument('--run-dir', default=None)
    sp.set_defaults(func=cmd_exec_cancel)

    sp = sub.add_parser('exec-queue-list')
    sp.add_argument('--caller-scope', default=None)
    sp.set_defaults(func=cmd_exec_queue_list)

    sp = sub.add_parser('exec-queue-cancel')
    sp.add_argument('--queue-id', required=True)
    sp.set_defaults(func=cmd_exec_queue_cancel)

    sp = sub.add_parser('_queue-waiter')
    sp.add_argument('--queue-id', required=True)
    sp.set_defaults(func=cmd_queue_waiter)

    sp = sub.add_parser('viewer-start')
    sp.add_argument('--port', type=int, default=18765)
    sp.set_defaults(func=cmd_viewer_start)

    return p


def main() -> None:
    parser = build_parser()
    try:
        args = parser.parse_args()
        args.func(args)
    except CliError as exc:
        emit_error(exc.code, exc.message, exc.exit_code, **exc.details)
    except (OSError, UnicodeDecodeError, sqlite3.Error) as exc:
        emit_error('local_state_unavailable', f'本机状态读取失败: {type(exc).__name__}', 1)
    except Exception as exc:
        emit_error(type(exc).__name__, str(exc), 1)


if __name__ == '__main__':
    sys.modules['commander_cli'] = sys.modules[__name__]
    main()
