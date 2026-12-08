"""자동M 순수 상태변화 — DESIGN-auto-m-exec.md 정방향 진입·청산 (①단계)."""
from datetime import datetime

import pytest

from kp_arb.auto_m import (
    Accum,
    AutoMSet,
    AutoMSettings,
    LegStatus,
    Signals,
    evaluate,
    fill_diff,
    halt_if_unhedged,
    limit_price,
    on_post_fill,
    on_post_reject,
    on_pre_ack,
    on_pre_cancelled,
    on_pre_fill,
    on_pre_reject,
    order_qty,
    parse_hms,
    pre_order_price,
    rel_quote,
    rel_quote_by_tick,
    release_halt,
    set_running,
)
from kp_arb.domain.enums import Instrument, Side, Underlying
from kp_arb.strategy_core import Block

U = Underlying.SK_HYNIX
SETTINGS = AutoMSettings(windows=(("09:00:00", "15:20:00"),), pre_delay_ms=1000)
NOW = datetime(2026, 9, 4, 10, 0, 0)


def _sig(mono: float = 100.0, **kw: object) -> Signals:
    # exec §4 실예: 이론가 200,000 · HL est 괴리 1.0% · 매도1호가 201,500
    base = dict(now=NOW, mono=mono, sf_spread_entry=0.01, s_spread_entry=0.01,
                sf_spread_exit=-0.01, hl_disp_bid=0.01, hl_disp_ask=0.01,
                sf_theory=200_000.0, stock_last=199_000.0,
                sf_asks=[(201_500.0, 5), (204_500.0, 3)], sf_bids=[(198_500.0, 4)],
                fx=1349.6, hl_bid1=191.9, hl_ask1=191.95, hl_est_bid=191.88, hl_est_ask=191.97)
    base.update(kw)
    return Signals(**base)  # type: ignore[arg-type]


def _set(**kw: object) -> AutoMSet:
    s = AutoMSet(target_qty=100, per_qty=10, switch_delay_s=30, en_sf=0.005, en_s=0.005,
                 ex_sf=-0.001)
    for k, v in kw.items():
        setattr(s, k, v)
    return s


def test_pure_pieces_match_exec_example() -> None:
    # exec §4 실예: 역산가 201,000(틱 3,000 내림), 한계 (201,500−3,000)×0.996 ≈ 197,706 → 발주
    assert pre_order_price(Side.BUY, 200_000, 0.01, 0.005, 3000) == 201_000
    assert round(limit_price(Side.BUY, 201_500, 3000, 0.004)) == 197_706
    assert pre_order_price(Side.SELL, 200_000, 0.01, 0.005, 3000) == 201_000  # 매도는 올림
    assert pre_order_price(Side.SELL, 200_000, 0.011, 0.005, 3000) == 204_000
    assert rel_quote([(100.0, 1), (102.0, 1), (105.0, 1)], 2) == 102 and rel_quote([], 1) is None
    # 국내 상대 N호가 = 1호가 ± (N−1)×시세 호가단위(§6.3 개정 2026-10-23 — LS 호가는 1호가만)
    assert rel_quote_by_tick(201_500.0, 1, Instrument.KR_STOCK_FUTURE, Side.BUY) == 201_500
    assert rel_quote_by_tick(201_500.0, 3, Instrument.KR_STOCK_FUTURE, Side.BUY) == 202_500
    assert rel_quote_by_tick(198_500.0, 2, Instrument.KR_STOCK_FUTURE, Side.SELL) == 198_000
    assert rel_quote_by_tick(70_000.0, 2, Instrument.KR_STOCK, Side.BUY) == 70_100  # 주식 100원
    assert rel_quote_by_tick(None, 2, Instrument.KR_STOCK, Side.BUY) is None
    assert order_qty(Block.ENTRY, 10, 100, 95) == 5 and order_qty(Block.ENTRY, 10, 100, 100) == 0
    assert order_qty(Block.EXIT, 10, 100, 3) == 3
    # 역방향(§7A·§7B): RT는 0 또는 음수, 진입 Min(1회, 목표−(RT×−1)) / 청산 Min(1회, RT×−1)
    assert order_qty(Block.ENTRY, 10, 100, -95, reverse=True) == 5
    assert order_qty(Block.ENTRY, 10, 100, -100, reverse=True) == 0
    assert order_qty(Block.EXIT, 10, 100, -3, reverse=True) == 3
    assert order_qty(Block.EXIT, 10, 100, 0, reverse=True) == 0
    assert fill_diff(4, -40) == 0 and fill_diff(4, -30) == 10
    assert parse_hms("08:30:10").second == 10 and parse_hms("09:00").hour == 9
    with pytest.raises(ValueError):
        parse_hms("9")


def test_g6_adds_month_dividend_to_threshold_for_futures_only() -> None:
    # exec §6.1(사용자 2026-11-13): 역산가 = 이론가 × (1 + HL괴리 − (기준값 + q)). 주문단위 500,
    # q 0.1% → 200,000 × (1 + 0.01 − 0.006) = 200,800 → 내림 200,500 (q 없으면 201,000). 한계
    # ≈ 200,196 안이라 발주. 입력 기준값(en_sf)은 그대로, 역산에만 더한다.
    s = _set(pre_tick=500)
    set_running(s, Block.ENTRY, True)
    assert [(a.kind, a.price) for a in evaluate(s, Block.ENTRY, _sig(), SETTINGS, U)] == [
        ("place_pre", 201_000.0)]
    s2 = _set(pre_tick=500)
    set_running(s2, Block.ENTRY, True)
    acts = evaluate(s2, Block.ENTRY, _sig(dividend=0.001), SETTINGS, U)
    assert [(a.kind, a.price) for a in acts] == [("place_pre", 200_500.0)]
    assert s2.en_sf == 0.005
    # q가 커서 역산가가 허용범위 아래로 내려가면(1.2% → 198,000 < 한계 200,196) 안 낸다 — 기존 G6
    s3 = _set()
    set_running(s3, Block.ENTRY, True)
    assert evaluate(s3, Block.ENTRY, _sig(dividend=0.012), SETTINGS, U) == []
    # 매도 선주문(역방향 진입·정방향 청산) 쪽 순수 식: 기준값 + q 올림
    assert pre_order_price(Side.SELL, 200_000, 0.01, 0.005 + 0.012, 500) == 199_000


def test_entry_round_trip_partial_fill_and_rt() -> None:
    # 감시 → 선주문 10계약 @201,000 → 4계약 체결 → HL 40 즉시 → 후주문 체결 → RT 4 (exec 실예)
    s = _set()
    set_running(s, Block.ENTRY, True)
    acts = evaluate(s, Block.ENTRY, _sig(), SETTINGS, U)
    assert [(a.kind, a.side, a.qty, a.price) for a in acts] == [
        ("place_pre", Side.BUY, 10, 201_000.0)]
    assert s.entry.status is LegStatus.PRE_RESTING
    on_pre_ack(s, Block.ENTRY, "2801")
    assert evaluate(s, Block.ENTRY, _sig(mono=101), SETTINGS, U) == []  # 같은 역산가 → 유지

    acts = on_pre_fill(s, Block.ENTRY, 4, 201_000.0, mono=102)
    assert [(a.kind, a.side, a.qty) for a in acts] == [("place_post", Side.SELL, 40)]
    assert s.entry.status is LegStatus.PRE_PARTIAL and s.entry.post_pending == 40
    on_post_fill(s, Block.ENTRY, 40, 1184.0, 1356.1, mono=103, settings=SETTINGS)
    assert s.rt == 4 and s.entry.post_pending == 0
    assert s.entry.status is LegStatus.PRE_PARTIAL  # 남은 6계약은 호가에 그대로
    assert s.last_entry_fill_mono == 103

    # 남은 수량 전부 체결 → 후주문 60 → 체결 → 딜레이 → 감시 복귀
    on_pre_fill(s, Block.ENTRY, 6, 201_000.0, mono=104)
    assert s.entry.status is LegStatus.POST_PENDING
    on_post_fill(s, Block.ENTRY, 60, 1184.0, 1356.1, mono=105, settings=SETTINGS)
    assert s.rt == 10 and s.entry.status is LegStatus.SETTLE_DELAY
    assert evaluate(s, Block.ENTRY, _sig(mono=105.5), SETTINGS, U) == []  # 1초 딜레이 중
    acts = evaluate(s, Block.ENTRY, _sig(mono=106.1), SETTINGS, U)
    assert acts and acts[0].kind == "place_pre" and acts[0].qty == 10  # Min(10, 100−10)


def test_replace_rule_cancel_then_wait_post_then_delay_then_fresh_qty() -> None:
    # 부분체결 4/10 상태에서 역산가 바뀜 → 남은 6 취소 → 병행 후주문 체결 확인(RT 4) → 딜레이 →
    # 신규 Min(10, 100−4) = 10 (exec §6 공통 규칙, 2026-09-03)
    s = _set()
    set_running(s, Block.ENTRY, True)
    evaluate(s, Block.ENTRY, _sig(), SETTINGS, U)
    on_pre_ack(s, Block.ENTRY, "2801")
    on_pre_fill(s, Block.ENTRY, 4, 201_000.0, mono=101)  # 후주문 40 대기 중
    # HL est 괴리 1%→2%면 역산가 203,000이지만 틱 3,000 내림으로 201,000 그대로 → 재발주 없음
    assert evaluate(s, Block.ENTRY, _sig(mono=101.5, hl_disp_bid=0.02), SETTINGS, U) == []
    # 3%면 205,000 → 내림 204,000 ≠ 201,000 → 재발주 규칙 발동. 호가도 같이 올라(매도1 204,500)
    # 204,000이 메이커 자리(결정 58: 상대호가를 넘는 역산가는 범위 시작으로 되돌리므로 호가가
    # 그대로면 201,000 유지 → 재발주 없음)
    up = dict(hl_disp_bid=0.03, sf_asks=[(204_500.0, 5), (207_500.0, 3)])
    acts = evaluate(s, Block.ENTRY, _sig(mono=102, **up), SETTINGS, U)
    assert [(a.kind, a.order_id) for a in acts] == [("cancel_pre", "2801")]
    assert evaluate(s, Block.ENTRY, _sig(mono=102.5, **up), SETTINGS, U) == []
    on_pre_cancelled(s, Block.ENTRY, mono=103, settings=SETTINGS)
    assert s.entry.await_post_then_delay and s.entry.status is LegStatus.PRE_PARTIAL
    assert evaluate(s, Block.ENTRY, _sig(mono=103.5, **up), SETTINGS, U) == []
    on_post_fill(s, Block.ENTRY, 40, 1184.0, 1356.1, mono=104, settings=SETTINGS)
    assert s.rt == 4 and s.entry.status is LegStatus.SETTLE_DELAY
    acts = evaluate(s, Block.ENTRY, _sig(mono=105.1, **up), SETTINGS, U)
    assert acts[0].kind == "place_pre" and acts[0].qty == 10 and acts[0].price == 204_000.0


