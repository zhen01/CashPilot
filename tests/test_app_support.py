"""Shared helpers for the AppTest suites (not a test module). AppTest is an in-process harness, not a browser."""

from __future__ import annotations

from html import unescape
from pathlib import Path
import re
import sys

from streamlit.testing.v1 import AppTest

APP = Path(__file__).resolve().parents[1] / "app"
APP_FILE = str(APP / "streamlit_app.py")
if str(APP) not in sys.path:
    sys.path.insert(0, str(APP))

_TAGS = re.compile(r"<[^>]+>")


def new_app(monkeypatch, backend: str = "real") -> AppTest:
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("CASHPILOT_TRACE_DELAY", "0")
    if backend == "stub":
        monkeypatch.setenv("CASHPILOT_FORCE_STUBS", "1")
    else:
        monkeypatch.delenv("CASHPILOT_FORCE_STUBS", raising=False)
    app = AppTest.from_file(APP_FILE, default_timeout=60)
    app.run()
    assert not app.exception, [e.value for e in app.exception]
    return app


def click(app, key):
    app.button(key=key).click().run()
    assert not app.exception, [e.value for e in app.exception]
    return app


def apply_scenario(app, name):
    app.sidebar.selectbox(key="scenario_choice").select(name).run()
    return click(app, "apply_scenario")


def plain(markup: str) -> str:
    return unescape(_TAGS.sub("", markup))


def texts(app) -> str:
    groups = (app.markdown, app.caption, app.success, app.error, app.warning, app.info)
    return "\n".join(plain(m.value) if "<" in m.value else m.value for g in groups for m in g)


def metrics(app):
    return {m.label: m.value for m in app.metric}


def frames(app):
    return [d.value for d in app.dataframe]


def banner_text(app) -> str:
    """Plain text of the mode banner (rendered as one themed HTML block)."""
    return " ".join(plain(m.value) for m in app.markdown if 'class="cp-banner' in m.value)


def everything(app) -> str:
    """Every proto the app rendered, as text; used to prove a secret never reaches the browser."""
    from google.protobuf.json_format import MessageToJson

    out = []

    def walk(block):
        for child in block:
            proto = getattr(child, "proto", None)
            if proto is not None:
                try:
                    out.append(MessageToJson(proto))
                except Exception:  # noqa: BLE001
                    out.append(str(proto))
            if hasattr(child, "children"):
                walk(child.children.values())

    walk(app.main)
    walk(app.sidebar)
    return "\n".join(out)
