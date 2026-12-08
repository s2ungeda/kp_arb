"""LS 시세 지연 감시(DESIGN-quote-lag, 사용자 2026-12-02) — 지연·바닥·판단·1분 집계·리포트."""
from __future__ import annotations

import time
from pathlib import Path

import pytest

from kp_arb.domain.enums import Instrument, Underlying
from kp_arb.quote_lag import (
    CSV_HEADER,
    KIND_FUT,
    KIND_FUT_NEXT,
    KIND_STOCK,
    LagTracker,
    QuoteLagMonitor,
    append_rows,
    check_limit,
    kind_of,
    lag_seconds,
    tod_seconds,
)

S = Underlying.SAMSUNG
# 2026-12-02 09:00:00(PC 지역시각) — 분 경계
BASE = time.mktime((2026, 12, 2, 9, 0, 0, 0, 0, -1))


def test_lag_seconds_from_hotime() -> None:
    # 한 건의 지연 = 받은 시각 − 거래소 호가시각(HHMMSS)
    tod = 9 * 3600 + 5.25                       # 09:00:05.25
    assert lag_seconds(90004.0, tod) == 1.25
    assert lag_seconds(90006.0, tod) == -0.75   # 거래소 시계가 앞서면 음수(시계 오차)
    assert lag_seconds(0.0, tod) is None        # hotime 없음
    assert lag_seconds(250000.0, tod) is None   # HHMMSS 범위 밖(epoch ms 등)
    assert lag_seconds(96100.0, tod) is None    # 분이 60 이상
    # 자정을 사이에 둔 건 — 하루를 더하거나 빼 맞춘다
    assert lag_seconds(235959.0, 0.5) == 1.5
    assert lag_seconds(1.0, 86399.5) == -1.5
    assert abs(tod_seconds(BASE + 5.5) - (9 * 3600 + 5.5)) < 1e-6


def test_kind_of_picks_only_stock_unified_and_stock_futures() -> None:
    assert kind_of(Instrument.KR_STOCK, "uni") == KIND_STOCK
    assert kind_of(Instrument.KR_STOCK, "krx") is None      # 같은 UH1의 KRX·NXT 벌은 안 센다
    assert kind_of(Instrument.KR_STOCK, "nxt") is None
    assert kind_of(Instrument.KR_STOCK_FUTURE, "krx") == KIND_FUT
    assert kind_of(Instrument.KR_STOCK_FUTURE_NEXT, "krx") == KIND_FUT_NEXT
    assert kind_of(Instrument.HL_PERP, "hl") is None        # HL은 대상 아님(사용자 "LS만")
    assert kind_of(Instrument.KR_FX_FUTURE, "krx") is None  # 원달러선물 제외


def test_check_limit_allows_zero_or_one_second_and_more() -> None:
    # 하한 1초(사용자 2026-12-07 — 처음엔 2초): 1도 되고 소수도 된다, 1 미만만 거부
    assert check_limit(0) == 0.0 and check_limit("2") == 2.0 and check_limit(3.5) == 3.5
    assert check_limit(1) == 1.0 and check_limit("1.5") == 1.5
    for bad in (0.99, 0.5, -1, "abc", None, True, float("nan")):
        with pytest.raises(ValueError):
            check_limit(bad)


def test_current_lag_is_lag_minus_floor_and_needs_samples() -> None:
    # 현재 시세 지연 = 지연 − 바닥. 바닥을 만든 시세가 20건 미만이면 판단하지 않는다
    t = LagTracker("samsung", KIND_STOCK)
    j = t.add(5.0, BASE, 2.0)                       # 첫 건이 5초 늦어도 표본 1건 — 판단 안 함
    assert (j.floor, j.over, j.judged, j.late) == (5.0, 0.0, False, False)
    for i in range(1, 19):
        t.add(0.3 + (i % 5) * 0.1, BASE + i * 0.1, 2.0)
    j = t.add(3.0, BASE + 2.0, 2.0)                 # 20번째 건 — 바닥 0.3, 현재 지연 2.7
    assert j.floor == 0.3 and abs(j.over - 2.7) < 1e-9 and j.judged and j.late
    j = t.add(2.2, BASE + 2.1, 2.0)                 # 1.9초 — 기준 아래 → 바로 정상
    assert abs(j.over - 1.9) < 1e-9 and not j.late
    j = t.add(2.3, BASE + 2.2, 2.0)                 # 딱 2.0초 — 기준 "이상"이라 지연 중
    assert j.late
    j = t.add(9.0, BASE + 2.3, 0.0)                 # 기준 0 = 판단 안 함
    assert not j.judged and not j.late