def test_gates_cancel_or_hold_resting_order() -> None:
    s = _set()
    set_running(s, Block.ENTRY, True)
    evaluate(s, Block.ENTRY, _sig(), SETTINGS, U)
    on_pre_ack(s, Block.ENTRY, "1")
    # G2 시간 밖 → 취소(옛 G5 S괴리 미달 취소는 결정 71로 필터 삭제)
    acts = evaluate(s, Block.ENTRY, _sig(mono=101, now=datetime(2026, 9, 4, 16, 0)),
                    SETTINGS, U)
    assert [a.kind for a in acts] == ["cancel_pre"]
    on_pre_cancelled(s, Block.ENTRY, mono=102, settings=SETTINGS)
    assert s.entry.status is LegStatus.ARMED and s.entry.pre_order_id is None
    # G6 한계 미달(역산가 197,000 < 197,706) → 안 냄
    assert evaluate(s, Block.ENTRY, _sig(mono=103, hl_disp_bid=-0.01), SETTINGS, U) == []
    # G2 시간 밖 → 안 냄
    off = _sig(mono=104, now=datetime(2026, 9, 4, 16, 0))
    assert evaluate(s, Block.ENTRY, off, SETTINGS, U) == []
    # 시장 정지 → 걸어둔 것 취소, 재개 딜레이 동안 안 냄
    evaluate(s, Block.ENTRY, _sig(mono=105), SETTINGS, U)
    on_pre_ack(s, Block.ENTRY, "2")
    assert [a.kind for a in evaluate(s, Block.ENTRY, _sig(mono=106, market_halted=True),
                                     SETTINGS, U)] == ["cancel_pre"]
    on_pre_cancelled(s, Block.ENTRY, mono=107, settings=SETTINGS)
    assert evaluate(s, Block.ENTRY, _sig(mono=108, resumed_mono=107.0), SETTINGS, U) == []
    assert evaluate(s, Block.ENTRY, _sig(mono=120, resumed_mono=107.0), SETTINGS, U)[0].kind \
        == "place_pre"


def test_signal_gate_has_no_spread_filter_for_entry_or_exit() -> None:
    # 결정 71(사용자 2026-10-14): 주식선물 진입의 S괴리 필터 삭제 — SF·S 괴리 둘 다 비교하지 않고
    # 기준값(진입SF)만 있으면 낸다(기준값은 역산가에). 청산은 전부터 비교 없음(2026-09-07).
    s = _set()
    set_running(s, Block.ENTRY, True)
    acts = evaluate(s, Block.ENTRY, _sig(sf_spread_entry=-0.05, s_spread_entry=0.001),
                    SETTINGS, U)  # SF·S 둘 다 크게 미달
    assert [a.kind for a in acts] == ["place_pre"]  # 그래도 발주 — 기준값은 역산가에만
    s3 = _set()
    s3.en_s = None  # 주식선물 진입S 칸은 표시용 — 비어 있어도 낸다
    set_running(s3, Block.ENTRY, True)
    assert evaluate(s3, Block.ENTRY, _sig(s_spread_entry=None), SETTINGS, U)[0].kind \
        == "place_pre"
    s2 = _set(pre_tick=500)
    s2.rt = 10  # 청산할 RT가 있어야 G4 통과
    set_running(s2, Block.EXIT, True)
    # 옛 규칙이면 SF괴리 0.05 > 청산 −0.001로 미달. hl_disp_ask −1.2% → 역산가 197,800 → 주문단위
    # 500 올림 198,000 → 범위 시작 199,000으로 보정(결정 58) ≤ 매도 한계 (198,500 + 500) × 1.004
    # = 199,796 (G6 통과)
    acts2 = evaluate(s2, Block.EXIT, _sig(sf_spread_exit=0.05, hl_disp_ask=-0.012), SETTINGS, U)
    assert [a.kind for a in acts2] == ["place_pre"]  # 청산은 조건 비교 없음
    s3 = _set()
    s3.ex_sf = None
    s3.rt = 10
    set_running(s3, Block.EXIT, True)
    assert evaluate(s3, Block.EXIT, _sig(), SETTINGS, U) == []  # 기준값 없으면 역산 불가 → 안 냄


def test_three_consecutive_pre_rejects_halt_only_that_side_with_alarm() -> None:
    # 결정 29(2026-09-11, 09-17 정정) → 결정 96(사용자 2026-12-07 "진입 거부로 막혀도 청산은 계속,
    # 반대로 청산이 막혀도 진입은 돌게"): 선주문이 연속 3회 거부되면 **거부된 쪽만** 중지 + 알람.
    # 반대쪽은 실행·걸린 선주문 그대로. 접수 뒤 체결이나 취소가 한 번이라도 있으면 연속은 끊긴다.
    # (전엔 세트 양쪽 중지 + 반대쪽 선주문 취소 — 사용자 지시로 전제가 바뀌어 고쳐 씀)
    from kp_arb.auto_m import PRE_REJECT_LIMIT

    s = _set()
    set_running(s, Block.ENTRY, True)
    set_running(s, Block.EXIT, True)
    s.rt = 10
    for i in range(1, PRE_REJECT_LIMIT):
        evaluate(s, Block.ENTRY, _sig(mono=100.0 + i), SETTINGS, U)
        acts = on_pre_reject(s, Block.ENTRY, mono=100.5 + i, settings=SETTINGS,
                             reason="증거금 부족")
        assert [a.kind for a in acts] == ["notify"] and s.entry.running
        assert f"({i}/{PRE_REJECT_LIMIT})" in acts[0].reason and "증거금 부족" in acts[0].reason
        assert s.entry.status is LegStatus.SETTLE_DELAY
    # 그 사이 청산 선주문이 걸려 있고 청산도 거부를 한 번 맞은 적이 있음 — 진입이 중지돼도 그대로
    s.exit.reject_streak = 1
    evaluate(s, Block.EXIT, _sig(mono=105.0), SETTINGS, U)
    on_pre_ack(s, Block.EXIT, "X1")
    exit_status = s.exit.status
    evaluate(s, Block.ENTRY, _sig(mono=106.0), SETTINGS, U)
    acts = on_pre_reject(s, Block.ENTRY, mono=106.5, settings=SETTINGS, reason="증거금 부족")
    kinds = [a.kind for a in acts]
    assert "halt" in kinds and "cancel_pre" not in kinds       # 알람은 halt 행동, 청산 취소 없음
    assert not s.entry.running and s.entry.status is LegStatus.HALTED
    assert "연속 3회" in s.entry.halt_reason and "진입 중지" in s.entry.halt_reason
    assert s.exit.running and s.exit.status is exit_status     # 청산은 계속
    assert s.exit.pre_order_id == "X1" and s.exit.halt_reason == ""
    assert s.entry.reject_streak == 0 and s.exit.reject_streak == 1
    assert "연속 3회" in next(a.reason for a in acts if a.kind == "halt")
    # 중지 뒤 또 거부가 와도 중지 유지·딜레이 없음
    assert on_pre_reject(s, Block.ENTRY, mono=107.0, settings=SETTINGS, reason="x") == []
    release_halt(s, Block.ENTRY)                               # 해제는 중지된 쪽만 대기로
    assert s.entry.status is LegStatus.IDLE and s.exit.status is exit_status and s.exit.running
    # 반대 방향: 청산이 연속 3회 거부 → 청산만 중지, 진입은 계속
    s3 = _set()
    set_running(s3, Block.ENTRY, True)
    set_running(s3, Block.EXIT, True)
    s3.rt = 10
    evaluate(s3, Block.ENTRY, _sig(mono=300.0), SETTINGS, U)
    on_pre_ack(s3, Block.ENTRY, "E1")
    entry_status = s3.entry.status
    for i in range(PRE_REJECT_LIMIT):
        acts = on_pre_reject(s3, Block.EXIT, mono=301.0 + i, settings=SETTINGS, reason="잔고 없음")
    assert [a.kind for a in acts] == ["halt", "notify"]
    assert s3.exit.status is LegStatus.HALTED and not s3.exit.running
    assert "청산 중지" in s3.exit.halt_reason
    assert s3.entry.running and s3.entry.status is entry_status
    assert s3.entry.pre_order_id == "E1"
    # 거부 2회 뒤 체결이 있으면 연속이 끊겨 다시 1부터
    s2 = _set()
    set_running(s2, Block.ENTRY, True)
    for i in range(2):
        evaluate(s2, Block.ENTRY, _sig(mono=200.0 + i), SETTINGS, U)
        on_pre_reject(s2, Block.ENTRY, mono=200.5 + i, settings=SETTINGS)
    evaluate(s2, Block.ENTRY, _sig(mono=203.0), SETTINGS, U)
    on_pre_ack(s2, Block.ENTRY, "3")
    on_pre_fill(s2, Block.ENTRY, 10, 201_000.0, mono=204.0)
    assert s2.entry.reject_streak == 0


def test_restore_drops_extra_saved_sets_with_warning(caplog: pytest.LogCaptureFixture) -> None:
    # 세트 수 3·3 → 4·2(2026-09-15) 뒤 첫 재시동: 저장본의 역방향 3번째 세트는 버리되, 거기에
    # RT·장부가 남아 있으면 경고(사람이 포지션 확인). 정방향은 3개만 복원되고 4번째는 기본값.
    import logging

    from kp_arb.auto_m import AutoMBook, _book_from_dict

    # (2026-09-16 세트 수 8·4로 늘림 — 저장본이 더 긴 경우는 역방향 5개로 재현)
    book = AutoMBook()
    raw = {"sets": [{"target_qty": 5}, {"target_qty": 6}, {"target_qty": 7}],
           "rev_sets": [{"target_qty": 1}, {"target_qty": 2}, {"target_qty": 3},
                        {"target_qty": 4},
                        {"target_qty": 9, "rt": -1, "sf_net": -1, "hl_net": 10.0}]}
    with caplog.at_level(logging.WARNING, logger="kp_arb.autom"):
        _book_from_dict(book, raw)
    assert [s.target_qty for s in book.sets] == [5, 6, 7, 0, 0, 0, 0, 0]
    assert [s.target_qty for s in book.rev_sets] == [1, 2, 3, 4]
    assert any("세트 수 축소" in r.getMessage() and "RT -1" in r.getMessage()
               for r in caplog.records)


def test_pre_reject_is_shown_with_reason_until_next_ack() -> None:
    # 사용자 2026-09-15: 선주문이 거부됐는지·사유가 뭔지 화면에서 알 수 없었다 → 마지막 거부를
    # 다리에 들고 있다가 상태줄에("거부(n/3): 사유"), 다음 접수가 오면 지운다. 3회째는
    # "실행 끔" 문구.
    s = _set()
    set_running(s, Block.ENTRY, True)
    evaluate(s, Block.ENTRY, _sig(), SETTINGS, U)
    on_pre_reject(s, Block.ENTRY, mono=100.5, settings=SETTINGS, reason="LS 02752 증거금부족")
    assert s.entry.last_reject == "선주문 거부(1/3): LS 02752 증거금부족"
    evaluate(s, Block.ENTRY, _sig(mono=200.0), SETTINGS, U)
    on_pre_ack(s, Block.ENTRY, "9")
    assert s.entry.last_reject == ""  # 접수됐으면 거부 표시 끝
    s.entry.reject_streak = 2
    on_pre_reject(s, Block.ENTRY, mono=201.0, settings=SETTINGS, reason="LS 02752 증거금부족")
    # 글은 결정 96(2026-12-07)으로 "세트 중지" → "진입 중지"(거부된 쪽만 중지)
    assert s.entry.last_reject.startswith("선주문 거부 연속 3회 → 진입 중지: LS 02752")
    assert not s.entry.running and not s.exit.running and s.entry.status is LegStatus.HALTED
    # 해제하면 거부 표시도 사라진다(사용자 2026-09-18: 재개 뒤에도 상태줄에 남아 있었음)
    release_halt(s, Block.ENTRY)
    assert s.entry.last_reject == "" and s.entry.last_reject_at == ""
    # 거부 1회 표시 중 실행을 껐다 켜도 지워진다(새 주문이 안 나가는 줄은 접수가 없어 영영 남았음)
    s5 = _set()
    set_running(s5, Block.ENTRY, True)
    evaluate(s5, Block.ENTRY, _sig(), SETTINGS, U)
    on_pre_reject(s5, Block.ENTRY, mono=100.5, settings=SETTINGS, reason="LS 02297 잔고 없음")
    assert s5.entry.last_reject.startswith("선주문 거부(1/3)")
    set_running(s5, Block.ENTRY, False)
    set_running(s5, Block.ENTRY, True)
    assert s5.entry.last_reject == ""


