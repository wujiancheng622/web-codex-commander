"""Windows worktree routing, Git identity and durable lifecycle operations."""
from __future__ import annotations

from contextlib import ExitStack, closing
import ctypes
from ctypes import wintypes
import json
import ntpath
import os
from pathlib import Path
import re
import shutil
import tempfile
import threading
import time
import uuid

import commander_cli as cli
from windows_job import Job

SCOPES = ('web_skill', 'desktop_skill', 'local_cli')
WT_ID = re.compile(r'wt_[0-9a-f]{32}\Z')
REQUEST = re.compile(r'wcc_wt_[a-z0-9]{1,20}_[a-z0-9]{1,32}\Z')
NEW = re.compile(r'new(?::([A-Za-z0-9_-]{1,32}))?\Z')
SNAPSHOT = ('worktree_id', 'operation_id', 'expected_generation', 'expected_revision',
            'expected_base_ref', 'expected_base_oid', 'expected_source_ref', 'expected_source_oid')
TERMINAL = ('succeeded', 'failed')
OPEN_OPERATION = "phase NOT IN ('succeeded','failed')"
UNSAFE_CONFIG = re.compile(r'^(merge\..+\.driver|filter\..+\.(clean|smudge|process)|extensions\.partialclone)$', re.I)
GIT_OPERATIONS = ('MERGE_HEAD', 'REBASE_HEAD', 'rebase-merge', 'rebase-apply', 'CHERRY_PICK_HEAD',
                  'REVERT_HEAD', 'sequencer', 'BISECT_LOG')
DEFAULT_ALLOWED = (r'D:\src\new_policy_test', r'D:\src\etf', r'D:\src\quant-report-archive',
                   r'D:\src\quant-report-replay', r'D:\src\qmt_gate', r'D:\src\policy')

SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_migrations(version INTEGER PRIMARY KEY, applied_ts REAL NOT NULL);
CREATE TABLE IF NOT EXISTS worktrees(
    worktree_id TEXT PRIMARY KEY, repo_key TEXT NOT NULL, repo_root TEXT NOT NULL,
    base_checkout_key TEXT NOT NULL, owner_channel TEXT NOT NULL, worktree_path TEXT NOT NULL UNIQUE,
    git_common_dir TEXT NOT NULL, git_admin_dir TEXT, worktree_vol_serial INTEGER,
    worktree_file_index TEXT, admin_vol_serial INTEGER, admin_file_index TEXT,
    creation_generation TEXT NOT NULL, slug TEXT, base_branch_ref TEXT NOT NULL, branch_ref TEXT NOT NULL,
    created_base_oid TEXT NOT NULL, merged_source_oid TEXT, merged_result_oid TEXT,
    status TEXT NOT NULL, caller_scope TEXT NOT NULL, create_request_id TEXT, revision INTEGER NOT NULL,
    created_ts REAL NOT NULL, updated_ts REAL NOT NULL,
    base_vol_serial INTEGER NOT NULL, base_file_index TEXT NOT NULL,
    common_vol_serial INTEGER NOT NULL, common_file_index TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS worktrees_repo ON worktrees(repo_key, status, updated_ts);
CREATE UNIQUE INDEX IF NOT EXISTS worktrees_branch ON worktrees(repo_key, branch_ref) WHERE status != 'removed';
CREATE UNIQUE INDEX IF NOT EXISTS worktrees_create_request ON worktrees(caller_scope, create_request_id);
CREATE TABLE IF NOT EXISTS worktree_routes(
    caller_scope TEXT NOT NULL, request_id TEXT NOT NULL, repo_key TEXT NOT NULL,
    worktree_id TEXT NOT NULL REFERENCES worktrees(worktree_id), creation_generation TEXT NOT NULL,
    owner_channel TEXT NOT NULL, directive_hash TEXT NOT NULL, created_ts REAL NOT NULL,
    PRIMARY KEY(caller_scope, request_id)
);
CREATE TABLE IF NOT EXISTS worktree_operations(
    operation_id TEXT PRIMARY KEY, worktree_id TEXT NOT NULL REFERENCES worktrees(worktree_id),
    repo_key TEXT NOT NULL, op_kind TEXT NOT NULL, request_hash TEXT NOT NULL,
    target_generation TEXT NOT NULL, expected_revision INTEGER NOT NULL, expected_base_ref TEXT NOT NULL,
    expected_base_oid TEXT NOT NULL, expected_source_ref TEXT NOT NULL, expected_source_oid TEXT NOT NULL,
    frozen_worktree_path TEXT NOT NULL, frozen_admin_dir TEXT NOT NULL, phase TEXT NOT NULL,
    owner_pid INTEGER, owner_ctime INTEGER, result_json TEXT, created_ts REAL NOT NULL, updated_ts REAL NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS worktree_repo_active_op ON worktree_operations(repo_key)
    WHERE phase NOT IN ('succeeded','failed');
CREATE TABLE IF NOT EXISTS worktree_runs(
    run_id TEXT PRIMARY KEY REFERENCES runs(run_id), worktree_id TEXT NOT NULL REFERENCES worktrees(worktree_id),
    creation_generation TEXT NOT NULL, worktree_path TEXT NOT NULL, created_ts REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS worktree_queue(
    queue_id TEXT PRIMARY KEY REFERENCES queued_launches(queue_id),
    worktree_id TEXT NOT NULL REFERENCES worktrees(worktree_id),
    creation_generation TEXT NOT NULL, worktree_path TEXT NOT NULL, created_ts REAL NOT NULL
);
INSERT OR IGNORE INTO schema_migrations VALUES(46, (julianday('now') - 2440587.5) * 86400);
"""


def fail(code, message, exit_code=2, **details):
    raise cli.CliError(code, message, exit_code, **details)


def initialized(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='worktrees'").fetchone() is not None


def native_path(raw):
    match = re.fullmatch(r'/mnt/([a-zA-Z])(/.*)?', str(raw))
    if match:
        return Path(ntpath.normpath(f'{match[1]}:{match[2] or "/"}'))
    if str(raw).startswith(('/', '\\\\')):
        fail('wsl_worktree_not_enabled_v46', 'Only Windows drive paths are supported')
    path = Path(raw)
    if os.name != 'nt' or not path.resolve().drive:
        fail('wsl_worktree_not_enabled_v46', 'Only Windows drive paths are supported')
    return path


def file_identity(path):
    class FileInformation(ctypes.Structure):
        _fields_ = [
            ('attributes', wintypes.DWORD), ('created', wintypes.FILETIME),
            ('accessed', wintypes.FILETIME), ('written', wintypes.FILETIME),
            ('volume', wintypes.DWORD), ('size_high', wintypes.DWORD), ('size_low', wintypes.DWORD),
            ('links', wintypes.DWORD), ('index_high', wintypes.DWORD), ('index_low', wintypes.DWORD),
        ]

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                  wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.GetFileInformationByHandle.argtypes = (wintypes.HANDLE, ctypes.POINTER(FileInformation))
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.CreateFileW(str(path), 0, 7, None, 3, 0x02000000 | 0x00200000, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        info = FileInformation()
        if not kernel.GetFileInformationByHandle(handle, ctypes.byref(info)):
            raise ctypes.WinError(ctypes.get_last_error())
        if info.attributes & 0x400:
            fail('worktree_identity_mismatch', 'Reparse points cannot stand in for frozen directories')
        return info.volume, str((info.index_high << 32) | info.index_low)
    finally:
        kernel.CloseHandle(handle)


def git_env(*, worker=False):
    env = os.environ.copy()
    if not worker:
        env = {key: value for key, value in env.items() if not key.upper().startswith('GIT_')}
        env.update(GIT_OPTIONAL_LOCKS='0', GIT_NO_REPLACE_OBJECTS='1', GIT_NO_LAZY_FETCH='1',
                   GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull)
    env.update(GIT_ALLOW_PROTOCOL='', GIT_TERMINAL_PROMPT='0', GIT_SSH_COMMAND='false')
    return env


class Git:
    def __init__(self, budget=15):
        self.deadline = time.monotonic() + budget

    def __enter__(self):
        self._hooks = tempfile.TemporaryDirectory(prefix='wcc-empty-hooks-')
        # A file cannot contain runnable hook entries, even with Git running as this user.
        self.hooks = Path(self._hooks.name) / 'disabled'
        self.hooks.touch()
        return self

    def __exit__(self, *_):
        self._hooks.cleanup()

    def run(self, cwd, *args, allow=(0,), limit=1024 * 1024, truncate=False):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            fail('git_probe_timeout', 'Git request budget exhausted', 1)
        options = ['-c', f'core.hooksPath={self.hooks.as_posix()}', '-c', 'core.fsmonitor=false',
                   '-c', 'core.untrackedCache=false', '-c', 'maintenance.auto=false',
                   '-c', 'gc.auto=0', '-c', 'diff.external=']
        exe = shutil.which('git.exe')
        if not exe:
            fail('git_unavailable', 'Windows Git could not be located', 1)
        argv = [exe, '--no-optional-locks', *options, *args]
        captured = [bytearray(), bytearray()]
        overflow = [False, False]
        readers = []

        def drain(index, stream, cap):
            with stream:
                while chunk := stream.read1(8192):
                    room = max(0, cap - len(captured[index]))
                    captured[index].extend(chunk[:room])
                    overflow[index] |= len(chunk) > room

        job = Job()
        try:
            with open(os.devnull, 'rb') as stdin:
                with ExitStack() as writers:
                    pipes = []
                    for index, cap in enumerate((limit, 16 * 1024)):
                        read_fd, write_fd = os.pipe()
                        stream = os.fdopen(read_fd, 'rb')
                        pipes.append(writers.enter_context(os.fdopen(write_fd, 'wb')))
                        reader = threading.Thread(target=drain, args=(index, stream, cap), daemon=True)
                        reader.start()
                        readers.append(reader)
                    job.start(argv, cwd, git_env(), stdin, *pipes)
            cleanup_budget = min(0.3, remaining / 4)
            finished = job.wait_slice(max(0, self.deadline - time.monotonic() - cleanup_budget))
        finally:
            try:
                verified = job.verify_empty(timeout=max(0, self.deadline - time.monotonic()))
            finally:
                job.close()
            for reader in readers:
                reader.join(max(0, self.deadline - time.monotonic()) if verified else 0)
            if not verified:
                fail('git_cleanup_unverified', 'Git process Job cleanup could not be verified', 1)
        if not finished or any(reader.is_alive() for reader in readers):
            fail('git_probe_timeout', 'Git request budget exhausted', 1)
        if overflow[0] and not truncate:
            fail('git_output_limit', 'Git metadata exceeds the inspection limit', 1)
        if job.returncode not in allow:
            fail('git_command_failed', captured[1].decode('utf-8', 'replace').strip() or 'Git failed',
                 1, git_exit_code=job.returncode)
        return bytes(captured[0]), job.returncode, overflow[0]

    def output(self, cwd, *args, **kwargs):
        return self.run(cwd, *args, **kwargs)[0].decode('utf-8', 'surrogateescape').strip()

    def oid(self, cwd, ref):
        return self.output(cwd, 'rev-parse', '--verify', '--end-of-options', ref + '^{commit}', allow=(0, 128))

    def config(self, cwd):
        keys = self.output(cwd, 'config', '--null', '--name-only', '--list').split('\0')
        if any(UNSAFE_CONFIG.fullmatch(key) for key in keys):
            fail('unsafe_git_config', 'Git configuration contains an external driver or partial clone')

    def status(self, cwd):
        raw = self.run(cwd, 'status', '--porcelain=v1', '-z', '--untracked-files=all', '--ignored=matching',
                       '--ignore-submodules=none')[0]
        entries = iter(raw.split(b'\0')[:-1])
        files = []
        for entry in entries:
            files.append(entry)
            if b'R' in entry[:2] or b'C' in entry[:2]:
                next(entries)
        return files

    def check_operations(self, admin):
        if any((admin / name).exists() for name in GIT_OPERATIONS):
            fail('git_operation_in_progress', 'Git has an operation in progress')

    def check_gitlinks(self, cwd, oid):
        for args in [('ls-files', '--stage', '-z'), ('ls-tree', '-r', '-z', oid)]:
            raw, _, _ = self.run(cwd, *args)
            if any(item.startswith(b'160000 ') for item in raw.split(b'\0')):
                fail('submodule_unsupported', 'Gitlinks are outside the v4.6 worktree scope')

    def ancestor(self, cwd, older, newer):
        _, code, _ = self.run(cwd, 'merge-base', '--is-ancestor', older, newer, allow=(0, 1))
        if code and self.output(cwd, 'rev-parse', '--is-shallow-repository') == 'true':
            fail('shallow_history_insufficient', 'The local shallow history cannot prove ancestry')
        return code == 0

    def entries(self, cwd):
        output, _, _ = self.run(cwd, 'worktree', 'list', '--porcelain', '-z')
        entries = {}
        for group in output.split(b'\0\0'):
            fields = group.decode('utf-8', 'surrogateescape').split('\0')
            if fields[0].startswith('worktree '):
                entries[cli.workspace_key(fields[0][9:])] = {field.split(' ', 1)[0] for field in fields[1:]}
        return entries


def same(a, b):
    return cli.workspace_key(str(a)) == cli.workspace_key(str(b))


def resolve_repo(git, raw, *, authorize=True):
    directory = native_path(raw)
    if not directory.is_dir():
        fail('not_a_git_repo', 'Repository path is missing')
    info = git.output(directory, 'rev-parse', '--is-bare-repository', allow=(0, 128))
    if info == 'true':
        fail('bare_repo_unsupported', 'A base checkout is required')
    if info != 'false':
        fail('not_a_git_repo', 'The directory is outside a Git checkout')
    root = Path(git.output(directory, 'rev-parse', '--show-toplevel')).resolve(strict=True)
    common = Path(git.output(root, 'rev-parse', '--path-format=absolute', '--git-common-dir')).resolve(strict=True)
    admin = Path(git.output(root, 'rev-parse', '--absolute-git-dir')).resolve(strict=True)
    if authorize:
        configured = os.environ.get('WCC_WORKTREE_ALLOWED_ROOTS')
        roots = (Path(path).resolve() for path in configured.split(os.pathsep) if path) if configured is not None else (
            Path(path).resolve() for path in DEFAULT_ALLOWED)
        if not any(same(root, allowed) and same(common, allowed / '.git') for allowed in roots):
            fail('repo_not_authorized', 'The real checkout and Git common directory must match an authorized repository')
    return root, common, admin


def lookup(db, worktree_id):
    if not WT_ID.fullmatch(worktree_id or ''):
        fail('invalid_worktree_id', 'Expected wt_ followed by 32 lowercase hexadecimal digits')
    row = db.execute('SELECT * FROM worktrees WHERE worktree_id=?', (worktree_id,)).fetchone()
    if row is None:
        fail('worktree_not_found', 'Unknown worktree ID')
    return dict(row)


def operation(db, operation_id):
    return db.execute('SELECT * FROM worktree_operations WHERE operation_id=?', (operation_id,)).fetchone()


def active_operation(db, repo_key):
    return db.execute(f'SELECT operation_id FROM worktree_operations WHERE repo_key=? AND {OPEN_OPERATION}',
                      (repo_key,)).fetchone()


def repo_checkout_keys(db, repo_key):
    keys = set()
    for row in db.execute('SELECT base_checkout_key,worktree_path FROM worktrees WHERE repo_key=?', (repo_key,)):
        keys.update((row['base_checkout_key'], cli.workspace_key(row['worktree_path'])))
    return keys


def assert_repo_idle(db, repo_key, keys=(), *, own_operation=None):
    op = active_operation(db, repo_key)
    if op and op['operation_id'] != own_operation:
        fail('worktree_busy', 'Repository has a lifecycle operation', operation_id=op['operation_id'])
    for key in repo_checkout_keys(db, repo_key).union(keys):
        outstanding = db.execute("""SELECT 1 FROM runs WHERE workspace_key=? AND
            (state IN ('starting','running') OR cleanup_state IN ('pending','failed')) LIMIT 1""", (key,)).fetchone()
        if outstanding or cli.workspace_blocker(db, key) or cli.queue_head(db, key):
            fail('worktree_busy', 'Repository has an occupied or queued checkout')


def legacy_native_path(cwd, channel):
    if channel == 'wsl':
        return native_path(cwd) if re.match(r'^/mnt/[A-Za-z](?:/|$)', cwd) else None
    return Path(cwd)


def enclosing_checkout(cwd, channel):
    path = legacy_native_path(cwd, channel)
    if path is None:
        return cli.workspace_key(cwd, channel)
    path = path.resolve()
    for candidate in (path, *path.parents):
        if os.path.lexists(candidate / '.git'):
            return cli.workspace_key(str(candidate))
    return cli.workspace_key(str(path))


def checkout_record(db, key):
    return next((row for row in db.execute("SELECT * FROM worktrees WHERE status != 'removed'")
                 if cli.workspace_key(row['worktree_path']) == key), None)


def registered_checkout_key(db, cwd, channel, fallback):
    native = legacy_native_path(cwd, channel)
    if native is None:
        return fallback
    lexical = Path(cli.workspace_key(str(native)))
    real = Path(fallback)
    for row in db.execute("SELECT worktree_path FROM worktrees WHERE status != 'removed'"):
        key = cli.workspace_key(row['worktree_path'])
        root = Path(key)
        if lexical.is_relative_to(root) or real.is_relative_to(root):
            return key
    return fallback


def check_launch(db, key, launch):
    row = checkout_record(db, key)
    repos = {entry[0] for entry in db.execute('SELECT repo_key FROM worktrees WHERE base_checkout_key=?', (key,))}
    if row:
        repos.add(row['repo_key'])
    for repo in repos:
        if active_operation(db, repo):
            fail('worktree_busy', 'Repository has an open lifecycle operation')
    if row:
        if row['status'] != 'active':
            fail('worktree_not_active', 'Worktree is unavailable for launch')
        if launch.get('worktree_id') and (launch['worktree_id'] != row['worktree_id'] or
                                        launch['creation_generation'] != row['creation_generation']):
            fail('worktree_route_mismatch', 'Worktree route generation has changed')
        verify_links(row)
    elif launch.get('worktree_id'):
        fail('worktree_route_mismatch', 'Worktree checkout is missing from the active registry')
    return row


def assert_identity(path, row, prefix):
    if not path.is_dir():
        fail('worktree_stale', 'Frozen directory is absent')
    if (not same(path.resolve(strict=True), path)
            or file_identity(path) != (row[f'{prefix}_vol_serial'], row[f'{prefix}_file_index'])):
        fail('worktree_identity_mismatch', 'Frozen directory file identity changed')


def read_link(path, prefix=''):
    try:
        if path.is_symlink():
            fail('worktree_identity_mismatch', 'Git link has been replaced by a symbolic link')
        line = path.read_text(encoding='utf-8').strip()
    except (OSError, UnicodeError):
        fail('worktree_identity_mismatch', 'Git link could not be read')
    if not line.startswith(prefix) or '\n' in line or '\r' in line:
        fail('worktree_identity_mismatch', 'Git link is malformed')
    target = Path(line[len(prefix):])
    return (path.parent / target).resolve()


def verify_checkout(row):
    checkout, admin = Path(row['worktree_path']), Path(row['git_admin_dir'])
    assert_identity(checkout, row, 'worktree')
    if not same(read_link(checkout / '.git', 'gitdir: '), admin):
        fail('worktree_identity_mismatch', 'Checkout points outside its frozen Git administration directory')


def verify_admin(row):
    checkout, admin = Path(row['worktree_path']), Path(row['git_admin_dir'])
    assert_identity(admin, row, 'admin')
    marker = admin / '.wcc_generation'
    if (marker.is_symlink() or not marker.is_file() or
            marker.read_text(encoding='utf-8').strip() != row['creation_generation'] or
            not same(read_link(admin / 'gitdir'), checkout / '.git') or
            not same(read_link(admin / 'commondir'), row['git_common_dir'])):
        fail('worktree_identity_mismatch', 'Git administration record or generation changed')


def verify_links(row):
    try:
        if not row['git_admin_dir']:
            fail('worktree_stale', 'Git administration directory has not been registered')
        verify_checkout(row)
        verify_admin(row)
    except cli.CliError as exc:
        if exc.code in ('worktree_stale', 'worktree_identity_mismatch'):
            exc.identity_observation = (row, 'stale' if exc.code == 'worktree_stale' else 'orphaned')
        raise


def note_identity(db, row, status):
    if not active_operation(db, row['repo_key']):
        db.execute("""UPDATE worktrees SET status=?,revision=revision+1,updated_ts=?
                      WHERE worktree_id=? AND creation_generation=? AND status IN ('active','merged')""",
                   (status, time.time(), row['worktree_id'], row['creation_generation']))


def verify_base(git, row):
    root = Path(row['repo_root'])
    assert_identity(root, row, 'base')
    assert_identity(Path(row['git_common_dir']), row, 'common')
    resolved, common, admin = resolve_repo(git, root, authorize=False)
    if not same(root, resolved) or not same(common, row['git_common_dir']) or not same(admin, common):
        fail('worktree_identity_mismatch', 'Base checkout Git identity changed')
    git.config(root)
    git.check_operations(admin)


def parse_directive(line):
    if isinstance(line, str):
        line = re.sub(r'^@Desktop Commander Remote Mcp @DevSpace\r?\n', '', line, count=1)
    if not isinstance(line, str) or len(line) > 1024 or any(c in line for c in '\r\n\0'):
        fail('invalid_worktree_directive', 'Expected one complete routing header')
    match = re.fullmatch(r'\[CODEX_ROUTE_DIRECTIVE ((?:[a-z_]+=[A-Za-z0-9_.:/-]+ ?)+)\]', line)
    if not match:
        fail('invalid_worktree_directive', 'Malformed Codex routing header')
    fields = {}
    for field in match[1].split():
        key, value = field.split('=', 1)
        if key in fields:
            fail('invalid_worktree_directive', 'Duplicate routing field')
        fields[key] = value
    request, target = fields.get('req', ''), fields.get('wt', '')
    if not REQUEST.fullmatch(request) or not (WT_ID.fullmatch(target) or NEW.fullmatch(target)):
        fail('invalid_worktree_directive', 'Worktree selector and reserved request ID must be paired')
    if fields.get('channel') == 'manual_mcp':
        fail('incompatible_channel_for_worktree', 'Manual MCP cannot use a worktree route')
    return request, target


def route_for_launch(db, args, request_id):
    worktree_id = getattr(args, 'worktree_id', None)
    if worktree_id is None:
        if request_id and request_id.startswith('wcc_wt_'):
            fail('worktree_required_for_wt_request', 'Reserved worktree requests require --worktree-id')
        return None
    if args.cwd is not None:
        fail('mutually_exclusive_cwd_and_worktree', 'Use either --cwd or --worktree-id')
    if args.channel != 'win':
        fail('wsl_worktree_not_enabled_v46', 'Worktree workers use Windows')
    scope = args.caller_scope
    route = db.execute('SELECT * FROM worktree_routes WHERE caller_scope=? AND request_id=?',
                       (scope, request_id)).fetchone()
    if (scope not in SCOPES or request_id != args.request_id or not REQUEST.fullmatch(request_id or '') or route is None
            or route['worktree_id'] != worktree_id or route['owner_channel'] != args.channel):
        fail('worktree_route_mismatch', 'The exact scope, request ID and worktree ID must have a registered route')
    row = lookup(db, worktree_id)
    if (row['creation_generation'], row['repo_key']) != (route['creation_generation'], route['repo_key']):
        fail('worktree_route_mismatch', 'The registered route generation or repository changed')
    return row


def put_route(db, row, scope, request, digest):
    db.execute('INSERT INTO worktree_routes VALUES(?,?,?,?,?,?,?,?)',
               (scope, request, row['repo_key'], row['worktree_id'], row['creation_generation'],
                row['owner_channel'], digest, time.time()))


def route_replay(db, scope, request, digest):
    row = db.execute('SELECT * FROM worktree_routes WHERE caller_scope=? AND request_id=?',
                     (scope, request)).fetchone()
    if row is None:
        pending = db.execute("""SELECT o.* FROM worktree_operations o JOIN worktrees w USING(worktree_id)
                             WHERE w.caller_scope=? AND w.create_request_id=? AND o.op_kind='create'""",
                             (scope, request)).fetchone()
        if pending is None:
            return None
        if pending['request_hash'] != digest:
            fail('request_id_conflict', 'Request ID is bound to different routing parameters')
        if pending['phase'] == 'failed':
            return json.loads(pending['result_json'])
        fail('worktree_busy', 'The original worktree creation must finish before replay',
             operation_id=pending['operation_id'])
    if row['directive_hash'] != digest:
        fail('request_id_conflict', 'Request ID is bound to different routing parameters')
    return lookup(db, row['worktree_id'])


def response(row, **extra):
    return {**dict(row), **extra}


def write_operation(db, row, snap, kind, digest):
    now = time.time()
    _, ctime = cli.get_win_process_info(os.getpid())
    if ctime is None:
        fail('operation_owner_unverified', 'Could not freeze operation owner identity', 1)
    db.execute("INSERT INTO worktree_operations VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,'preparing',?,?,NULL,?,?)",
               (snap['operation_id'], row['worktree_id'], row['repo_key'], kind, digest,
                snap['expected_generation'], snap['expected_revision'], snap['expected_base_ref'],
                snap['expected_base_oid'], snap['expected_source_ref'], snap['expected_source_oid'],
                row['worktree_path'], row['git_admin_dir'] or '', os.getpid(), ctime, now, now))


def update_op(db, op_id, phase, result=None):
    db.execute('UPDATE worktree_operations SET phase=?,result_json=?,updated_ts=? WHERE operation_id=?',
               (phase, json.dumps(result) if result is not None else None, time.time(), op_id))


def settle(db, op, row, status=None, *, phase='succeeded', **extra):
    if status:
        db.execute('UPDATE worktrees SET status=?,revision=revision+1,updated_ts=? WHERE worktree_id=?',
                   (status, time.time(), row['worktree_id']))
        if status == 'merged':
            db.execute('UPDATE worktrees SET merged_source_oid=?,merged_result_oid=? WHERE worktree_id=?',
                       (op['expected_source_oid'], op['expected_source_oid'], row['worktree_id']))
    data = response(lookup(db, row['worktree_id']), operation_id=op['operation_id'], phase=phase, **extra)
    update_op(db, op['operation_id'], phase, data)
    return data


def create(git, root, common, base, scope, request=None, digest=None, slug=None):
    git.config(root)
    git.check_operations(common)
    head = git.oid(root, 'HEAD')
    if not head:
        fail('unborn_branch_unsupported', 'Repository HEAD has no commit')
    if not base:
        base = git.output(root, 'symbolic-ref', '-q', 'HEAD', allow=(0, 1))
        if not base:
            fail('detached_head_requires_base', 'Detached HEAD requires --base')
    if not base.startswith('refs/heads/'):
        base = 'refs/heads/' + base
    if git.run(root, 'check-ref-format', base, allow=(0, 1))[1]:
        fail('invalid_base_branch', 'Expected a valid local branch')
    base_oid = git.oid(root, base)
    if not base_oid:
        fail('invalid_base_branch', 'Base branch does not exist locally')
    git.check_gitlinks(root, base_oid)
    dirty = bool(git.status(root))
    rid, generation, op_id = 'wt_' + uuid.uuid4().hex, uuid.uuid4().hex, uuid.uuid4().hex
    repo_key, checkout_key = cli.workspace_key(str(common)), cli.workspace_key(str(root))
    storage = Path(os.environ.get('WCC_WORKTREES_ROOT', r'D:\CodexTasks\worktrees')).resolve()
    storage.mkdir(parents=True, exist_ok=True)
    if storage.is_relative_to(root) or root.is_relative_to(storage):
        fail('invalid_worktrees_root', 'Worktree storage and base checkout must be disjoint')
    folder = storage / (re.sub(r'[^A-Za-z0-9_-]', '_', root.name)[:40] + '_' + cli.canonical_hash(repo_key)[:8])
    folder.mkdir(exist_ok=True)
    if folder.resolve() != folder:
        fail('invalid_worktrees_root', 'Worktree storage subdirectory resolves outside its assigned path')
    path = folder / rid
    branch = 'refs/heads/wcc/' + (slug + '-' if slug else '') + rid
    # Git chooses the administration directory from the checkout basename.
    admin = common / 'worktrees' / rid
    if admin.parent.exists() and not same(admin.parent.resolve(strict=True), admin.parent):
        fail('worktree_identity_mismatch', 'Git worktree administration parent resolves outside its assigned path')
    now = time.time()
    bv, bi = file_identity(root)
    cv, ci = file_identity(common)
    with cli.state_transaction() as db:
        if request and (previous := route_replay(db, scope, request, digest)):
            return response(previous, deduplicated=True, request_id=request)
        assert_repo_idle(db, repo_key, (checkout_key,))
        db.execute("""INSERT INTO worktrees(
            worktree_id,repo_key,repo_root,base_checkout_key,owner_channel,worktree_path,git_common_dir,git_admin_dir,
            creation_generation,slug,base_branch_ref,branch_ref,created_base_oid,status,caller_scope,create_request_id,
            revision,created_ts,updated_ts,base_vol_serial,base_file_index,common_vol_serial,common_file_index)
            VALUES(?,?,?,?,'win',?,?,?,?,?,?,?,?,'stale',?,?,0,?,?,?,?,?,?)""",
                   (rid, repo_key, str(root), checkout_key, str(path), str(common), str(admin), generation,
                    slug, base, branch, base_oid, scope, request, now, now, bv, bi, cv, ci))
        row = lookup(db, rid)
        snap = dict(operation_id=op_id, expected_generation=generation, expected_revision=0,
                    expected_base_ref=base, expected_base_oid=base_oid, expected_source_ref=branch,
                    expected_source_oid=base_oid)
        write_operation(db, row, snap, 'create', digest or cli.canonical_hash(snap))
    try:
        verify_base(git, row)
        if git.oid(root, base) != base_oid:
            fail('worktree_snapshot_conflict', 'Base branch moved before creation', http_status=409)
        if path.exists() or admin.exists():
            fail('worktree_identity_mismatch', 'Creation paths are already occupied')
        with cli.state_transaction() as db:
            update_op(db, op_id, 'landing')
        git.run(root, 'worktree', 'add', '-b', branch.removeprefix('refs/heads/'), '--', str(path), base_oid)
        with (admin / '.wcc_generation').open('x', encoding='utf-8') as marker:
            marker.write(generation + '\n')
        wv, wi = file_identity(path)
        av, ai = file_identity(admin)
        row.update(worktree_vol_serial=wv, worktree_file_index=wi, admin_vol_serial=av, admin_file_index=ai)
        with cli.state_transaction() as db:
            db.execute("""UPDATE worktrees SET worktree_vol_serial=?,worktree_file_index=?,
                       admin_vol_serial=?,admin_file_index=? WHERE worktree_id=?""", (wv, wi, av, ai, rid))
            update_op(db, op_id, 'verifying', {'source_repo_dirty': dirty})
        return postcondition(git, op_id, row)
    except Exception as exc:
        return operation_exception(op_id, exc)


def route(args):
    request, target = parse_directive(args.directive_header)
    with Git() as git:
        root, common, _ = resolve_repo(git, args.repo)
        scope = args.caller_scope
        digest = cli.canonical_hash([args.directive_header, cli.workspace_key(str(common)), args.base])
        with cli.state_transaction() as db:
            if previous := route_replay(db, scope, request, digest):
                return response(previous, deduplicated=True, request_id=request)
            if WT_ID.fullmatch(target):
                row = lookup(db, target)
                if row['repo_key'] != cli.workspace_key(str(common)):
                    fail('worktree_route_mismatch', 'Worktree belongs to a different repository')
                check_launch(db, cli.workspace_key(row['worktree_path']), row)
                put_route(db, row, scope, request, digest)
                return response(row, request_id=request)
        return create(git, root, common, args.base, scope, request, digest, NEW.fullmatch(target)[1])


def create_local(args):
    if args.slug and not NEW.fullmatch('new:' + args.slug):
        fail('invalid_slug', 'Slug must contain up to 32 ASCII letters, digits, underscores or dashes')
    with Git() as git:
        root, common, _ = resolve_repo(git, args.repo)
        return create(git, root, common, args.base, args.caller_scope, slug=args.slug)


def base_snapshot(row, git):
    verify_base(git, row)
    root = Path(row['repo_root'])
    ref = git.output(root, 'symbolic-ref', '-q', 'HEAD', allow=(0, 1))
    return ref, git.oid(root, ref) if ref else ''


def snapshot(row, git, *, require_clean=False, bases=None):
    if bases is None:
        base_ref, base_oid = base_snapshot(row, git)
    else:
        key = row['repo_key'], row['base_checkout_key']
        if key not in bases:
            bases[key] = base_snapshot(row, git)
        base_ref, base_oid = bases[key]
    verify_links(row)
    root, wt = Path(row['repo_root']), Path(row['worktree_path'])
    git.config(wt)
    git.check_operations(Path(row['git_admin_dir']))
    source_ref = git.output(wt, 'symbolic-ref', '-q', 'HEAD', allow=(0, 1))
    if base_ref != row['base_branch_ref'] or source_ref != row['branch_ref']:
        fail('worktree_snapshot_conflict', 'Checkout branch differs from its recorded branch', http_status=409)
    source_oid = git.oid(wt, source_ref)
    if not base_oid or not source_oid:
        fail('worktree_snapshot_conflict', 'Frozen branch is missing', http_status=409)
    if not same(git.output(wt, 'rev-parse', '--absolute-git-dir'), row['git_admin_dir']):
        fail('worktree_identity_mismatch', 'Git did not resolve the frozen administration directory')
    if require_clean and (tracked_status(git, root) or git.status(wt)):
        fail('worktree_dirty', 'Merge requires clean base and source checkouts')
    return {'worktree_id': row['worktree_id'], 'expected_generation': row['creation_generation'],
            'expected_revision': row['revision'], 'expected_base_ref': base_ref, 'expected_base_oid': base_oid,
            'expected_source_ref': source_ref, 'expected_source_oid': source_oid}


def tracked_status(git, path):
    return [item for item in git.status(path) if not item.startswith(b'!! ')]


def validate_snapshot(raw):
    if not isinstance(raw, dict) or any(key not in raw for key in SNAPSHOT):
        fail('invalid_snapshot', 'All eight frozen snapshot fields are required')
    snap = {key: raw[key] for key in SNAPSHOT}
    for key in SNAPSHOT:
        value = snap[key]
        if key == 'expected_revision':
            if type(value) is not int or value < 0:
                fail('invalid_snapshot', 'Revision must be a nonnegative integer')
        elif not isinstance(value, str) or not value or len(value) > 512 or any(c in value for c in '\r\n\0'):
            fail('invalid_snapshot', 'Invalid frozen snapshot field')
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', snap['operation_id']):
        fail('invalid_snapshot', 'Invalid operation ID')
    for name in ('expected_base_oid', 'expected_source_oid'):
        if not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', snap[name]):
            fail('invalid_snapshot', 'Invalid frozen commit ID')
    return snap


def replay(op, digest):
    if op['request_hash'] != digest:
        fail('operation_id_conflict', 'Operation ID was used with a different snapshot', http_status=409)
    if op['phase'] in TERMINAL:
        return {**json.loads(op['result_json']), 'deduplicated': True}
    return None


def lifecycle(kind, raw, *, force=False, mode='ff-only', on_registered=None):
    if kind == 'merge' and mode != 'ff-only':
        fail('unsupported_merge_mode_v46', 'Only ff-only is supported')
    snap = validate_snapshot(raw)
    op_id = snap['operation_id']
    digest = cli.canonical_hash([kind, snap, force, mode])
    with cli.state_transaction() as db:
        old = operation(db, op_id)
        if old and (cached := replay(old, digest)) is not None:
            return cached
        row = lookup(db, snap['worktree_id'])
        if old is None:
            assert_repo_idle(db, row['repo_key'])
    if old:
        return recover(op_id)
    with Git() as git:
        try:
            actual = snapshot(row, git)
        except cli.CliError as exc:
            if observation := getattr(exc, 'identity_observation', None):
                with cli.state_transaction() as db:
                    note_identity(db, *observation)
            raise
        if any(snap[key] != val for key, val in actual.items()):
            fail('worktree_snapshot_conflict', 'Worktree snapshot changed', http_status=409)
        with cli.state_transaction() as db:
            old = operation(db, op_id)
            if old:
                cached = replay(old, digest)
                if cached is not None:
                    return cached
                fail('worktree_busy', 'Operation is already owned by another process')
            current = lookup(db, row['worktree_id'])
            allowed = ('active',) if kind == 'merge' else ('active', 'merged')
            if current['revision'] != row['revision'] or current['status'] not in allowed:
                fail('worktree_snapshot_conflict', 'Worktree state changed', http_status=409)
            assert_repo_idle(db, row['repo_key'])
            write_operation(db, row, snap, kind, digest)
        if on_registered:
            on_registered(dict(operation_id=op_id, phase='preparing'))
        try:
            current = snapshot(row, git, require_clean=kind == 'merge')
            if current != actual:
                fail('worktree_snapshot_conflict', 'Checkout changed before landing', http_status=409)
            root, wt = Path(row['repo_root']), Path(row['worktree_path'])
            source_oid, base_oid = snap['expected_source_oid'], snap['expected_base_oid']
            git.check_gitlinks(root, source_oid)
            git.check_gitlinks(wt, source_oid)
            if kind == 'merge' and not git.ancestor(root, base_oid, source_oid):
                fail('non_fast_forward', 'Source is not a fast-forward of the base')
            if kind == 'remove':
                if 'locked' in git.entries(root).get(cli.workspace_key(str(wt)), set()):
                    fail('worktree_locked', 'Git has locked the checkout')
                if not force and (git.status(wt) or not git.ancestor(root, source_oid, base_oid)):
                    fail('worktree_not_safe_to_remove', 'Checkout is dirty or contains unmerged commits')
            with cli.state_transaction() as db:
                update_op(db, op_id, 'landing')
            if kind == 'merge':
                git.run(root, 'merge', '--ff-only', '--no-overwrite-ignore', source_oid)
            else:
                git.run(root, 'worktree', 'remove', *(['--force'] if force else []), '--', str(wt))
            return postcondition(git, op_id, row)
        except Exception as exc:
            return operation_exception(op_id, exc)


def operation_exception(op_id, exc):
    with cli.state_transaction() as db:
        op = operation(db, op_id)
        if op['phase'] == 'preparing':
            data = {'phase': 'failed', 'operation_id': op_id,
                    'error': {'code': getattr(exc, 'code', 'operation_failed'), 'message': str(exc),
                              **getattr(exc, 'details', {})}, 'exit_code': getattr(exc, 'exit_code', 1)}
            update_op(db, op_id, 'failed', data)
        else:
            data = {'phase': 'needs_recovery', 'operation_id': op_id, 'verification': 'unknown',
                    'error': {'code': 'needs_recovery', 'message': str(exc)}, 'exit_code': 1}
            update_op(db, op_id, 'needs_recovery', data)
            db.execute('UPDATE worktree_operations SET owner_pid=NULL,owner_ctime=NULL WHERE operation_id=?', (op_id,))
    return data


def postcondition(git, op_id, row, *, recovering=False):
    with closing(cli.open_state(read_only=True)) as db:
        op = operation(db, op_id)
    root, wt, admin = (Path(row[key]) for key in ('repo_root', 'worktree_path', 'git_admin_dir'))
    if (op['target_generation'] != row['creation_generation'] or op['expected_revision'] != row['revision']
            or not same(op['frozen_worktree_path'], wt) or not same(op['frozen_admin_dir'], admin)):
        fail('needs_recovery', 'Lifecycle operation no longer matches the frozen registry entry', 1)
    verify_base(git, row)
    if op['op_kind'] == 'create':
        if (recovering and not os.path.lexists(wt) and not os.path.lexists(admin)
                and not git.oid(root, op['expected_source_ref'])):
            with cli.state_transaction() as db:
                return settle(db, op, row, phase='failed', reason='git_write_not_observed')
        verify_links(row)
        if (git.oid(wt, 'HEAD') == op['expected_source_oid']
                and git.output(wt, 'symbolic-ref', 'HEAD') == op['expected_source_ref']):
            request = row['create_request_id']
            observation = json.loads(op['result_json'] or '{}')
            with cli.state_transaction() as db:
                if request:
                    put_route(db, row, row['caller_scope'], request, op['request_hash'])
                return settle(db, op, row, 'active', request_id=request,
                              source_repo_dirty=observation.get('source_repo_dirty'))
    elif op['op_kind'] == 'merge':
        ref = git.output(root, 'symbolic-ref', '-q', 'HEAD', allow=(0, 1))
        head = git.oid(root, 'HEAD')
        if ref == op['expected_base_ref'] and not tracked_status(git, root):
            if head == op['expected_source_oid']:
                verify_links(row)
                with cli.state_transaction() as db:
                    return settle(db, op, row, 'merged')
            if recovering and head == op['expected_base_oid']:
                with cli.state_transaction() as db:
                    return settle(db, op, row, phase='failed', reason='git_write_not_observed')
    elif op['op_kind'] == 'remove':
        exists, admin_exists = os.path.lexists(wt), os.path.lexists(admin)
        if recovering and exists != admin_exists:
            if git.oid(root, op['expected_source_ref']) != op['expected_source_oid']:
                fail('needs_recovery', 'Source branch changed after removal began', 1)
            if exists:
                verify_checkout(row)
                shutil.rmtree(wt)
            else:
                verify_admin(row)
                shutil.rmtree(admin)
        if (not (os.path.lexists(wt) or os.path.lexists(admin)
                 or cli.workspace_key(str(wt)) in git.entries(root))
                and git.oid(root, op['expected_source_ref']) == op['expected_source_oid']):
            with cli.state_transaction() as db:
                return settle(db, op, row, 'removed')
    fail('needs_recovery', 'Git postcondition could not be proved', 1)


def recover(op_id):
    with cli.state_transaction() as db:
        old = operation(db, op_id)
        if old is None:
            fail('operation_not_found', 'Unknown operation ID')
        if old['phase'] in TERMINAL:
            return {**json.loads(old['result_json']), 'deduplicated': True}
        alive, reason = cli.is_pid_alive(old['owner_pid'], old['owner_ctime'])
        released = old['phase'] == 'needs_recovery' and old['owner_pid'] is None
        if not released and (alive or reason not in ('exited', 'pid_reused') or old['owner_ctime'] is None):
            fail('worktree_busy', 'Lifecycle operation owner has not been verified exited')
        row = lookup(db, old['worktree_id'])
        assert_repo_idle(db, row['repo_key'], own_operation=op_id)
        if old['phase'] == 'preparing':
            return settle(db, old, row, phase='failed', reason='git_write_not_started')
        _, ctime = cli.get_win_process_info(os.getpid())
        if ctime is None:
            fail('operation_owner_unverified', 'Could not freeze recovery owner identity', 1)
        db.execute("UPDATE worktree_operations SET owner_pid=?,owner_ctime=?,phase='verifying',updated_ts=? WHERE operation_id=?",
                   (os.getpid(), ctime, time.time(), op_id))
    try:
        with Git() as git:
            return postcondition(git, op_id, row, recovering=True)
    except Exception as exc:
        return operation_exception(op_id, exc)


def list_rows(db, *, status='all', offset=0, limit=100, worktree_id=None):
    if not initialized(db):
        return {'initialized': False, 'items': []}
    conditions, params = [], []
    if status != 'all' and not worktree_id:
        conditions.append('status=?')
        params.append(status)
    if worktree_id:
        conditions.append('worktree_id=?')
        params.append(worktree_id)
    where = ' WHERE ' + ' AND '.join(conditions) if conditions else ''
    rows = db.execute('SELECT * FROM worktrees' + where + ' ORDER BY updated_ts DESC,worktree_id LIMIT ? OFFSET ?',
                      (*params, limit + 1, offset)).fetchall()
    return {'initialized': True, 'items': [dict(row) for row in rows[:limit]],
            'next_offset': offset + limit if len(rows) > limit else None}


def list_local(args):
    if not cli.STATE_DB.is_file():
        return {'initialized': False, 'items': []}
    with closing(cli.open_state(read_only=True)) as db:
        return list_rows(db, status=args.status, worktree_id=args.worktree_id)


def dispatch(args):
    if getattr(args, 'strict_push_sandbox', False):
        fail('strict_push_sandbox_unavailable', 'OS-level push sandboxing is unavailable in v4.6')
    if getattr(args, 'delete_branch', False):
        fail('delete_branch_not_enabled_v46', 'v4.6 preserves the worktree branch')
    command = args.cmd.removeprefix('worktree-')
    if command in ('merge', 'remove'):
        result = lifecycle(command, vars(args), force=getattr(args, 'force', False), mode=getattr(args, 'mode', 'ff-only'))
    elif command == 'recover':
        result = recover(args.operation_id)
    else:
        result = {'route': route, 'create': create_local, 'list': list_local}[command](args)
    cli.emit_json(result)
    if result.get('exit_code') and not result.get('deduplicated'):
        raise SystemExit(result['exit_code'])


def add_commands(sub):
    for name in ('route', 'create', 'list', 'merge', 'remove', 'recover'):
        parser = sub.add_parser('worktree-' + name)
        parser.set_defaults(func=dispatch)
        if name in ('route', 'create'):
            parser.add_argument('--repo', required=True)
            parser.add_argument('--base')
            parser.add_argument('--caller-scope', choices=SCOPES, default='local_cli', required=name == 'route')
            parser.add_argument('--strict-push-sandbox', action='store_true')
        if name == 'route':
            parser.add_argument('--directive-header', required=True)
        if name == 'create':
            parser.add_argument('--slug')
        if name == 'list':
            parser.add_argument('--status', choices=('active', 'merged', 'removed', 'stale', 'orphaned', 'all'), default='all')
            parser.add_argument('--worktree-id')
        if name in ('merge', 'remove'):
            for key in SNAPSHOT:
                parser.add_argument('--' + key.replace('_', '-'), required=True, type=int if key == 'expected_revision' else str)
        if name == 'merge':
            parser.add_argument('--mode', default='ff-only')
        if name == 'remove':
            parser.add_argument('--force', action='store_true')
            parser.add_argument('--delete-branch', action='store_true')
        if name == 'recover':
            parser.add_argument('--operation-id', required=True)