def test_floor_follows_last_thirty_minutes() -> None:
    # 바닥은 하루 최소가 아니라 최근 30분 최소 — PC 시계가 흘러 지연이 다 같이 커지면 바닥도
    # 따라간다
    t = LagTracker("samsung", KIND_STOCK)
    for i in range(30):
        t.add(0.1, BASE + i, 2.0)                           # 09:00 — 바닥 0.1
    for m in range(1, 31):
        for i in range(30):
            j = t.add(0.5, BASE + m * 60 + i, 2.0)          # 09:01~09:30 — 지연 0.5로 다 같이 커짐
        if m < 30:
            assert j.floor == 0.1                           # 30분 안엔 아침 바닥이 남는다
    assert j.floor == 0.5                                   # 09:30 — 09:00의 0.1은 30분이 지나 빠짐
    j = t.add(2.4, BASE + 30 * 60 + 40, 2.0)
    assert abs(j.over - 1.9) < 1e-9 and not j.late          # 옛 바닥이었으면 2.3으로 지연 중


def test_minute_rows_count_per_second_and_lag_range() -> None:
    # 1분 집계: 총 건수 + 초당 건수의 최소·최대·평균(안 온 초는 0) + 지연 최소·최대 + 바닥 +
    # 지연 중 건수
    m = QuoteLagMonitor()
    m.limit_s = 2.0
    hot = 90000.0                                           # 09:00:00
    for sec in range(60):                                   # 초마다 1건, 5초엔 3건 더
        for k in range(4 if sec == 5 else 1):
            m.note(S, KIND_STOCK, hot, BASE + sec + k * 0.01)   # 지연 = 0~59.03초(hotime 고정)
    m.note(S, KIND_FUT, 90010.0, BASE + 10.5)               # 선물은 1건뿐
    assert m.roll(BASE + 59.9) == []                        # 분이 안 끝났다
    rows = m.roll(BASE + 60.2)
    assert [(r.kind, r.count) for r in rows] == [(KIND_FUT, 1), (KIND_STOCK, 63)]
    fut, stock = rows
    assert (stock.sec_min, stock.sec_max, stock.sec_avg) == (1, 4, 63 / 60)
    assert stock.lag_min == 0.0 and abs(stock.lag_max - 59.0) < 1e-6 and stock.floor == 0.0
    assert abs(stock.over_max - 59.0) < 1e-6 and fut.over_max == 0.0   # 그 1분의 (지연 − 바닥) 최대
    assert stock.late_count == 63 - 19          # 20번째 건부터 판단 — 그 뒤는 전부 2초 이상
    assert (fut.sec_min, fut.sec_max, fut.count) == (0, 1, 1)   # 59초는 한 건도 없었다
    assert fut.lag_min == fut.lag_max == 0.5
    assert stock.late_secs == 44 and stock.longest_run == 44    # 판단이 시작된 16초부터 내내
    assert stock.cells()[:4] == ["09:00", "samsung", "주식", "63"]
    assert m.roll(BASE + 61.0) == []                        # 같은 분을 두 번 내지 않는다
    assert m.roll(BASE + 200.0) == []                       # 시세가 없던 분은 줄이 없다


