"""Local read-only Audit Viewer for Codex Commander (127.0.0.1:18765).

Displays the exact, unmodified prompt Gemini sent to Codex (`prompt.txt`) side by side
with the exact, unmodified raw output Codex returned (`codex_report.md` / raw logs),
covering both Channel B (`runs/`) and Channel A (`pilot_manual_runs/`).
Loopback-only, with prompt capture and authenticated cancellation.
"""
from __future__ import annotations

import argparse
from concurrent.futures import Future, TimeoutError
from contextlib import closing, nullcontext
import datetime
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import re
import secrets
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request

import commander_cli as cli

COMMANDER_ROOT = Path(__file__).resolve().parent
RUNS_DIR = COMMANDER_ROOT / 'runs'
CAPTURES_DIR = RUNS_DIR / '_user_captures'
PILOT_MANUAL_RUNS_DIR = Path(r'D:\src\new_policy_test\strategy_research_pipeline\pilot_manual_runs')
DEFAULT_HOST = '127.0.0.1'
DEFAULT_PORT = 18765
MAX_TEXT_BYTES = 2 * 1024 * 1024  # 2 MiB cap for primary prompt/report
MAX_LOG_BYTES = 512 * 1024        # 512 KiB tail cap for raw stdout/stderr logs
MAX_CAPTURE_BYTES = 256 * 1024    # 256 KiB cap for browser capture POST
SAFE_ID_RE = re.compile(r'^[A-Za-z0-9_.\-\u4e00-\u9fff]+$')
SAFE_REQ_ID_RE = re.compile(r'^wcc_[A-Za-z0-9_\-]{4,64}$')
HTML_ROUTES = frozenset(('/', '/index.html', '/web', '/web/', '/desktop', '/desktop/'))
CANCEL_CSRF_TOKEN = secrets.token_urlsafe(32)
MAX_CANCEL_BYTES = 4096
CANCEL_WAIT_SEC = 26
CANCEL_LOCK = threading.Lock()
CANCELLATIONS: dict[tuple[str, str], Future] = {}
OUTPUT_LOCK = threading.Lock()
OUTPUT_BASELINES: dict[tuple[str, str], tuple[int, float]] = {}
CHAIN_SUFFIX = re.compile(r'_(?:r[123]|s2|build|audit|fix|verify)$')
STAGE_ROUND_RE = re.compile(r'(?:^|[_\-])r([1-9]\d*)(?:$|[_\-])', re.IGNORECASE)
STAGE_KEYWORDS = (
    ('review', '评审'),
    ('audit', '审计'),
    ('build', '实施'),
    ('impl', '实施'),
    ('fix', '修复'),
    ('verify', '验收'),
    ('patch', '修补'),
    ('scan', '扫描'),
    ('test', '测试'),
    ('s2', '阶段2'),
)


def _extract_stage_label(run_id: str, request_id: str, task_mode: str) -> str:
    combined = f'{run_id} {request_id}'.lower()
    m_round = STAGE_ROUND_RE.search(run_id) or STAGE_ROUND_RE.search(request_id)
    round_num = m_round.group(1) if m_round else ''
    mode_map = {'review': '评审', 'build': '实施', 'audit': '审计', 'fix': '修复', 'verify': '验收'}
    kind = mode_map.get((task_mode or '').strip().lower(), '')
    if not kind:
        for kw, label in STAGE_KEYWORDS:
            if re.search(rf'(?:^|[_\-]){kw}(?:$|[_\-])', combined):
                kind = label
                break
    if round_num and kind:
        return f'R{round_num} {kind}'
    if round_num:
        return f'R{round_num}'
    return kind


def _read_prompt_headline(path: Path, max_chars: int = 90) -> str:
    if not path.is_file():
        return ''
    try:
        with path.open('rb') as f:
            raw = f.read(2048)
        text = raw.decode('utf-8', errors='replace')
        for line in text.splitlines():
            clean = re.sub(r'^[\s#>*\-`]+', '', line).strip()
            clean = re.sub(r'\*\*(.+?)\*\*', r'\1', clean)
            clean = re.sub(r'\s+', ' ', clean)
            if clean:
                return (clean[:max_chars] + '…') if len(clean) > max_chars else clean
    except Exception:
        pass
    return ''


def _load_browser_capture(request_id: str | None) -> tuple[str, str]:
    """Return (raw_prompt, source_path) if a browser-direct capture exists for request_id.

    Falls back to stripping known multi-round suffixes (e.g. _r2, _build) so split
    follow-up rounds from the same user prompt still match the original capture.
    """
    if not request_id or not SAFE_REQ_ID_RE.match(request_id):
        return '', ''
    candidates = [request_id]
    base_id = CHAIN_SUFFIX.sub('', request_id)
    if base_id and base_id != request_id and SAFE_REQ_ID_RE.match(base_id):
        candidates.append(base_id)
    for cid in candidates:
        cap_path = CAPTURES_DIR / f'{cid}.json'
        if not cap_path.is_file() or not _is_within(cap_path, CAPTURES_DIR):
            continue
        data = _safe_read_json(cap_path)
        raw = data.get('raw_prompt')
        if isinstance(raw, str) and raw.strip():
            return raw, str(cap_path)
    return '', ''


