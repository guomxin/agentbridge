"""Shared dual-theme styles for AgentBridge trusted card interaction pages.

Matches the Ceramic Daylight (light) and Obsidian Telemetry (dark) visual system
used across Workspace, Admin Console, Original Viewer, and MCP App while keeping
strict self-contained inline CSS compatible with per-response CSP nonces and
Telegram WebApp runtime theme overrides (no external assets, no localStorage).
"""
from __future__ import annotations

AUTH_THEME_TOKENS_CSS = """
    :root {
      color-scheme: light dark;
      --sans: Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif;
      --mono: ui-monospace, "SFMono-Regular", Menlo, Consolas, monospace;

      /* Ceramic Daylight (light default) */
      --paper: #f3f6fb;
      --surface: #ffffff;
      --card-bg: linear-gradient(180deg, #ffffff, #f8fbff);
      --body-bg:
        radial-gradient(ellipse 74% 40% at 56% -12%, rgb(37 99 235 / 10%), transparent 68%),
        radial-gradient(ellipse 46% 30% at 92% 4%, rgb(6 182 212 / 7%), transparent 65%),
        var(--paper);
      --ink: #0f1b2d;
      --ink-strong: #091322;
      --muted: #586a84;
      --line: rgb(15 23 42 / 12%);
      --line-strong: rgb(15 23 42 / 20%);
      --teal: #2563eb;
      --teal-dark: #1d4ed8;
      --cyan: #0891b2;
      --cyan-soft: rgb(8 145 178 / 12%);
      --green: #047857;
      --green-soft: rgb(16 185 129 / 12%);
      --green-border: rgb(5 150 105 / 28%);
      --amber: #b45309;
      --red: #be123c;
      --button-ink: #ffffff;
      --button-hover: #1d4ed8;
      --primary-btn-bg: linear-gradient(135deg, #3b82f6, #2563eb 72%, #1d4ed8);
      --primary-btn-hover-bg: linear-gradient(135deg, #4f91fc, #2c6af0 72%, #2154e0);
      --primary-btn-border: rgb(37 99 235 / 80%);
      --primary-btn-shadow: inset 0 1px 0 rgb(255 255 255 / 26%), 0 6px 18px -6px rgb(37 99 235 / 58%);
      --primary-btn-hover-shadow: inset 0 1px 0 rgb(255 255 255 / 32%), 0 8px 22px -6px rgb(37 99 235 / 72%);
      --field-bg: #ffffff;
      --field-ink: #0f1b2d;
      --field-label: #33455f;
      --field-border: #bfd0e6;
      --subtle-bg: #f4f7fc;
      --subtle-ink: #0f1b2d;
      --subtle-muted: #586a84;
      --table-bg: #eef3fa;
      --selected-bg: #e8f0fe;
      --selected-ink: #1d4ed8;
      --selected-border: #2563eb;
      --warning-bg: #fff8eb;
      --warning-ink: #854d0e;
      --warning-border: rgb(217 119 6 / 36%);
      --error-bg: #fff1f2;
      --error-ink: #9f1239;
      --error-border: rgb(225 29 72 / 32%);
      --disabled-bg: #e7eef7;
      --disabled-ink: #586a84;
      --secondary-bg: #ffffff;
      --secondary-ink: #0f1b2d;
      --focus-ring: #0891b2;
      --card-shadow:
        inset 0 1px 0 #ffffff,
        0 2px 6px rgb(15 23 42 / 6%),
        0 18px 42px -18px rgb(15 23 42 / 18%);
      --scrollbar-thumb: #bccadd;
      --scrollbar-track: transparent;
      accent-color: var(--teal);
      scrollbar-color: var(--scrollbar-thumb) var(--scrollbar-track);
    }

    @media (prefers-color-scheme: dark) {
      :root {
        /* Obsidian Telemetry (dark) */
        --paper: #060a12;
        --surface: #0d1628;
        --card-bg: linear-gradient(180deg, rgb(20 33 58 / 96%), rgb(10 17 31 / 98%));
        --body-bg:
          radial-gradient(ellipse 75% 44% at 56% -12%, rgb(37 99 235 / 17%), transparent 68%),
          radial-gradient(ellipse 46% 32% at 92% 4%, rgb(56 232 225 / 7%), transparent 65%),
          var(--paper);
        --ink: #f1f5f9;
        --ink-strong: #ffffff;
        --muted: #8fa3c2;
        --line: rgb(148 163 184 / 18%);
        --line-strong: rgb(148 163 184 / 30%);
        --teal: #3b82f6;
        --teal-dark: #60a5fa;
        --cyan: #38e8e1;
        --cyan-soft: rgb(56 232 225 / 14%);
        --green: #6ee7b7;
        --green-soft: rgb(16 185 129 / 15%);
        --green-border: rgb(52 211 153 / 32%);
        --amber: #fbbf24;
        --red: #fda4af;
        --button-ink: #ffffff;
        --button-hover: #2563eb;
        --field-bg: #080f1d;
        --field-ink: #f1f5f9;
        --field-label: #cbd5e1;
        --field-border: #2c4060;
        --subtle-bg: #0a1222;
        --subtle-ink: #f1f5f9;
        --subtle-muted: #93a8c7;
        --table-bg: #101c33;
        --selected-bg: #152b52;
        --selected-ink: #93c5fd;
        --selected-border: #60a5fa;
        --warning-bg: #291e0c;
        --warning-ink: #fde68a;
        --warning-border: rgb(251 191 36 / 34%);
        --error-bg: #2c121b;
        --error-ink: #fecdd3;
        --error-border: rgb(251 113 133 / 36%);
        --disabled-bg: #162238;
        --disabled-ink: #8fa3c2;
        --secondary-bg: #132038;
        --secondary-ink: #f1f5f9;
        --focus-ring: #38e8e1;
        --card-shadow:
          inset 0 1px 0 rgb(255 255 255 / 9%),
          0 4px 12px rgb(0 0 0 / 45%),
          0 22px 48px -18px rgb(0 0 0 / 82%);
        --scrollbar-thumb: #2b3c58;
      }
    }

    html[data-agent-host="telegram"] {
      --body-bg: var(--paper);
      --card-bg: var(--surface);
      --primary-btn-bg: var(--teal);
      --primary-btn-hover-bg: var(--button-hover);
      --primary-btn-border: transparent;
      --primary-btn-shadow: none;
      --primary-btn-hover-shadow: none;
    }
"""