def test_place_pre_keeps_hl_est_of_post_side_for_fill_comparison() -> None:
    # 사용자 2026-09-14: 선주문 발주 시점 HL est(후주문 방향)를 들고 있다가 후주문 체결가와
    # 비교한다. 정방향 진입 = 후주문 HL 매도 → 매수호가창 est(hl_est_bid). 재발주면 새 값으로.
    s = _set()
    set_running(s, Block.ENTRY, True)
    acts = evaluate(s, Block.ENTRY, _sig(), SETTINGS, U)
    assert [a.kind for a in acts] == ["place_pre"] and s.entry.pre_est == 191.88
    on_pre_ack(s, Block.ENTRY, "1")
    evaluate(s, Block.ENTRY, _sig(hl_disp_bid=0.03), SETTINGS, U)  # 역산가 변경 → 취소
    on_pre_cancelled(s, Block.ENTRY, mono=101.0, settings=SETTINGS)
    acts = evaluate(s, Block.ENTRY, _sig(mono=102.0, hl_disp_bid=0.03, hl_est_bid=195.5),
                    SETTINGS, U)
    assert [a.kind for a in acts] == ["place_pre"] and s.entry.pre_est == 195.5


def test_fill_before_cancel_confirmation_does_not_freeze_in_delay() -> None:
    # 실측 2026-09-11 오후: 역산가 변경으로 취소를 보냈는데 취소보다 체결이 먼저(LS는 취소를 01433
    # 거부) → 후주문까지 잡혀 판이 끝났는데 '취소 확인 대기' 표시가 남아 딜레이대기('쉼')에서 영영
    # 못 나옴. 선주문이 끝나면(체결·취소·거부) 그 표시도 지워야 한다.
    s = _set()
    set_running(s, Block.ENTRY, True)
    acts = evaluate(s, Block.ENTRY, _sig(), SETTINGS, U)
    assert [a.kind for a in acts] == ["place_pre"] and s.entry.pre_price == 201_000.0
    on_pre_ack(s, Block.ENTRY, "1")
    acts = evaluate(s, Block.ENTRY, _sig(hl_disp_bid=0.03, sf_asks=[(204_500.0, 5)]),
                    SETTINGS, U)  # 역산가 204,000(매도1 204,500 → 메이커 자리, 결정 58)
    assert [a.kind for a in acts] == ["cancel_pre"] and s.entry.replace_pending
    on_pre_fill(s, Block.ENTRY, 10, 201_000.0, mono=101.0)                # 취소 전에 전량 체결
    assert s.entry.status is LegStatus.POST_PENDING
    acts = on_post_fill(s, Block.ENTRY, 100.0, 1184.0, 1356.0, 102.0, SETTINGS)
    assert acts == [] and s.entry.status is LegStatus.SETTLE_DELAY
    assert not s.entry.replace_pending                                    # 판 끝 → 표시 정리
    acts = evaluate(s, Block.ENTRY, _sig(mono=104.0), SETTINGS, U)        # 딜레이 지남
    assert s.entry.block_reason != "후주문/취소 확인 대기"
    assert [a.kind for a in acts] == ["place_pre"]                        # 다음 판 진행


def test_reverse_entry_is_sf_sell_hl_buy_with_flipped_gates() -> None:
    # exec §7A(2026-09-14): 역방향 진입 = SF 매도 → HL 매수. G5는 매도호가창 S괴리 < +HP/-S,
    # G6는 HL 매도호가창 est·주문단위 올림·한계 (상대매수N호가+1틱)(1+범위) 이하. RT는 −쪽으로,
    # SF 순잔고 −, HL 순잔고 +. 화면 RT는 −값 그대로.
    s = AutoMSet(target_qty=100, per_qty=10, switch_delay_s=30, en_sf=0.005, en_s=0.005,
                 ex_sf=-0.001, reverse=True, pre_tick=500)
    assert s.entry.pre_side is Side.SELL and s.entry.post_side is Side.BUY
    assert s.exit.pre_side is Side.BUY and s.exit.post_side is Side.SELL
    set_running(s, Block.ENTRY, True)
    # (역방향 G5 S괴리 필터도 결정 71로 삭제 — s_spread_exit 값은 판정에 안 쓰임)
    # 통과: 역산가 = 200,000×(1 − 2.0% − 0.5%) = 195,000 → 주문단위 500 올림 195,000; 한계(매도) =
    # (매수1호가 198,500 + 500) × 1.004 = 199,796 → 195,000 ≤ 한계. 다만 매수1호가(198,500) 안쪽이라
    # 범위 시작 199,000으로 되돌려 메이커로 건다(결정 58, 사용자 2026-09-30)
    acts = evaluate(s, Block.ENTRY, _sig(s_spread_exit=-0.01, hl_disp_ask=-0.02), SETTINGS, U)
    assert [a.kind for a in acts] == ["place_pre"]
    assert acts[0].side is Side.SELL and acts[0].qty == 10 and acts[0].price == 199_000
    assert "범위 199,000~199,796" in s.entry.block_reason
    assert "메이커 보정 195,000→199,000" in s.entry.block_reason
    # 역산가가 한계보다 높으면(너무 비싸게 팔려고 물러남) 범위 밖
    on_pre_ack(s, Block.ENTRY, "R1")
    evaluate(s, Block.ENTRY, _sig(s_spread_exit=-0.01, hl_disp_ask=0.03), SETTINGS, U)
    assert "G6 범위 밖" in s.entry.block_reason
    # 체결: SF 매도 4계약 → 후주문 HL 매수 40, RT −4, SF 순잔고 −4
    evaluate(s, Block.ENTRY, _sig(s_spread_exit=-0.01, hl_disp_ask=-0.02), SETTINGS, U)
    acts = on_pre_fill(s, Block.ENTRY, 4, 195_000.0, mono=101.0)
    assert [a.kind for a in acts] == ["place_post"] and acts[0].side is Side.BUY
    assert acts[0].qty == 40 and s.rt == -4 and s.sf_net == -4 and s.held == 4
    assert s.fill_diff == -40  # 후주문 대기 중 — SF −4×10 + HL 0
    acts = on_post_fill(s, Block.ENTRY, 40.0, 1190.0, 1356.1, 102.0, SETTINGS)
    assert s.hl_net == 40 and s.fill_diff == 0 and s.entry.post_pending == 0
    assert acts == [] and s.entry.status is LegStatus.PRE_PARTIAL  # 선주문 6계약 아직 걸림
    # 역방향 청산 = SF 매수 → HL 매도, 수량 Min(1회, RT×−1) = 4, RT는 0 쪽으로
    set_running(s, Block.EXIT, True)
    acts = evaluate(s, Block.EXIT, _sig(mono=140.0), SETTINGS, U)  # 전환대기 30초 지난 뒤
    assert [a.kind for a in acts] == ["place_pre"] and acts[0].side is Side.BUY
    assert acts[0].qty == 4 and acts[0].price == 201_000  # 정방향 진입과 같은 계산(내림·하한)
    on_pre_ack(s, Block.EXIT, "R2")
    on_pre_fill(s, Block.EXIT, 4, 201_000.0, mono=141.0)
    assert s.rt == 0 and s.sf_net == 0
    on_post_fill(s, Block.EXIT, 40.0, 1184.0, 1355.9, 142.0, SETTINGS)
    assert s.hl_net == 0 and s.fill_diff == 0


def test_reverse_sets_and_risk_round_trip_through_dict() -> None:
    # 책의 역방향 3세트(rev_sets)·리스크방지 역방향 값이 저장·복원되고, 복원된 세트는 reverse 유지
    from dataclasses import asdict

    from kp_arb.auto_m import AutoMScreen, autom_from_dict

    screen = AutoMScreen()
    book = screen.book(U)
    # 세트 수: 정방향 8·역방향 4(사용자 확정 2026-09-16, 전엔 4·2)
    assert len(book.sets) == 8 and len(book.rev_sets) == 4
    assert all(s.reverse and s.entry.reverse for s in book.rev_sets)
    assert len(book.all_sets()) == 12 and book.sets_of(True) is book.rev_sets
    book.rev_sets[1].target_qty, book.rev_sets[1].rt, book.rev_sets[1].sf_net = 7, -3, -3
    book.rev_sets[1].en_sf = -0.015
    screen.risk_rev_en, screen.risk_rev_gap = 0.004, 0.002
    screen.settings_stock.hl_trade_trigger = True  # HL 체결 판정 계기(결정 63) — 상품별 저장
    raw = asdict(screen)
    restored = AutoMScreen()
    assert restored.settings.hl_trade_trigger is False  # 기본 해제
    autom_from_dict(restored, raw)
    assert restored.settings_stock.hl_trade_trigger and not restored.settings.hl_trade_trigger
    r = restored.book(U).rev_sets[1]
    assert (r.target_qty, r.rt, r.sf_net, r.en_sf) == (7, -3, -3, -0.015) and r.reverse
    assert r.held == 3 and restored.book(U).sets[1].target_qty == 0
    assert (restored.risk_rev_en, restored.risk_rev_ex, restored.risk_rev_gap) == (
        0.004, 0.0, 0.002)


def test_limit_uses_market_tick_not_order_unit() -> None:
    # 사용자 확정 2026-09-08: 한계의 "상대1호가 − 1틱"에서 1틱은 시세 호가단위(20만 원대 500),
    # 선주문 주문단위(설정 3,000)는 역산가를 주문 단위로 맞출 때만. 매도1호가 201,500 →
    # 한계 (201,500 − 500) × 0.996 = 200,196 (옛 계산은 3,000을 빼 197,706).
    s = _set()
    set_running(s, Block.ENTRY, True)
    acts = evaluate(s, Block.ENTRY, _sig(), SETTINGS, U)
    assert [a.kind for a in acts] == ["place_pre"]
    # 로그엔 범위의 시작호가(상대1호가 − 1틱 = 201,000)와 한계를 함께(사용자 2026-09-11)
    assert "범위 201,000~200,196" in s.entry.block_reason
    assert "호가단위 500" in s.entry.block_reason
    # 발주 근거에 그때의 SF 1호가·환율(사용자 2026-09-11) + HL 1호가·est(후주문 방향, 2026-09-14)
    assert "매수1 198,500 매도1 201,500 환율 1,349.60" in s.entry.block_reason
    # 진입 후주문 = HL 매도 → 매수호가창 est(191.88)
    assert "HL 매수1 191.9 매도1 191.95 est 191.88" in s.entry.block_reason
    # 청산 후주문 = HL 매수 → 매도호가창 est(191.97) — 같은 근거 줄 형식
    s2 = _set(pre_tick=500)
    s2.rt = 10
    set_running(s2, Block.EXIT, True)
    evaluate(s2, Block.EXIT, _sig(hl_disp_ask=-0.02), SETTINGS, U)  # 196,500 → 199,000 ≤ 한계
    assert s2.exit.block_reason.startswith("통과")
    assert "HL 매수1 191.9 매도1 191.95 est 191.97" in s2.exit.block_reason
    assert "주문단위 3000" in s.entry.block_reason  # 역산가 반올림 단위는 그대로 설정값