def _save_browser_capture(payload: dict) -> tuple[bool, str]:
    req_id = str(payload.get('request_id') or '').strip()
    raw_prompt = payload.get('raw_prompt')
    if not SAFE_REQ_ID_RE.match(req_id):
        return False, 'invalid_request_id'
    if not isinstance(raw_prompt, str) or not raw_prompt.strip():
        return False, 'empty_raw_prompt'
    CAPTURES_DIR.mkdir(parents=True, exist_ok=True)
    cap_path = CAPTURES_DIR / f'{req_id}.json'
    if not _is_within(cap_path, CAPTURES_DIR):
        return False, 'invalid_path'
    record = {
        'request_id': req_id,
        'raw_prompt': raw_prompt,
        'model': str(payload.get('model') or ''),
        'effort': str(payload.get('effort') or ''),
        'channel': str(payload.get('channel') or ''),
        'deadline': payload.get('deadline'),
        'source_ui': str(payload.get('source_ui') or 'chrome_extension'),
        'captured_ts': time.time(),
    }
    tmp = CAPTURES_DIR / f'.{req_id}.{os.getpid()}.tmp'
    try:
        tmp.write_bytes(json.dumps(record, ensure_ascii=False, indent=2).encode('utf-8'))
        os.replace(tmp, cap_path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    return True, str(cap_path)


def _safe_read_json(path: Path) -> dict:
    try:
        if path.is_file():
            data = json.loads(path.read_text(encoding='utf-8', errors='replace'))
            return data if isinstance(data, dict) else {}
    except Exception:
        pass
    return {}


def _safe_read_text(path: Path, max_bytes: int = MAX_TEXT_BYTES, tail: bool = False) -> tuple[str, bool, int]:
    if not path.is_file():
        return '', False, 0
    try:
        size = path.stat().st_size
        with path.open('rb') as f:
            if size <= max_bytes:
                raw = f.read()
                truncated = False
            elif tail:
                f.seek(size - max_bytes)
                raw = f.read(max_bytes)
                truncated = True
            else:
                raw = f.read(max_bytes)
                truncated = True
        return raw.decode('utf-8', errors='replace'), truncated, size
    except Exception as exc:
        return f'[读取失败: {exc}]', False, 0


def _read_preview(path: Path, max_chars: int = 240) -> str:
    if not path.is_file():
        return ''
    try:
        with path.open('rb') as f:
            raw = f.read(4096)
        text = raw.decode('utf-8', errors='replace').strip()
        text = re.sub(r'\s+', ' ', text)
        return (text[:max_chars] + '…') if len(text) > max_chars else text
    except Exception:
        return ''


def _fmt_ts(ts: float | int | str | None) -> str:
    if ts is None:
        return ''
    if isinstance(ts, str):
        return ts
    try:
        return datetime.datetime.fromtimestamp(float(ts)).strftime('%Y-%m-%d %H:%M:%S')
    except Exception:
        return str(ts)


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except Exception:
        return False


def _infer_origin(caller_scope: str | None, request_id: str | None, has_browser_capture: bool = False) -> str:
    scope = (caller_scope or '').strip().lower()
    req = (request_id or '').strip()
    if scope in ('web_gemini', 'web', 'chrome_extension'):
        return 'web'
    if scope in ('antigravity_desktop', 'antigravity', 'desktop'):
        return 'desktop'
    if has_browser_capture or req.startswith('wcc_'):
        return 'web'
    return 'desktop'


def b_records(conn) -> list[tuple[Path, dict, dict]]:
    records = []
    indexed = set()
    if conn is not None:
        for row in conn.execute('SELECT run_id, workspace_key, meta_json, status_json FROM runs'):
            run_id = row['run_id']
            indexed.add(run_id)
            meta = {**json.loads(row['meta_json']), 'workspace_key': row['workspace_key']}
            records.append((RUNS_DIR / run_id, meta, json.loads(row['status_json'])))
    if RUNS_DIR.is_dir():
        for entry in RUNS_DIR.iterdir():
            if (entry.name not in indexed and SAFE_ID_RE.fullmatch(entry.name) and '..' not in entry.name
                    and (entry / 'meta.json').is_file() and entry.resolve().parent == RUNS_DIR.resolve()):
                records.append((entry, _safe_read_json(entry / 'meta.json'), _safe_read_json(entry / 'status.json')))
    return records


def b_record(run_id: str) -> tuple[Path, dict, dict] | None:
    path = RUNS_DIR / run_id
    resolved = path.resolve()
    if resolved.parent != RUNS_DIR.resolve() or resolved.name != run_id:
        return None
    if cli.STATE_DB.is_file():
        with closing(cli.open_state(read_only=True)) as conn:
            row = cli.run_record(conn, run_id)
        if row is not None:
            meta = {**json.loads(row['meta_json']), 'workspace_key': row['workspace_key']}
            return path, meta, json.loads(row['status_json'])
    if (path / 'meta.json').is_file():
        return path, _safe_read_json(path / 'meta.json'), _safe_read_json(path / 'status.json')
    return None


def b_origin(entry: Path, meta: dict) -> str:
    return _infer_origin(meta.get('caller_scope'), meta.get('request_id'),
                         (entry / 'user_prompt_browser.txt').is_file())


def run_workspace(meta: dict, status: dict) -> str:
    if meta.get('workspace_key'):
        return meta['workspace_key']
    cwd = meta.get('cwd') or status.get('cwd')
    if cwd:
        try:
            return cli.workspace_key(cwd, meta.get('channel') or status.get('channel') or 'win')
        except cli.CliError:
            pass
    return ''


def elapsed_seconds(status: dict, started_ts) -> float | None:
    finished_ts = status.get('finished_ts')
    if status.get('duration_sec') is not None:
        return status['duration_sec']
    if isinstance(started_ts, (int, float)):
        if isinstance(finished_ts, (int, float)):
            return round(max(0, finished_ts - started_ts), 1)
        if status.get('state') == 'running':
            return round(max(0, time.time() - started_ts), 1)
    return None


def observe_output(entry: Path, state: str) -> dict:
    with OUTPUT_LOCK:
        if state != 'running':
            for name in cli.OUTPUT_LOGS:
                OUTPUT_BASELINES.pop((entry.name, name), None)
            return {'last_output_age_sec': None, 'output_silent': False}
        samples = cli.sample_output(entry)
        now = time.monotonic()
        ages = []
        first = False
        for name in cli.OUTPUT_LOGS:
            key = entry.name, name
            size = samples.get(name, (0, None))[0]
            previous = OUTPUT_BASELINES.get(key)
            first = first or previous is None
            if previous is None or previous[0] != size:
                OUTPUT_BASELINES[key] = (size, now)
            ages.append(now - OUTPUT_BASELINES[key][1])
        age = None if first else min(ages)
    return {'last_output_age_sec': None if age is None else round(age, 2),
            'output_silent': age is not None and age >= 600}


def list_channel_b_runs() -> list[dict]:
    items: list[dict] = []
    with closing(cli.open_state(read_only=True)) if cli.STATE_DB.is_file() else nullcontext() as conn:
        records = b_records(conn)
    for entry, meta, status in records:
        prompt_path = entry / 'prompt.txt'
        browser_prompt_path = entry / 'user_prompt_browser.txt'
        user_prompt_path = entry / 'user_prompt.txt'
        report_path = entry / 'codex_report.md'
        req_id = meta.get('request_id') or ''
        cap_raw, _ = _load_browser_capture(req_id)
        created_ts = float(meta.get('created_ts') or status.get('created_ts') or entry.stat().st_mtime)
        started_ts = status.get('started_ts') or created_ts
        browser_preview = _read_preview(browser_prompt_path, 400) or (re.sub(r'\s+', ' ', cap_raw.strip())[:400] if cap_raw else '')
        cli_user_preview = _read_preview(user_prompt_path, 400)
        user_preview = browser_preview or cli_user_preview
        prompt_preview = _read_preview(prompt_path, 400)
        prompt_headline = _read_prompt_headline(prompt_path, 90)
        preview_kind = 'browser' if browser_preview else ('user' if cli_user_preview else 'codex')
        origin = b_origin(entry, meta)
        task_mode = meta.get('task_mode') or ''
        items.append({
            'source': 'b',
            'source_label': '直连 CLI',
            'origin': origin,
            'origin_label': '🌐 网页端' if origin == 'web' else '🖥️ 桌面端',
            'id': entry.name,
            'channel': meta.get('channel') or status.get('channel') or 'win',
            'state': status.get('state') or 'unknown',
            'model': meta.get('model') or status.get('model') or '',
            'effort': meta.get('effort') or status.get('effort') or '',
            'cwd': meta.get('cwd') or status.get('cwd') or '',
            'request_id': req_id,
            'caller_scope': meta.get('caller_scope') or '',
            'workspace_key': run_workspace(meta, status),
            'chain_id': meta.get('chain_id'),
            'task_mode': task_mode,
            'stage_label': _extract_stage_label(entry.name, req_id, task_mode),
            'prompt_headline': prompt_headline,
            'created_ts': created_ts,
            'created_at': _fmt_ts(created_ts),
            'elapsed_sec': elapsed_seconds(status, started_ts),
            **observe_output(entry, status.get('state')),
            'has_prompt': prompt_path.is_file(),
            'has_user_prompt': bool(user_preview),
            'has_report': report_path.is_file() and report_path.stat().st_size > 0,
            'user_preview': user_preview,
            'preview': user_preview or prompt_preview,
            'preview_kind': preview_kind,
        })
    return items


def list_channel_a_runs(*, overview_only: bool = False) -> list[dict]:
    items: list[dict] = []
    if not PILOT_MANUAL_RUNS_DIR.is_dir():
        return items
    for entry in PILOT_MANUAL_RUNS_DIR.iterdir():
        if not entry.is_dir():
            continue
        req_path = entry / 'request.json'
        if not req_path.is_file():
            continue
        req = _safe_read_json(req_path)
        snap = _safe_read_json(entry / 'snapshot.json')
        prompt_path = entry / 'input' / 'prompt.txt'
        state = snap.get('status') or ('cancelled' if (entry / 'cancel.requested').is_file() else 'recorded')
        if (entry / 'wsl-exited.json').is_file() and state == 'recorded':
            ex = _safe_read_json(entry / 'wsl-exited.json')
            rc = ex.get('returncode')
            state = 'succeeded' if rc == 0 else ('failed' if rc is not None else state)
        elif (entry / 'wsl-running.json').is_file() and state == 'recorded':
            state = 'running'
        if overview_only:
            items.append({'id': entry.name, 'source': 'a', 'state': state,
                          'channel': req.get('task_type') or 'manual_mcp',
                          'model': snap.get('codex_model') or req.get('codex_model'),
                          'effort': snap.get('codex_effort') or req.get('codex_effort'),
                          'duration_sec': snap.get('elapsed_seconds'), 'finished_ts': snap.get('finished_at')})
            continue
        created_ts = float(req.get('created_at') or entry.stat().st_mtime)
        user_raw = str(req.get('user_intent') or req.get('title_or_name') or '').strip()
        user_preview = re.sub(r'\s+', ' ', user_raw)[:400]
        prompt_preview = _read_preview(prompt_path, 400)
        has_report = any((entry / name).is_file() and (entry / name).stat().st_size > 0 for name in ('report.md', 'audit.md', 'stdout.log'))
        items.append({
            'source': 'a',
            'source_label': '量化沙盒',
            'origin': 'desktop',
            'origin_label': '🖥️ 桌面端',
            'id': entry.name,
            'channel': req.get('task_type') or 'manual_mcp',
            'state': state,
            'model': snap.get('codex_model') or req.get('codex_model') or '',
            'effort': snap.get('codex_effort') or req.get('codex_effort') or '',
            'cwd': str(entry),
            'request_id': req.get('task_id') or entry.name,
            'task_mode': req.get('result_tier') or '',
            'created_ts': created_ts,
            'created_at': _fmt_ts(created_ts),
            'elapsed_sec': snap.get('elapsed_seconds'),
            'has_prompt': prompt_path.is_file() or bool(req.get('title_or_name')),
            'has_user_prompt': bool(user_preview),
            'has_report': has_report,
            'user_preview': user_preview,
            'preview': user_preview or prompt_preview,
            'preview_kind': 'user' if user_preview else 'codex',
        })
    return items


def list_queue_runs() -> list[dict]:
    if not cli.STATE_DB.is_file():
        return []
    with closing(cli.open_state(read_only=True)) as conn:
        rows = cli.read_queue(conn)
    items = []
    for row in rows:
        response = cli.queue_response(row)
        origin = _infer_origin(row['caller_scope'], row['request_id'])
        preview = row['prompt'].decode('utf-8', errors='replace')[:400]
        items.append({**response, 'id': row['queue_id'], 'source': 'queue', 'source_label': '排队',
                      'origin': origin, 'created_at': _fmt_ts(row['created_ts']), 'preview': preview})
    return items


def assign_chain_keys(items: list[dict]) -> None:
    primary = {}
    for item in items:
        scope = item.get('caller_scope')
        explicit = item.get('chain_id')
        item['chain_key'] = explicit or (scope if scope and scope.startswith('pipeline:') and scope[9:]
                                        else f"{item['source']}:{item['id']}")
        group = item['source'], scope, item.get('workspace_key')
        if group[1] and group[2]:
            for field in ('id', 'request_id'):
                if item.get(field):
                    key = group, field, item[field]
                    primary[key] = None if key in primary else item['chain_key']
    for item in items:
        scope = item.get('caller_scope')
        group = item['source'], scope, item.get('workspace_key')
        if not (scope and group[2]) or item.get('chain_id') or item['chain_key'].startswith('pipeline:'):
            continue
        for field in ('id', 'request_id'):
            value = item.get(field) or ''
            base = CHAIN_SUFFIX.sub('', value)
            match = primary.get((group, field, base))
            if base != value and match:
                item['chain_key'] = match
                break
    # Annotate chronological split round index/total per logical request chain
    split_groups: dict[str, list[dict]] = {}
    for item in items:
        ck = item.get('chain_key') or f"{item['source']}:{item['id']}"
        req_id = (item.get('request_id') or '').strip()
        base_req = CHAIN_SUFFIX.sub('', req_id) if req_id.startswith('wcc_') else ''
        gkey = f'chain:{ck}' if item.get('chain_id') else (f'req:{base_req}' if base_req else f'chain:{ck}')
        split_groups.setdefault(gkey, []).append(item)
    for group_items in split_groups.values():
        group_items.sort(key=lambda x: (float(x.get('created_ts') or 0.0), str(x.get('id') or '')))
        total = len(group_items)
        for idx, it in enumerate(group_items, start=1):
            it['split_index'] = idx
            it['split_total'] = total


def get_all_runs(limit: int = 100, origin: str = 'all') -> list[dict]:
    combined = list_channel_b_runs() + list_queue_runs()
    if origin != 'web':
        combined += list_channel_a_runs()
    assign_chain_keys(combined)
    if origin in ('web', 'desktop'):
        combined = [r for r in combined if r.get('origin') == origin]
    combined.sort(key=lambda x: float(x.get('created_ts') or 0.0), reverse=True)
    return combined[:limit]


def web_status(since_ts: float, since_id: str, origin: str) -> dict:
    server_ts = time.time()
    active = {'running': 0, 'starting': 0, 'queued': 0}
    completed = []
    records = []
    with closing(cli.open_state(read_only=True)) if cli.STATE_DB.is_file() else nullcontext() as conn:
        if conn is not None:
            conn.execute('BEGIN')
        if conn is not None and cli.has_queue_table(conn):
            for row in conn.execute("SELECT caller_scope, request_id FROM queued_launches WHERE status='queued'"):
                if origin == 'all' or origin == _infer_origin(row['caller_scope'], row['request_id']):
                    active['queued'] += 1
        direct = b_records(conn)
    for entry, meta, status in direct:
        if origin == 'all' or b_origin(entry, meta) == origin:
            records.append({
                'id': entry.name, 'source': 'b', 'state': status.get('state'),
                'channel': meta.get('channel') or status.get('channel') or 'win',
                'model': meta.get('model') or status.get('model'),
                'effort': meta.get('effort') or status.get('effort'),
                'duration_sec': elapsed_seconds(status, status.get('started_ts') or meta.get('created_ts')),
                'finished_ts': status.get('finished_ts') or status.get('cancelled_ts'),
            })
    if origin != 'web':
        records.extend(list_channel_a_runs(overview_only=True))
    for record in records:
        state, finished = record['state'], record['finished_ts']
        if state in ('running', 'starting'):
            active[state] += 1
        elif state in cli.TERMINAL_STATES and isinstance(finished, (int, float)) and math.isfinite(finished):
            if (finished, record['id']) > (since_ts, since_id):
                completed.append(record)
    completed.sort(key=lambda record: (record['finished_ts'], record['id']))
    return {'active': active, 'server_ts': server_ts, 'completed': completed}


def get_run_detail(source: str, run_id: str) -> dict | None:
    if not run_id or not SAFE_ID_RE.fullmatch(run_id) or '..' in run_id:
        return None
    if source == 'queue' and cli.STATE_DB.is_file():
        with closing(cli.open_state(read_only=True)) as conn:
            row = cli.get_queued_launch(conn, run_id) if cli.has_queue_table(conn) else None
        if row is not None:
            response = cli.queue_response(row)
            return {
                **response, 'source': 'queue', 'source_label': '排队', 'id': run_id,
                'created_at': _fmt_ts(row['created_ts']), 'status_detail': response,
                'prompt_text': row['prompt'].decode('utf-8'), 'prompt_bytes': len(row['prompt']),
                'user_prompt_text': (row['user_prompt'] or b'').decode('utf-8'),
                'user_prompt_exists': bool(row['user_prompt']), 'user_prompt_bytes': len(row['user_prompt'] or b''),
                'user_prompt_source': 'cli_passed', 'prompt_path': 'queued_launches', 'report_path': '—',
                'stdout_path': '—', 'stderr_path': '—',
            }
    if source == 'b':
        record = b_record(run_id)
        if record is None:
            return None
        run_dir, meta, status = record
        prompt_path = run_dir / 'prompt.txt'
        browser_prompt_path = run_dir / 'user_prompt_browser.txt'
        user_prompt_path = run_dir / 'user_prompt.txt'
        report_path = run_dir / 'codex_report.md'
        stdout_path = run_dir / 'codex_stdout.jsonl'
        stderr_path = run_dir / 'codex_stderr.log'

        prompt_text, prompt_trunc, prompt_bytes = _safe_read_text(prompt_path, MAX_TEXT_BYTES, tail=False)
        user_prompt_source = 'none'
        if browser_prompt_path.is_file() and browser_prompt_path.stat().st_size > 0:
            user_prompt_text, user_prompt_trunc, user_prompt_bytes = _safe_read_text(browser_prompt_path, MAX_TEXT_BYTES, tail=False)
            eff_user_path = str(browser_prompt_path)
            user_prompt_source = 'browser_direct'
        else:
            cap_raw, cap_path = _load_browser_capture(meta.get('request_id'))
            if cap_raw:
                user_prompt_text = cap_raw
                user_prompt_trunc = False
                user_prompt_bytes = len(cap_raw.encode('utf-8'))
                eff_user_path = cap_path
                user_prompt_source = 'browser_direct'
            else:
                user_prompt_text, user_prompt_trunc, user_prompt_bytes = _safe_read_text(user_prompt_path, MAX_TEXT_BYTES, tail=False)
                eff_user_path = str(user_prompt_path)
                user_prompt_source = 'cli_passed' if (user_prompt_path.is_file() and user_prompt_bytes > 0) else 'none'
        report_text, report_trunc, report_bytes = _safe_read_text(report_path, MAX_TEXT_BYTES, tail=False)
        stdout_text, stdout_trunc, stdout_bytes = _safe_read_text(stdout_path, MAX_LOG_BYTES, tail=True)
        stderr_text, stderr_trunc, stderr_bytes = _safe_read_text(stderr_path, MAX_LOG_BYTES, tail=True)

        started_ts = status.get('started_ts') or meta.get('created_ts')
        finished_ts = status.get('finished_ts')
        return {
            'source': 'b',
            'source_label': '直连 CLI (Win/WSL)',
            'id': run_id,
            'state': status.get('state') or 'unknown',
            'channel': meta.get('channel') or status.get('channel') or 'win',
            'model': meta.get('model') or status.get('model') or '',
            'effort': meta.get('effort') or status.get('effort') or '',
            'cwd': meta.get('cwd') or status.get('cwd') or '',
            'request_id': meta.get('request_id') or '',
            'task_mode': meta.get('task_mode') or '',
            'deadline': meta.get('deadline'),
            'created_at': _fmt_ts(meta.get('created_ts') or status.get('created_ts')),
            'finished_at': _fmt_ts(finished_ts),
            'elapsed_sec': elapsed_seconds(status, started_ts),
            **observe_output(run_dir, status.get('state')),
            'prompt_path': str(prompt_path),
            'prompt_exists': prompt_path.is_file(),
            'prompt_text': prompt_text,
            'prompt_truncated': prompt_trunc,
            'prompt_bytes': prompt_bytes,
            'prompt_sha256': meta.get('prompt_sha256') or (hashlib.sha256(prompt_text.encode('utf-8')).hexdigest() if prompt_text else ''),
            'user_prompt_path': eff_user_path,
            'user_prompt_source': user_prompt_source,
            'user_prompt_exists': bool(user_prompt_text),
            'user_prompt_text': user_prompt_text,
            'user_prompt_truncated': user_prompt_trunc,
            'user_prompt_bytes': user_prompt_bytes,
            'report_path': str(report_path),
            'report_exists': report_path.is_file() and report_bytes > 0,
            'report_text': report_text,
            'report_truncated': report_trunc,
            'report_bytes': report_bytes,
            'stdout_path': str(stdout_path),
            'stdout_text': stdout_text,
            'stdout_truncated': stdout_trunc,
            'stdout_bytes': stdout_bytes,
            'stderr_path': str(stderr_path),
            'stderr_text': stderr_text,
            'stderr_truncated': stderr_trunc,
            'stderr_bytes': stderr_bytes,
            'status_detail': status,
        }

    if source == 'a':
        run_dir = PILOT_MANUAL_RUNS_DIR / run_id
        if not run_dir.is_dir() or not _is_within(run_dir, PILOT_MANUAL_RUNS_DIR):
            return None
        req = _safe_read_json(run_dir / 'request.json')
        snap = _safe_read_json(run_dir / 'snapshot.json')
        prompt_path = run_dir / 'input' / 'prompt.txt'
        prompt_text, prompt_trunc, prompt_bytes = _safe_read_text(prompt_path, MAX_TEXT_BYTES, tail=False)
        if not prompt_text and req.get('search_text'):
            prompt_text = str(req.get('search_text'))
            prompt_bytes = len(prompt_text.encode('utf-8'))
        user_prompt_text = str(req.get('user_intent') or req.get('title_or_name') or '').strip()
        user_prompt_bytes = len(user_prompt_text.encode('utf-8'))

        report_candidates = [
            run_dir / 'report.md',
            run_dir / 'audit.md',
            run_dir / 'work' / 'report.md',
            run_dir / 'work' / 'audit.md',
        ]
        raw_report_str = snap.get('raw_report_path')
        if isinstance(raw_report_str, str) and raw_report_str.strip():
            report_candidates.insert(0, Path(raw_report_str))
        report_path = next((p for p in report_candidates if p.is_file() and p.stat().st_size > 0), run_dir / 'report.md')
        report_text, report_trunc, report_bytes = _safe_read_text(report_path, MAX_TEXT_BYTES, tail=False)

        stdout_path = run_dir / 'stdout.log'
        stderr_path = run_dir / 'stderr.log'
        stdout_text, stdout_trunc, stdout_bytes = _safe_read_text(stdout_path, MAX_LOG_BYTES, tail=True)
        stderr_text, stderr_trunc, stderr_bytes = _safe_read_text(stderr_path, MAX_LOG_BYTES, tail=True)

        state = snap.get('status') or ('cancelled' if (run_dir / 'cancel.requested').is_file() else 'recorded')
        return {
            'source': 'a',
            'source_label': '量化沙盒 (Manual MCP)',
            'id': run_id,
            'state': state,
            'channel': req.get('task_type') or 'manual_mcp',
            'model': snap.get('codex_model') or req.get('codex_model') or '',
            'effort': snap.get('codex_effort') or req.get('codex_effort') or '',
            'cwd': str(run_dir),
            'request_id': req.get('task_id') or run_id,
            'task_mode': req.get('result_tier') or '',
            'deadline': None,
            'created_at': _fmt_ts(req.get('created_at')),
            'finished_at': _fmt_ts(snap.get('finished_at')),
            'elapsed_sec': snap.get('elapsed_seconds'),
            'prompt_path': str(prompt_path),
            'prompt_exists': prompt_path.is_file(),
            'prompt_text': prompt_text,
            'prompt_truncated': prompt_trunc,
            'prompt_bytes': prompt_bytes,
            'prompt_sha256': hashlib.sha256(prompt_text.encode('utf-8')).hexdigest() if prompt_text else '',
            'user_prompt_path': str(run_dir / 'request.json'),
            'user_prompt_source': 'channel_a_request' if user_prompt_text else 'none',
            'user_prompt_exists': bool(user_prompt_text),
            'user_prompt_text': user_prompt_text,
            'user_prompt_truncated': False,
            'user_prompt_bytes': user_prompt_bytes,
            'report_path': str(report_path),
            'report_exists': report_path.is_file() and report_bytes > 0,
            'report_text': report_text,
            'report_truncated': report_trunc,
            'report_bytes': report_bytes,
            'stdout_path': str(stdout_path),
            'stdout_text': stdout_text,
            'stdout_truncated': stdout_trunc,
            'stdout_bytes': stdout_bytes,
            'stderr_path': str(stderr_path),
            'stderr_text': stderr_text,
            'stderr_truncated': stderr_trunc,
            'stderr_bytes': stderr_bytes,
            'status_detail': snap or req,
        }
    return None


HTML_PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>Codex 指挥台 · 指令与原始输出透明审计</title>
<style>
  :root {
    --bg: #0c0f16;
    --panel: #131823;
    --card: #181f2e;
    --card-hover: #1f283b;
    --border: #253047;
    --text: #e6edf7;
    --muted: #8b9bb4;
    --accent: #3b82f6;
    --accent-soft: rgba(59,130,246,0.16);
    --green: #22c55e;
    --red: #ef4444;
    --amber: #f59e0b;
    --mono: "Cascadia Code", "JetBrains Mono", Consolas, "Microsoft YaHei Mono", monospace;
  }
  * { box-sizing: border-box; }
  html, body {
    margin: 0; padding: 0; height: 100%; overflow: hidden;
    background: var(--bg); color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Microsoft YaHei", sans-serif;
    font-size: 13px;
  }
  .app { display: flex; height: 100vh; width: 100vw; }

  /* Left Sidebar */
  .sidebar {
    width: 380px; min-width: 260px; max-width: 680px; flex-shrink: 0;
    background: var(--panel); border-right: 1px solid var(--border);
    display: flex; flex-direction: column; height: 100%;
  }
  .resizer {
    width: 5px; cursor: col-resize; background: transparent; flex-shrink: 0;
    transition: background 0.15s;
  }
  .resizer:hover, .resizer.dragging { background: rgba(59,130,246,0.55); }
  .side-head {
    padding: 14px 14px 10px; border-bottom: 1px solid var(--border);
    display: flex; flex-direction: column; gap: 10px;
  }
  .brand {
    display: flex; align-items: center; justify-content: space-between; gap: 8px;
  }
  .brand-title { font-size: 14px; font-weight: 700; color: #f8fafc; letter-spacing: 0.2px; }
  .brand-sub { font-size: 11px; color: var(--muted); margin-top: 2px; }
  .btn {
    background: var(--card); color: var(--text); border: 1px solid var(--border);
    border-radius: 6px; padding: 5px 10px; font-size: 12px; cursor: pointer;
    transition: background 0.12s, border-color 0.12s; white-space: nowrap;
  }
  .btn:hover { background: var(--card-hover); border-color: #3b4d70; }
  .btn-primary { background: var(--accent); border-color: #60a5fa; color: #fff; font-weight: 600; }
  .btn-primary:hover { background: #2563eb; }
  .btn.active { background: var(--accent-soft); border-color: var(--accent); color: #93c5fd; }

  .search-box {
    width: 100%; background: #0b0e14; color: var(--text);
    border: 1px solid var(--border); border-radius: 7px;
    padding: 7px 10px; font-size: 12px; outline: none;
  }
  .search-box:focus { border-color: var(--accent); }
  .filter-row { display: flex; gap: 6px; align-items: center; justify-content: space-between; }
  .pills { display: flex; gap: 5px; }
  .pill {
    background: transparent; color: var(--muted); border: 1px solid var(--border);
    border-radius: 999px; padding: 3px 9px; font-size: 11px; cursor: pointer;
  }
  .pill.active { background: var(--accent-soft); color: #93c5fd; border-color: var(--accent); font-weight: 600; }
  .auto-label { display: flex; align-items: center; gap: 4px; font-size: 11px; color: var(--muted); cursor: pointer; }
  .auto-label input { accent-color: var(--accent); margin: 0; }

  .run-list {
    flex: 1; overflow-y: auto; padding: 8px; display: flex; flex-direction: column; gap: 6px;
  }
  .run-item {
    background: var(--card); border: 1px solid var(--border); border-radius: 8px;
    padding: 9px 10px; cursor: pointer; transition: border-color 0.12s, background 0.12s;
    display: flex; flex-direction: column; gap: 5px;
  }
  .run-item:hover { background: var(--card-hover); border-color: #3b4d70; }
  .run-item.selected { background: #1a253b; border-color: var(--accent); box-shadow: inset 3px 0 0 var(--accent); }
  .run-top { display: flex; align-items: center; justify-content: space-between; gap: 6px; }
  .run-id {
    font-family: var(--mono); font-size: 11.5px; font-weight: 600; color: #f1f5f9;
    overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  }
  .badge {
    font-size: 10.5px; font-weight: 600; padding: 1px 7px; border-radius: 999px;
    border: 1px solid transparent; white-space: nowrap;
  }
  .st-succeeded { background: rgba(34,197,94,0.14); color: #4ade80; border-color: rgba(34,197,94,0.35); }
  .st-running, .st-starting { background: rgba(59,130,246,0.18); color: #60a5fa; border-color: rgba(59,130,246,0.45); }
  .st-failed, .st-timed_out, .st-finished_unverified { background: rgba(239,68,68,0.15); color: #f87171; border-color: rgba(239,68,68,0.35); }
  .st-cancelled, .st-recorded, .st-unknown { background: rgba(148,163,184,0.14); color: #cbd5e1; border-color: rgba(148,163,184,0.3); }

  .run-meta { display: flex; flex-wrap: wrap; gap: 6px; font-size: 11px; color: var(--muted); }
  .run-preview {
    font-size: 11.5px; color: #cbd5e1; line-height: 1.45;
    display: -webkit-box; -webkit-line-clamp: 3; -webkit-box-orient: vertical; overflow: hidden;
    word-break: break-word;
  }
  .run-list.expanded-previews .run-preview {
    display: block; -webkit-line-clamp: unset; overflow: visible; white-space: pre-wrap;
  }
  .preview-tag {
    display: inline-block; font-size: 10px; font-weight: 600; padding: 0 5px;
    border-radius: 4px; margin-right: 5px; vertical-align: 1px;
  }
  .preview-tag-user { background: rgba(245,158,11,0.16); color: #fbbf24; border: 1px solid rgba(245,158,11,0.35); }
  .preview-tag-browser { background: rgba(34,197,94,0.16); color: #4ade80; border: 1px solid rgba(34,197,94,0.4); }
  .preview-tag-codex { background: rgba(148,163,184,0.12); color: #94a3b8; border: 1px solid rgba(148,163,184,0.25); }
  .run-stage-row { display: flex; flex-wrap: wrap; align-items: center; gap: 5px; }
  .stage-pill {
    font-size: 10.5px; font-weight: 600; padding: 1px 6px; border-radius: 5px;
    background: rgba(99,102,241,0.18); color: #a5b4fc; border: 1px solid rgba(99,102,241,0.42);
    white-space: nowrap;
  }
  .stage-pill-single {
    font-size: 10.5px; font-weight: 600; padding: 1px 6px; border-radius: 5px;
    background: rgba(59,130,246,0.14); color: #93c5fd; border: 1px solid rgba(59,130,246,0.32);
    white-space: nowrap;
  }
  .run-sub-prompt {
    font-size: 11px; color: #93c5fd; line-height: 1.35;
    overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  }

  /* User Original Prompt Banner */
  .user-prompt-box {
    margin: 10px 10px 0 10px; background: var(--panel);
    border: 1px solid rgba(245,158,11,0.38); border-radius: 10px;
    display: flex; flex-direction: column; flex-shrink: 0; overflow: hidden;
  }
  .user-prompt-box.missing { border-color: var(--border); }
  .user-prompt-head {
    padding: 7px 12px; background: rgba(245,158,11,0.08);
    border-bottom: 1px solid rgba(245,158,11,0.22);
    display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap;
  }
  .user-prompt-box.missing .user-prompt-head {
    background: #141a26; border-bottom: none;
  }
  .user-prompt-body {
    max-height: 180px; overflow: auto; padding: 10px 14px; background: #0d1119;
  }
  .user-prompt-box.collapsed .user-prompt-body { display: none; }
  .user-prompt-box.collapsed .user-prompt-head { border-bottom: none; }
  .user-prompt-hint { font-size: 11.5px; color: var(--muted); }

  /* Right Detail Area */
  .main { flex: 1; display: flex; flex-direction: column; height: 100%; min-width: 0; }
  .topbar {
    padding: 12px 16px; background: var(--panel); border-bottom: 1px solid var(--border);
    display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap;
  }
  .meta-group { display: flex; flex-direction: column; gap: 4px; min-width: 0; }
  .detail-title {
    display: flex; align-items: center; gap: 8px; flex-wrap: wrap;
    font-family: var(--mono); font-size: 13.5px; font-weight: 700; color: #f8fafc;
  }
  .detail-sub {
    display: flex; flex-wrap: wrap; gap: 12px; font-size: 11.5px; color: var(--muted);
  }
  .detail-sub span strong { color: #cbd5e1; font-weight: 600; }
  .toolbar { display: flex; gap: 6px; align-items: center; }
  .badge.output-silent { background: #3b2b14; color: #ffd180; }
  .chain-heading { padding: 8px 12px; font-size: 12px; overflow-wrap: anywhere; }

  .split {
    flex: 1; display: grid; grid-template-columns: 1fr 1fr; gap: 10px;
    padding: 10px; min-height: 0; overflow: hidden;
  }
  .split.stacked { grid-template-columns: 1fr; grid-template-rows: 1fr 1fr; }

  .pane {
    background: var(--panel); border: 1px solid var(--border); border-radius: 10px;
    display: flex; flex-direction: column; min-height: 0; overflow: hidden;
  }
  .pane-head {
    padding: 9px 12px; background: #161d2b; border-bottom: 1px solid var(--border);
    display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap;
  }
  .pane-title { font-size: 12.5px; font-weight: 700; color: #f8fafc; display: flex; align-items: center; gap: 6px; }
  .pane-stats { font-size: 11px; color: var(--muted); font-family: var(--mono); }
  .pane-path {
    padding: 5px 12px; background: #0e131d; border-bottom: 1px solid #1e273a;
    font-family: var(--mono); font-size: 11px; color: #7c90b0;
    overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  }
  .pane-body {
    flex: 1; overflow: auto; padding: 12px 14px; background: #0b0e14;
  }
  .raw-pre {
    margin: 0; white-space: pre-wrap; word-break: break-word;
    font-family: var(--mono); font-size: 12.5px; line-height: 1.62; color: #e2e8f0;
  }
  .empty-state {
    height: 100%; display: flex; flex-direction: column; align-items: center; justify-content: center;
    color: var(--muted); gap: 8px; text-align: center; padding: 24px;
  }
  .tab-bar { display: flex; gap: 4px; }
  .tab-btn {
    background: transparent; color: var(--muted); border: 1px solid var(--border);
    border-radius: 5px; padding: 2px 8px; font-size: 11px; cursor: pointer;
  }
  .tab-btn.active { background: var(--accent-soft); color: #93c5fd; border-color: var(--accent); font-weight: 600; }
  .toast {
    position: fixed; bottom: 16px; right: 18px; background: #1e293b; color: #f8fafc;
    border: 1px solid var(--accent); border-radius: 8px; padding: 8px 14px; font-size: 12px;
    box-shadow: 0 8px 24px rgba(0,0,0,0.45); opacity: 0; pointer-events: none; transition: opacity 0.18s;
  }
  .toast.show { opacity: 1; }
</style>
</head>
<body>
<div class="app">
  <aside class="sidebar">
    <div class="side-head">
      <div class="brand">
        <div>
          <div class="brand-title" id="brand-title">🔍 Codex 指令与原始输出审计</div>
          <div class="brand-sub" id="brand-sub">100% 原始文件直读 · 零转述</div>
        </div>
        <button class="btn" id="btn-refresh" title="立即刷新列表与当前任务">🔄 刷新</button>
      </div>
      <div class="pills" id="origin-nav" style="gap:6px;">
        <a class="pill" data-origin="web" href="/web" style="text-decoration:none;">🌐 网页端</a>
        <a class="pill" data-origin="desktop" href="/desktop" style="text-decoration:none;">🖥️ 桌面端</a>
        <a class="pill" data-origin="all" href="/" style="text-decoration:none;">全部</a>
      </div>
      <input class="search-box" id="search-input" type="search" placeholder="搜索任务 ID、目录、模型或指令关键词..." />
      <div class="filter-row">
        <div class="pills" id="source-pills">
          <button class="pill active" data-src="all">全部</button>
          <button class="pill" data-src="b">直连 CLI</button>
          <button class="pill" data-src="a">量化沙盒</button>
          <button class="pill" data-src="queue">排队</button>
        </div>
        <div style="display:flex;align-items:center;gap:8px;">
          <button class="pill" id="btn-expand-list" title="在左侧列表中展开/折叠完整提示词摘要">展开摘要</button>
          <label class="auto-label" title="每 5 秒自动同步运行中任务的状态与输出">
            <input type="checkbox" id="chk-auto" checked />
            <span>5s 刷新</span>
          </label>
        </div>
      </div>
      <label class="auto-label">视图
        <select id="chain-view">
          <option value="flat">平铺</option>
          <option value="chain">链路分组</option>
        </select>
      </label>
    </div>
    <div class="run-list" id="run-list">
      <div class="empty-state">正在加载本地任务记录...</div>
    </div>
  </aside>
  <div class="resizer" id="sidebar-resizer" title="左右拖动调整左侧列表宽度"></div>

  <main class="main">
    <div class="topbar">
      <div class="meta-group">
        <div class="detail-title" id="detail-title">请从左侧选择一条 Codex 派单记录</div>
        <div class="detail-sub" id="detail-sub">这里会原文对照展示：Gemini 实际发给 Codex 的 prompt.txt，以及 Codex 实际返回的 codex_report.md。</div>
      </div>
      <div class="toolbar">
        <button class="btn" id="btn-cancel" hidden>取消任务</button>
        <button class="btn" id="btn-layout" title="切换左右分栏 / 上下分栏">◫ 左右对照</button>
        <button class="btn" id="btn-wrap" title="切换自动换行">↩ 自动换行: 开</button>
      </div>
    </div>

    <section class="user-prompt-box missing collapsed" id="user-prompt-box">
      <div class="user-prompt-head">
        <div class="pane-title">
          <span>🗣️ 我输入给 Gemini 的原始提示词</span>
          <span class="user-prompt-hint" id="user-prompt-hint"></span>
        </div>
        <div style="display:flex;align-items:center;gap:8px;">
          <span class="pane-stats" id="user-prompt-stats">—</span>
          <button class="btn" id="btn-copy-user-prompt">📋 复制原话</button>
          <button class="btn" id="btn-toggle-user-prompt">展开</button>
        </div>
      </div>
      <div class="user-prompt-body">
        <pre class="raw-pre" id="user-prompt-content"></pre>
      </div>
    </section>

    <div class="split" id="split-view">
      <section class="pane">
        <div class="pane-head">
          <div class="pane-title">📤 Gemini 实际下发给 Codex 的指令原文</div>
          <div style="display:flex;align-items:center;gap:8px;">
            <span class="pane-stats" id="prompt-stats">—</span>
            <button class="btn" id="btn-copy-prompt">📋 复制指令</button>
          </div>
        </div>
        <div class="pane-path" id="prompt-path">文件路径：—</div>
        <div class="pane-body">
          <pre class="raw-pre" id="prompt-content">（未选择任务）</pre>
        </div>
      </section>

      <section class="pane">
        <div class="pane-head">
          <div class="pane-title">📥 Codex 实际返回的原始输出</div>
          <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
            <div class="tab-bar" id="output-tabs">
              <button class="tab-btn active" data-tab="report">最终报告 (codex_report.md)</button>
              <button class="tab-btn" data-tab="stdout">实时流 (stdout)</button>
              <button class="tab-btn" data-tab="stderr">错误流 (stderr)</button>
            </div>
            <span class="pane-stats" id="output-stats">—</span>
            <button class="btn" id="btn-copy-output">📋 复制输出</button>
          </div>
        </div>
        <div class="pane-path" id="output-path">文件路径：—</div>
        <div class="pane-body">
          <pre class="raw-pre" id="output-content">（未选择任务）</pre>
        </div>
      </section>
    </div>
  </main>
</div>
<div class="toast" id="toast"></div>

<script>
const PAGE_ORIGIN = location.pathname.startsWith('/web')
  ? 'web'
  : (location.pathname.startsWith('/desktop') ? 'desktop' : 'all');

(() => {
  const titleEl = document.getElementById('brand-title');
  const subEl = document.getElementById('brand-sub');
  if (PAGE_ORIGIN === 'web') {
    document.title = '🌐 Gemini 网页端 · Codex 审计台';
    titleEl.textContent = '🌐 Gemini 网页端 · Codex 审计';
    subEl.textContent = '仅展示 Chrome 网页端派发记录 · 100% 原始文件直读';
  } else if (PAGE_ORIGIN === 'desktop') {
    document.title = '🖥️ Antigravity 桌面端 · Codex 审计台';
    titleEl.textContent = '🖥️ Antigravity 桌面端 · Codex 审计';
    subEl.textContent = '仅展示本地桌面端派发记录 · 100% 原始文件直读';
  }
  document.querySelectorAll('#origin-nav .pill').forEach(a => {
    a.classList.toggle('active', a.dataset.origin === PAGE_ORIGIN);
  });
})();

const state = {
  runs: [],
  filterSource: 'all',
  query: '',
  selectedKey: null,
  detailRequest: 0,
  groupChains: false,
  cancelling: new Set(),
  detail: null,
  outputTab: 'report',
  stacked: false,
  wrap: true,
  expandList: false,
  userPromptCollapsed: false,
};
const CANCEL_TOKEN = '__WCC_CANCEL_TOKEN__';

const elList = document.getElementById('run-list');
const elSearch = document.getElementById('search-input');
const elDetailTitle = document.getElementById('detail-title');
const elDetailSub = document.getElementById('detail-sub');
const elCancel = document.getElementById('btn-cancel');
const elUserBox = document.getElementById('user-prompt-box');
const elUserHint = document.getElementById('user-prompt-hint');
const elUserStats = document.getElementById('user-prompt-stats');
const elUserContent = document.getElementById('user-prompt-content');
const elBtnToggleUser = document.getElementById('btn-toggle-user-prompt');
const elPromptPath = document.getElementById('prompt-path');
const elPromptStats = document.getElementById('prompt-stats');
const elPromptContent = document.getElementById('prompt-content');
const elOutputPath = document.getElementById('output-path');
const elOutputStats = document.getElementById('output-stats');
const elOutputContent = document.getElementById('output-content');
const elSplit = document.getElementById('split-view');
const elToast = document.getElementById('toast');

function showToast(msg) {
  elToast.textContent = msg;
  elToast.classList.add('show');
  clearTimeout(showToast._t);
  showToast._t = setTimeout(() => elToast.classList.remove('show'), 1800);
}

function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}

function fmtStats(text, bytes, truncated) {
  if (!text) return '0 字';
  const lines = text.split('\n').length;
  const kb = (bytes / 1024).toFixed(1);
  return `${text.length.toLocaleString()} 字 · ${lines} 行 · ${kb} KB${truncated ? ' (已截断)' : ''}`;
}

function stateBadge(st) {
  const safe = esc(st || 'unknown');
  const cls = ['succeeded','running','starting','failed','timed_out','cancelled','finished_unverified','recorded'].includes(st) ? `st-${st}` : 'st-unknown';
  return `<span class="badge ${cls}">${safe}</span>`;
}

function outputBadge(run) {
  return run.output_silent ? '<span class="badge output-silent">输出静默 ≥10 分钟</span>' : '';
}

function stageBadge(run) {
  const idx = Number(run.split_index || 0);
  const total = Number(run.split_total || 0);
  const stage = run.stage_label || '';
  if (total > 1 && idx > 0) {
    const text = stage ? `拆分第 ${idx}/${total} 轮 · ${stage}` : `拆分第 ${idx}/${total} 轮`;
    return `<span class="stage-pill">${esc(text)}</span>`;
  }
  if (stage) {
    return `<span class="stage-pill-single">${esc(stage)}</span>`;
  }
  return '';
}

function filteredRuns() {
  const q = state.query.trim().toLowerCase();
  return state.runs.filter(r => {
    if (state.filterSource !== 'all' && r.source !== state.filterSource) return false;
    if (!q) return true;
    return [r.id, r.cwd, r.model, r.effort, r.state, r.preview, r.request_id, r.stage_label, r.prompt_headline]
      .some(v => String(v || '').toLowerCase().includes(q));
  });
}

function renderList() {
  const list = filteredRuns();
  if (!list.length) {
    elList.innerHTML = '<div class="empty-state">没有匹配的 Codex 任务记录</div>';
    return;
  }
  const renderRun = r => {
    const key = `${r.source}:${r.id}`;
    const sel = key === state.selectedKey ? ' selected' : '';
    const dur = r.elapsed_sec != null ? `${r.elapsed_sec}s` : '—';
    const modelTag = r.model ? `${r.model}${r.effort ? '·' + r.effort : ''}` : r.channel;
    const tagHtml = r.preview_kind === 'browser'
      ? '<span class="preview-tag preview-tag-browser">原版直采</span>'
      : (r.preview_kind === 'user'
        ? '<span class="preview-tag preview-tag-user">我的原话</span>'
        : '<span class="preview-tag preview-tag-codex">下发指令</span>');
    const stageHtml = stageBadge(r);
    const subPromptHtml = (r.preview_kind !== 'codex' && r.prompt_headline)
      ? `<div class="run-sub-prompt" title="${esc(r.prompt_headline)}">↳ 内部下发：${esc(r.prompt_headline)}</div>`
      : '';
    return `
      <div class="run-item${sel}" data-key="${esc(key)}">
        <div class="run-top">
          <span class="run-id" title="${esc(r.id)}">${esc(r.id)}</span>
          ${stateBadge(r.state)} ${outputBadge(r)}
        </div>
        ${stageHtml ? `<div class="run-stage-row">${stageHtml}</div>` : ''}
        <div class="run-meta">
          <span>${esc(r.source_label)}</span>
          <span>${esc(modelTag)}</span>
          <span>${esc(dur)}</span>
          <span>${esc(r.created_at)}</span>
        </div>
        ${subPromptHtml}
        <div class="run-preview" title="${esc(r.preview || '')}">${tagHtml}${esc(r.preview || '(无指令预览)')}</div>
      </div>
    `;
  };
  if (!state.groupChains) {
    elList.innerHTML = list.map(renderRun).join('');
    return;
  }
  const groups = new Map();
  for (const run of list) {
    if (!groups.has(run.chain_key)) groups.set(run.chain_key, []);
    groups.get(run.chain_key).push(run);
  }
  elList.innerHTML = Array.from(groups, ([key, runs]) =>
    `<section><div class="chain-heading">${esc(key)}</div>${runs.map(renderRun).join('')}</section>`
  ).join('');
}

function renderOutputTab() {
  const d = state.detail;
  if (!d) return;
  document.querySelectorAll('#output-tabs .tab-btn').forEach(b => {
    b.classList.toggle('active', b.dataset.tab === state.outputTab);
  });
  if (state.outputTab === 'report') {
    elOutputPath.textContent = `文件路径：${d.report_path}`;
    if (d.report_exists) {
      elOutputStats.textContent = fmtStats(d.report_text, d.report_bytes, d.report_truncated);
      elOutputContent.textContent = d.report_text;
    } else if (d.state === 'running' || d.state === 'starting') {
      elOutputStats.textContent = '执行中...';
      elOutputContent.textContent = '（任务仍在运行中，codex_report.md 尚未生成。可点击上方「实时流 (stdout)」查看 Codex 正在输出的原始日志。）';
    } else {
      elOutputStats.textContent = '无报告文件';
      elOutputContent.textContent = '（该任务未生成 codex_report.md，可能已取消或中途异常。可切换到上方「实时流 (stdout)」或「错误流 (stderr)」查看原始记录。）';
    }
  } else if (state.outputTab === 'stdout') {
    elOutputPath.textContent = `文件路径：${d.stdout_path}`;
    elOutputStats.textContent = fmtStats(d.stdout_text, d.stdout_bytes, d.stdout_truncated);
    elOutputContent.textContent = d.stdout_text || '（stdout 为空）';
  } else {
    elOutputPath.textContent = `文件路径：${d.stderr_path}`;
    elOutputStats.textContent = fmtStats(d.stderr_text, d.stderr_bytes, d.stderr_truncated);
    elOutputContent.textContent = d.stderr_text || '（stderr 为空）';
  }
}

function renderDetail() {
  const d = state.detail;
  if (!d) return;
  const listMatch = state.runs.find(r => `${r.source}:${r.id}` === `${d.source}:${d.id}`);
  const stageHtml = listMatch ? stageBadge(listMatch) : '';
  elDetailTitle.innerHTML = `<span>${esc(d.id)}</span> ${stageHtml} ${stateBadge(d.state)} ${outputBadge(d)}`;
  const elapsed = d.elapsed_sec ?? d.status_detail?.duration_sec;
  const dur = elapsed != null ? `${elapsed}s` : '—';
  renderCancel();
  const sha = d.prompt_sha256 ? d.prompt_sha256.slice(0, 12) : '—';
  elDetailSub.innerHTML = `
    <span>通道: <strong>${esc(d.source_label)} / ${esc(d.channel)}</strong></span>
    <span>模型: <strong>${esc(d.model || '—')} ${esc(d.effort || '')}</strong></span>
    <span>耗时: <strong>${esc(dur)}</strong></span>
    <span>创建: <strong>${esc(d.created_at || '—')}</strong></span>
    <span>工作目录: <strong>${esc(d.cwd || '—')}</strong></span>
    <span>指令 SHA256: <strong>${esc(sha)}</strong></span>
  `;
  elPromptPath.textContent = `文件路径：${d.prompt_path}`;
  if (d.prompt_text) {
    elPromptStats.textContent = fmtStats(d.prompt_text, d.prompt_bytes, d.prompt_truncated);
    elPromptContent.textContent = d.prompt_text;
  } else {
    elPromptStats.textContent = '未找到指令文件';
    elPromptContent.textContent = '（未找到 prompt.txt）';
  }
  if (d.user_prompt_exists && d.user_prompt_text) {
    elUserBox.classList.remove('missing');
    elUserBox.classList.toggle('collapsed', state.userPromptCollapsed);
    elUserHint.textContent = d.user_prompt_source === 'browser_direct'
      ? '🔒 浏览器原版直采（按下回车瞬间捕获，100% 未经 Gemini 经手）'
      : (d.user_prompt_source === 'cli_passed' ? '（派单时由 CLI 记录）' : '');
    elUserStats.textContent = fmtStats(d.user_prompt_text, d.user_prompt_bytes, d.user_prompt_truncated);
    elUserContent.textContent = d.user_prompt_text;
    elBtnToggleUser.textContent = state.userPromptCollapsed ? '展开' : '收起';
    elBtnToggleUser.style.display = '';
  } else {
    elUserBox.classList.add('missing', 'collapsed');
    elUserHint.textContent = '（该条为早期历史记录，未单独落盘用户原始口语；此后新派发的任务都会自动记录并展示在此处）';
    elUserStats.textContent = '历史记录无单独原话';
    elUserContent.textContent = '';
    elBtnToggleUser.style.display = 'none';
  }
  renderOutputTab();
}

function renderCancel() {
  const d = state.detail;
  const sameSelection = d && state.selectedKey === `${d.source}:${d.id}`;
  const retry = ['pending', 'failed'].includes(d?.status_detail?.cleanup_state);
  elCancel.hidden = !CANCEL_TOKEN || !sameSelection || !(
    (d.source === 'queue' && d.state === 'queued') ||
    (d.source === 'b' && (retry || ['starting', 'running'].includes(d.state)))
  );
  elCancel.textContent = retry ? '重试清理' : '取消任务';
  elCancel.disabled = state.cancelling.has(state.selectedKey);
}

elCancel.addEventListener('click', async () => {
  const d = state.detail;
  const key = state.selectedKey;
  if (elCancel.hidden || elCancel.disabled || !d || key !== `${d.source}:${d.id}`) return;
  const target = {source: d.source, id: d.id};
  if (!window.confirm(`${elCancel.textContent} ${target.source}:${target.id}？`)) return;
  state.cancelling.add(key);
  renderCancel();
  try {
    const res = await fetch('/api/cancel', {
      method: 'POST',
      headers: {'Content-Type': 'application/json', 'X-WCC-Cancel-Token': CANCEL_TOKEN},
      body: JSON.stringify(target),
    });
    const result = await res.json();
    if (!res.ok) throw new Error(result.error || `HTTP ${res.status}`);
    showToast(result.cleanup_status || result.state);
    await loadRuns(false);
  } catch (err) {
    showToast(`取消请求失败: ${err.message}`);
  } finally {
    state.cancelling.delete(key);
    renderCancel();
  }
});

async function loadDetail(source, id, keepTab = false) {
  const request = ++state.detailRequest;
  state.selectedKey = `${source}:${id}`;
  renderCancel();
  renderList();
  try {
    const res = await fetch(`/api/run?source=${encodeURIComponent(source)}&id=${encodeURIComponent(id)}`, { cache: 'no-store' });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const detail = await res.json();
    if (request !== state.detailRequest) return;
    state.detail = detail;
    if (!keepTab) {
      state.outputTab = state.detail.report_exists ? 'report' : (state.detail.stdout_text ? 'stdout' : 'report');
    }
    renderDetail();
  } catch (err) {
    if (request === state.detailRequest) showToast(`加载详情失败: ${err.message}`);
  }
}

async function loadRuns(autoSelectFirst = false, refreshDetail = true) {
  try {
    const res = await fetch(`/api/runs?limit=120&origin=${encodeURIComponent(PAGE_ORIGIN)}`, { cache: 'no-store' });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    state.runs = data.runs || [];
    renderList();
    if (autoSelectFirst && !state.selectedKey && state.runs.length > 0) {
      await loadDetail(state.runs[0].source, state.runs[0].id);
    } else if (refreshDetail && state.selectedKey) {
      const [src, ...rest] = state.selectedKey.split(':');
      await loadDetail(src, rest.join(':'), true);
    }
  } catch (err) {
    elList.innerHTML = `<div class="empty-state">加载失败: ${esc(err.message)}</div>`;
  }
}

elList.addEventListener('click', (e) => {
  const item = e.target.closest('.run-item');
  if (!item) return;
  const [src, ...rest] = item.dataset.key.split(':');
  loadDetail(src, rest.join(':'));
});

document.getElementById('source-pills').addEventListener('click', (e) => {
  const btn = e.target.closest('.pill');
  if (!btn) return;
  state.filterSource = btn.dataset.src;
  document.querySelectorAll('#source-pills .pill').forEach(p => p.classList.toggle('active', p === btn));
  renderList();
});

elSearch.addEventListener('input', () => {
  state.query = elSearch.value;
  renderList();
});

document.getElementById('chain-view').addEventListener('change', (event) => {
  state.groupChains = event.target.value === 'chain';
  renderList();
});

document.getElementById('output-tabs').addEventListener('click', (e) => {
  const btn = e.target.closest('.tab-btn');
  if (!btn) return;
  state.outputTab = btn.dataset.tab;
  renderOutputTab();
});

document.getElementById('btn-refresh').addEventListener('click', async () => {
  await loadRuns(false);
  showToast('已刷新本地最新记录');
});

document.getElementById('btn-layout').addEventListener('click', (e) => {
  state.stacked = !state.stacked;
  elSplit.classList.toggle('stacked', state.stacked);
  e.target.textContent = state.stacked ? '⬓ 上下对照' : '◫ 左右对照';
});

document.getElementById('btn-wrap').addEventListener('click', (e) => {
  state.wrap = !state.wrap;
  const mode = state.wrap ? 'pre-wrap' : 'pre';
  elUserContent.style.whiteSpace = mode;
  elPromptContent.style.whiteSpace = mode;
  elOutputContent.style.whiteSpace = mode;
  e.target.textContent = state.wrap ? '↩ 自动换行: 开' : '↩ 自动换行: 关';
});

document.getElementById('btn-expand-list').addEventListener('click', (e) => {
  state.expandList = !state.expandList;
  elList.classList.toggle('expanded-previews', state.expandList);
  e.target.classList.toggle('active', state.expandList);
  e.target.textContent = state.expandList ? '收起摘要' : '展开摘要';
});

elBtnToggleUser.addEventListener('click', () => {
  state.userPromptCollapsed = !state.userPromptCollapsed;
  elUserBox.classList.toggle('collapsed', state.userPromptCollapsed);
  elBtnToggleUser.textContent = state.userPromptCollapsed ? '展开' : '收起';
});

document.getElementById('btn-copy-user-prompt').addEventListener('click', () => {
  copyText(state.detail?.user_prompt_text || '', '原始提示词');
});

// Resizable left sidebar
(() => {
  const sidebar = document.querySelector('.sidebar');
  const resizer = document.getElementById('sidebar-resizer');
  let dragging = false;
  resizer.addEventListener('mousedown', (e) => {
    dragging = true;
    resizer.classList.add('dragging');
    document.body.style.userSelect = 'none';
    e.preventDefault();
  });
  window.addEventListener('mousemove', (e) => {
    if (!dragging) return;
    const w = Math.max(260, Math.min(680, e.clientX));
    sidebar.style.width = `${w}px`;
  });
  window.addEventListener('mouseup', () => {
    if (!dragging) return;
    dragging = false;
    resizer.classList.remove('dragging');
    document.body.style.userSelect = '';
  });
})();

async function copyText(text, label) {
  if (!text) return showToast(`${label}为空`);
  try {
    await navigator.clipboard.writeText(text);
    showToast(`已复制${label}`);
  } catch {
    showToast('复制失败，请手动选中复制');
  }
}

document.getElementById('btn-copy-prompt').addEventListener('click', () => {
  copyText(state.detail?.prompt_text || '', '指令原文');
});

document.getElementById('btn-copy-output').addEventListener('click', () => {
  const d = state.detail;
  if (!d) return;
  const text = state.outputTab === 'report' ? d.report_text : (state.outputTab === 'stdout' ? d.stdout_text : d.stderr_text);
  copyText(text || '', '原始输出');
});

setInterval(() => {
  if (document.getElementById('chk-auto').checked && !document.hidden) {
    loadRuns(false);
  }
}, 5000);

const deepLink = new URLSearchParams(location.search);
const linkedSource = deepLink.get('source');
const linkedRun = deepLink.get('run');
if (linkedRun && ['a', 'b', 'queue'].includes(linkedSource)) {
  loadDetail(linkedSource, linkedRun);
  loadRuns(false, false);
} else {
  loadRuns(true);
}
</script>
</body>
</html>
"""


def cancel_target(source: str, run_id: str) -> tuple[int, dict]:
    if source == 'queue':
        result = cli.cancel_queued_launch(run_id)
        return (200, result) if result is not None else (404, {'error': 'run_not_found'})
    record = b_record(run_id)
    if record is None:
        return 404, {'error': 'run_not_found'}
    path, meta, status = record
    if (meta.get('channel') or status.get('channel')) not in ('win', 'wsl'):
        return 403, {'error': 'unsupported_channel'}
    result, _ = cli.cancel_run(path)
    return 200, result


def finish_cancellation(key: tuple[str, str], future: Future) -> None:
    try:
        future.set_result(cancel_target(*key))
    except (cli.CliError, OSError, sqlite3.Error):
        future.set_result((503, {'error': 'cancel_state_unavailable'}))
    except Exception as exc:
        future.set_exception(exc)
    finally:
        with CANCEL_LOCK:
            CANCELLATIONS.pop(key, None)


def cancel_once(source: str, run_id: str) -> tuple[int, dict]:
    key = source, run_id
    with CANCEL_LOCK:
        future = CANCELLATIONS.get(key)
        if future is None:
            future = Future()
            CANCELLATIONS[key] = future
            threading.Thread(target=finish_cancellation, args=(key, future), daemon=True).start()
    try:
        return future.result(timeout=CANCEL_WAIT_SEC)
    except TimeoutError:
        if source == 'b':
            record = b_record(run_id)
            snapshot = record[2] if record else {}
        else:
            with closing(cli.open_state(read_only=True)) as conn:
                row = cli.get_queued_launch(conn, run_id) if cli.has_queue_table(conn) else None
                snapshot = cli.queue_response(row) if row is not None else {}
        return 202, {
            'id': run_id, 'source': source, 'cleanup_status': 'checking_authoritative_state',
            **{field: snapshot.get(field) for field in ('state', 'cleanup_state', 'launched_run_id')},
        }


class AuditViewerHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args) -> None:
        return  # Quiet background service

    @property
    def canonical_host(self) -> str:
        return f'{DEFAULT_HOST}:{self.server.server_port}'

    def _send_bytes(self, code: int, content_type: str, body: bytes, *, location: str | None = None) -> None:
        self.send_response(code)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        if location:
            self.send_header('Location', location)
        path = urllib.parse.urlsplit(self.path).path
        if path in HTML_ROUTES:
            self.send_header('Content-Security-Policy', "frame-ancestors 'none'")
        origin = self.headers.get('Origin') or ''
        if (path in ('/api/capture', '/api/web-status')
                and (origin in ('https://gemini.google.com', f'http://{self.canonical_host}')
                     or origin.startswith('chrome-extension://'))):
            self.send_header('Access-Control-Allow-Origin', origin)
            self.send_header('Vary', 'Origin')
            self.send_header('Access-Control-Allow-Private-Network', 'true')
            self.send_header('Access-Control-Allow-Headers', 'Content-Type')
            self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, code: int, payload: object) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        self._send_bytes(code, 'application/json; charset=utf-8', raw)

    def do_OPTIONS(self) -> None:
        self._send_bytes(204, 'text/plain; charset=utf-8', b'')

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == '/api/cancel':
            self.post_cancel()
            return
        if parsed.path != '/api/capture':
            self._send_json(404, {'error': 'not_found'})
            return
        payload = self.read_json_body(MAX_CAPTURE_BYTES)
        if payload is None:
            return
        ok, detail = _save_browser_capture(payload)
        if not ok:
            self._send_json(400, {'error': detail})
            return
        self._send_json(200, {'ok': True, 'saved': detail})

    def read_json_body(self, cap: int) -> dict | None:
        try:
            lengths = self.headers.get_all('Content-Length') or []
            if len(lengths) != 1 or self.headers.get('Transfer-Encoding'):
                raise ValueError
            length = int(lengths[0])
        except ValueError:
            self._send_json(400, {'error': 'invalid_content_length'})
            return None
        if length <= 0 or length > cap:
            self._send_json(413, {'error': 'payload_too_large_or_empty'})
            return None
        try:
            self.connection.settimeout(5)
            body = self.rfile.read(length)
            payload = json.loads(body.decode('utf-8'))
            if not isinstance(payload, dict):
                raise ValueError('not object')
        except (ValueError, OSError, RecursionError):
            self._send_json(400, {'error': 'invalid_json'})
            return None
        return payload

    def post_cancel(self) -> None:
        expected_origin = f'http://{self.canonical_host}'
        tokens = self.headers.get_all('X-WCC-Cancel-Token') or []
        if (self.headers.get_all('Host') != [self.canonical_host]
                or self.headers.get_all('Origin') != [expected_origin]
                or len(tokens) != 1
                or not hmac.compare_digest(tokens[0].encode('utf-8'), CANCEL_CSRF_TOKEN.encode('ascii'))):
            self._send_json(403, {'error': 'cancel_forbidden'})
            return
        if self.headers.get_content_type() != 'application/json':
            self._send_json(415, {'error': 'expected_json'})
            return
        payload = self.read_json_body(MAX_CANCEL_BYTES)
        if payload is None:
            return
        source, run_id = payload.get('source'), payload.get('id')
        if source not in ('b', 'queue'):
            self._send_json(403, {'error': 'unsupported_source'})
            return
        if (set(payload) != {'source', 'id'} or not isinstance(run_id, str)
                or not SAFE_ID_RE.fullmatch(run_id) or '..' in run_id or len(run_id) > 128):
            self._send_json(400, {'error': 'invalid_target'})
            return
        code, result = cancel_once(source, run_id)
        self._send_json(code, result)

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path in HTML_ROUTES:
            host = self.headers.get_all('Host')
            if host == [f'localhost:{self.server.server_port}']:
                target = urllib.parse.urlunsplit(('http', self.canonical_host, path, parsed.query, ''))
                self._send_bytes(302, 'text/plain; charset=utf-8', b'', location=target)
                return
            token = CANCEL_CSRF_TOKEN if host == [self.canonical_host] else ''
            html = HTML_PAGE.replace('__WCC_CANCEL_TOKEN__', token)
            self._send_bytes(200, 'text/html; charset=utf-8', html.encode('utf-8'))
            return
        if path == '/api/health':
            self._send_json(200, {'ok': True, 'service': 'codex_commander_audit_viewer', 'runs_dir': str(RUNS_DIR)})
            return
        if path == '/api/runs':
            try:
                limit = max(1, min(500, int((qs.get('limit') or ['100'])[0])))
            except ValueError:
                limit = 100
            origin = (qs.get('origin') or ['all'])[0]
            self._send_json(200, {'runs': get_all_runs(limit=limit, origin=origin)})
            return
        if path == '/api/web-status':
            try:
                since_ts = float((qs.get('since_ts') or ['0'])[0])
                since_id = (qs.get('since_id') or [''])[0]
                origin = (qs.get('origin') or ['all'])[0]
                if not math.isfinite(since_ts) or origin not in ('all', 'web', 'desktop') or len(since_id) > 128:
                    raise ValueError
            except ValueError:
                self._send_json(400, {'error': 'invalid_status_cursor'})
                return
            self._send_json(200, web_status(since_ts, since_id, origin))
            return
        if path == '/api/run':
            source = (qs.get('source') or ['b'])[0]
            run_id = (qs.get('id') or [''])[0]
            detail = get_run_detail(source, run_id)
            if detail is None:
                self._send_json(404, {'error': 'run_not_found'})
                return
            self._send_json(200, detail)
            return

        self._send_json(404, {'error': 'not_found'})


def is_viewer_healthy(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT, timeout: float = 0.6) -> bool:
    url = f'http://{host}:{port}/api/health'
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            if resp.status == 200:
                data = json.loads(resp.read().decode('utf-8', errors='replace'))
                return bool(data.get('ok'))
    except Exception:
        pass
    return False


def ensure_running(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> dict:
    url = f'http://{host}:{port}'
    if is_viewer_healthy(host, port):
        return {'running': True, 'started': False, 'url': url}

    launcher = sys.executable
    creationflags = 0
    if os.name == 'nt':
        # The uv virtual environment's pythonw.exe can start a console child.
        # The viewer uses only the standard library, so launch the base
        # interpreter directly and explicitly suppress console creation.
        base_exe = Path(sys.base_prefix) / 'python.exe'
        if not base_exe.is_file():
            raise FileNotFoundError(f'Base Python interpreter not found: {base_exe}')
        launcher = str(base_exe)
        creationflags = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    subprocess.Popen(
        [launcher, '-B', '-X', 'utf8', str(Path(__file__).resolve()), '--host', host, '--port', str(port)],
        cwd=str(COMMANDER_ROOT),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=creationflags,
        close_fds=True,
    )
    deadline = time.monotonic() + 4.0
    while time.monotonic() < deadline:
        if is_viewer_healthy(host, port, timeout=0.4):
            return {'running': True, 'started': True, 'url': url}
        time.sleep(0.15)
    return {'running': False, 'started': False, 'url': url}


def serve(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> None:
    if host not in ('127.0.0.1', 'localhost'):
        raise ValueError('Audit viewer only permits loopback binding (127.0.0.1)')
    ThreadingHTTPServer.allow_reuse_address = True
    server = ThreadingHTTPServer((host, port), AuditViewerHandler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def main() -> None:
    p = argparse.ArgumentParser(description='Codex Commander Read-Only Audit Viewer')
    p.add_argument('--host', default=DEFAULT_HOST)
    p.add_argument('--port', type=int, default=DEFAULT_PORT)
    p.add_argument('--ensure-running', action='store_true')
    args = p.parse_args()
    if args.ensure_running:
        res = ensure_running(args.host, args.port)
        print(json.dumps(res, ensure_ascii=False))
        sys.exit(0 if res['running'] else 1)
    serve(args.host, args.port)


if __name__ == '__main__':
    main()