AUTH_BASE_CHROME_CSS = """
    * { box-sizing: border-box; }
    html, body { min-height: 100%; }
    body {
      margin: 0;
      background: var(--body-bg);
      color: var(--ink);
      font-family: var(--sans);
      font-synthesis: none;
      letter-spacing: 0;
      -webkit-font-smoothing: antialiased;
    }
    .shell, .auth-shell {
      min-height: 100vh;
      min-height: 100dvh;
      display: flex;
      flex-direction: column;
      align-items: center;
      align-items: safe center;
      justify-content: center;
      justify-content: safe center;
      gap: 14px;
      padding: 32px 18px;
    }
    .card, .auth-card {
      position: relative;
      flex: 0 0 auto;
      max-width: 100%;
      background: var(--card-bg);
      border: 1px solid var(--line);
      border-radius: 16px;
      box-shadow: var(--card-shadow);
      padding: 28px 30px;
      overflow: clip;
    }
    .card::before, .auth-card::before {
      content: "";
      position: absolute;
      inset: 0 0 auto 0;
      height: 2px;
      background: linear-gradient(90deg, var(--cyan), var(--teal) 65%, transparent);
      pointer-events: none;
    }
    .card-header {
      display: flex;
      align-items: center;
      gap: 14px;
      margin-bottom: 22px;
    }
    .brand-mark {
      position: relative;
      width: 42px;
      height: 42px;
      flex: 0 0 auto;
      border-radius: 11px;
      background: linear-gradient(145deg, #60a5fa, #2563eb 62%, #1d4ed8);
      box-shadow:
        inset 0 1px 1px rgb(255 255 255 / 45%),
        0 0 0 1px rgb(96 165 250 / 45%),
        0 6px 18px -6px rgb(37 99 235 / 55%);
    }
    .brand-mark span { display: none; }
    .brand-mark::before, .brand-mark::after {
      content: "";
      position: absolute;
      inset: 16%;
    }
    .brand-mark::before {
      background: #ffffff;
      clip-path: polygon(0 82%, 35% 18%, 60% 18%, 25% 82%);
    }
    .brand-mark::after {
      background: #67e8f9;
      clip-path: polygon(48% 39%, 70% 39%, 100% 82%, 72% 82%);
      filter: drop-shadow(0 0 4px rgb(56 232 225 / 55%));
    }
    .eyebrow {
      display: flex;
      align-items: center;
      gap: 7px;
      margin: 0 0 5px;
      color: var(--cyan);
      font: 650 11px/1.3 var(--mono);
      letter-spacing: 0.12em;
      text-transform: uppercase;
      overflow-wrap: anywhere;
    }
    .eyebrow::before {
      content: "";
      width: 12px;
      height: 2px;
      border-radius: 2px;
      background: var(--cyan);
      box-shadow: 0 0 8px var(--cyan-soft);
      flex: none;
    }
    h1 {
      margin: 0;
      color: var(--ink-strong);
      font-size: 22px;
      line-height: 1.3;
      font-weight: 700;
      letter-spacing: -0.02em;
      overflow-wrap: anywhere;
    }
    .card.status-card { width: min(100%, 520px); }
    .status-card { text-align: center; padding-block: 42px; }
    .status-card .eyebrow { justify-content: center; }
    .status-mark {
      position: relative;
      width: 48px;
      height: 48px;
      margin: 0 auto 18px;
      border-radius: 14px;
      border: 1px solid var(--green-border);
      background: var(--green-soft);
      color: var(--green);
      display: grid;
      place-items: center;
    }
    .status-mark::before {
      content: "";
      width: 16px;
      height: 16px;
      border: 3px solid currentColor;
      border-radius: 50%;
      box-shadow: 0 0 10px currentColor;
    }
    .status-card.error .status-mark {
      border-color: var(--error-border);
      background: var(--error-bg);
      color: var(--red);
    }
    .status-card.error .status-mark::before {
      border-radius: 4px;
      transform: rotate(45deg);
      box-shadow: none;
    }
    .status-card.processing .status-mark {
      border-color: var(--warning-border);
      background: var(--warning-bg);
      color: var(--amber);
    }
    .status-card.neutral .status-mark {
      border-color: var(--line-strong);
      background: var(--subtle-bg);
      color: var(--muted);
    }
    .status-card.neutral .status-mark::before { box-shadow: none; }
    .status-copy {
      margin: 14px auto 0;
      max-width: 380px;
      color: var(--muted);
      line-height: 1.7;
      font-size: 14px;
    }
    .status-copy:empty { display: none; }
    #agentbridge-back {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      min-height: 40px;
      margin-top: 18px;
      padding: 8px 18px;
      border-radius: 10px;
      border: 1px solid var(--line-strong);
      background: var(--secondary-bg);
      color: var(--secondary-ink);
      font-size: 13px;
      font-weight: 600;
      text-decoration: none;
      transition: background-color .16s ease-out, border-color .16s ease-out, color .16s ease-out;
    }
    .shell > #agentbridge-back, .auth-shell > #agentbridge-back { margin-top: 0; }
    #agentbridge-back:hover {
      background: var(--selected-bg);
      border-color: var(--selected-border);
      color: var(--selected-ink);
    }
    #agentbridge-back:focus-visible {
      outline: 2px solid var(--focus-ring);
      outline-offset: 2px;
    }
    footer {
      margin-top: 20px;
      color: var(--muted);
      font-size: 12px;
      line-height: 1.55;
      text-align: center;
    }
    @media (prefers-reduced-motion: no-preference) {
      .status-card.processing .status-mark::before {
        animation: auth-status-pulse 1.6s ease-in-out infinite;
      }
    }
    @keyframes auth-status-pulse {
      0%, 100% { opacity: 1; }
      50% { opacity: 0.35; }
    }
    @media (prefers-reduced-motion: reduce) {
      *, *::before, *::after {
        transition-duration: 0.01ms !important;
        animation: none !important;
      }
    }
    @media (forced-colors: active) {
      .card, .auth-card, button, input, select, textarea, .notice, .form-error, #agentbridge-back {
        border: 1px solid CanvasText;
      }
    }
"""
