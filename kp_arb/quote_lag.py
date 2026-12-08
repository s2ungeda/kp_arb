"""LS 시세 지연 감시 — 종목·시세 종류별 실시간 판단 + 1분 집계(DESIGN-quote-lag, 사용자 2026-12-02).

한 건의 지연 = 받은 PC 시각 − 호가에 찍힌 거래소 시각(hotime, 초 단위). 바닥 = 최근 30분의 지연
최솟값, 현재 시세 지연 = 지연 − 바닥. 그것이 공통설정의 N초 이상이면 "지연 중". 1분마다 건수·
초당 건수(최소·최대·평균)·지연 최소·최대를 리포트 한 줄로 낸다. 이번 단계는 판단·리포트뿐 —
주문은 막지 않는다. 순수 로직(시계는 부르는 쪽이 넣는다) + CSV 덧붙이기 하나.
"""
from __future__ import annotations

import csv
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path

from .domain.enums import Instrument, Underlying

KIND_STOCK = "주식"        # 주식 통합호가 UH1(통합 한 벌)
KIND_FUT = "선물"          # 주식선물 호가 JH0 근월물
KIND_FUT_NEXT = "선물차"   # 주식선물 호가 JH0 차근월물

FLOOR_MINUTES = 30      # 바닥 = 최근 30분 최소(§3)
MIN_SAMPLES = 20        # 바닥을 만든 시세가 이보다 적으면 판단 안 함(§3)
START_LOG_GAP_S = 10.0  # 같은 종목·시세의 "지연 시작" 로그 간격(§4)
DEFAULT_LIMIT_S = 2.0   # 기준 N의 기본값(사용자 2026-12-02)
RUN_GAP_S = 60          # 시세가 이만큼 끊기면 이어진 지연으로 보지 않는다(§5)
MIN_LIMIT_S = 1.0  # 기준 N의 하한(12-07 2초 → 1초) — hotime이 초 단위라 그 아래는 못 가림(§4)

CSV_HEADER = ("시각", "종목", "시세", "건수", "초당최소", "초당최대", "초당평균", "지연최소",
              "지연최대", "지연최소(30)", "현재지연최대", "지연중건수", "지연초수", "최장지속(초)")
# 지연최소(30) = 바닥(최근 30분 최소), 현재지연최대 = 그 1분의 (지연 − 바닥) 최댓값 — N과 비교,
# 지연초수 = 그 1분 중 지연이 이어진 초, 최장지속 = 그 분에 걸친 지연의 가장 긴 길이(앞 분 포함)


def tod_seconds(now: float) -> float:
    """epoch 초 → 그 PC 지역시각의 자정 기준 초(소수 포함)."""
    lt = time.localtime(now)
    return lt.tm_hour * 3600 + lt.tm_min * 60 + lt.tm_sec + (now - int(now))


def lag_seconds(hotime: float, now_tod_s: float) -> float | None:
    """한 건의 지연(초) — 거래소 호가시각 hotime(HHMMSS) 대비 받은 시각(자정 기준 초). hotime이
    없거나(0) HHMMSS 꼴이 아니면 None. 자정을 사이에 둔 건은 하루를 더하거나 빼 맞춘다(§2)."""
    if hotime <= 0 or hotime >= 240000:
        return None
    h = int(hotime)
    hh, mm, ss = h // 10000, h // 100 % 100, h % 100
    if mm >= 60 or ss >= 60:
        return None
    lag = now_tod_s - (hh * 3600 + mm * 60 + ss)
    if lag > 43200:
        lag -= 86400
    elif lag < -43200:
        lag += 86400
    return lag


def kind_of(instrument: Instrument, market: str) -> str | None:
    """호가 한 건이 어느 시세 종류인가 — 대상이 아니면 None. 주식은 통합(uni) 한 벌만 센다(UH1
    한 건이 통합·KRX·NXT 세 벌로 갈라져 온다)."""
    if instrument in (Instrument.KR_STOCK, Instrument.KR_ETF):
        return KIND_STOCK if market == "uni" else None
    if market == "hl":
        return None
    if instrument is Instrument.KR_STOCK_FUTURE:
        return KIND_FUT
    if instrument is Instrument.KR_STOCK_FUTURE_NEXT:
        return KIND_FUT_NEXT
    return None


def check_limit(value: object) -> float:
    """공통설정의 기준 N(초) 검사 — 0(판단 안 함) 또는 1초 이상. 아니면 ValueError(§4)."""
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        raise ValueError("시세 지연 기준은 숫자(초)")
    v = float(value)
    if v != v or v < 0:
        raise ValueError("시세 지연 기준은 0 이상")
    if 0 < v < MIN_LIMIT_S:
        raise ValueError("시세 지연 기준은 0(판단 안 함) 또는 1초 이상 — LS 시세 시각이 초 단위라 "
                         "1초 미만은 구분 못 함")
    return v