def _hot(sec_of_day: int) -> float:
    return float(sec_of_day // 3600 * 10000 + sec_of_day // 60 % 60 * 100 + sec_of_day % 60)


def test_late_seconds_and_longest_run_in_minute_rows() -> None:
    # 지속은 초 단위로 본다: 그 초에 받은 건이 전부 지연 중이면 지연된 초, 정상인 초가 나오면 끊긴다
    m = QuoteLagMonitor()
    day0 = 9 * 3600

    def feed(sec: float, lag: float) -> None:           # 09:00:00 + sec 에, lag초 늦은 시세 한 건
        m.note(S, KIND_STOCK, _hot(day0 + int(sec - lag)), BASE + sec)

    for i in range(20):
        feed(i * 0.01, 0.0 + i * 0.01)                  # 0초: 표본 20건, 바닥 0
    for sec in (10, 11, 12):
        feed(sec + 0.5, 3.5)                            # 10~12초: 3.5초 지연
    feed(12.9, 0.9)                                     # 12초에 정상 건 하나 → 12초는 정상
    feed(20.5, 2.5)
    feed(23.5, 2.5)                                     # 20·23초 지연, 사이는 시세 없음 → 4초
    feed(24.5, 0.5)                                     # 정상 — 끊김
    feed(58.5, 2.5)
    feed(59.5, 2.5)                                     # 58~59초 지연 → 다음 분으로 이어짐
    feed(60.5, 2.5)
    feed(61.5, 2.5)                                     # 09:01:00~01초까지 4초째
    feed(62.5, 0.5)
    rows = m.roll(BASE + 121.0)
    first, second = rows
    assert (first.late_secs, first.longest_run) == (2 + 4 + 2, 4)
    assert (second.late_secs, second.longest_run) == (2, 4)     # 앞 분의 2초를 합쳐 4초
    assert first.cells()[-2:] == ["8", "4"]
    # 시세가 60초 넘게 끊긴 뒤의 지연은 앞의 지연과 잇지 않는다
    feed(170.5, 2.5)
    feed(260.5, 2.5)
    third, fourth = m.roll(BASE + 301.0)
    assert (third.late_secs, third.longest_run) == (1, 1)
    assert (fourth.late_secs, fourth.longest_run) == (1, 1)


def test_start_log_is_limited_and_end_follows_only_logged_start() -> None:
    # "지연 시작" 줄은 같은 종목·시세에 10초에 한 번, "해제" 줄은 시작 줄을 남겼을 때만
    m = QuoteLagMonitor()
    m.limit_s = 2.0
    for i in range(20):
        m.note(S, KIND_STOCK, 90000.0, BASE + i * 0.01)     # 바닥 0
    texts = []
    for now, hot in ((1.0, 90000.0),      # 지연 1.0 — 정상
                     (3.0, 90000.0),      # 3.0 — 시작(로그)
                     (3.1, 90003.0),      # 0.1 — 해제(로그)
                     (6.0, 90003.0),      # 3.0 — 시작(10초 안이라 로그 없음)
                     (6.1, 90006.0),      # 0.1 — 해제(시작 줄이 없었으니 로그 없음)
                     (14.0, 90010.0)):    # 4.0 — 시작(10초 지나 로그)
        out = m.note(S, KIND_STOCK, hot, BASE + now)
        assert out is not None
        texts.append(out[1])
    assert texts == [
        None,
        "시세 지연 시작 samsung 주식 — 지연 3.000s 바닥 0.000s (기준 2.000s)",
        "시세 지연 해제 samsung 주식 — 지연 0.100s 바닥 0.000s",
        None, None,
        "시세 지연 시작 samsung 주식 — 지연 4.000s 바닥 0.000s (기준 2.000s)"]
    assert m.note(S, KIND_STOCK, 0.0, BASE + 15.0) is None  # hotime 없는 건은 세지 않는다
    assert m.snapshot() == {"samsung": {"주식": {"lag": 4.0, "floor": 0.0, "over": 4.0,
                                                "late": True}}}


def test_append_rows_writes_header_once(tmp_path: Path) -> None:
    m = QuoteLagMonitor()
    assert m.limit_s == 2.0                                 # 기본 기준 2초
    m.note(S, KIND_STOCK, 90000.0, BASE + 0.25)
    m.note(S, KIND_STOCK, 90100.0, BASE + 60.5)
    append_rows(tmp_path, m.roll(BASE + 61.0))
    append_rows(tmp_path, m.roll(BASE + 121.0))
    path = tmp_path / "quote_lag_20261202.csv"
    lines = path.read_text(encoding="utf-8-sig").splitlines()
    assert lines[0] == ",".join(CSV_HEADER)
    assert lines[1:] == ["09:00,samsung,주식,1,0,1,0.0,0.250,0.250,0.250,0.000,0,0,0",
                         "09:01,samsung,주식,1,0,1,0.0,0.500,0.500,0.250,0.250,0,0,0"]
    assert path.read_bytes().count(b"\xef\xbb\xbf") == 1    # BOM은 파일 머리에 한 번만
