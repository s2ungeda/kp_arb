"""화면 갱신 줄이기(ui_quiet, 사용자 2026-12-02) — 안 바뀐 값은 Tk에 다시 넣지 않는다."""
from __future__ import annotations

from typing import Any

import pytest

from kp_arb.ui_quiet import changed_options, quiet_configure


def test_changed_options_keeps_only_new_values() -> None:
    sent = {"text": "1.23", "fg": "red"}
    assert changed_options(sent, {"text": "1.23", "fg": "red"}) == {}
    assert changed_options(sent, {"text": "1.24", "fg": "red"}) == {"text": "1.24"}
    assert changed_options(sent, {"bg": None}) == {"bg": None}   # 처음 넣는 옵션은 넣는다
    assert changed_options({}, {"text": ""}) == {"text": ""}


class _Widget:
    """Tk 없이 configure 호출만 기록하는 가짜 위젯."""

    def __init__(self) -> None:
        self.calls: list[tuple[Any, dict[str, Any]]] = []
        self.fail = False


def _orig(self: _Widget, cnf: Any = None, **kw: Any) -> Any:
    if self.fail:
        raise RuntimeError("창 닫힘")
    self.calls.append((cnf, kw))
    return "query" if not kw else None


def test_quiet_configure_sends_only_changes() -> None:
    cfg = quiet_configure(_orig)
    w = _Widget()
    cfg(w, text="10", fg="black")
    cfg(w, text="10", fg="black")               # 전부 같다 — 안 넣는다
    cfg(w, text="11", fg="black")               # text만 넣는다
    cfg(w, {"text": "11"}, bg="white")          # lbl["text"] = … 꼴(dict)도 같은 기억을 쓴다
    assert w.calls == [(None, {"text": "10", "fg": "black"}), (None, {"text": "11"}),
                       (None, {"bg": "white"})]
    assert cfg(w) == "query" and cfg(w, "text") == "query"   # 값을 묻는 호출은 그대로
    assert w.calls[-2:] == [(None, {}), ("text", {})]


def test_quiet_configure_keeps_memory_per_widget_and_on_failure() -> None:
    cfg = quiet_configure(_orig)
    a, b = _Widget(), _Widget()
    cfg(a, text="1")
    cfg(b, text="1")                            # 다른 위젯은 따로 기억
    assert len(a.calls) == 1 and len(b.calls) == 1
    a.fail = True
    with pytest.raises(RuntimeError):
        cfg(a, text="2")
    a.fail = False
    cfg(a, text="2")                            # 실패한 값은 기억하지 않아 다시 넣는다
    assert a.calls[-1] == (None, {"text": "2"})