def test_gate_cancel_is_sent_once_until_confirmed() -> None:
    # 실측 2026-09-08: G2로 막힌 채 매 틱 취소를 다시 보내 0.2초에 3번 나감 → 확인 올 때까지 1번만.
    s = _set()
    set_running(s, Block.ENTRY, True)
    evaluate(s, Block.ENTRY, _sig(), SETTINGS, U)
    on_pre_ack(s, Block.ENTRY, "7244")
    off = _sig(mono=101, now=datetime(2026, 9, 4, 16, 0))
    assert [a.kind for a in evaluate(s, Block.ENTRY, off, SETTINGS, U)] == ["cancel_pre"]
    assert evaluate(s, Block.ENTRY, _sig(mono=101.1, now=off.now), SETTINGS, U) == []  # 재전송 없음
    assert evaluate(s, Block.ENTRY, _sig(mono=101.2, now=off.now), SETTINGS, U) == []
    on_pre_cancelled(s, Block.ENTRY, mono=102, settings=SETTINGS)  # 확인 → 표시 정리
    assert not s.entry.cancel_sent and s.entry.pre_order_id is None
    evaluate(s, Block.ENTRY, _sig(mono=103), SETTINGS, U)  # 다시 시간 안 → 새 선주문
    on_pre_ack(s, Block.ENTRY, "7245")
    assert [a.kind for a in evaluate(s, Block.ENTRY, _sig(mono=104, now=off.now), SETTINGS, U)] \
        == ["cancel_pre"]  # 새 주문은 다시 1번 취소 가능


def test_cancel_waits_for_data_and_alarms_only_on_repeated_rejects() -> None:
    # exec ㅂ3(사용자 2026-10-01, 결정 61): 취소를 보낸 뒤에는 **시간으로 다시 보내지 않는다** —
    # 통보가 올 때까지 기다린다(옛 "3초 안에 확인 없으면 재전송"은 폐기). 다시 보내는 것은 취소
    # 요청이 거부돼 표시가 되돌려진 때뿐이고, 그렇게 보낸 횟수가 3회를 넘으면 한 번 알람(alarm) —
    # 상태줄 "취소실패", 사람이 수동 취소.
    from kp_arb.auto_m import CANCEL_ALARM_TRIES, on_pre_cancel_failed

    s = _set()
    set_running(s, Block.ENTRY, True)
    s.entry.pre_qty = 1
    on_pre_ack(s, Block.ENTRY, "7001")
    acts = set_running(s, Block.ENTRY, False)                  # 끔 → 취소 1회
    assert [a.kind for a in acts] == ["cancel_pre"] and s.entry.cancel_tries == 1
    for mono in (101.0, 103.0, 160.0, 4000.0):                 # 아무리 지나도 재전송 없음
        assert evaluate(s, Block.ENTRY, _sig(mono=mono), SETTINGS, U) == []
    assert s.entry.cancel_tries == 1 and s.entry.cancel_sent and not s.entry.cancel_alarmed
    kinds: list[str] = []
    while s.entry.cancel_tries <= CANCEL_ALARM_TRIES:          # 취소 거부 → 다음 판정에서 다시
        on_pre_cancel_failed(s, Block.ENTRY)
        kinds += [a.kind for a in evaluate(s, Block.ENTRY, _sig(mono=4001.0), SETTINGS, U)]
    assert kinds == ["cancel_pre", "cancel_pre", "cancel_pre", "alarm"]  # 4회째에 알람 한 번
    assert s.entry.cancel_alarmed and s.entry.pre_order_id == "7001"
    on_pre_cancel_failed(s, Block.ENTRY)                       # 그 뒤 거부에도 다시, 알람은 한 번뿐
    again = evaluate(s, Block.ENTRY, _sig(mono=4002.0), SETTINGS, U)
    assert [a.kind for a in again] == ["cancel_pre"]
    on_pre_cancelled(s, Block.ENTRY, mono=4003.0, settings=SETTINGS)  # 확정 → 표시 전부 정리
    assert s.entry.cancel_tries == 0 and not s.entry.cancel_alarmed and not s.entry.cancel_sent
    # 접수 때 보낸 취소(발주 응답 전에 실행 끔)도 같다 — 그 뒤 판정에서 다시 보내지 않는다
    s2 = _set()
    set_running(s2, Block.ENTRY, True)
    s2.entry.status, s2.entry.pre_qty = LegStatus.PRE_RESTING, 1
    set_running(s2, Block.ENTRY, False)
    assert [a.kind for a in on_pre_ack(s2, Block.ENTRY, "7002")] == ["cancel_pre"]
    assert evaluate(s2, Block.ENTRY, _sig(mono=200.0), SETTINGS, U) == []
    assert evaluate(s2, Block.ENTRY, _sig(mono=203.0), SETTINGS, U) == []


def test_accum_matched_uses_smaller_side() -> None:
    # 사용자 확정 2026-09-08: 매매결과 수량은 LS·HL 누적 체결량 중 적은 쪽(SF 1 = HL 10).
    acc = Accum(hl_qty=0.588, hl_px_sum=0.588 * 1313.1, fx_sum=0.588 * 1340.0,
                sf_qty=1, sf_px_sum=1_836_000.0)
    assert acc.matched_hl() == pytest.approx(0.588) and acc.matched_sf() == pytest.approx(0.0588)
    full = Accum(hl_qty=40.0, hl_px_sum=40 * 1184.0, fx_sum=40 * 1356.0, sf_qty=4,
                 sf_px_sum=4 * 1_602_000.0)
    assert full.matched_hl() == 40 and full.matched_sf() == 4
    more_hl = Accum(hl_qty=45.0, hl_px_sum=45 * 1184.0, fx_sum=45 * 1356.0, sf_qty=4,
                    sf_px_sum=4 * 1_602_000.0)
    assert more_hl.matched_hl() == 40  # HL이 더 많아도 SF 4계약(=40) 기준


def test_block_reason_records_gate_and_basis() -> None:
    # 판정 근거 한 줄 — 어느 게이트에서 막혔는지·통과 시 역산가 계산 근거(로그는 바뀔 때만).
    s = _set()
    assert evaluate(s, Block.ENTRY, _sig(), SETTINGS, U) == []
    assert s.entry.block_reason.startswith("G1")
    set_running(s, Block.ENTRY, True)
    evaluate(s, Block.ENTRY, _sig(now=datetime(2026, 9, 4, 16, 0)), SETTINGS, U)
    assert s.entry.block_reason.startswith("G2")
    evaluate(s, Block.ENTRY, _sig(hl_disp_bid=-0.01), SETTINGS, U)
    assert "G6 범위 밖" in s.entry.block_reason and "범위 201,000~200,196" in s.entry.block_reason
    evaluate(s, Block.ENTRY, _sig(), SETTINGS, U)
    assert s.entry.block_reason.startswith("통과") and "201,000" in s.entry.block_reason
    on_pre_ack(s, Block.ENTRY, "1")
    evaluate(s, Block.ENTRY, _sig(mono=101), SETTINGS, U)
    assert s.entry.block_reason.startswith("유지")


def test_switch_delay_and_exit_leg() -> None:
    # 청산: SF 매도(올림) — 직전 진입 체결 뒤 전환딜레이 30초 동안 안 냄, 수량 Min(1회, RT)
    s = _set(rt=3, last_entry_fill_mono=100.0)
    set_running(s, Block.EXIT, True)
    assert evaluate(s, Block.EXIT, _sig(mono=110), SETTINGS, U) == []
    # 매도 한계 = (상대매수1호가 + 1틱)×(1+범위): 매수1호가 198,500이면 202,306 < 204,000 → 안 냄
    assert evaluate(s, Block.EXIT, _sig(mono=131), SETTINGS, U) == []
    acts = evaluate(s, Block.EXIT, _sig(mono=132, sf_bids=[(203_000.0, 4)]), SETTINGS, U)
    assert [(a.kind, a.side, a.qty, a.price) for a in acts] == [
        ("place_pre", Side.SELL, 3, 204_000.0)]  # 200,000×(1+0.01+0.001)=202,200 → 올림 204,000
    on_pre_ack(s, Block.EXIT, "9")
    on_pre_fill(s, Block.EXIT, 3, 204_000.0, mono=132)
    on_post_fill(s, Block.EXIT, 30, 1190.0, 1357.0, mono=133, settings=SETTINGS)
    assert s.rt == 0 and s.last_exit_fill_mono == 133
    # 진입은 이제 직전 청산 뒤 30초 전환대기
    set_running(s, Block.ENTRY, True)
    assert evaluate(s, Block.ENTRY, _sig(mono=140), SETTINGS, U) == []


def test_halts_and_running_off() -> None:
    s = _set()
    set_running(s, Block.ENTRY, True)
    evaluate(s, Block.ENTRY, _sig(), SETTINGS, U)
    on_pre_ack(s, Block.ENTRY, "1")
    on_pre_fill(s, Block.ENTRY, 10, 201_000.0, mono=101)
    acts = on_post_reject(s, Block.ENTRY, "insufficient margin")
    assert s.entry.status is LegStatus.HALTED and [a.kind for a in acts] == ["halt", "notify"]
    assert evaluate(s, Block.ENTRY, _sig(mono=102), SETTINGS, U) == []  # 중지는 사람이 풀어야
    release_halt(s, Block.ENTRY)
    assert s.entry.status is LegStatus.IDLE and not s.entry.running

    # 실행 끔 → 미체결 취소, 포지션 유지 / 선주문 거부 → 딜레이 뒤 재시도
    set_running(s, Block.ENTRY, True)
    evaluate(s, Block.ENTRY, _sig(mono=103), SETTINGS, U)
    on_pre_ack(s, Block.ENTRY, "2")
    assert [a.kind for a in set_running(s, Block.ENTRY, False)] == ["cancel_pre"]
    on_pre_cancelled(s, Block.ENTRY, mono=104, settings=SETTINGS)
    assert s.entry.status is LegStatus.IDLE
    set_running(s, Block.ENTRY, True)
    evaluate(s, Block.ENTRY, _sig(mono=105), SETTINGS, U)
    on_pre_reject(s, Block.ENTRY, mono=106, settings=SETTINGS)
    assert s.entry.status is LegStatus.SETTLE_DELAY
    # 체결차 판정(후주문 대기 없음) — 한도 = 1회주문수량×10 = 100(사용자 확정 2026-09-10)
    s2 = _set()
    set_running(s2, Block.ENTRY, True)
    assert halt_if_unhedged(s2, Block.ENTRY, 10) == [] and s2.fill_diff == 10  # 한도 미만 → 계속
    assert [a.kind for a in halt_if_unhedged(s2, Block.ENTRY, 100)] == ["halt", "notify"]
    assert halt_if_unhedged(_set(), Block.ENTRY, 0) == []


def test_accum_sprd_matches_excel_i25() -> None:
    # 엑셀 메인 I25: (환×HL − S현재가)/S현재가 − (SF − SF이론가)/SF이론가
    # S현재가·SF이론가도 후주문 체결 시점 값의 HL 수량 가중평균(사용자 확정 2026-09-10) — 고정값.
    acc = Accum()
    acc.hl_qty, acc.hl_px_sum, acc.fx_sum = 40, 1083.5 * 40, 1413.0 * 40
    acc.sf_qty, acc.sf_px_sum = 4, 1_529_000 * 4
    stock, theory = 1_520_000.0, 1_525_000.0
    acc.s_px_sum, acc.theory_sum, acc.ref_qty = stock * 40, theory * 40, 40
    want = (1413.0 * 1083.5 - stock) / stock - (1_529_000 - theory) / theory
    assert acc.sprd() == pytest.approx(want)
    assert Accum().sprd() is None
    no_ref = Accum(hl_qty=40, hl_px_sum=1083.5 * 40, fx_sum=1413.0 * 40,
                   sf_qty=4, sf_px_sum=1_529_000 * 4)
    assert no_ref.sprd() is None  # 체결 시점 시세가 없었으면 계산 불가(실시간으로 대체 안 함)
    # 옛 누적(기준값 없음, ref_qty 0)에 새 판이 붙으면 분모는 기록된 수량(ref_qty)만 — 안 섞임
    pend = Accum(hl_qty=10, hl_px_sum=1083.5 * 10, fx_sum=1413.0 * 10, sf_qty=1,
                 sf_px_sum=1_529_000, s_px_sum=stock * 10, theory_sum=theory * 10, ref_qty=10)
    no_ref.add_round(pend)
    assert no_ref.hl_qty == 50 and no_ref.ref_qty == 10
    assert no_ref.s_avg() == stock and no_ref.theory_avg() == theory
    acc.clear()
    assert acc.hl_qty == 0 and acc.sf_qty == 0 and acc.s_px_sum == 0 and acc.ref_qty == 0


