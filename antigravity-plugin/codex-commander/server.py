"""Antigravity MCP App server for the Codex Commander side-pane UI."""
from __future__ import annotations

import json
import os
from pathlib import Path
import site
from typing import Any

_VENV_SITE = Path(r"D:\CodexTasks\quant-manual-mcp\.venv-manual-mcp\Lib\site-packages")
if _VENV_SITE.is_dir():
    site.addsitedir(str(_VENV_SITE))

from mcp.server import MCPServer
from mcp.types import ToolAnnotations

PLUGIN_ROOT = Path(__file__).resolve().parent
APP_URI = "ui://codex-commander/app.html"
EFFORTS = ("low", "medium", "high", "xhigh", "max", "ultra")
DEADLINES = (900, 1800, 3600)
CHANNELS = (
    {"id": "auto", "label": "自动路由", "desc": "按任务所在环境自动选 MCP / Win / WSL"},
    {"id": "mcp", "label": "研报沙盒 MCP", "desc": "走 quant-manual-research 隔离查库与沙盒"},
    {"id": "windows_cli", "label": "Windows CLI", "desc": "Windows codex 最高权限（QMT/网关/D盘）"},
    {"id": "wsl_cli", "label": "WSL2 CLI", "desc": "WSL codex 最高权限（Ubuntu/ETF/Linux）"},
)
FALLBACK_MODELS = [
    {"slug": "gpt-6.2-sol", "visibility": "list", "default_effort": "high", "efforts": list(EFFORTS)},
    {"slug": "gpt-6.2-astra", "visibility": "list", "default_effort": "high", "efforts": list(EFFORTS)},
    {"slug": "gpt-6.1-terra", "visibility": "list", "default_effort": "high", "efforts": list(EFFORTS)},
    {"slug": "gpt-6.1-sol", "visibility": "list", "default_effort": "high", "efforts": list(EFFORTS)},
    {"slug": "gpt-6-astra", "visibility": "list", "default_effort": "medium", "efforts": list(EFFORTS)},
    {"slug": "gpt-6-sol", "visibility": "list", "default_effort": "medium", "efforts": list(EFFORTS)},
    {"slug": "gpt-6-luna", "visibility": "list", "default_effort": "medium", "efforts": ["low", "medium", "high", "xhigh", "max"]},
    {"slug": "gpt-5.6-luna", "visibility": "list", "default_effort": "medium", "efforts": ["low", "medium", "high", "xhigh", "max"]},
]


def _data_dir() -> Path:
    raw = os.environ.get("CODEX_COMMANDER_DATA_DIR", "").strip()
    path = Path(raw) if raw and "${" not in raw else (PLUGIN_ROOT / "data")
    path.mkdir(parents=True, exist_ok=True)
    return path


def _models_cache_path() -> Path:
    raw = os.environ.get("CODEX_MODELS_CACHE", "").strip()
    return Path(raw) if raw else (Path.home() / ".codex" / "models_cache.json")


def _app_html_path() -> Path:
    raw = os.environ.get("CODEX_COMMANDER_APP_HTML", "").strip()
    return Path(raw) if raw else (PLUGIN_ROOT / "dist" / "app.html")


def load_models() -> list[dict[str, Any]]:
    cache_path = _models_cache_path()
    if not cache_path.is_file():
        return list(FALLBACK_MODELS)
    try:
        payload = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return list(FALLBACK_MODELS)
    raw_models = payload.get("models", payload) if isinstance(payload, dict) else payload
    if not isinstance(raw_models, list):
        return list(FALLBACK_MODELS)

    parsed: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw_models:
        if not isinstance(item, dict):
            continue
        slug = str(item.get("slug") or item.get("id") or "").strip()
        if not slug or slug in seen:
            continue
        seen.add(slug)
        raw_levels = item.get("supported_reasoning_levels") or []
        efforts: list[str] = []
        for entry in raw_levels:
            eff = entry.get("effort") if isinstance(entry, dict) else entry
            if isinstance(eff, str) and eff in EFFORTS and eff not in efforts:
                efforts.append(eff)
        if not efforts:
            efforts = list(EFFORTS)
        default_eff = str(item.get("default_reasoning_level") or "high")
        if default_eff not in efforts:
            default_eff = efforts[0]
        parsed.append(
            {
                "slug": slug,
                "visibility": str(item.get("visibility") or "list"),
                "default_effort": default_eff,
                "efforts": efforts,
            }
        )
    return parsed or list(FALLBACK_MODELS)


