"""코어 이벤트 루프 지연 계측(검토 2026-12-02 §4-3)."""
from __future__ import annotations

from kp_arb.loop_lag import LoopLagMeter


def test_loop_lag_meter_summary_and_reset() -> None:
    m = LoopLagMeter()
    assert m.take() is None                      # 잰 것이 없으면 줄도 없다
    for lag in (0.001, 0.0185, 0.020, 0.031, -0.002):   # 음수(일찍 깸)는 0으로
        m.note(lag)
    assert m.take() == "루프 지연 — 최대 31ms 평균 14.1ms 20ms 넘음 2번 (타이머 5번)"
    assert m.take() is None                      # 꺼내면 비운다
    m.note(0.004)
    assert m.take() == "루프 지연 — 최대 4ms 평균 4.0ms 20ms 넘음 0번 (타이머 1번)"
