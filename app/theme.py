"""Visual theme: static CSS and tiny HTML helpers.

Safety rule: the CSS is a static string. HTML helpers only accept whitelisted
kinds and html-escape every text argument, so document, LLM or user text is
never interpreted as HTML.
"""

from __future__ import annotations

from html import escape

import streamlit as st

GREEN = "#0F362A"
DEEP = "#0F2821"
CREAM = "#F5F2EB"
SOFT = "#5B7F6E"
AMBER = "#B7791F"
ERROR = "#A33A2B"

CSS = """
<style>
@import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600&family=Newsreader:opsz,wght@6..72,400;6..72,500;6..72,600&display=swap');

:root {
  --cp-green: #0F362A; --cp-deep: #0F2821; --cp-cream: #F5F2EB; --cp-soft: #5B7F6E;
  --cp-amber: #B7791F; --cp-error: #A33A2B; --cp-hair: rgba(15,54,42,.15);
  --cp-serif: 'Newsreader', 'Playfair Display', Georgia, 'Times New Roman', serif;
  --cp-sans: 'Inter', -apple-system, 'Segoe UI', Roboto, sans-serif;
}
html, body, [data-testid="stAppViewContainer"], [data-testid="stMarkdownContainer"] {
  font-family: var(--cp-sans);
}
[data-testid="stAppViewContainer"] { background: var(--cp-cream); }
[data-testid="stHeader"] { background: transparent; }
.block-container { padding-top: 2.2rem; max-width: 1180px; }

h1, h2, h3, [data-testid="stHeading"] h1, [data-testid="stHeading"] h2, [data-testid="stHeading"] h3 {
  font-family: var(--cp-serif) !important; color: var(--cp-green); font-weight: 500; letter-spacing: -0.01em;
}
.cp-wordmark { font-family: var(--cp-serif); font-size: 2.4rem; font-weight: 500; color: var(--cp-green);
  letter-spacing: -0.02em; line-height: 1.1; margin: 0; }
.cp-tagline { color: var(--cp-soft); font-size: .95rem; margin: .25rem 0 1.4rem 0; }
.cp-eyebrow { font-variant: all-small-caps; letter-spacing: .14em; font-size: .85rem; font-weight: 600;
  color: var(--cp-soft); margin: 1.6rem 0 -.35rem 0; }

/* Metric cards */
[data-testid="stMetric"] { background: #fff; border: 1px solid var(--cp-hair); border-radius: 8px; padding: 14px 16px; }
[data-testid="stMetricLabel"] p { font-variant: all-small-caps; letter-spacing: .1em; color: var(--cp-soft); font-size: .85rem; }
[data-testid="stMetricValue"] { font-family: var(--cp-serif); color: var(--cp-green); font-variant-numeric: tabular-nums lining-nums; }

/* Bordered containers and tables */
[data-testid="stVerticalBlockBorderWrapper"] { background: #fff; border-color: var(--cp-hair) !important; border-radius: 8px; }
[data-testid="stDataFrame"] { border: 1px solid var(--cp-hair); border-radius: 6px; font-variant-numeric: tabular-nums; }
blockquote { border-left: 2px solid var(--cp-soft); color: #274238; background: rgba(15,54,42,.04); padding: .4rem .8rem; }
hr { border-color: var(--cp-hair); }

/* Buttons */
.stButton > button, .stDownloadButton > button { border-radius: 6px; font-weight: 500; font-family: var(--cp-sans); }
.stButton > button[kind="primary"] { background: var(--cp-green); color: var(--cp-cream); border: 1px solid var(--cp-green); }
.stButton > button[kind="primary"]:hover { background: var(--cp-deep); border-color: var(--cp-deep); }
.stButton > button[kind="secondary"] { background: transparent; color: var(--cp-green); border: 1px solid var(--cp-green); }
.stButton > button:disabled { opacity: .45; }

/* Sidebar */
[data-testid="stSidebar"] { background: var(--cp-deep); border-right: 1px solid rgba(245,242,235,.12); }
[data-testid="stSidebar"] * { color: var(--cp-cream); }
[data-testid="stSidebar"] .cp-eyebrow { color: #9DB8AA; margin-top: 1.2rem; }
[data-testid="stSidebar"] .stButton > button[kind="secondary"] { color: var(--cp-cream); border-color: rgba(245,242,235,.5); }
[data-testid="stSidebar"] .stButton > button[kind="secondary"]:hover { border-color: var(--cp-cream); background: rgba(245,242,235,.08); }
[data-testid="stSidebar"] input, [data-testid="stSidebar"] [data-baseweb="select"] > div {
  background: #162A22 !important; border-color: rgba(245,242,235,.25) !important; }
[data-testid="stSidebar"] [data-testid="stCaptionContainer"] { color: #9DB8AA; }
.cp-side-note { font-size: .8rem; line-height: 1.45; color: #9DB8AA; margin: .4rem 0 .8rem 0; }

/* Pills and banners */
.cp-pill { display: inline-block; font-size: .72rem; font-weight: 600; letter-spacing: .04em; padding: 2px 9px;
  border-radius: 999px; border: 1px solid; vertical-align: middle; white-space: nowrap; }
.cp-pill-verified { color: #0F362A; background: rgba(15,54,42,.08); border-color: rgba(15,54,42,.35); }
.cp-pill-corroborated { color: #3F5F52; background: rgba(91,127,110,.15); border-color: rgba(91,127,110,.5); }
.cp-pill-unverified { color: #A33A2B; background: rgba(163,58,43,.07); border-color: rgba(163,58,43,.45); }
.cp-pill-live { color: #F5F2EB; background: #0F362A; border-color: #0F362A; }
.cp-pill-replay { color: #0F362A; background: transparent; border-color: #0F362A; }
.cp-pill-ok { color: #0F362A; background: rgba(15,54,42,.08); border-color: rgba(15,54,42,.35); }
.cp-pill-warn { color: #B7791F; background: rgba(183,121,31,.08); border-color: rgba(183,121,31,.5); }
.cp-pill-bad { color: #A33A2B; background: rgba(163,58,43,.07); border-color: rgba(163,58,43,.45); }
.cp-pill-neutral { color: #54665f; background: rgba(84,102,95,.07); border-color: rgba(84,102,95,.35); }
.cp-pill-stub { color: #B7791F; background: rgba(183,121,31,.08); border-color: rgba(183,121,31,.5); }
[data-testid="stSidebar"] .cp-pill-live { background: #F5F2EB; color: #0F2821; border-color: #F5F2EB; }
[data-testid="stSidebar"] .cp-pill-replay { color: #F5F2EB; border-color: rgba(245,242,235,.6); }

.cp-banner { border: 1px solid var(--cp-hair); border-left: 4px solid var(--cp-green); background: #fff;
  border-radius: 6px; padding: .7rem 1rem; margin: 0 0 1rem 0; font-size: .92rem; color: var(--cp-deep); }
.cp-banner b { font-family: var(--cp-serif); font-size: 1.05rem; letter-spacing: .02em; margin-right: .4rem; }
.cp-banner-llm { border-left-color: var(--cp-green); background: rgba(15,54,42,.06); }
.cp-banner-replay { border-left-color: var(--cp-soft); }
.cp-banner-stub { border-left-color: var(--cp-amber); background: rgba(183,121,31,.07); }
.cp-banner-fallback { border-left-color: var(--cp-error); background: rgba(163,58,43,.06); }

/* Decision passport: recorded events (solid) vs generated text (dashed, amber) */
[class*="st-key-recorded_"] { border-left: 4px solid var(--cp-green) !important; }
[class*="st-key-generated_"] { border: 1px dashed var(--cp-amber) !important; background: rgba(183,121,31,.06) !important; }
</style>
"""

