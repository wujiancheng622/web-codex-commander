"""Deterministic Programmatic Quality Gate Evaluator (v4).

Implements A1 + A2 + A3 architectural hardening:
- A1 (Evidence decides, strict schema, no label inflation):
  * Validates every finding's required fields, severity enum (P0/P1/P2), and real
    JSON boolean for `depends_on_unrealistic_tamper` (alias `uses_mock_or_tamper`).
    Malformed findings or string booleans ("false") return INPUT_ERROR (exit 3).
  * Hard blocking (`FAIL_FIX_REQUIRED`) comes ONLY from local trusted deterministic
    checkers (invariants) or verified arbitration. Model self-reported P0/P1 labels
    never directly create hard blocks; they route to `needs_internal_arbitration`.
  * Normal engineering mock tests are NOT filtered as noise; only findings whose
    trigger depends on unrealistic tampering (`depends_on_unrealistic_tamper=true`)
    are filtered.
- A2 (Profile completeness, snapshot hash binding, persistent review session, 3-state arbitration):
  * Supports `--profile web_commander|generic_py|quant_strategy`. Zero-coverage or
    missing required checks return `INCOMPLETE` (exit 4), never `PASS`.
  * Computes deterministic `target_snapshot_hash` over checked files.
  * Optional `--session-file` persists `repair_round` (cap 2), `arbitration_round`
    (cap 1), and 3-state arbitration outcomes (`CONFIRMED` / `REFUTED` / `UNRESOLVED`),
    returning `HOLD_UNRESOLVED` (exit 5) when unresolved instead of implicit PASS.
- A3 (Strict waiver governance):
  * Waivers require non-empty `rule_id`, `scope`, and `reason`; matches strictly
    by `rule_id` + normalized relative path `scope` (never by scanner self-id).
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
import posixpath
from pathlib import Path
import re
import subprocess
import sys
import time

from commander_cli import atomic_write_json, canonical_hash

ROOT_DIR = Path(__file__).resolve().parent
DEFAULT_WAIVERS = ROOT_DIR / 'waivers.json'
VALID_SEVERITIES = frozenset({'P0', 'P1', 'P2'})
VALID_PROFILES = frozenset({'web_commander', 'generic_py', 'quant_strategy'})
VALID_ARBITRATION = frozenset({'CONFIRMED', 'REFUTED', 'UNRESOLVED'})
MAX_REPAIR_ROUNDS = 2
MAX_ARBITRATION_ROUNDS = 1


class GateInputError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def emit_json(payload: dict, exit_code: int) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    sys.exit(exit_code)


def emit_error(code: str, message: str, exit_code: int = 3) -> None:
    emit_json({
        'verdict': 'INPUT_ERROR',
        'error': {'code': code, 'message': message},
    }, exit_code)


def run_cmd(cmd: list[str], cwd: Path, timeout: int = 20) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=timeout,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
    except subprocess.TimeoutExpired:
        return 124, '', f'timeout_after_{timeout}s'
    except OSError as exc:
        return 127, '', str(exc)


def compute_snapshot_hash(target_dir: Path, files: list[Path]) -> str:
    h = hashlib.sha256()
    for p in sorted(set(files), key=lambda x: str(x).lower()):
        try:
            rel = p.resolve().relative_to(target_dir.resolve()).as_posix()
        except ValueError:
            rel = p.name
        h.update(rel.encode('utf-8'))
        h.update(b'\0')
        try:
            h.update(p.read_bytes())
        except OSError:
            h.update(b'<unreadable>')
        h.update(b'\0')
    return h.hexdigest()[:16]


def check_invariants(target_dir: Path, profile: str) -> tuple[list[dict], list[str], str]:
    results: list[dict] = []
    incomplete_reasons: list[str] = []
    hashed_files: list[Path] = []

    # 1. Pure in-memory Python syntax check (zero disk writes)
    py_files = sorted(p for p in target_dir.glob('*.py') if p.is_file())
    hashed_files.extend(py_files)
    if not py_files:
        incomplete_reasons.append('INV-PY-SYNTAX: no .py files found in target directory')
        results.append({'rule_id': 'INV-PY-SYNTAX', 'status': 'INCOMPLETE', 'passed': False, 'checked_files': [], 'detail': 'zero python files covered'})
    else:
        py_errs = []
        for pf in py_files:
            try:
                compile(pf.read_text(encoding='utf-8'), str(pf), 'exec')
            except (OSError, UnicodeDecodeError, SyntaxError, ValueError) as exc:
                py_errs.append(f'{pf.name}: {type(exc).__name__}: {exc}')
        results.append({
            'rule_id': 'INV-PY-SYNTAX',
            'status': 'PASS' if not py_errs else 'FAIL',
            'passed': not py_errs,
            'checked_files': [p.name for p in py_files],
            'detail': '; '.join(py_errs) if py_errs else f'{len(py_files)} python file(s) compiled cleanly in memory',
        })

    # 2. No hardcoded 8001/8003 trading endpoints in Python sources
    if py_files:
        trade_hits = []
        for pf in py_files:
            src = pf.read_text(encoding='utf-8', errors='replace')
            if re.search(r'(?:127\.0\.0\.1|localhost):800[13]\b', src):
                trade_hits.append(pf.name)
        results.append({
            'rule_id': 'INV-NO-TRADE-PORTS',
            'status': 'PASS' if not trade_hits else 'FAIL',
            'passed': not trade_hits,
            'checked_files': [p.name for p in py_files],
            'detail': 'no hardcoded 8001/8003 endpoints' if not trade_hits else f'hardcoded trading port in: {", ".join(trade_hits)}',
        })

    # Profile-specific checks for web_commander
    if profile == 'web_commander':
        ext_dir = target_dir / 'chrome-extension'
        js_files = sorted(ext_dir.glob('*.js')) if ext_dir.is_dir() else []
        hashed_files.extend(js_files)
        if not js_files:
            incomplete_reasons.append('INV-JS-SYNTAX: missing chrome-extension/*.js')
            results.append({'rule_id': 'INV-JS-SYNTAX', 'status': 'INCOMPLETE', 'passed': False, 'checked_files': [], 'detail': 'missing chrome-extension/*.js'})
        else:
            js_errs = []
            for jf in js_files:
                rc, out, err = run_cmd(['node', '--check', str(jf)], target_dir)
                if rc != 0:
                    js_errs.append(f'{jf.name}: {err or out}')
            results.append({
                'rule_id': 'INV-JS-SYNTAX',
                'status': 'PASS' if not js_errs else 'FAIL',
                'passed': not js_errs,
                'checked_files': [p.name for p in js_files],
                'detail': '; '.join(js_errs) if js_errs else f'{len(js_files)} JS file(s) passed node --check',
            })

        manifest = ext_dir / 'manifest.json'
        if not manifest.is_file():
            incomplete_reasons.append('INV-MANIFEST-JSON: missing chrome-extension/manifest.json')
            results.append({'rule_id': 'INV-MANIFEST-JSON', 'status': 'INCOMPLETE', 'passed': False, 'detail': 'manifest.json missing'})
        else:
            hashed_files.append(manifest)
            try:
                m = json.loads(manifest.read_text(encoding='utf-8'))
                ok = isinstance(m, dict) and m.get('manifest_version') == 3 and bool(m.get('name')) and bool(m.get('version'))
                detail = f"MV3 valid v{m.get('version')}" if ok else 'missing required MV3 fields'
            except (OSError, UnicodeDecodeError, ValueError) as exc:
                ok, detail = False, str(exc)
            results.append({'rule_id': 'INV-MANIFEST-JSON', 'status': 'PASS' if ok else 'FAIL', 'passed': ok, 'detail': detail})

        cli_py = target_dir / 'commander_cli.py'
        if not cli_py.is_file():
            incomplete_reasons.append('INV-CLI-ERRORS-JSON: missing commander_cli.py')
            results.append({'rule_id': 'INV-CLI-ERRORS-JSON', 'status': 'INCOMPLETE', 'passed': False, 'detail': 'commander_cli.py missing'})
        else:
            rc1, out1, _ = run_cmd([sys.executable, '-B', '-X', 'utf8', str(cli_py), 'get-task'], target_dir)
            rc2, out2, _ = run_cmd([sys.executable, '-B', '-X', 'utf8', str(cli_py), 'exec-check', '--run-dir', str(target_dir)], target_dir)
            try:
                j1 = json.loads(out1)
                j2 = json.loads(out2)
                ok = (
                    rc1 == 2 and isinstance(j1, dict) and j1.get('error', {}).get('code') == 'invalid_arguments'
                    and rc2 == 2 and isinstance(j2, dict) and j2.get('error', {}).get('code') == 'unmanaged_run_dir'
                )
            except ValueError:
                ok = False
            results.append({
                'rule_id': 'INV-CLI-ERRORS-JSON',
                'status': 'PASS' if ok else 'FAIL',
                'passed': ok,
                'detail': 'parsed JSON error envelopes verified' if ok else f'rc1={rc1}, rc2={rc2}',
            })

        content_js = ext_dir / 'content.js'
        if not content_js.is_file():
            incomplete_reasons.append('INV-QUILL-NORM: missing chrome-extension/content.js')
            results.append({'rule_id': 'INV-QUILL-NORM', 'status': 'INCOMPLETE', 'passed': False, 'detail': 'content.js missing'})
        else:
            js_probe = (
                r"const fs=require('fs');"
                r"const src=fs.readFileSync(process.argv[1],'utf8');"
                r"const hasQuillCollapse=src.includes('\\n(?: *\\n)*');"
                r"const hasLeadingBlank=src.includes('^(?:[ \\t]*\\r?\\n)+');"
                r"const hasArmedHref=src.includes('armedHref');"
                r"if(!hasQuillCollapse || !hasLeadingBlank || !hasArmedHref){console.error('MISSING_GUARD');process.exit(1);}"
                r"console.log('QUILL_STRIP_SESSION_OK');"
            )
            rc, out, err = run_cmd(['node', '-e', js_probe, str(content_js)], target_dir)
            results.append({
                'rule_id': 'INV-QUILL-NORM',
                'status': 'PASS' if rc == 0 else 'FAIL',
                'passed': rc == 0,
                'detail': out if rc == 0 else (err or out),
            })

    snap_hash = compute_snapshot_hash(target_dir, hashed_files)
    return results, incomplete_reasons, snap_hash


def load_waivers(path: Path | None) -> list[dict]:
    if path is None:
        return []
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise GateInputError('invalid_waiver_file', f'Cannot parse waiver file {path}: {exc}') from exc
    if not isinstance(raw, list):
        raise GateInputError('invalid_waiver_file', f'Waiver file must be a JSON array: {path}')
    validated: list[dict] = []
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            raise GateInputError('invalid_waiver_file', f'Waiver entry #{idx} must be an object.')
        fields = [item.get(key) for key in ('rule_id', 'scope', 'reason')]
        if any(not isinstance(value, str) or not value.strip() for value in fields):
            raise GateInputError('invalid_waiver_file', f'Waiver entry #{idx} requires non-empty rule_id, scope, and reason (global unscoped waivers are disallowed).')
        rid, scope, reason = (value.strip() for value in fields)
        scope = posixpath.normpath(scope.replace('\\', '/'))
        if scope in ('.', '..') or scope.startswith(('/', '../')) or re.match(r'^[A-Za-z]:', scope):
            raise GateInputError('invalid_waiver_file', f'Waiver entry #{idx} requires a relative POSIX scope.')
        validated.append({'rule_id': rid.upper(), 'scope': scope, 'reason': reason})
    return validated


def find_matching_waiver(waivers: list[dict], rule_id: str, file_and_line: str, target_dir: Path) -> dict | None:
    location = re.sub(r':\d+(?::\d+)?$', '', file_and_line).replace('\\', '/')
    if not location or '\0' in location:
        return None
    path = Path(location)
    if path.drive and not path.is_absolute():
        return None
    try:
        full_path = target_dir / path
        full_path.resolve().relative_to(target_dir)
        relative = Path(os.path.abspath(full_path)).relative_to(target_dir).as_posix()
    except (ValueError, OSError, RuntimeError):
        return None
    for waiver in waivers:
        scope = waiver['scope']
        if waiver['rule_id'] == rule_id and (relative == scope or relative.startswith(scope + '/')):
            return waiver
    return None


def parse_findings_file(findings_path: Path) -> list[dict]:
    if not findings_path.is_file():
        raise GateInputError('missing_findings_file', f'Findings file does not exist: {findings_path}')
    try:
        raw = json.loads(findings_path.read_text(encoding='utf-8'))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise GateInputError('invalid_findings_json', f'Cannot parse findings JSON {findings_path}: {type(exc).__name__}: {exc}') from exc

    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, dict) and isinstance(raw.get('findings'), list):
        items = raw['findings']
    else:
        raise GateInputError('invalid_findings_schema', 'Findings JSON must be a list or an object containing a "findings" list.')

    validated: list[dict] = []
    seen_ids = set()
    for idx, f in enumerate(items, 1):
        if not isinstance(f, dict):
            raise GateInputError('invalid_findings_schema', f'Finding #{idx} must be a JSON object.')
        fid = f.get('id')
        sev = f.get('severity')
        rule_id = f.get('rule_id')
        summary = f.get('summary')
        real_trigger = f.get('real_trigger')
        file_and_line = f.get('file_and_line', '')

        if not isinstance(fid, str) or not fid.strip():
            raise GateInputError('invalid_findings_schema', f'Finding #{idx} missing non-empty string "id".')
        if fid.strip() in seen_ids:
            raise GateInputError('invalid_findings_schema', f'Duplicate finding id: {fid}')
        seen_ids.add(fid.strip())
        if not isinstance(sev, str) or sev.upper() not in VALID_SEVERITIES:
            raise GateInputError('invalid_findings_schema', f'Finding {fid} has invalid severity {sev!r}; expected P0/P1/P2.')
        if not isinstance(rule_id, str) or not rule_id.strip():
            raise GateInputError('invalid_findings_schema', f'Finding {fid} missing non-empty string "rule_id".')
        if not isinstance(summary, str) or not summary.strip():
            raise GateInputError('invalid_findings_schema', f'Finding {fid} missing non-empty string "summary".')
        if not isinstance(real_trigger, str):
            raise GateInputError('invalid_findings_schema', f'Finding {fid} must have string "real_trigger".')
        if not isinstance(file_and_line, str):
            raise GateInputError('invalid_findings_schema', f'Finding {fid} must have string "file_and_line".')

        # Strict boolean check: reject string "false"/"true" so bool("false") bug can never happen
        if 'depends_on_unrealistic_tamper' in f:
            tamper_val = f['depends_on_unrealistic_tamper']
        elif 'uses_mock_or_tamper' in f:
            tamper_val = f['uses_mock_or_tamper']
        else:
            tamper_val = False
        if not isinstance(tamper_val, bool):
            raise GateInputError('invalid_findings_schema', f'Finding {fid} tamper flag must be a JSON boolean, got {type(tamper_val).__name__}.')

        validated.append({
            'id': fid.strip(),
            'severity': sev.upper(),
            'rule_id': rule_id.strip().upper(),
            'file_and_line': file_and_line.strip(),
            'real_trigger': real_trigger.strip(),
            'repro_cmd': str(f.get('repro_cmd') or '').strip(),
            'depends_on_unrealistic_tamper': tamper_val,
            'summary': summary.strip(),
        })
    return validated


def evaluate_findings(findings_path: Path | None, waivers: list[dict], target_dir: Path) -> dict:
    summary = {
        'needs_internal_arbitration': [],
        'waived': [],
        'filtered_noise': [],
        'info_backlog': [],
    }
    if findings_path is None:
        return summary

    items = parse_findings_file(findings_path)
    for f in items:
        matched_waiver = find_matching_waiver(waivers, f['rule_id'], f['file_and_line'], target_dir)
        if matched_waiver:
            summary['waived'].append({
                'id': f['id'],
                'rule_id': f['rule_id'],
                'scope': matched_waiver['scope'],
                'reason': matched_waiver['reason'],
            })
            continue

        if f['severity'] == 'P2':
            summary['info_backlog'].append({'id': f['id'], 'severity': 'P2', 'rule_id': f['rule_id'], 'summary': f['summary']})
            continue

        if f['depends_on_unrealistic_tamper']:
            summary['filtered_noise'].append({
                'id': f['id'],
                'severity': f['severity'],
                'rule_id': f['rule_id'],
                'reason': 'depends_on_unrealistic_tamper',
                'summary': f['summary'],
            })
            continue

        # A1: Model self-reported P0/P1 NEVER directly causes hard block without evidence verification;
        # ALL non-waived, non-tamper P0/P1 findings route to internal arbitration (even if real_trigger is empty,
        # never silently discarded as noise).
        summary['needs_internal_arbitration'].append(f)

    return summary


def load_arbitration(args) -> dict:
    binding = (args.arbitration_issue, args.arbitration_snapshot, args.arbitration_evidence)
    if args.arbitration_outcome or any(value is not None for value in binding):
        if args.arbitration_file or not args.arbitration_outcome or not all(value and value.strip() for value in binding):
            raise GateInputError('invalid_arbitration_binding', 'Single arbitration requires outcome, issue, snapshot and evidence.')
        records = [dict(zip(('issue_id', 'snapshot_hash', 'evidence', 'outcome'), (*binding, args.arbitration_outcome)))]
    elif args.arbitration_file:
        raw = json.loads(Path(args.arbitration_file).read_text(encoding='utf-8'))
        records = raw.get('decisions') if isinstance(raw, dict) else raw
        if not isinstance(records, list):
            raise GateInputError('invalid_arbitration_file', 'Expected a decisions list.')
    else:
        return {}
    decisions = {}
    for record in records:
        fields = ('issue_id', 'snapshot_hash', 'outcome', 'evidence')
        if not isinstance(record, dict) or any(not isinstance(record.get(key), str) for key in fields):
            raise GateInputError('invalid_arbitration_record', 'Decision requires string issue_id, snapshot_hash, outcome and evidence.')
        decision = {key: record[key].strip() for key in fields}
        if not decision['issue_id'] or not decision['snapshot_hash'] or decision['outcome'] not in VALID_ARBITRATION:
            raise GateInputError('invalid_arbitration_record', 'Invalid issue ID, snapshot hash or outcome.')
        if 'action_id' in record:
            if not isinstance(record['action_id'], str) or not record['action_id'].strip():
                raise GateInputError('invalid_arbitration_record', 'action_id must be a non-empty string.')
            decision['action_id'] = record['action_id'].strip()
        key = decision['issue_id'], decision['snapshot_hash']
        if key in decisions and decisions[key] != decision:
            raise GateInputError('conflicting_arbitration', f'Conflicting decisions for {key[0]} at {key[1]}.')
        decisions[key] = decision
    return decisions


def apply_arbitration(findings: dict, decisions: dict, snap_hash: str) -> list[dict]:
    pending = findings['needs_internal_arbitration']
    findings['needs_internal_arbitration'] = []
    for outcome in ('refuted', 'confirmed', 'unresolved'):
        findings[f'arbitrated_{outcome}'] = []
    applied = []
    for finding in pending:
        decision = decisions.get((finding['id'], snap_hash))
        if decision and decision['evidence']:
            findings['arbitrated_' + decision['outcome'].lower()].append({**finding, 'arbitration': decision})
            applied.append(decision)
        else:
            findings['needs_internal_arbitration'].append(finding)
    return applied


@contextmanager
def session_lock(path: Path):
    if os.name != 'nt':
        import fcntl
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)
        return

    import ctypes
    from ctypes import wintypes
    name = 'Local\\web_commander_gate_' + canonical_hash(os.path.normcase(str(path)))
    api = ctypes.WinDLL('kernel32', use_last_error=True)
    api.CreateMutexW.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
    api.CreateMutexW.restype = wintypes.HANDLE
    api.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    api.WaitForSingleObject.restype = wintypes.DWORD
    api.ReleaseMutex.argtypes = api.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = api.CreateMutexW(None, False, name)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if api.WaitForSingleObject(handle, 5000) not in (0, 0x80):
            raise GateInputError('session_busy', f'Could not lock session {path}.')
        try:
            yield
        finally:
            api.ReleaseMutex(handle)
    finally:
        api.CloseHandle(handle)


def update_session(path: Path | None, snap_hash: str, profile: str, verdict: str,
                   repair_ids: list[str], applied: list[dict]) -> tuple[dict | None, bool]:
    if path is None:
        return None, False
    path.parent.mkdir(parents=True, exist_ok=True)
    with session_lock(path):
        sess = (json.loads(path.read_text(encoding='utf-8')) if path.exists() else
                {'created_ts': time.time(), 'repair_rounds': 0, 'arbitration_rounds': 0, 'history': []})
        if not isinstance(sess, dict) or any(type(sess.get(key)) is not int or sess[key] < 0
                                             for key in ('repair_rounds', 'arbitration_rounds')):
            raise GateInputError('invalid_session_file', 'Session requires non-negative integer round counts.')
        if sess.get('profile', profile) != profile:
            raise GateInputError('session_profile_mismatch', 'Session already belongs to another profile.')
        for key, kind, default in (('history', list, []), ('repair_actions', list, []), ('arbitration_actions', dict, {})):
            if not isinstance(sess.setdefault(key, default), kind):
                raise GateInputError('invalid_session_file', f'Invalid session field {key}.')
        repair_key = canonical_hash([snap_hash, verdict, sorted(repair_ids)])
        fallback = 'round:' + canonical_hash([snap_hash, verdict, sorted(d['issue_id'] for d in applied)])
        actions = sess['arbitration_actions']
        groups = {}
        for decision in applied:
            if decision.get('action_id'):
                groups.setdefault('id:' + decision['action_id'], []).append(decision)
        fingerprints = {key: canonical_hash(sorted(records, key=lambda d: d['issue_id']))
                        for key, records in groups.items()}
        if any(key in actions and actions[key] != value for key, value in fingerprints.items()):
            raise GateInputError('arbitration_action_mismatch', 'Arbitration action ID reused with different decisions.')
        all_explicit_replay = all(d.get('action_id') and 'id:' + d['action_id'] in actions for d in applied)
        new_arbitration = bool(applied and fallback not in actions and not all_explicit_replay)
        blocked = (
            (verdict == 'FAIL_FIX_REQUIRED' and sess['repair_rounds'] >= MAX_REPAIR_ROUNDS)
            or (verdict == 'ESCALATE_INTERNAL_ARBITRATION' and sess['arbitration_rounds'] >= MAX_ARBITRATION_ROUNDS)
            or (new_arbitration and sess['arbitration_rounds'] >= MAX_ARBITRATION_ROUNDS)
        )
        if not blocked:
            if verdict == 'FAIL_FIX_REQUIRED' and repair_key not in sess['repair_actions']:
                sess['repair_rounds'] += 1
                sess['repair_actions'].append(repair_key)
            if new_arbitration:
                sess['arbitration_rounds'] += 1
            if applied:
                actions.update(fingerprints)
                actions[fallback] = True
        actual = 'HOLD_UNRESOLVED' if blocked else verdict
        now = time.time()
        sess.update(target_snapshot_hash=snap_hash, profile=profile, last_verdict=actual, updated_ts=now,
                    repair_budget_exhausted=sess['repair_rounds'] >= MAX_REPAIR_ROUNDS,
                    arbitration_budget_exhausted=sess['arbitration_rounds'] >= MAX_ARBITRATION_ROUNDS)
        sess['history'].append({'ts': now, 'snapshot_hash': snap_hash, 'verdict': actual,
                                'requested_verdict': verdict, 'budget_blocked': blocked, 'arbitration': applied})
        atomic_write_json(path, sess)
        return sess, blocked


class GateArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise GateInputError('invalid_arguments', message)


def main() -> None:
    p = GateArgumentParser(description='Deterministic Programmatic Quality Gate Evaluator v4')
    p.add_argument('--target', default=str(ROOT_DIR))
    p.add_argument('--profile', default='web_commander', choices=sorted(VALID_PROFILES))
    p.add_argument('--findings-json', default=None)
    p.add_argument('--waiver-file', default=str(DEFAULT_WAIVERS))
    p.add_argument('--session-file', default=None)
    p.add_argument('--arbitration-outcome', default=None, choices=sorted(VALID_ARBITRATION))
    p.add_argument('--arbitration-file')
    p.add_argument('--arbitration-issue')
    p.add_argument('--arbitration-snapshot')
    p.add_argument('--arbitration-evidence')

    try:
        args = p.parse_args()
        decisions = load_arbitration(args)
        target_dir = Path(args.target).resolve()
        if not target_dir.is_dir():
            raise GateInputError('invalid_target_dir', f'--target must be an existing directory: {target_dir}')

        invariants, incomplete_reasons, snap_hash = check_invariants(target_dir, args.profile)
        failed_invariants = [r for r in invariants if r.get('status') == 'FAIL']
        waivers = load_waivers(Path(args.waiver_file) if args.waiver_file else None)
        findings = evaluate_findings(Path(args.findings_json) if args.findings_json else None, waivers, target_dir)
        applied = apply_arbitration(findings, decisions, snap_hash)

        if incomplete_reasons:
            verdict, exit_code = 'INCOMPLETE', 4
        elif failed_invariants or findings['arbitrated_confirmed']:
            verdict, exit_code = 'FAIL_FIX_REQUIRED', 1
        elif findings['arbitrated_unresolved']:
            verdict, exit_code = 'HOLD_UNRESOLVED', 5
        elif findings['needs_internal_arbitration']:
            verdict, exit_code = 'ESCALATE_INTERNAL_ARBITRATION', 2
        else:
            verdict, exit_code = 'PASS', 0

        repair_ids = [f['id'] for f in findings['arbitrated_confirmed']]
        repair_ids.extend(r['rule_id'] for r in failed_invariants)
        session, budget_blocked = update_session(
            Path(args.session_file).resolve() if args.session_file else None,
            snap_hash,
            args.profile,
            verdict,
            repair_ids, applied,
        )
        if budget_blocked:
            verdict, exit_code = 'HOLD_UNRESOLVED', 5
    except GateInputError as exc:
        emit_error(exc.code, exc.message, exit_code=3)
    except (OSError, ValueError) as exc:
        emit_error('input_unavailable', str(exc))

    emit_json({
        'verdict': verdict,
        'profile': args.profile,
        'budget_blocked': budget_blocked,
        **({'scope_note': '仅覆盖基础工程预检（Python 语法与禁交易端口）。正式 V1 策略账本与 result_tier 需要独立验收。'}
           if args.profile == 'quant_strategy' else {}),
        'target': str(target_dir),
        'target_snapshot_hash': snap_hash,
        'incomplete_reasons': incomplete_reasons,
        'invariants': invariants,
        'failed_invariant_count': len(failed_invariants),
        'findings_summary': {
            'needs_internal_arbitration_count': len(findings['needs_internal_arbitration']),
            **{f'arbitrated_{outcome}_count': len(findings[f'arbitrated_{outcome}'])
               for outcome in ('refuted', 'confirmed', 'unresolved')},
            'waived_count': len(findings['waived']),
            'filtered_noise_count': len(findings['filtered_noise']),
            'info_backlog_count': len(findings['info_backlog']),
        },
        'findings': findings,
        'session': session,
    }, exit_code)


if __name__ == '__main__':
    main()
