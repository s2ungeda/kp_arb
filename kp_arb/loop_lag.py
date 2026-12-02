"""코어 이벤트 루프 지연 계측(검토 2026-12-02 §4-3, 사용자 "계측도 넣어줘").

0.1초 타이머가 실제로 몇 ms 늦게 깼는지를 잰다 — 루프를 붙드는 일(상태 저장·화면용 본문 만들기 등)이
있으면 그만큼 늦는다. 10분마다 최대·건수 한 줄을 코어 로그에 남긴다. 순수 로직(시계는 부르는 쪽 —
``time.perf_counter``로 잰다. 한가할 때도 윈도우 타이머 박자로 5~10ms 늦게 깨므로 그것이 바닥이다).
"""
from __future__ import annotations

SLOW_S = 0.02  # 이보다 늦게 깬 횟수를 따로 센다(바닥 10ms + 붙들림 10ms 이상)


class LoopLagMeter:
    """깨어남 지연 모으기 — note로 한 번씩 넣고 take로 요약을 꺼내며 비운다."""

    def __init__(self, slow_s: float = SLOW_S) -> None:
        self.slow_s = slow_s
        self._n = 0
        self._max = 0.0
        self._sum = 0.0
        self._slow = 0

    def note(self, lag_s: float) -> None:
        lag = max(0.0, lag_s)
        self._n += 1
        self._sum += lag
        self._max = max(self._max, lag)
        if lag >= self.slow_s:
            self._slow += 1

    def take(self) -> str | None:
        """요약 글을 돌려주고 비운다. 한 번도 안 쟀으면 None."""
        if not self._n:
            return None
        avg_ms = self._sum / self._n * 1000
        text = (f"루프 지연 — 최대 {self._max * 1000:.0f}ms 평균 {avg_ms:.1f}ms "
                f"{self.slow_s * 1000:.0f}ms 넘음 {self._slow}번 (타이머 {self._n}번)")
        self._n, self._max, self._sum, self._slow = 0, 0.0, 0.0, 0
        return text