_PILL_KINDS = {"verified", "corroborated", "unverified", "live", "replay", "stub", "ok", "warn", "bad", "neutral"}
_BANNER_KINDS = {"llm", "replay", "stub", "fallback"}


def inject() -> None:
    """Inject the static theme CSS (call once per script run)."""
    st.markdown(CSS, unsafe_allow_html=True)


def pill(kind: str, label: str) -> str:
    """HTML for a small pill. ``kind`` is whitelisted; ``label`` is escaped."""
    kind = kind if kind in _PILL_KINDS else "replay"
    return f'<span class="cp-pill cp-pill-{kind}">{escape(label)}</span>'


def banner_html(kind: str, title: str, text: str) -> str:
    kind = kind if kind in _BANNER_KINDS else "replay"
    return f'<div class="cp-banner cp-banner-{kind}"><b>{escape(title)}</b>{escape(text)}</div>'


def banner(kind: str, title: str, text: str) -> None:
    st.markdown(banner_html(kind, title, text), unsafe_allow_html=True)


def wordmark() -> None:
    st.markdown('<p class="cp-wordmark">CashPilot</p>'
                '<p class="cp-tagline">Sandbox payment planning, verified by deterministic code</p>',
                unsafe_allow_html=True)


def eyebrow(label: str) -> None:
    st.markdown(f'<div class="cp-eyebrow">{escape(label)}</div>', unsafe_allow_html=True)
