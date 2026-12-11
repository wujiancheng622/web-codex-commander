import esbuild from 'esbuild';
import fs from 'node:fs';
import path from 'node:path';

const outHtml = process.argv[2] || path.resolve('dist/app.html');
const result = await esbuild.build({
  entryPoints: ['app.ts'],
  bundle: true,
  minify: true,
  charset: 'utf8',
  format: 'iife',
  platform: 'browser',
  target: 'es2022',
  write: false,
});

const jsCode = result.outputFiles[0].text;
const html = `<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Codex 指挥台</title>
  <style>
    :root {
      color-scheme: light dark;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      padding: 12px;
      background: var(--color-background-primary, #0f172a);
      color: var(--color-text-primary, #e2e8f0);
      font-family: var(--font-sans, system-ui, -apple-system, "Segoe UI", sans-serif);
      font-size: 13px;
      line-height: 1.45;
    }
    .shell { display: flex; flex-direction: column; gap: 10px; max-width: 100%; }
    .hdr { display: flex; flex-direction: column; gap: 6px; }
    .title-row { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
    .title { font-size: 15px; font-weight: 700; }
    .badge {
      font-size: 11px; padding: 2px 8px; border-radius: 999px;
      border: 1px solid var(--color-border-primary, #334155);
    }
    .badge-ok { background: var(--color-background-success, rgba(16,185,129,0.16)); color: var(--color-text-success, #34d399); }
    .badge-warn { background: var(--color-background-warning, rgba(245,158,11,0.16)); color: var(--color-text-warning, #fbbf24); }
    .route-banner {
      padding: 8px 10px; border-radius: 8px; font-size: 12px;
      border: 1px solid var(--color-border-primary, #334155);
    }
    .route-gemini { background: var(--color-background-secondary, #1e293b); }
    .route-codex {
      background: var(--color-background-info, rgba(56,189,248,0.16));
      border-color: var(--color-border-info, #38bdf8);
      color: var(--color-text-primary, #f8fafc);
    }
    .notice {
      padding: 8px 10px; border-radius: 8px; font-size: 12px;
      background: var(--color-background-warning, rgba(245,158,11,0.14));
      border: 1px solid var(--color-border-warning, #f59e0b);
    }
    .card {
      background: var(--color-background-secondary, #1e293b);
      border: 1px solid var(--color-border-primary, #334155);
      border-radius: 10px;
      padding: 10px;
      display: flex;
      flex-direction: column;
      gap: 8px;
    }
    .sec-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
    .sec-title { font-weight: 600; font-size: 12.5px; }
    .chk { display: inline-flex; align-items: center; gap: 4px; font-size: 11.5px; color: var(--color-text-secondary, #94a3b8); cursor: pointer; }
    .field { display: flex; flex-direction: column; gap: 5px; }
    .lbl { font-size: 11.5px; color: var(--color-text-secondary, #94a3b8); }
    .select, .textarea {
      width: 100%;
      background: var(--color-background-primary, #0f172a);
      color: var(--color-text-primary, #e2e8f0);
      border: 1px solid var(--color-border-primary, #334155);
      border-radius: 6px;
      padding: 6px 8px;
      font: inherit;
    }
    .textarea { resize: vertical; min-height: 78px; }
    .select:focus, .textarea:focus { outline: 2px solid var(--color-ring-primary, #38bdf8); outline-offset: 1px; }
    .pills { display: flex; flex-wrap: wrap; gap: 5px; }
    .pill {
      padding: 4px 8px; border-radius: 6px; font-size: 11.5px; cursor: pointer;
      background: var(--color-background-primary, #0f172a);
      color: var(--color-text-primary, #e2e8f0);
      border: 1px solid var(--color-border-primary, #334155);
    }
    .pill.active {
      background: var(--color-background-info, rgba(56,189,248,0.22));
      border-color: var(--color-border-info, #38bdf8);
      font-weight: 600;
    }
    .pill:disabled { opacity: 0.38; cursor: not-allowed; }
    .hint { margin: 0; font-size: 11.5px; color: var(--color-text-secondary, #94a3b8); }
    .btn-row { display: flex; gap: 8px; flex-wrap: wrap; }
    .btn {
      padding: 7px 12px; border-radius: 7px; font: inherit; font-weight: 600;
      cursor: pointer; border: 1px solid var(--color-border-primary, #334155);
    }
    .btn:disabled { opacity: 0.45; cursor: not-allowed; }
    .btn-primary {
      flex: 1 1 auto;
      background: #0284c7;
      border-color: #38bdf8;
      color: #ffffff;
    }
    .btn-secondary {
      width: 100%;
      background: var(--color-background-primary, #0f172a);
      color: var(--color-text-primary, #e2e8f0);
    }
    .btn-active {
      width: 100%;
      background: var(--color-background-info, rgba(56,189,248,0.24));
      border-color: var(--color-border-info, #38bdf8);
      color: var(--color-text-primary, #f8fafc);
    }
    .btn-ghost {
      background: transparent;
      color: var(--color-text-secondary, #94a3b8);
    }
    .toast {
      padding: 7px 10px; border-radius: 7px; font-size: 12px;
      border: 1px solid var(--color-border-primary, #334155);
    }
    .toast-ok { background: var(--color-background-success, rgba(16,185,129,0.16)); border-color: var(--color-border-success, #10b981); }
    .toast-err { background: var(--color-background-danger, rgba(239,68,68,0.16)); border-color: var(--color-border-danger, #ef4444); }
    .toast-info { background: var(--color-background-secondary, #1e293b); }
  </style>
</head>
<body>
  <div id="app">正在加载 Codex 指挥台...</div>
  <script>${jsCode.replace(/<\/script/gi, '<\\/script')}</script>
</body>
</html>
`;

fs.mkdirSync(path.dirname(outHtml), { recursive: true });
fs.writeFileSync(outHtml, html, 'utf-8');
console.log('BUILT_HTML:', outHtml, 'bytes=', Buffer.byteLength(html, 'utf-8'));