def test_sprd_is_fixed_at_post_fill_time_not_live() -> None:
    # 사용자 2026-09-10: "매매결과 Sprd가 계속 바뀐다" → 체결 시점 S현재가·SF이론가로 고정.
    # 두 판의 체결 시점 시세가 달라도 각 판 값의 HL 수량 가중평균으로 굳고, 뒤의 시세와 무관.
    s = _set()
    set_running(s, Block.ENTRY, True)
    evaluate(s, Block.ENTRY, _sig(), SETTINGS, U)
    on_pre_ack(s, Block.ENTRY, "1")
    on_pre_fill(s, Block.ENTRY, 10, 201_000.0, mono=101)
    on_post_fill(s, Block.ENTRY, 100, 1184.0, 1356.0, mono=102, settings=SETTINGS,
                 stock_last=199_000.0, sf_theory=200_000.0)
    acc = s.entry.acc
    assert acc.s_avg() == 199_000.0 and acc.theory_avg() == 200_000.0
    first = acc.sprd()
    assert first == pytest.approx((1356.0 * 1184.0 - 199_000) / 199_000
                                  - (201_000 - 200_000) / 200_000)
    # 다음 판(딜레이 뒤): 체결 시점 시세가 다름 → 가중평균으로 섞임
    evaluate(s, Block.ENTRY, _sig(mono=104), SETTINGS, U)
    on_pre_ack(s, Block.ENTRY, "2")
    on_pre_fill(s, Block.ENTRY, 10, 201_000.0, mono=105)
    on_post_fill(s, Block.ENTRY, 100, 1184.0, 1356.0, mono=106, settings=SETTINGS,
                 stock_last=201_000.0, sf_theory=202_000.0)
    assert acc.s_avg() == 200_000.0 and acc.theory_avg() == 201_000.0
    assert acc.sprd() != first and acc.sprd() == acc.sprd()  # 이후 시세와 무관하게 같은 값


def test_price_offset_shifts_order_unit_grid() -> None:
    # 사용자 2026-09-15: 주문단위 3,000의 기준점을 세트마다 둔다. 0이면 0·3,000·6,000…, 1,000이면
    # 1,000·4,000·7,000…. 매수 내림·매도 올림은 그대로.
    from kp_arb.auto_m import price_offset_errors, snap_to_unit

    assert snap_to_unit(Side.BUY, 1_797_500, 3000, 0) == 1_797_000
    assert snap_to_unit(Side.SELL, 1_797_500, 3000, 0) == 1_800_000
    assert snap_to_unit(Side.BUY, 1_797_500, 3000, 1000) == 1_795_000
    assert snap_to_unit(Side.SELL, 1_797_500, 3000, 1000) == 1_798_000
    assert snap_to_unit(Side.BUY, 1_798_000, 3000, 1000) == 1_798_000  # 격자 위면 그대로
    assert pre_order_price(Side.BUY, 200_000, 0.01, 0.005, 3000, 1000) == 199_000
    assert pre_order_price(Side.BUY, 200_000, 0.01, 0.005, 3000) == 201_000  # 기본 0 = 옛 결과
    assert price_offset_errors(0, 3000) == [] and price_offset_errors(2999, 3000) == []
    assert "0 이상" in price_offset_errors(-1, 3000)[0]
    assert "미만" in price_offset_errors(3000, 3000)[0]


def test_gate_applies_set_price_offset_and_rejects_off_tick_price() -> None:
    # 시작호가 1,000 → 역산가 201,000이 199,000으로(범위 밖이라 미발주), 근거 줄에 시작호가 표기.
    s = _set(price_offset=1000)
    set_running(s, Block.ENTRY, True)
    assert evaluate(s, Block.ENTRY, _sig(), SETTINGS, U) == []
    assert s.entry.block_reason.startswith("G6 범위 밖 역산가 199,000")
    # 시작호가 250 → 198,250은 시세 호가단위 500에 안 맞아 LS가 거부 → 내지 않고 사유 표시
    s2 = _set(price_offset=250)
    set_running(s2, Block.ENTRY, True)
    assert evaluate(s2, Block.ENTRY, _sig(), SETTINGS, U) == []
    assert "호가단위 500에 안 맞음" in s2.entry.block_reason
    assert "시작호가 250" in s2.entry.block_reason
    # 통과 줄에도 시작호가가 남는다
    s3 = _set()
    set_running(s3, Block.ENTRY, True)
    evaluate(s3, Block.ENTRY, _sig(), SETTINGS, U)
    assert "주문단위 3000 시작호가 0 " in s3.entry.block_reason


def test_price_offset_survives_restore() -> None:
    from kp_arb.auto_m import AutoMBook, _book_from_dict

    book = AutoMBook()
    _book_from_dict(book, {"sets": [{"target_qty": 5, "price_offset": 1000}, {"target_qty": 6}]})
    assert book.sets[0].price_offset == 1000 and book.sets[1].price_offset == 0


def test_restore_recomputes_fill_diff_with_product_ratio() -> None:
    # 운영 11-09 화면: 주식 세트(주식 −80·HL +80 = 완전 헤지)가 재시동 뒤 체결차 −720으로 보임 —
    # 복원이 세트 product가 아직 "sf"(비율 10)일 때 체결차를 계산한 것. 주식은 1:1로 0이어야 한다.
    from kp_arb.auto_m import AutoMBook, _book_from_dict

    stock = AutoMBook()
    _book_from_dict(stock, {"product": "stock", "sets": [{"sf_net": -80, "hl_net": 80.0},
                                                         {"sf_net": -100, "hl_net": 100.0}]})
    assert stock.product == "stock" and stock.sets[0].product == "stock"
    assert stock.sets[0].fill_diff == 0 and stock.sets[1].fill_diff == 0
    sf = AutoMBook()
    _book_from_dict(sf, {"product": "sf", "sets": [{"sf_net": -8, "hl_net": 80.0}]})
    assert sf.sets[0].fill_diff == 0  # 주식선물은 1계약 = HL 10


def test_post_fill_without_fx_is_excluded_from_fx_average() -> None:
    # 사용자 확정 2026-09-15: 환진입가는 원달러선물 1호가 → LS 현물환 → 없음. 없으면 그 체결은
    # 환 없이 쌓여 환평균·Sprd 분모에서 빠진다(0으로 희석하지 않는다).
    from kp_arb.auto_m import Accum

    s = _set()
    s.rt = 1
    on_pre_fill(s, Block.ENTRY, 1, 201_000.0, mono=100)
    on_post_fill(s, Block.ENTRY, 4, 1184.0, None, mono=101, settings=SETTINGS,
                 stock_last=199_000.0, sf_theory=200_000.0)
    assert s.entry.pending.fx_avg() is None and s.entry.pending.fx_qty == 0
    on_post_fill(s, Block.ENTRY, 6, 1184.0, 1356.0, mono=102, settings=SETTINGS,
                 stock_last=199_000.0, sf_theory=200_000.0)
    # 10 = 1 SF × 10이라 판이 끝나 누적으로 합쳐짐 — 분모(fx_qty)는 환이 있던 6만
    acc = s.entry.acc
    assert acc.hl_qty == 10 and acc.fx_qty == 6 and acc.fx_avg() == 1356.0
    # 짝맞춤(중지)으로 합칠 때도 환이 있던 판만 분모에 들어간다
    pend = Accum(hl_qty=10, hl_px_sum=11840.0, fx_sum=1356.0 * 6, fx_qty=6, sf_qty=1,
                 sf_px_sum=201_000.0)
    part = Accum()
    part.add_round(pend, matched_only=True)
    assert part.fx_avg() == 1356.0 and part.fx_qty == part.matched_hl() == 10
    no_fx = Accum(hl_qty=10, hl_px_sum=11840.0, sf_qty=1, sf_px_sum=201_000.0)
    part2 = Accum()
    part2.add_round(no_fx, matched_only=True)
    assert part2.fx_qty == 0 and part2.fx_avg() is None
    none_at_all = Accum(hl_qty=10, hl_px_sum=11840.0)
    assert none_at_all.fx_avg() is None and none_at_all.sprd() is None
    old_saved = Accum(hl_qty=10, hl_px_sum=11840.0, fx_sum=13560.0)  # fx_qty 없는 옛 저장본
    assert old_saved.fx_avg() == 1356.0


def test_missing_judgment_fx_holds_orders_without_halting() -> None:
    # exec 결정 47(사용자 확정 2026-09-28): 판정 환율을 못 구하면(G0) **주문만 안 낸다** — 세트는
    # 실행 상태 그대로, 걸어둔 선주문은 취소, 값이 돌아오면 재개. (옛 09-15 "세트 중지·사람이
    # 해제"는 잠깐의 결측에도 재시작이 번거로워 폐기.)
    s = _set()
    set_running(s, Block.ENTRY, True)
    assert evaluate(s, Block.ENTRY, _sig(fx=None), SETTINGS, U) == []   # 낼 주문 없음
    assert s.entry.running and s.entry.status is not LegStatus.HALTED
    assert s.exit.status is not LegStatus.HALTED
    # 환율이 돌아오면 같은 판정으로 선주문이 나간다(중지·해제 절차 없음)
    acts = evaluate(s, Block.ENTRY, _sig(), SETTINGS, U)
    assert [a.kind for a in acts] == ["place_pre"]
    assert s.entry.status is LegStatus.PRE_RESTING
    # 걸어둔 선주문이 있는 채로 환율이 비면 취소(G2와 같은 대기)
    s.entry.pre_order_id = "77"
    acts = evaluate(s, Block.ENTRY, _sig(fx=None), SETTINGS, U)
    assert [a.kind for a in acts] == ["cancel_pre"]
    assert s.entry.status is not LegStatus.HALTED and s.entry.running
    # 실행이 꺼져 있으면(G1) 환율이 없어도 그냥 대기
    idle = _set()
    assert evaluate(idle, Block.EXIT, _sig(fx=None), SETTINGS, U) == []
    assert idle.exit.status is not LegStatus.HALTED


def test_ls_feed_down_holds_orders_and_cancels_resting() -> None:
    # G0-1(운영 사고 2026-09-29 14:55): xing COM 스레드가 멈춰 LS가 전부 섰는데 (당시 HL선 전략이)
    # HL 주문을 계속 냈다 → LS 피드가 끊김/정지면 주문 안 냄 + 걸어둔 선주문 취소, 세트는 실행 유지,
    # 회복하면 재개.
    s = _set()
    set_running(s, Block.ENTRY, True)
    assert evaluate(s, Block.ENTRY, _sig(ls_feed_ok=False), SETTINGS, U) == []
    assert s.entry.running and s.entry.status is not LegStatus.HALTED
    acts = evaluate(s, Block.ENTRY, _sig(), SETTINGS, U)       # 회복 → 선주문
    assert [a.kind for a in acts] == ["place_pre"]
    s.entry.pre_order_id = "77"
    acts = evaluate(s, Block.ENTRY, _sig(ls_feed_ok=False), SETTINGS, U)
    assert [a.kind for a in acts] == ["cancel_pre"]             # 걸어둔 선주문은 걷는다
    assert s.entry.running and s.entry.status is not LegStatus.HALTED