@dataclass(frozen=True)
class Judgment:
    """시세 한 건의 판단 결과."""

    lag: float      # 이 건의 지연(초)
    floor: float    # 바닥(최근 30분 최소)
    over: float     # 현재 시세 지연 = lag − floor
    late: bool      # 지연 중
    judged: bool    # 판단했는가(기준이 0이거나 표본이 모자라면 False)


@dataclass(frozen=True)
class MinuteRow:
    """1분 집계 한 줄(§5·§6)."""

    minute: int        # epoch 분(= epoch 초 // 60) — 그 1분의 시작
    underlying: str
    kind: str
    count: int
    sec_min: int
    sec_max: int
    sec_avg: float
    lag_min: float
    lag_max: float
    floor: float
    over_max: float    # 그 1분의 현재 시세 지연(지연 − 바닥) 최댓값
    late_count: int
    late_secs: int     # 그 1분 중 지연이 이어진 초(0~60)
    longest_run: int   # 그 분에 걸친 지연 중 가장 긴 길이(초, 앞 분에서 이어진 것 포함)

    def cells(self) -> list[str]:
        lt = time.localtime(self.minute * 60)
        return [f"{lt.tm_hour:02d}:{lt.tm_min:02d}", self.underlying, self.kind, str(self.count),
                str(self.sec_min), str(self.sec_max), f"{self.sec_avg:.1f}",
                f"{self.lag_min:.3f}", f"{self.lag_max:.3f}", f"{self.floor:.3f}",
                f"{self.over_max:.3f}", str(self.late_count), str(self.late_secs),
                str(self.longest_run)]