def load_prefs() -> dict[str, Any]:
    prefs_path = _data_dir() / "prefs.json"
    defaults = {
        "model": "gpt-6.2-sol",
        "reasoning_effort": "high",
        "channel": "auto",
        "deadline": 3600,
        "show_hidden_models": False,
        "show_panel_send": False,
        "strict_gate": True,
    }
    if not prefs_path.is_file():
        return defaults
    try:
        loaded = json.loads(prefs_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return defaults
    if not isinstance(loaded, dict):
        return defaults
    result = dict(defaults)
    if isinstance(loaded.get("model"), str) and loaded["model"].strip():
        result["model"] = loaded["model"].strip()
    if loaded.get("reasoning_effort") in EFFORTS:
        result["reasoning_effort"] = loaded["reasoning_effort"]
    if loaded.get("channel") in {c["id"] for c in CHANNELS}:
        result["channel"] = loaded["channel"]
    if isinstance(loaded.get("show_hidden_models"), bool):
        result["show_hidden_models"] = loaded["show_hidden_models"]
    if isinstance(loaded.get("show_panel_send"), bool):
        result["show_panel_send"] = loaded["show_panel_send"]
    if isinstance(loaded.get("strict_gate"), bool):
        result["strict_gate"] = loaded["strict_gate"]
    if isinstance(loaded.get("deadline"), int) and loaded["deadline"] in DEADLINES:
        result["deadline"] = loaded["deadline"]
    return result


def save_prefs(
    model: str | None = None,
    reasoning_effort: str | None = None,
    channel: str | None = None,
    show_hidden_models: bool | None = None,
    show_panel_send: bool | None = None,
    strict_gate: bool | None = None,
    deadline: int | None = None,
) -> dict[str, Any]:
    current = load_prefs()
    if isinstance(model, str) and model.strip():
        current["model"] = model.strip()
    if isinstance(reasoning_effort, str) and reasoning_effort.strip() in EFFORTS:
        current["reasoning_effort"] = reasoning_effort.strip()
    if isinstance(channel, str) and channel.strip() in {c["id"] for c in CHANNELS}:
        current["channel"] = channel.strip()
    if isinstance(show_hidden_models, bool):
        current["show_hidden_models"] = show_hidden_models
    if isinstance(show_panel_send, bool):
        current["show_panel_send"] = show_panel_send
    if isinstance(strict_gate, bool):
        current["strict_gate"] = strict_gate
    if isinstance(deadline, int) and deadline in DEADLINES:
        current["deadline"] = deadline
    prefs_path = _data_dir() / "prefs.json"
    prefs_path.write_text(json.dumps(current, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return current


def build_state() -> dict[str, Any]:
    return {
        "models": load_models(),
        "efforts": list(EFFORTS),
        "channels": list(CHANNELS),
        "prefs": load_prefs(),
    }


def build_server() -> MCPServer:
    mcp = MCPServer("Codex 指挥台", version="1.0.0")
    readonly = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True)

    pane_meta = {
        "ui": {"resourceUri": APP_URI},
        "com.google.antigravity/ui": {
            "entrypoints": [
                {"type": "aux_pane", "title": "Codex 指挥台"},
                {"type": "global", "title": "Codex 指挥台"},
            ]
        },
    }
    app_only_meta = {"ui": {"visibility": ["app"]}}

    @mcp.tool(name="open_codex_commander", title="Codex 指挥台", annotations=readonly, meta=pane_meta)
    def open_codex_commander() -> dict[str, Any]:
        """在侧边栏打开 Codex 指挥台，提供模型/推理强度选择与一键发单/挂载开关。"""
        return build_state()

    @mcp.tool(name="get_commander_state", annotations=readonly, meta=app_only_meta)
    def get_commander_state() -> dict[str, Any]:
        """供前端面板读取最新模型列表与偏好设置。"""
        return build_state()

    @mcp.tool(name="save_commander_prefs", meta=app_only_meta)
    def save_commander_prefs(
        model: str | None = None,
        reasoning_effort: str | None = None,
        channel: str | None = None,
        show_hidden_models: bool | None = None,
        show_panel_send: bool | None = None,
        strict_gate: bool | None = None,
        deadline: int | None = None,
    ) -> dict[str, Any]:
        """持久化用户选择的 Codex 模型、推理级别、执行通道、超时上限与门禁开关。"""
        return {"prefs": save_prefs(model, reasoning_effort, channel, show_hidden_models, show_panel_send, strict_gate, deadline)}

    @mcp.tool(name="open_audit_viewer", meta=app_only_meta)
    def open_audit_viewer() -> dict[str, Any]:
        """确保本机透明审计服务运行并用系统默认浏览器打开 http://127.0.0.1:18765。"""
        import subprocess
        import webbrowser

        url = "http://127.0.0.1:18765/desktop"
        cli_py = Path(r"D:\CodexTasks\quant-manual-mcp\.venv-manual-mcp\Scripts\python.exe")
        viewer_script = Path(r"D:\CodexTasks\web-codex-commander\runs_viewer.py")
        if cli_py.is_file() and viewer_script.is_file():
            try:
                subprocess.run(
                    [str(cli_py), "-B", "-X", "utf8", str(viewer_script), "--ensure-running"],
                    timeout=6,
                    check=False,
                    capture_output=True,
                )
            except Exception:
                pass
        opened = webbrowser.open(url)
        return {"ok": True, "opened": bool(opened), "url": url}

    @mcp.resource(
        APP_URI,
        name="Codex 指挥台面板",
        mime_type="text/html;profile=mcp-app",
        meta={"ui": {"prefersBorder": False}},
    )
    def app_html() -> str:
        html_path = _app_html_path()
        if not html_path.is_file():
            return "<!doctype html><html><body><p>Codex 指挥台前端尚未构建。</p></body></html>"
        return html_path.read_text(encoding="utf-8")

    return mcp


def main() -> None:
    build_server().run(transport="stdio")


if __name__ == "__main__":
    main()