def test_hl_feed_down_holds_orders_and_cancels_resting() -> None:
    # G0-1 보강(사용자 2026-10-01, 결정 60): LS뿐 아니라 HL 채널이 끊겨도 — 어느 한쪽이라도 끊기면
    # 나가 있는 선주문 취소 후 대기. 세트는 실행 유지, 회복하면 재개.
    s = _set()
    set_running(s, Block.ENTRY, True)
    assert evaluate(s, Block.ENTRY, _sig(hl_feed_ok=False), SETTINGS, U) == []
    assert "HL 피드 끊김" in s.entry.block_reason
    assert s.entry.running and s.entry.status is not LegStatus.HALTED
    acts = evaluate(s, Block.ENTRY, _sig(), SETTINGS, U)       # 회복 → 선주문
    assert [a.kind for a in acts] == ["place_pre"]
    s.entry.pre_order_id = "78"
    acts = evaluate(s, Block.ENTRY, _sig(hl_feed_ok=False), SETTINGS, U)
    assert [a.kind for a in acts] == ["cancel_pre"]
    assert s.entry.running and s.entry.status is not LegStatus.HALTED


def test_wake_times_list_delay_switch_and_resume_deadlines() -> None:
    # 판정은 시세가 올 때만(사용자 2026-10-01, 결정 59) — 시간으로 풀리는 조건은 엔진이 타이머로
    # 판정하도록 끝나는 시각을 알려 준다: 선주문 딜레이 끝 · 전환대기 끝 · 재개 딜레이 끝.
    from kp_arb.auto_m import wake_times

    s = _set()                                    # 전환딜레이 30초
    assert wake_times(s, SETTINGS, None) == []    # 실행 꺼짐 + 대기 → 판정 대상 아님
    set_running(s, Block.ENTRY, True)
    assert wake_times(s, SETTINGS, None) == []    # 감시 중 — 시간으로 풀릴 것이 없다
    on_pre_reject(s, Block.ENTRY, mono=100.0, settings=SETTINGS)  # 거부 → 선주문 딜레이 1초
    assert s.entry.status is LegStatus.SETTLE_DELAY
    assert wake_times(s, SETTINGS, None) == [101.0]
    s.last_exit_fill_mono = 90.0                  # 직전 청산 체결 → 진입은 30초 전환대기
    assert sorted(wake_times(s, SETTINGS, None)) == [101.0, 120.0]
    # 시장 정지·VI가 풀린 시각 + 재개 딜레이(10초)
    assert sorted(wake_times(s, SETTINGS, 95.0)) == [101.0, 105.0, 120.0]
    s.switch_delay_s = 0                          # 전환딜레이 0이면 그 타이머는 없다
    assert sorted(wake_times(s, SETTINGS, None)) == [101.0]


def test_next_edge_s_is_seconds_to_nearest_window_boundary_today() -> None:
    # 주문가능시간 경계(시작·끝)도 타이머로 — 오늘 남은 경계 중 가장 가까운 것까지 남은 초.
    st = AutoMSettings(windows=(("08:30:10", "08:46:20"), ("15:35:30", "15:46:55")))
    assert st.next_edge_s(datetime(2026, 10, 1, 8, 30, 0)) == 10.0     # 첫 구간 시작
    assert st.next_edge_s(datetime(2026, 10, 1, 8, 30, 10)) == 970.0   # 경계 위 → 다음(끝 08:46:20)
    assert st.next_edge_s(datetime(2026, 10, 1, 15, 46, 54, 500_000)) == 0.5
    assert st.next_edge_s(datetime(2026, 10, 1, 15, 46, 55)) is None   # 오늘 남은 경계 없음


def test_price_offset_must_be_multiple_of_market_tick() -> None:
    # 사용자 2026-09-15: 잘못 넣으면(삼성 호가단위 500에 시작호가 100) 저장 때 바로 경고창.
    # 코어 스냅샷 sf_tick(지금 가격대 호가단위)이 있을 때만 검사, 없으면 G6이 잡는다.
    from kp_arb.auto_m import price_offset_errors

    samsung = price_offset_errors(100, 500, 500)[0]  # 실측 15:17 — 삼성 500 호가에 100
    assert "호가단위(500)의 배수" in samsung and "가능한 값: 0" in samsung
    msg = price_offset_errors(500, 3000, 1000)[0]
    assert "호가단위(1,000)의 배수" in msg and "가능한 값: 0, 1,000, 2,000" in msg
    assert price_offset_errors(1000, 3000, 1000) == []
    assert price_offset_errors(500, 1000, 500) == []
    assert price_offset_errors(500, 3000, None) == []  # 시세 없음 → 건너뜀


def test_last_round_snapshot_is_kept_per_leg() -> None:
    # 사용자 목업 2026-09-16: 오른쪽 아래 블록 = 그 방향에서 마지막으로 끝난 한 판의 매매내역.
    # 판이 누적에 합쳐질 때 그 판(pending)을 복사해 두고 순번을 매긴다(세트 간 최근 비교용).
    s = _set()
    assert s.entry.last_round is None
    on_pre_fill(s, Block.ENTRY, 1, 201_000.0, mono=100)
    on_post_fill(s, Block.ENTRY, 10, 1184.0, 1356.0, mono=101, settings=SETTINGS,
                 stock_last=199_000.0, sf_theory=200_000.0)
    lr = s.entry.last_round
    assert lr is not None and lr.hl_qty == 10 and lr.sf_avg() == 201_000.0
    assert lr.fx_avg() == 1356.0 and lr.sprd() == s.entry.acc.sprd()
    seq1 = s.entry.last_round_seq
    on_pre_fill(s, Block.ENTRY, 1, 202_000.0, mono=102)
    on_post_fill(s, Block.ENTRY, 10, 1190.0, 1356.0, mono=103, settings=SETTINGS,
                 stock_last=199_000.0, sf_theory=200_000.0)
    assert s.entry.last_round is not None and s.entry.last_round.sf_avg() == 202_000.0
    assert s.entry.last_round_seq > seq1  # 최근 판이 큰 순번
    assert s.entry.acc.sf_qty == 2  # 누적은 두 판 합


def test_set_pre_tick_overrides_common_unit() -> None:
    # 2026-09-16: 선주문 주문단위를 공통설정(종목별)에서 세트설정으로 — 세트값이 있으면 그것,
    # 0이면 공통설정 종목값(옛 저장본 호환). 역산가 201,000은 3,000 배수·1,000 배수 모두 그대로,
    # HL 괴리 2%면 원값 203,000 → 3,000 내림 201,000 / 1,000 내림 203,000.
    s = _set()
    set_running(s, Block.ENTRY, True)
    acts = evaluate(s, Block.ENTRY, _sig(hl_disp_bid=0.02), SETTINGS, U)
    assert acts[0].price == 201_000.0 and "주문단위 3000" in s.entry.block_reason  # 공통 3,000
    s2 = _set(pre_tick=1000)
    set_running(s2, Block.ENTRY, True)
    acts = evaluate(s2, Block.ENTRY, _sig(hl_disp_bid=0.02, sf_asks=[(203_500.0, 5)]),
                    SETTINGS, U)  # 매도1 203,500 → 203,000은 메이커 자리(결정 58)
    assert acts[0].price == 203_000.0 and "주문단위 1000" in s2.entry.block_reason
    # 호가가 201,500 그대로면 203,000은 상대호가를 넘으므로 201,000(매도1 − 1틱)으로 되돌린다
    s3 = _set(pre_tick=1000)
    set_running(s3, Block.ENTRY, True)
    assert evaluate(s3, Block.ENTRY, _sig(hl_disp_bid=0.02), SETTINGS, U)[0].price == 201_000.0
    assert "메이커 보정 203,000→201,000" in s3.entry.block_reason
    from kp_arb.auto_m import AutoMBook, _book_from_dict

    book = AutoMBook()
    _book_from_dict(book, {"sets": [{"pre_tick": 1000}, {"target_qty": 1}]})
    assert book.sets[0].pre_tick == 1000 and book.sets[1].pre_tick == 0


def _stock_set() -> AutoMSet:
    # 주식 종목 상태(exec §7C): 세트·매매결과에 상품(비율 1)이 전파된 세트
    from kp_arb.auto_m import AutoMBook

    book = AutoMBook(product="stock")
    s = book.sets[0]
    s.target_qty, s.per_qty, s.switch_delay_s = 100, 10, 0
    s.en_s, s.ex_sf = 0.0025, -0.001  # 진입 0.25% / 청산 −0.1%
    s.pre_tick = 100
    return s


def _stock_sig(**kw: object) -> Signals:
    # 주식 100,000원, 매수1호가 100,000·매도1호가 100,100, HL 매수호가창 est 74.30 × 1,350 = 100,305
    base = dict(now=NOW, mono=100.0, sf_spread_entry=None, s_spread_entry=None,
                sf_spread_exit=None, hl_disp_bid=None, hl_disp_ask=None, sf_theory=None,
                stock_last=100_000.0, sf_asks=[(100_100.0, 50), (100_200.0, 30)],
                sf_bids=[(100_000.0, 40)], fx=1350.0, hl_bid1=74.3, hl_ask1=74.4,
                hl_est_bid=74.30, hl_est_ask=74.40, product="stock")
    base.update(kw)
    return Signals(**base)  # type: ignore[arg-type]


def test_stock_book_propagates_product_and_ratio() -> None:
    # 주식 종목 상태는 세트 비율 1(주 1 = HL 1), 상대 상품 KR_STOCK, 매매결과 Sprd 주식 식
    from kp_arb.auto_m import AutoMBook, _book_from_dict
    from kp_arb.domain.enums import Instrument

    book = AutoMBook(product="stock")
    assert book.counterpart is Instrument.KR_STOCK and book.hl_ratio == 1
    s = book.sets[0]
    assert s.product == "stock" and s.hl_ratio == 1 and s.entry.acc.stock and s.entry.acc.ratio == 1
    assert fill_diff(3, -3, 1) == 0 and fill_diff(3, -30) == 0  # 주식 1:1 / 주식선물 1:10
    restored = AutoMBook()
    _book_from_dict(restored, {"product": "stock", "sets": [{"target_qty": 5}]})
    assert restored.product == "stock" and restored.sets[0].hl_ratio == 1
    assert restored.sets[0].entry.pending.ratio == 1


def test_stock_book_credit_defaults_live_in_core() -> None:
    # 2026-09-17 실측: 화면만 아래 2세트를 기본 신용으로 그렸더니 코어에 붙자(코어 값이 원본)
    # 풀렸다. 기본값은 코어 종목 상태에 — 새 주식 종목 상태는 12세트(결정 87, 전엔 5) 중 11·12번
    # 세트 신용, 복원은 저장값 우선, 저장본에 credit이 없는 옛 세트는 기본 규칙. 주식선물 종목
    # 상태는 8세트 전부 False.
    from kp_arb.auto_m import SET_COUNT_FWD, STOCK_SET_ROWS, AutoMBook, _book_from_dict

    book = AutoMBook(product="stock")
    assert len(book.sets) == STOCK_SET_ROWS == 12
    assert [i for i, s in enumerate(book.sets) if s.credit] == [10, 11]
    sf = AutoMBook()
    assert len(sf.sets) == SET_COUNT_FWD == 8 and not any(s.credit for s in sf.sets)
    restored = AutoMBook()
    _book_from_dict(restored, {"product": "stock",
                               "sets": [{"credit": True}, {}, {}, {"credit": False}]})
    assert len(restored.sets) == 12
    assert [i for i, s in enumerate(restored.sets) if s.credit] == [0, 10, 11]