class LagTracker:
    """(종목, 시세 종류) 하나의 지연 추적 — 바닥·판단·1분 집계."""

    def __init__(self, underlying: str, kind: str) -> None:
        self.underlying, self.kind = underlying, kind
        self._past: deque[tuple[int, float, int]] = deque()  # 닫힌 분: (분, 그 분 최소, 건수)
        self._minute: int | None = None
        self._secs: dict[int, int] = {}
        self._sec_late: dict[int, bool] = {}   # 초 → 그 초에 받은 건이 전부 지연 중이었나
        self._run_start: int | None = None     # 이어지는 지연의 첫 초(epoch 초)
        self._run_last = 0                     # 그 지연의 마지막 지연 초
        self._count = 0
        self._min = 0.0
        self._max = 0.0
        self._over_max = 0.0
        self._late_count = 0
        self.last: Judgment | None = None
        self._rows: list[MinuteRow] = []

    def _drop_old(self, minute: int) -> None:
        while self._past and self._past[0][0] <= minute - FLOOR_MINUTES:
            self._past.popleft()

    def _floor(self) -> tuple[float, int]:
        """(바닥, 바닥을 만든 건수) — 닫힌 분들과 지금 분."""
        floor = min([m for _minute, m, _n in self._past] + [self._min])
        return floor, sum(n for _minute, _m, n in self._past) + self._count

    def close_until(self, minute: int) -> None:
        """지금 분이 `minute`보다 앞이면 닫아 집계 한 줄을 쌓는다."""
        if self._minute is None or self._minute >= minute:
            return
        if self._count:
            floor, _n = self._floor()
            counts = list(self._secs.values())
            late_secs, longest = self._runs(self._minute)
            self._rows.append(MinuteRow(
                self._minute, self.underlying, self.kind, self._count,
                0 if len(counts) < 60 else min(counts), max(counts), self._count / 60.0,
                self._min, self._max, floor, self._over_max, self._late_count, late_secs,
                longest))
            self._past.append((self._minute, self._min, self._count))
        self._minute, self._secs, self._count, self._late_count = None, {}, 0, 0
        self._over_max, self._sec_late = 0.0, {}

    def _runs(self, minute: int) -> tuple[int, int]:
        """닫는 분의 (지연초수, 최장지속) — 초 단위로 본다: 그 초에 받은 건이 전부 지연 중이면
        지연된 초, 그런 초가 정상인 초 없이 이어진 길이가 지속. 시세가 안 온 초는 끊지 않고
        길이에 넣되, 60초 넘게 끊겼으면 새로 센다. 앞 분에서 이어진 지연은 합쳐 센다(§5)."""
        base = minute * 60
        late_secs = longest = 0
        for sec in sorted(self._sec_late):
            t = base + sec
            if not self._sec_late[sec]:
                self._run_start = None
                continue
            if self._run_start is None or t - self._run_last > RUN_GAP_S:
                self._run_start = t
                late_secs += 1
            else:
                late_secs += t - max(self._run_last, base - 1)
            self._run_last = t
            longest = max(longest, t - self._run_start + 1)
        return late_secs, longest

    def add(self, lag: float, now: float, limit_s: float) -> Judgment:
        minute = int(now // 60)
        self.close_until(minute)
        self._drop_old(minute)
        if self._minute is None:
            self._minute, self._min, self._max = minute, lag, lag
        self._min, self._max = min(self._min, lag), max(self._max, lag)
        self._count += 1
        sec = int(now) % 60
        self._secs[sec] = self._secs.get(sec, 0) + 1
        floor, n = self._floor()
        over = max(0.0, lag - floor)
        self._over_max = max(self._over_max, over)
        judged = limit_s > 0 and n >= MIN_SAMPLES
        late = judged and over >= limit_s - 1e-9  # 2.3 − 0.3 = 1.9999999999999998 같은 찌꺼기 보정
        if late:
            self._late_count += 1
        self._sec_late[sec] = late and self._sec_late.get(sec, True)
        self.last = Judgment(lag, floor, over, late, judged)
        return self.last

    def take_rows(self) -> list[MinuteRow]:
        rows, self._rows = self._rows, []
        return rows


class QuoteLagMonitor:
    """전 종목·시세 종류의 지연 감시 — 코어가 호가마다 note, 1초쯤마다 roll."""

    def __init__(self) -> None:
        self.limit_s = DEFAULT_LIMIT_S
        self._trackers: dict[tuple[Underlying, str], LagTracker] = {}
        self._logged: dict[tuple[Underlying, str], float] = {}  # "시작" 줄을 남긴 시각
        self._open: set[tuple[Underlying, str]] = set()         # "시작" 줄을 남기고 안 닫은 것

    def note(self, underlying: Underlying, kind: str, hotime: float,
             now: float) -> tuple[Judgment, str | None] | None:
        """호가 한 건 반영 → (판단, 남길 로그 글 또는 None). hotime을 못 읽으면 None."""
        lag = lag_seconds(hotime, tod_seconds(now))
        if lag is None:
            return None
        key = (underlying, kind)
        tracker = self._trackers.get(key)
        if tracker is None:
            tracker = self._trackers[key] = LagTracker(underlying.value, kind)
        was = tracker.last.late if tracker.last is not None else False
        j = tracker.add(lag, now, self.limit_s)
        text: str | None = None
        if j.late and not was:
            if now - self._logged.get(key, float("-inf")) >= START_LOG_GAP_S:
                self._logged[key] = now
                self._open.add(key)
                text = (f"시세 지연 시작 {underlying.value} {kind} — 지연 {j.lag:.3f}s "
                        f"바닥 {j.floor:.3f}s (기준 {self.limit_s:.3f}s)")
        elif was and not j.late and key in self._open:
            self._open.discard(key)
            text = (f"시세 지연 해제 {underlying.value} {kind} — 지연 {j.lag:.3f}s "
                    f"바닥 {j.floor:.3f}s")
        return j, text

    def roll(self, now: float) -> list[MinuteRow]:
        """지난 분들을 닫고 집계 줄을 돌려준다(분, 종목, 시세 순)."""
        minute = int(now // 60)
        rows: list[MinuteRow] = []
        for tracker in self._trackers.values():
            tracker.close_until(minute)
            rows.extend(tracker.take_rows())
        return sorted(rows, key=lambda r: (r.minute, r.underlying, r.kind))

    def snapshot(self) -> dict[str, dict[str, dict[str, float | bool]]]:
        """/state `quote_lag` — {종목: {시세 종류: {lag, floor, over, late}}}."""
        out: dict[str, dict[str, dict[str, float | bool]]] = {}
        for (u, kind), tracker in self._trackers.items():
            j = tracker.last
            if j is not None:
                out.setdefault(u.value, {})[kind] = {
                    "lag": round(j.lag, 3), "floor": round(j.floor, 3),
                    "over": round(j.over, 3), "late": j.late}
        return out


def append_rows(log_dir: Path, rows: list[MinuteRow]) -> None:
    """리포트 덧붙이기 — logs/quote_lag_YYYYMMDD.csv(그 분의 PC 날짜). 새 파일이면 머리줄과
    utf-8-sig(엑셀에서 바로 열리게)."""
    by_day: dict[str, list[MinuteRow]] = {}
    for row in rows:
        by_day.setdefault(time.strftime("%Y%m%d", time.localtime(row.minute * 60)), []).append(row)
    for day, day_rows in by_day.items():
        path = log_dir / f"quote_lag_{day}.csv"
        new = not path.exists()
        with path.open("a", newline="", encoding="utf-8-sig" if new else "utf-8") as f:
            w = csv.writer(f)
            if new:
                w.writerow(CSV_HEADER)
            w.writerows(r.cells() for r in day_rows)
