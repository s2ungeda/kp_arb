"""화면 갱신 줄이기 — 값이 안 바뀐 라벨·버튼은 Tk에 다시 넣지 않는다(사용자 2026-12-02).

화면들은 0.3초마다 수백 칸에 ``.config(text=…)``를 부른다. Tk는 같은 값이어도 그 칸을 다시 그려서
(실측: 체결쏴 갱신 한 번에 값 넣기 6ms + 다시 그리기 9~13ms, 길면 40ms 이상) 창을 끄는 동안 그만큼씩
움직임이 멈춘다 — 끌 때 뚝뚝 끊기는 원인. 넣으려는 값의 93%는 직전과 같았다. 여기서 마지막으로 넣은
값을 기억해 달라진 것만 넘긴다. 화면마다 프로세스가 따로라 그 프로세스의 tk.Label·tk.Button에만
건다.
"""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

_ATTR = "_kp_sent"  # 위젯마다: 마지막으로 Tk에 넣은 {옵션: 값}


def changed_options(sent: dict[str, Any], want: dict[str, Any]) -> dict[str, Any]:
    """넣으려는 옵션 중 마지막으로 넣은 값과 다른 것만. 순수 로직."""
    missing = object()
    return {k: v for k, v in want.items() if sent.get(k, missing) != v}


def quiet_configure(orig: Callable[..., Any]) -> Callable[..., Any]:
    """``configure``를 감싼다 — 달라진 옵션만 원래 함수로 넘기고, 전부 같으면 아무것도 안 한다.
    값을 묻는 호출(``config()``·``config("text")``)은 그대로 넘긴다. 원래 함수가
    실패하면(창 닫힘 등) 기억을 바꾸지 않는다."""

    def configure(self: Any, cnf: Any = None, **kw: Any) -> Any:
        if isinstance(cnf, dict):
            want = {**cnf, **kw}
        elif cnf is None and kw:
            want = kw
        else:
            return orig(self, cnf, **kw)
        sent: dict[str, Any] = self.__dict__.setdefault(_ATTR, {})
        todo = changed_options(sent, want)
        if not todo:
            return None
        result = orig(self, **todo)
        sent.update(todo)
        return result

    return configure


def install() -> None:
    """이 프로세스의 tk.Label·tk.Button에 건다(여러 번 불러도 한 번만)."""
    import tkinter as tk

    classes: tuple[type, ...] = (tk.Label, tk.Button)
    for cls in classes:
        if cls.__dict__.get("_kp_quiet"):
            continue
        wrapped = quiet_configure(tk.Misc.configure)
        setattr(cls, "configure", wrapped)  # noqa: B010 - 클래스에 거는 것이라 setattr
        setattr(cls, "config", wrapped)  # noqa: B010
        setattr(cls, "_kp_quiet", True)  # noqa: B010