def test_stock_book_restore_from_old_8_set_save_keeps_saved_and_extends() -> None:
    # 결정 87(2026-11-03): 옛 저장본(코어 세트 8개, 4·5번 신용)을 12세트로 복원 — 앞 8개는 저장값
    # 그대로(4·5번 신용 유지), 9~12번은 새 기본(11·12번 신용). 값은 사람이 체크로 맞춘다.
    from kp_arb.auto_m import AutoMBook, _book_from_dict

    saved = [{"target_qty": 100 + i, "credit": i in (3, 4)} for i in range(8)]
    restored = AutoMBook()
    _book_from_dict(restored, {"product": "stock", "sets": saved})
    assert [s.target_qty for s in restored.sets[:8]] == [100 + i for i in range(8)]
    assert all(s.target_qty == 0 for s in restored.sets[8:])
    assert [i for i, s in enumerate(restored.sets) if s.credit] == [3, 4, 10, 11]
    assert all(s.product == "stock" and s.hl_ratio == 1 for s in restored.sets)


def test_credit_code_for_stock_sets() -> None:
    # 결정 40 + 2026-09-17 추측값: 신용 세트 진입 003(융자신규)·청산 101(융자상환), 아니면 000
    from kp_arb.auto_m import Block, credit_code_for

    assert credit_code_for(Block.ENTRY, False) == "000"
    assert credit_code_for(Block.EXIT, False) == "000"
    assert credit_code_for(Block.ENTRY, True) == "003"
    assert credit_code_for(Block.EXIT, True) == "101"


def test_stock_book_market_default_and_restore() -> None:
    # 2026-09-17: 주식 API는 통합 미지원 → 종목 상태에 거래소(krx/nxt) 보관. 주식 기본 NXT(사용자
    # 같은 날), 저장·복원은 저장값 우선, 잘못된 값은 기본으로. 주식선물 종목 상태는 krx(안 씀).
    from kp_arb.auto_m import AutoMBook, _book_from_dict

    assert AutoMBook(product="stock").market == "nxt" and AutoMBook().market == "krx"
    restored = AutoMBook()
    _book_from_dict(restored, {"product": "stock", "market": "krx"})
    assert restored.market == "krx"
    old = AutoMBook()
    _book_from_dict(old, {"product": "stock"})  # 옛 저장본(거래소 없음) → 기본 NXT
    assert old.market == "nxt"
    bad = AutoMBook()
    _book_from_dict(bad, {"product": "stock", "market": "uni"})
    assert bad.market == "nxt"


def test_stock_entry_uses_top_quote_formula_and_one_to_one_hedge() -> None:
    # exec §7C(사용자 확정 2026-09-16/17): 수치 = (H − 매수1호가)/매수1호가 = 0.305% > 0.25% 통과,
    # 주문가 = H/(1+0.25%) = 100,054.9 → 주문단위 100 내림 100,000, 허용범위(매도1호가 100,100 −
    # 1틱 100)×(1−0.4%) = 99,600 이상 → 발주. 체결되면 HL 후주문 = 주수 × 1.
    from kp_arb.auto_m import stock_monitor_value

    s = _stock_set()
    sig = _stock_sig()
    assert abs(stock_monitor_value(sig, Side.SELL) - 0.00305) < 1e-9
    set_running(s, Block.ENTRY, True)
    acts = evaluate(s, Block.ENTRY, sig, SETTINGS, U)
    assert [(a.kind, a.side, a.qty, a.price) for a in acts] == [
        ("place_pre", Side.BUY, 10, 100_000.0)]
    assert "주문가 100,000 = H 100,305/(1+0.250%)" in s.entry.block_reason
    assert "호가단위 100" in s.entry.block_reason
    on_pre_ack(s, Block.ENTRY, "S1")
    acts = on_pre_fill(s, Block.ENTRY, 4, 100_000.0, mono=101)
    assert [(a.kind, a.side, a.qty) for a in acts] == [("place_post", Side.SELL, 4)]  # 1:1
    assert s.entry.post_pending == 4 and s.fill_diff == 4
    on_post_fill(s, Block.ENTRY, 4, 74.3, 1350.0, mono=102, settings=SETTINGS,
                 stock_last=100_000.0, sf_theory=None)
    assert s.rt == 4 and s.fill_diff == 0 and s.entry.post_pending == 0
    # 수치가 낮아도(0.05% < 0.25%) 주식은 **필터 없이** 역산가로 걸어 둔다(사용자 확정 2026-09-18,
    # 주식선물의 S괴리 필터와 다름): H = 74.11×1350 = 100,048 → /1.0025 = 99,799 → 단위 100 내림
    # 99,700 — 매수1호가(100,000) 뒤에 서지만 체결되면 기준값이 보장된다.
    s2 = _stock_set()
    set_running(s2, Block.ENTRY, True)
    acts = evaluate(s2, Block.ENTRY, _stock_sig(hl_est_bid=74.11), SETTINGS, U)
    assert [(a.kind, a.side, a.qty, a.price) for a in acts] == [
        ("place_pre", Side.BUY, 10, 99_700.0)]


def test_stock_sprd_and_halt_limit() -> None:
    # 주식 Sprd = (환×HL평균 − S진입가)/S진입가 한 항 — S는 그 판의 주식 평균 체결가(sf_avg,
    # 사용자 정정 2026-09-28; 옛 S현재가 s_avg는 쓰지 않는다). 중지 한도 = 1회주문수량(주)
    from kp_arb.auto_m import Accum, diff_limit

    s = _stock_set()
    assert diff_limit(s) == 10  # 주식선물이면 100
    acc = Accum(hl_qty=4, hl_px_sum=4 * 74.3, fx_sum=4 * 1350.0, fx_qty=4, sf_qty=4,
                sf_px_sum=4 * 100_000.0, s_px_sum=4 * 101_000.0, ref_qty=4, ratio=1, stock=True)
    assert abs(acc.sprd() - (74.3 * 1350.0 - 100_000.0) / 100_000.0) < 1e-12  # 체결가 기준
    no_fill = Accum(hl_qty=4, hl_px_sum=4 * 74.3, fx_sum=4 * 1350.0, fx_qty=4,
                    s_px_sum=4 * 101_000.0, ref_qty=4, ratio=1, stock=True)
    assert no_fill.sprd() is None  # 주식 체결가가 없으면 계산 불가(현재가로 대체 안 함)
    assert acc.matched_hl() == 4 and acc.matched_sf() == 4
    # 중지 사유 문구의 배수도 상품 비율로(주식 ×1) — 전엔 주식도 "×10"으로 찍혔다(개발 로그 10-01)
    set_running(s, Block.ENTRY, True)
    s.sf_net, s.entry.post_pending = 10, 10.0  # 주식 10주 체결, HL 후주문 10이 통째로 거부됨
    acts = on_post_reject(s, Block.ENTRY, "HL 거부", qty=10.0, mono=100.0, settings=SETTINGS)
    assert "halt" in [a.kind for a in acts]
    assert f"(1회주문수량 {s.per_qty}×1)" in s.entry.halt_reason


def test_stock_post_fill_records_sprd_base_without_sf_theory() -> None:
    # 실측 2026-09-17: 주식은 SF이론가가 없어(None) 후주문 체결 때 S현재가 기준값이 기록되지 않아
    # 누적·마지막 판 Sprd가 "-"였다. 주식은 S현재가만 있으면 기록해 Sprd = (환×HL평균 − S)/S.
    s = _stock_set()
    set_running(s, Block.ENTRY, True)
    on_pre_fill(s, Block.ENTRY, 1, 254_500.0, mono=100)  # 주식 1주 → HL 1계약 대기
    on_post_fill(s, Block.ENTRY, 1, 184.6, 1381.9, mono=101, settings=SETTINGS,
                 stock_last=255_000.0, sf_theory=None)
    acc = s.entry.acc
    assert acc.ref_qty == 1 and acc.s_avg() == 255_000.0
    # Sprd의 S는 주식 평균 체결가(254,500) — S현재가(255,000)가 아님(사용자 정정 2026-09-28)
    assert abs(acc.sprd() - (1381.9 * 184.6 - 254_500.0) / 254_500.0) < 1e-12
    assert s.entry.last_round is not None and s.entry.last_round.sprd() == acc.sprd()
    # 주식선물은 종전대로 둘 다 있어야 기록
    sf = _set()
    set_running(sf, Block.ENTRY, True)
    on_pre_fill(sf, Block.ENTRY, 1, 201_000.0, mono=100)
    on_post_fill(sf, Block.ENTRY, 10, 1184.0, 1356.1, mono=101, settings=SETTINGS,
                 stock_last=199_000.0, sf_theory=None)
    assert sf.entry.acc.ref_qty == 0 and sf.entry.acc.sprd() is None


def test_stock_auction_no_longer_special_for_sf_entry() -> None:
    # 결정 57(동시호가 때 S괴리 비교 생략)은 결정 71(S괴리 필터 자체 삭제)로 뜻이 없어짐 —
    # 동시호가든 아니든, S괴리 값이 있든 없든 기준값(진입SF)만 있으면 낸다. 근거 문구의 '필터
    # 생략' 표시도 없음. 역방향도 같다.
    s = _set()
    set_running(s, Block.ENTRY, True)
    acts = evaluate(s, Block.ENTRY, _sig(s_spread_entry=0.001, stock_auction=True),
                    SETTINGS, U)
    assert [a.kind for a in acts] == ["place_pre"]
    assert "필터 생략" not in s.entry.block_reason and "G5" not in s.entry.block_reason
    s2 = _set()
    set_running(s2, Block.ENTRY, True)
    assert evaluate(s2, Block.ENTRY, _sig(s_spread_entry=None), SETTINGS, U)[0].kind \
        == "place_pre"
    # 진입SF 기준값이 없으면 안 낸다(역산가를 못 구함)
    s3 = _set(en_sf=None)
    set_running(s3, Block.ENTRY, True)
    assert evaluate(s3, Block.ENTRY, _sig(), SETTINGS, U) == []
    assert "G5 진입SF 기준값 없음" in s3.entry.block_reason
    r = AutoMSet(target_qty=100, per_qty=10, switch_delay_s=30, en_sf=0.005, en_s=0.005,
                 ex_sf=-0.001, reverse=True, pre_tick=500)
    set_running(r, Block.ENTRY, True)
    acts = evaluate(r, Block.ENTRY, _sig(s_spread_exit=0.02, hl_disp_ask=-0.02), SETTINGS, U)
    assert [a.kind for a in acts] == ["place_pre"]  # 옛 역방향 G5 미달값이어도 낸다


def test_maker_start_keeps_order_inside_range_start() -> None:
    # 결정 58: 범위 시작(상대N호가 ∓ 1틱)이 안쪽 경계 — 매도는 그 이상, 매수는 그 이하로만.
    # 순수 함수.
    from kp_arb.auto_m import maker_start

    # 주문단위 500(= 시세 호가단위)이면 범위 시작 그대로
    assert maker_start(Side.SELL, 270_000.0, 270_500.0, 500) == 270_500.0  # 매수1과 같음 → 한 틱
    assert maker_start(Side.SELL, 271_000.0, 270_500.0, 500) == 271_000.0  # 이미 바깥 → 그대로
    assert maker_start(Side.BUY, 204_000.0, 201_000.0, 500) == 201_000.0   # 매도1 넘음 → 한 틱 아래
    assert maker_start(Side.BUY, 199_000.0, 201_000.0, 500) == 199_000.0
    # 결정 66(사용자 2026-10-01): 되돌린 자리도 세트의 주문단위 격자(시작호가 + k×주문단위)에 —
    # 매도는 범위 시작 위쪽 첫 격자, 매수는 아래쪽 첫 격자. 하이닉스 운영 설정(주문단위 2,000,
    # 시작호가 0/1,000)이면 두 세트가 보정 뒤에도 서로 다른 자리에 선다.
    assert maker_start(Side.SELL, 1_598_000.0, 1_601_000.0, 2000, 0) == 1_602_000.0
    assert maker_start(Side.SELL, 1_599_000.0, 1_601_000.0, 2000, 1000) == 1_601_000.0
    assert maker_start(Side.BUY, 1_606_000.0, 1_603_000.0, 2000, 0) == 1_602_000.0
    assert maker_start(Side.BUY, 1_605_000.0, 1_603_000.0, 2000, 1000) == 1_603_000.0
    assert maker_start(Side.SELL, 270_000.0, 270_500.0, 3000) == 273_000.0
    # 범위 시작과 같은 값은 안쪽이 아니다 — 그대로(이미 격자 위)
    assert maker_start(Side.SELL, 1_602_000.0, 1_602_000.0, 2000, 0) == 1_602_000.0


def test_maker_correction_snaps_to_order_unit_and_respects_limit() -> None:
    # 결정 66: 보정한 주문가를 주문단위에 맞춘 뒤 한계를 본다. 매수1호가 198,500 → 범위 시작
    # 199,000(호가단위 500). 범위 1%면 한계 199,000 × 1.01 = 200,990.
    wide = AutoMSettings(windows=(("09:00:00", "15:20:00"),), pre_range=0.01)
    sig = _sig(hl_disp_ask=-0.02)  # 청산(SF 매도) 역산가 196,200 — 매수1호가 안쪽
    a = _set(pre_tick=2000)                        # 격자 …198,000·200,000…
    b = _set(pre_tick=2000, price_offset=1000)     # 격자 …197,000·199,000·201,000…
    for s in (a, b):
        s.rt = 10
        set_running(s, Block.EXIT, True)
    acts_a = evaluate(a, Block.EXIT, sig, wide, U)
    acts_b = evaluate(b, Block.EXIT, sig, wide, U)
    assert acts_a[0].price == 200_000.0 and "메이커 보정 198,000→200,000" in a.exit.block_reason
    assert acts_b[0].price == 199_000.0 and "메이커 보정 197,000→199,000" in b.exit.block_reason
    # 범위가 좁아(0.4% → 한계 199,796) 격자에 맞춘 200,000이 한계를 넘으면 내지 않는다
    c = _set(pre_tick=2000)
    c.rt = 10
    set_running(c, Block.EXIT, True)
    assert evaluate(c, Block.EXIT, sig, SETTINGS, U) == []
    assert "G6 범위 밖 역산가 198,000 메이커 보정 198,000→200,000" in c.exit.block_reason


def test_pick_repay_loan_oldest_first_minus_reserved() -> None:
    # 결정 78(사용자 2026-10-15): 상환은 오래된 대출일부터 그 대출일의 쓸 수 있는 잔량만큼. 쓸 수
    # 있는 잔량 =
    # 조회 잔량 − 걸린 상환 미체결·발주 중 수량(reserved). 전부 0 이하면 빈칸(LS 거부 → 결정 29).
    from kp_arb.auto_m import pick_repay_loan

    loans = [("20260917", 10.0), ("20260915", 2.0)]          # 정렬 전 순서는 무관
    assert pick_repay_loan(loans, {}, 4) == ("20260915", 2)   # 오래된 것부터, 잔량 2만큼
    assert pick_repay_loan(loans, {}, 1) == ("20260915", 1)   # 잔량이 넉넉하면 판정 수량 그대로
    assert pick_repay_loan(loans, {"20260915": 2}, 4) == ("20260917", 4)   # 미체결이 다 차지 → 다음
    assert pick_repay_loan(loans, {"20260915": 1}, 4) == ("20260915", 1)   # 남은 1만
    assert pick_repay_loan(loans, {"20260915": 2, "20260917": 10}, 4) == ("", 4)  # 전부 참 → 대기
    assert pick_repay_loan([], {}, 3) == ("", 3)
    assert pick_repay_loan([("20260915", 0.0)], {}, 3) == ("", 3)
    # 두 세트가 같은 틱에 잔량 3을 나눠 갖는 모양: 첫 세트 2 예약 → 둘째는 1
    assert pick_repay_loan([("20260915", 3.0)], {}, 2) == ("20260915", 2)
    assert pick_repay_loan([("20260915", 3.0)], {"20260915": 2}, 2) == ("20260915", 1)


def test_stock_trade_slots_market_and_conflicts() -> None:
    # 결정 80(사용자 2026-10-15): 주식 주문가능시간 4구간 — 구간마다 사용·시작~끝·거래소. 지금
    # 시각이 든 사용 구간의 거래소로 선주문이 나간다. 사용 구간이 겹치면(거래소가 달라 어디로 낼지
    # 모름) 저장 거부.
    from datetime import time as _t

    from kp_arb.auto_m import TradeSlot, active_slot, default_stock_slots, slot_conflicts

    slots = (TradeSlot(True, "08:00:05", "08:50:00", "nxt"),
             TradeSlot(True, "09:00:00", "15:20:00", "krx"),
             TradeSlot(False, "15:40:00", "20:00:00", "nxt"),   # 꺼진 구간은 무시
             TradeSlot(True, "15:40:00", "20:00:00", "nxt"))
    st = AutoMSettings(slots=slots)
    assert st.market_at(_t(8, 30)) == "nxt" and st.market_at(_t(10, 0)) == "krx"
    assert st.market_at(_t(15, 30)) is None and st.market_at(_t(16, 0)) == "nxt"
    assert st.in_window(_t(10, 0)) and not st.in_window(_t(15, 30))
    assert active_slot(slots, _t(16, 0)) is slots[3]
    assert st.next_edge_s(datetime(2026, 10, 15, 8, 59, 50)) == 10.0     # 2구간 시작
    assert slot_conflicts(slots) == []
    bad = (TradeSlot(True, "09:00:00", "15:20:00", "krx"),
           TradeSlot(True, "15:00:00", "16:00:00", "nxt"))
    assert any("1구간과 2구간이 겹침" in p for p in slot_conflicts(bad))
    assert any("시작이 끝보다" in p
               for p in slot_conflicts((TradeSlot(True, "10:00:00", "09:00:00"),)))
    assert any("형식 오류" in p for p in slot_conflicts((TradeSlot(True, "25:00", "x"),)))
    assert slot_conflicts((TradeSlot(False, "10:00:00", "09:00:00"),)) == []  # 꺼진 구간은 안 봄
    # slots가 없으면 옛 windows 규칙(주식선물)
    old = AutoMSettings(windows=(("09:00:00", "15:20:00"),))
    assert old.market_at(_t(10, 0)) is None and old.in_window(_t(10, 0))
    assert [sl.enabled for sl in default_stock_slots()] == [True, False, False, False]


def test_effective_slots_falls_back_to_windows() -> None:
    # 주식선물이 설정창에서 아직 저장하지 않았으면 옛 2구간(windows)을 사용 구간으로 본다(결정 80).
    from kp_arb.auto_m import TradeSlot

    st = AutoMSettings(windows=(("08:30:10", "08:46:20"), ("15:35:30", "15:46:55")))
    assert st.effective_slots() == (TradeSlot(True, "08:30:10", "08:46:20", "krx"),
                                    TradeSlot(True, "15:35:30", "15:46:55", "krx"))
    st.slots = (TradeSlot(False, "09:00:00", "10:00:00", "krx"),)
    assert st.effective_slots() == st.slots


def test_price_limit_breach_pure() -> None:
    # 결정 91 — 폭 밖 판정은 방향과 무관(폭 밖 가격은 LS가 매수·매도 모두 거부), 모르면 통과
    from kp_arb.auto_m import price_limit_breach

    assert price_limit_breach(199_000.0, 198_000.0, 100_000.0) == "상한가 198,000 위"
    assert price_limit_breach(99_000.0, 198_000.0, 100_000.0) == "하한가 100,000 아래"
    assert price_limit_breach(150_000.0, 198_000.0, 100_000.0) == ""
    assert price_limit_breach(150_000.0, None, None) == ""
    assert price_limit_breach(198_000.0, 198_000.0, 100_000.0) == ""   # 상한가 자체는 낼 수 있다


def test_evaluate_waits_outside_price_limits_and_cancels_resting() -> None:
    # 결정 91(사용자 2026-11-09): 하이닉스 상한가 30% 때 청산(매도) 역산가가 상한가 위 → 옛 동작은
    # LS 거부 3회 → 세트 중지. 이제는 내지 않고 "가격제한폭 밖 — 대기", 거부 횟수 0, 걸린 선주문은
    # 취소(범위 밖과 같은 취급). 폭 안으로 돌아오면 그대로 재개.
    s = AutoMSet(target_qty=100, per_qty=10, switch_delay_s=30, en_sf=0.005, en_s=0.005,
                 ex_sf=-0.001, reverse=True, pre_tick=500)   # 역방향 진입 = SF 매도(199,000)
    set_running(s, Block.ENTRY, True)
    acts = evaluate(s, Block.ENTRY, _sig(s_spread_exit=-0.01, hl_disp_ask=-0.02,
                                         limit_up=198_000.0, limit_dn=100_000.0), SETTINGS, U)
    assert acts == [] and s.entry.pre_order_id is None
    assert "G6 가격제한폭 밖 — 상한가 198,000 위 역산가 199,000" in s.entry.block_reason
    assert s.entry.reject_streak == 0
    # 폭 안(상한가가 역산가 위) → 평소대로 발주
    acts = evaluate(s, Block.ENTRY, _sig(s_spread_exit=-0.01, hl_disp_ask=-0.02,
                                         limit_up=260_000.0, limit_dn=140_000.0), SETTINGS, U)
    assert [a.kind for a in acts] == ["place_pre"] and acts[0].price == 199_000
    on_pre_ack(s, Block.ENTRY, "R1")
    # 걸린 채 폭이 좁아져(또는 역산가가 밖으로) 밖이 되면 취소 + 대기
    acts = evaluate(s, Block.ENTRY, _sig(s_spread_exit=-0.01, hl_disp_ask=-0.02,
                                         limit_up=198_000.0, limit_dn=100_000.0), SETTINGS, U)
    assert [a.kind for a in acts] == ["cancel_pre"] and acts[0].order_id == "R1"
    assert "가격제한폭 밖" in s.entry.block_reason
    # 매수(정방향 진입)가 하한가 아래면 같은 대기
    b = AutoMSet(target_qty=100, per_qty=10, switch_delay_s=30, en_sf=0.005, en_s=0.005,
                 ex_sf=-0.001, pre_tick=500)
    set_running(b, Block.ENTRY, True)
    acts = evaluate(b, Block.ENTRY, _sig(limit_up=260_000.0, limit_dn=250_000.0), SETTINGS, U)
    assert acts == [] and "하한가 250,000 아래" in b.entry.block_reason
    # 상한가·하한가를 모르면(None) 관문 건너뜀 — 종전 동작
    acts = evaluate(b, Block.ENTRY, _sig(), SETTINGS, U)
    assert [a.kind for a in acts] == ["place_pre"]
