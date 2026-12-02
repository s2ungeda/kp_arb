"""부트스트랩 계약 테스트 — 시동(스냅샷→실시간 결선)과 선물 월물 선택. 라이브 없음."""
from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import pytest

from kp_arb.bootstrap import (
    HLAmendForbidden,
    LiveSystem,
    select_near_month_futures,
    startup_symbol_error,
)
from kp_arb.domain.enums import Account, Instrument, OrderType, Side, Underlying, Venue
from kp_arb.domain.models import OrderIntent, Position, Quote
from kp_arb.gateways.ls_ws import Fill, LSWebSocketClient, WSClosed
from kp_arb.gateways.mock_ls import MockLSGateway
from kp_arb.order_book import OrderBook, OrderStatus
from kp_arb.session_service import SessionService

SAMSUNG = Underlying.SAMSUNG


# --- 선물 최근월물 선택 (t8401 실측 shape) ---

MASTER_ROWS = [
    {"hname": "삼성전자   F 202608", "shcode": "A1168000", "basecode": "A005930"},
    {"hname": "삼성전자   F 202607", "shcode": "A1167000", "basecode": "A005930"},
    {"hname": "삼성전자   F 202703", "shcode": "A1173000", "basecode": "A005930"},
    {"hname": "삼성전자   SP 2607-2", "shcode": "D116768S", "basecode": "A005930"},  # 스프레드 제외
    {"hname": "현대차     F 202607", "shcode": "A1667000", "basecode": "A005380"},
    {"hname": "SK하이닉스 F 202607", "shcode": "A5067000", "basecode": "A000660"},
    {"hname": "카카오     F 202607", "shcode": "A9997000", "basecode": "A035720"},  # 대상 외
]


def test_record_fill_appends_from_applied_fill() -> None:
    # 체결내역 보관 — 실제 적용 시점(order+체결량)으로 기록(종목·방향 함께).
    from collections import deque
    from types import SimpleNamespace

    ob = OrderBook()
    order = ob.track("O1", OrderIntent(
        venue=Venue.HYPERLIQUID, underlying=Underlying.SAMSUNG,
        instrument=Instrument.HL_PERP, side=Side.SELL, qty=0.1,
        order_type=OrderType.LIMIT, price=163.0))
    sys = SimpleNamespace(order_book=ob, fills=deque(maxlen=200))
    LiveSystem._record_fill(sys, order, 0.1, 163.5, "F1")  # type: ignore[arg-type]
    assert len(sys.fills) == 1
    assert sys.fills[0]["side"] == "sell"
    assert sys.fills[0]["qty"] == 0.1 and sys.fills[0]["price"] == 163.5


def test_taker_immediate_fill_recorded_once_via_on_fill_applied() -> None:
    # 회귀(2026-08-20): taker 즉시체결(apply_place_fill)이 체결내역에 1회 잡히고,
    # 뒤늦은 userFills 재통보는 흡수돼 중복 안 됨 — 통보 타이밍 경합과 무관.
    from collections import deque
    from types import SimpleNamespace

    from kp_arb.gateways.ls_ws import Fill

    ob = OrderBook()
    sys = SimpleNamespace(order_book=ob, fills=deque(maxlen=200))
    ob.on_fill_applied.append(
        lambda o, q, p, fid: LiveSystem._record_fill(sys, o, q, p, fid))  # type: ignore[arg-type]
    ob.track("O1", OrderIntent(
        venue=Venue.HYPERLIQUID, underlying=Underlying.SAMSUNG,
        instrument=Instrument.HL_PERP, side=Side.SELL, qty=0.1,
        order_type=OrderType.LIMIT, price=163.0))
    ob.apply_place_fill(Fill(fill_id="place-O1", order_id="O1", qty=0.1,
                             price=163.5, fee=0.0, ts=0.0, venue=Venue.HYPERLIQUID))
    assert len(sys.fills) == 1 and sys.fills[0]["qty"] == 0.1  # 즉시체결 기록됨
    ob.on_fill(Fill(fill_id="tid-1", order_id="O1", qty=0.1, price=163.5, fee=0.0, ts=0.0,
                    venue=Venue.HYPERLIQUID))
    assert len(sys.fills) == 1  # 재통보 흡수 → 중복 없음


def test_record_cancel_captures_time_and_intent() -> None:
    # 취소내역 보관 — 취소된(잔여) 수량·종목·방향·시각을 담는다(주문 리스트 '취소' 행).
    from collections import deque
    from types import SimpleNamespace

    ob = OrderBook()
    order = ob.track("O9", OrderIntent(
        venue=Venue.HYPERLIQUID, underlying=Underlying.SK_HYNIX,
        instrument=Instrument.HL_PERP, side=Side.BUY, qty=0.05,
        order_type=OrderType.LIMIT, price=1400.0, source="자동M"))
    sys = SimpleNamespace(cancels=deque(maxlen=200), fills=deque(maxlen=200))
    LiveSystem._record_cancel(sys, order)
    assert len(sys.cancels) == 1
    c = sys.cancels[0]
    assert c["side"] == "buy" and c["qty"] == 0.05 and c["time"]  # 시각 채워짐
    assert c["source"] == "자동M"  # 출처 — 주문 리스트 '출처' 칸·필터(2026-09-11)
    LiveSystem._record_fill(sys, order, 0.05, 1400.0, "f1")
    assert sys.fills[0]["source"] == "자동M" and sys.fills[0]["qty"] == 0.05


def test_record_reject_keeps_reason_kind_and_intent() -> None:
    # 사용자 2026-09-18: 거부내역을 주문리스트에서 보고 싶다 — REST 단계 거부는 주문이 안 생겨
    # 어디에도 안 남았다. 발주/취소/응답없음 종류, 사유(공백 정리·300자), 출처·꼬리표를 담는다.
    from collections import deque
    from types import SimpleNamespace

    sys = SimpleNamespace(rejects=deque(), fills=deque(), cancels=deque(), _daylog_state={})
    intent = OrderIntent(venue=Venue.LS, underlying=Underlying.SAMSUNG,
                         instrument=Instrument.KR_STOCK, side=Side.SELL, qty=1,
                         order_type=OrderType.LIMIT, price=256_500.0, source="자동M",
                         tag="주정1청")
    LiveSystem._record_reject(  # type: ignore[arg-type]
        sys, intent, "CSPAT00601 rejected (02297):  유가증권 잔고가\n없습니다.")
    LiveSystem._record_reject(sys, intent, "REST CFOAT00300 응답 없음: ", kind="취소",  # type: ignore[arg-type]
                              order_id="18780")
    assert [r["kind"] for r in sys.rejects] == ["취소", "발주"]  # 최신 우선
    r = sys.rejects[1]
    assert r["reason"] == "CSPAT00601 rejected (02297): 유가증권 잔고가 없습니다."
    assert (r["underlying"], r["side"], r["qty"], r["price"]) == ("samsung", "sell", 1, 256_500.0)
    assert r["source"] == "자동M" and r["tag"] == "주정1청" and r["order_id"] == "" and r["time"]
    assert sys.rejects[0]["order_id"] == "18780"


def test_ls_cancel_and_reject_events_record_cancels_once() -> None:
    # 2026-09-17 운영 보고: 주문리스트 '취소' 체크를 켜도 취소 주문이 안 보임 — 취소내역 기록이
    # HL 통보에만 연결돼 LS 취소(SC3/H01)·거부(SC4)가 빠져 있었다. LS 통보도 기록하고, 정정으로
    # 장부에서 먼저 취소된 원주문에 통보가 또 와도 한 번만 남긴다. 상태(취소/거부)도 담는다.
    from collections import deque
    from types import SimpleNamespace

    from kp_arb.gateways.ls_ws import OrderEvent

    ob = OrderBook()
    sys = SimpleNamespace(order_book=ob, cancels=deque(), fills=deque(),
                          _daylog_state={})  # 날짜 상태가 없으면 기록마다 당일 보관분을 비운다

    def apply_event(event: OrderEvent) -> None:  # bootstrap의 LS 통보 처리와 같은 순서
        order = ob.on_order_event(event)
        if event.kind in ("cancel", "reject") and order is not None:
            LiveSystem._record_cancel(sys, order)  # type: ignore[arg-type]

    intent = OrderIntent(venue=Venue.LS, underlying=Underlying.SK_HYNIX,
                         instrument=Instrument.KR_STOCK_FUTURE, side=Side.SELL, qty=1,
                         order_type=OrderType.LIMIT, price=1_700_000.0, source="자동M",
                         tag="선정1진")
    ob.track("3326", intent)
    ob.track("3327", intent)
    ob.track("3328", intent)
    apply_event(OrderEvent(kind="ack", order_id="3326", venue=Venue.LS))
    assert not sys.cancels  # 접수 통보는 기록 안 함
    apply_event(OrderEvent(kind="cancel", order_id="3400", org_order_id="3326",
                           venue=Venue.LS))  # 취소 통보
    apply_event(OrderEvent(kind="reject", order_id="3327",
                           venue=Venue.LS))                         # 거부 통보
    ob.on_cancel("3328")  # 정정 — 원주문을 장부에서 먼저 취소
    apply_event(OrderEvent(kind="cancel", order_id="3401", org_order_id="3328",
                           venue=Venue.LS))  # 뒤따르는 통보
    apply_event(OrderEvent(kind="cancel", order_id="3401", org_order_id="3328",
                           venue=Venue.LS))  # 같은 통보 재수신
    assert [c["order_id"] for c in sys.cancels] == ["3328", "3327", "3326"]  # 최신 우선, 중복 없음
    by_id = {c["order_id"]: c for c in sys.cancels}
    assert by_id["3326"]["status"] == "cancelled" and by_id["3327"]["status"] == "rejected"
    assert by_id["3326"]["tag"] == "선정1진" and by_id["3326"]["source"] == "자동M"
    assert by_id["3326"]["price"] == 1_700_000.0 and by_id["3326"]["qty"] == 1


async def test_guarded_ws_restarts_then_stops(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    # graceful close(run 정상 반환) → 재시작(재연결) / WSClosed → 종료 / 예외 → 포기.
    orig_sleep = asyncio.sleep
    monkeypatch.setattr("kp_arb.bootstrap.asyncio.sleep", lambda *_: orig_sleep(0))
    calls = {"n": 0}

    async def make_run() -> None:
        calls["n"] += 1
        if calls["n"] < 3:
            return          # graceful close → 재시작
        raise WSClosed      # 커넥터 종료 → 재시작 안 함

    await LiveSystem._guarded_ws("HL", make_run)
    assert calls["n"] == 3  # 정상반환 2회 재시작 후 WSClosed로 종료(무한 아님)


async def test_guarded_ws_gives_up_on_error(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    # 예외(설정·인증 등)면 재시작 안 하고 그 채널만 포기(무한 재시도 방지).
    calls = {"n": 0}

    async def make_run() -> None:
        calls["n"] += 1
        raise RuntimeError("auth 실패")

    await LiveSystem._guarded_ws("선물", make_run)  # 예외 삼키고 반환
    assert calls["n"] == 1  # 1회만 — 재시작 안 함


async def test_guarded_ws_reports_dead_channel() -> None:
    # 채널이 예외로 영구 중단되면 on_dead 콜백 → LiveSystem이 팝업용 실패로 기록.
    async def make_run() -> None:
        raise RuntimeError("auth 실패")

    system, _, _ = _system([])
    await LiveSystem._guarded_ws("주식", make_run, system._mark_ws_dead)
    assert system.startup_load_error == "WS 채널(주식) 중단"
    system._mark_ws_dead("HL")  # 먼저 기록된 실패는 덮지 않는다
    assert system.startup_load_error == "WS 채널(주식) 중단"


def test_startup_symbol_error_rules() -> None:
    # 시동 '종목' 판정 — 근·차근월물 누락·원달러 월물 없음을 작업명에 담는다(차근도 실패, §5.11).
    expected = [Underlying.SAMSUNG, Underlying.SK_HYNIX]
    fx = [("175W09", 202609)]
    near = {Underlying.SAMSUNG: "A1", Underlying.SK_HYNIX: "A2"}
    nxt = {Underlying.SAMSUNG: "B1", Underlying.SK_HYNIX: "B2"}
    assert startup_symbol_error(expected, near, fx, nxt) is None
    err = startup_symbol_error(expected, {Underlying.SAMSUNG: "A1"}, fx, nxt)
    assert err is not None and "근월물 없음" in err and "sk_hynix" in err
    err = startup_symbol_error(expected, near, fx, {Underlying.SAMSUNG: "B1"})
    assert err == "종목(주식선물 차근월물 없음: sk_hynix)"  # 근월물은 정상 → 차근만 문제
    err = startup_symbol_error(expected, near, [], nxt)
    assert err == "종목(원달러선물 월물 없음)"
    err = startup_symbol_error(expected, {}, [], {})
    assert err is not None and "근월물 없음" in err and "원달러선물 월물 없음" in err


def test_select_near_month_futures() -> None:
    symbols = select_near_month_futures(MASTER_ROWS)
    assert symbols == {
        Underlying.SAMSUNG: "A1167000",   # 202607 < 202608 < 202703
        Underlying.HYUNDAI: "A1667000",
        Underlying.SK_HYNIX: "A5067000",
    }


def test_select_ignores_spread_and_unknown() -> None:
    rows = [
        {"hname": "삼성전자   SP 2607-2", "shcode": "D116768S", "basecode": "A005930"},
        {"hname": "카카오     F 202607", "shcode": "A9997000", "basecode": "A035720"},
    ]
    assert select_near_month_futures(rows) == {}


# --- LiveSystem 시동 (mock 게이트웨이 + 가짜 WS) ---


class FakeConnection:
    def __init__(self, frames: list[str]) -> None:
        self.frames = frames
        self.sent: list[str] = []

    async def send(self, message: str) -> None:
        self.sent.append(message)

    async def _gen(self) -> AsyncIterator[str]:
        for frame in self.frames:
            yield frame
        raise WSClosed  # 프레임 소진 = 세션 종료(테스트) — _guarded_ws 재시작 루프를 끊는다

    def __aiter__(self) -> AsyncIterator[str]:
        return self._gen()


class FakeConnector:
    def __init__(self, frames: list[str]) -> None:
        self.conn = FakeConnection(frames)

    async def connect(self) -> FakeConnection:
        return self.conn


def _fill_frame(order_id: str) -> str:
    return json.dumps({"header": {"tr_cd": "SC1"},
                       "body": {"execno": "1", "ordno": order_id, "execqty": "10",
                                "execprc": "70000", "exectime": "100000000"}})


def _system(
    stock_frames: list[str], deriv_frames: list[str] | None = None
) -> tuple[LiveSystem, FakeConnector, FakeConnector | None]:
    gw = MockLSGateway()
    gw.seed_balance(Account.KR_STOCK, 5_000_000)
    gw.seed_position(Position(venue=Venue.LS, instrument=Instrument.KR_STOCK,
                              underlying=SAMSUNG, side=Side.BUY, qty=100,
                              avg_price=290_000, account=Account.KR_STOCK))
    stock_connector = FakeConnector(stock_frames)
    deriv_connector = FakeConnector(deriv_frames) if deriv_frames is not None else None
    system = LiveSystem(
        gateway=gw,  # type: ignore[arg-type]  # LSGateway 계약만 사용
        order_book=OrderBook(),
        session=SessionService(),
        stock_ws=LSWebSocketClient(stock_connector),
        deriv_ws=(LSWebSocketClient(deriv_connector)
                  if deriv_connector is not None else None),
    )
    return system, stock_connector, deriv_connector


def test_stock_last_market_is_that_exchanges_weighted_first_level() -> None:
    # 체결쏴 주식 종목 상태의 현재가 = 그 거래소(krx/nxt) 1호가 가중값(2026-11-04, §7C).
    # 통합(uni)은 stock_last와 같다. 그 거래소 호가가 없으면 None, 동시호가 땐 통합 직전 값.
    system, _, _ = _system([], deriv_frames=[])
    assert system.stock_last_market(SAMSUNG, "nxt") is None
    system.quotes[(SAMSUNG, Instrument.KR_STOCK, "nxt")] = Quote(
        underlying=SAMSUNG, instrument=Instrument.KR_STOCK, bid=99_000.0, ask=99_100.0, ts=0,
        bid_qty=40.0, ask_qty=60.0, market="nxt")
    system.quotes[(SAMSUNG, Instrument.KR_STOCK, "uni")] = Quote(
        underlying=SAMSUNG, instrument=Instrument.KR_STOCK, bid=100_000.0, ask=100_100.0, ts=0,
        bid_qty=50.0, ask_qty=50.0, market="uni")
    assert system.stock_last_market(SAMSUNG, "nxt") == 99_040.0    # 99,000 + 100 × 40/100
    assert system.stock_last_market(SAMSUNG, "uni") == system.stock_last(SAMSUNG) == 100_050.0
    assert system.stock_last_market(SAMSUNG, "krx") is None         # KRX 호가 없음(마감 뒤)
    from kp_arb.gateways.ls_ws import MarketStatus
    system.session.on_market_status(MarketStatus(tr_key="0", body={"jangubun": "1",
                                                                     "jstatus": "31"}))
    assert system.session.stock_auction()                            # 주식 장마감 동시호가
    assert system.stock_last_market(SAMSUNG, "nxt") == 100_050.0    # 멈춘 구간: 통합 직전 값


def test_fx_entry_rate_priority_by_futures_window() -> None:
    # 자동M 정산용 환진입가(§10, exec 결정 47 — 사용자 확정 2026-09-28): HL 방향 무관 한 값.
    # 외환선물 우선시간(기본 08:45:00~15:45:00) 안 = 선물 역산현물가 → LS 현물환,
    # 밖 = LS 현물환 → 선물 역산현물가. 07:30 전은 계산 안 함. 둘 다 없으면 None.
    from datetime import datetime

    system, _, _ = _system([], deriv_frames=[])
    inside, outside = datetime(2026, 9, 28, 10, 0), datetime(2026, 9, 28, 16, 0)
    assert system.fx_entry_rate(inside) is None               # 둘 다 없음
    system.usdkrw_spot, system.usdkrw_spot_src = 1_349.6, "LS"
    assert system.fx_entry_rate(inside) == 1_349.6            # 안이지만 역산가 없음 → 현물
    assert system.fx_entry_rate(outside) == 1_349.6
    system.usdkrw_theory = 1_351.0
    assert system.fx_entry_rate(inside) == 1_351.0            # 안 → 역산현물가 우선
    assert system.fx_entry_rate(outside) == 1_349.6           # 밖 → 현물 우선
    system.usdkrw_spot = None
    assert system.fx_entry_rate(outside) == 1_351.0           # 밖이지만 현물 없음 → 역산가
    assert system.fx_entry_rate(datetime(2026, 9, 28, 7, 29, 59)) is None  # 07:30 전
    assert system.fx_entry_rate(datetime(2026, 9, 28, 7, 30)) == 1_351.0


def test_ws_statuses_collects_present_clients() -> None:
    # WS 세션 현황(Phase 8-3c) — 살아있는 채널만 모으고 없는 채널(HL)은 건너뛴다.
    system, _, _ = _system([], deriv_frames=[])
    statuses = system.ws_statuses()
    assert len(statuses) == 2  # LS 주식 + LS 선물 (HL 미설정 → 제외)
    assert all(s.venue == "LS" for s in statuses)
    assert [s.to_dict()["connected"] for s in statuses] == [False, False]  # 시동 전


async def test_refresh_snapshot_keeps_futures_orders_without_open_order_query() -> None:
    # 실측 2026-09-09: 선물 미체결 TR이 없어 빈 결과인데 "조회 성공"으로 보고 걸린 선주문 #20851을
    # 유령으로 지움 → 체결 통보 미아 → 자동M이 없는 주문 취소 되풀이. 조회가 되는 계좌(주식)만 정리.
    import time as _t

    from kp_arb.domain.models import OrderIntent

    system, _, _ = _system([])
    ob = system.order_book

    def intent(inst: Instrument, account: Account) -> OrderIntent:
        return OrderIntent(venue=Venue.LS, underlying=SAMSUNG, instrument=inst, side=Side.BUY,
                           qty=1, order_type=OrderType.LIMIT, price=1.0, account=account)

    fut = ob.track("D1", intent(Instrument.KR_STOCK_FUTURE, Account.KR_DERIV))
    stk = ob.track("S1", intent(Instrument.KR_STOCK, Account.KR_STOCK))
    fut.placed_ts = stk.placed_ts = _t.monotonic() - 60  # 유예(15초) 지난 옛 주문
    await system.refresh_snapshot()  # mock: 미체결 조회는 둘 다 빈 결과
    assert ob.order("D1") is not None   # 선물: 조회 불가 계좌 → 보존
    assert ob.order("S1") is None       # 주식: 실제 조회 결과에 없음 → 유령 정리


async def test_refresh_snapshot_open_orders_500_keeps_balance_and_positions(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # 실측 2026-09-14 10:47:22: '적' 재조회 중 선물 미체결(t0434)만 LS 500 ×3. 잔고·포지션은
    # 받았고 미체결만 못 받았는데 옛 문구 "이 계좌 없이 계속"은 계좌 전체를 뺀 듯 읽혔다
    # → 실패 단계·유지 내용을 문구에 명시.
    import logging
    import time as _t

    from kp_arb.gateways.ls_tr import RestError

    system, _, _ = _system([])
    gw = system._gw
    assert isinstance(gw, MockLSGateway)
    gw.seed_position(Position(venue=Venue.LS, instrument=Instrument.KR_STOCK_FUTURE,
                              underlying=SAMSUNG, side=Side.BUY, qty=2, avg_price=1.0,
                              account=Account.KR_DERIV))
    gw._balances[Account.KR_DERIV] = 777.0

    async def boom(account: Account) -> list[object]:
        if account is Account.KR_DERIV:
            raise RestError("REST t0434 failed after 3 attempts")
        return []

    gw.get_open_orders = boom  # type: ignore[method-assign]
    ob = system.order_book
    fut = ob.track("D1", OrderIntent(
        venue=Venue.LS, underlying=SAMSUNG, instrument=Instrument.KR_STOCK_FUTURE, side=Side.BUY,
        qty=1, order_type=OrderType.LIMIT, price=1.0, account=Account.KR_DERIV))
    fut.placed_ts = _t.monotonic() - 60
    with caplog.at_level(logging.WARNING, logger="kp_arb.bootstrap"):
        await system.refresh_snapshot()
    assert ob.balance(Account.KR_DERIV) == 777.0  # 잔고 갱신
    fut_qty = ob.position_qty(SAMSUNG, Instrument.KR_STOCK_FUTURE, Account.KR_DERIV)
    assert fut_qty == 2  # 포지션 갱신
    assert ob.order("D1") is not None  # 미체결 보존
    msg = next(r.getMessage() for r in caplog.records if "계좌 스냅샷" in r.getMessage())
    assert "kr_deriv 계좌 스냅샷: 미체결 조회 실패" in msg and "잔고·포지션은 갱신" in msg
    assert "t0434" in msg


async def test_cancel_with_no_remaining_qty_is_order_gone_without_sending() -> None:
    # 운영 실측 2026-09-14 #6548: 체결 통보가 먼저 반영돼 잔량 0인데 취소를 보내면 LS 02897
    # "취소수량을 잘못 입력". 잔량 0이면 보내지 않고 OrderGoneError(정정 amend와 같은 규칙).
    from kp_arb.gateways.ls import OrderGoneError
    from kp_arb.gateways.ls_ws import Fill

    system, _, _ = _system([])
    gw = system._gw
    sent: list[str] = []

    async def spy(order_id: str, qty: float | None = None, account: Any = None) -> None:
        sent.append(order_id)

    gw.cancel_order = spy  # type: ignore[method-assign]
    ob = system.order_book
    ob.track("D1", OrderIntent(
        venue=Venue.LS, underlying=SAMSUNG, instrument=Instrument.KR_STOCK_FUTURE, side=Side.BUY,
        qty=1, order_type=OrderType.LIMIT, price=1.0, account=Account.KR_DERIV))
    ob.on_fill(Fill(fill_id="f1", order_id="D1", qty=1, price=1.0, ts=0,
                    venue=Venue.LS))  # 전량 체결
    with pytest.raises(OrderGoneError):
        await system.cancel("D1")
    assert sent == []  # 거래소로 안 나감


def test_snapshot_failure_note_by_stage() -> None:
    from kp_arb.bootstrap import snapshot_failure_note

    assert snapshot_failure_note("잔고").startswith("잔고 0으로 표시")
    assert snapshot_failure_note("포지션").startswith("잔고는 갱신")
    assert "유령 정리 안 함" in snapshot_failure_note("미체결")


async def test_hl_reconnect_resync_leaves_ls_book_alone() -> None:
    # 사용자 확정 2026-09-09: 재연결 재동기는 끊긴 시장만. HL 재연결이 LS 주식 주문·포지션을
    # 건드리면 안 된다(옛: 전체 재동기 → 주식 미체결이 빈 결과라 유령 정리 대상).
    import time as _t

    system, _, _ = _system([])
    ob = system.order_book
    stk = ob.track("S1", OrderIntent(
        venue=Venue.LS, underlying=SAMSUNG, instrument=Instrument.KR_STOCK, side=Side.BUY,
        qty=1, order_type=OrderType.LIMIT, price=1.0, account=Account.KR_STOCK))
    stk.placed_ts = _t.monotonic() - 60
    before = ob.position_qty(SAMSUNG, Instrument.KR_STOCK, Account.KR_STOCK)
    await system.refresh_snapshot(scope=system._RECONNECT_SCOPE["HL"])  # HL만
    assert ob.order("S1") is not None                                    # LS 주문 보존
    assert ob.position_qty(SAMSUNG, Instrument.KR_STOCK, Account.KR_STOCK) == before
    await system.refresh_snapshot(scope=system._RECONNECT_SCOPE["주식"])  # 주식 재연결
    assert ob.order("S1") is None                                        # 주식은 실제 조회 → 정리


def test_set_fx_fut_window_changes_effective_rate_source() -> None:
    # 외환선물 우선시간(exec 결정 47)을 설정창에서 바꾸면 판정 환율 출처가 즉시 그 창을 따른다.
    # 창 안 = 선물 역산현물가만, 밖 = 현물 우선.
    from datetime import datetime

    system, _, _ = _system([])
    system._apply_fx_spot(1386.1)
    system.usdkrw_theory = 1387.0
    at_9 = datetime(2026, 9, 4, 9, 0)
    assert system.usdkrw_effective(at_9) == (1387.0, "선물역산")  # 기본 08:45:00~15:45:00 안
    system.set_fx_fut_window("10:00:00", "15:00:00")
    assert system.usdkrw_effective(at_9) == (1386.1, "현물")      # 새 창 밖 → 현물 우선
    with pytest.raises(ValueError):
        system.set_fx_fut_window("25:00:00", "15:00:00")
    # 2구간: 어느 구간이든 안이면 "안". 비우면 1구간만
    system.set_fx_fut_window("10:00:00", "15:00:00", "08:30:00", "09:30:00")
    assert system.usdkrw_effective(at_9)[1] == "선물역산"
    assert system.usdkrw_effective(datetime(2026, 9, 4, 9, 45))[1] == "현물"
    system.set_fx_fut_window("10:00:00", "15:00:00", "", "")
    assert system.usdkrw_effective(at_9)[1] == "현물"
    # 초 단위 경계: 08:45:00부터 "안"
    system.set_fx_fut_window("08:45:00", "15:45:00")
    assert system.usdkrw_effective(datetime(2026, 9, 4, 8, 44, 59))[1] == "현물"
    assert system.usdkrw_effective(datetime(2026, 9, 4, 8, 45, 0))[1] == "선물역산"


def test_fx_spot_source_marked_ls() -> None:
    # 현물환율 출처 — LS 실시간 수신이면 "LS"(하나고시 백업과 구분해 상태줄에 표시).
    system, _, _ = _system([])
    assert system.usdkrw_spot_src is None
    system._apply_fx_spot(1386.1)
    assert system.usdkrw_spot == 1386.1 and system.usdkrw_spot_src == "LS"


def test_set_carry_rates_recomputes_fx_theory_immediately() -> None:
    # 금리 설정을 바꾸면 다음 선물 틱을 기다리지 않고 환율이론가를 즉시 다시 계산한다.
    system, _, _ = _system([])
    system._fx_futures = ("175W09", 202609)
    system._fx_months = [("175W09", 202609)]
    system._apply_fx_price("175W09", 1357.9)
    system._apply_fx_quote("175W09", 1357.8, 1358.0)  # 이론가는 현재가+1호가 셋 평균(2026-09-15)
    before = system.usdkrw_theory
    assert before is not None
    system.set_carry_rates(fx=0.004, eq=0.03)  # 1.0% → 0.4%
    after = system.usdkrw_theory
    assert after is not None and after < before  # 금리가 낮아졌으니 환산값도 내려간다


def test_fx_price_only_near_month_feeds_theory() -> None:
    # §9.1 — 근·차근 둘 다 저장하되, 환율이론가는 최근월물로만 갱신(차근에 섞이지 않게).
    system, _, _ = _system([])
    system._fx_futures = ("175W07", 202607)
    system._fx_months = [("175W07", 202607), ("175W08", 202608)]

    system._apply_fx_price("175W08", 1600.0)  # 차근월물 먼저
    system._apply_fx_quote("175W08", 1599.0, 1601.0)
    assert system.fx_futures_price["175W08"] == 1600.0
    assert system.usdkrw_theory is None       # 차근은 이론가에 안 먹임
    assert system.usdkrw_futures is None

    system._apply_fx_price("175W07", 1530.0)  # 최근월물 현재가만 → 아직 계산불가(호가 없음)
    assert system.fx_futures_price["175W07"] == 1530.0
    assert system.usdkrw_futures == 1530.0
    assert system.usdkrw_theory is None
    system._apply_fx_quote("175W07", 1529.0, 1531.0)  # 1호가까지 오면 계산
    assert system.usdkrw_theory is not None    # 최근월물만 이론가 갱신


def test_fx_reception_notifies_on_fx_except_futures_quote() -> None:
    # 자동M 판정 계기(exec §4, 사용자 2026-10-01): 환율은 현물환율 수신과 원달러선물 **체결** 수신만
    # 알린다. 원달러선물 호가는 값 계산에만 쓰고 알리지 않는다. 차근월물 체결도 판정 환율에 안
    # 쓰이므로 알리지 않는다.
    system, _, _ = _system([])
    system._fx_futures = ("175W07", 202607)
    system._fx_months = [("175W07", 202607), ("175W08", 202608)]
    calls: list[str] = []
    system.on_fx.append(lambda: calls.append("fx"))

    system._apply_fx_quote("175W07", 1529.0, 1531.0)  # 호가 → 알림 없음
    assert calls == [] and system.fx_futures_quote["175W07"] == (1529.0, 1531.0)
    system._apply_fx_price("175W08", 1600.0)          # 차근월물 체결 → 알림 없음
    assert calls == []
    system._apply_fx_price("175W07", 1530.0)          # 최근월물 체결 → 알림
    assert calls == ["fx"]
    system._apply_fx_spot(1386.1)                     # 현물환율 → 알림
    assert calls == ["fx", "fx"]


def test_set_fx_futures_code_switches_month_for_theory_and_entry_rate() -> None:
    # 공통설정 원달러선물 콤보(사용자 2026-09-28): 고른 월물이 역산현물가·환진입가에 쓰인다.
    # 바꾸는 즉시 저장해 둔 그 월물 값으로 다시 계산하고, 목록에 없는 코드는 최근월물.
    from datetime import datetime

    system, _, _ = _system([])
    system._fx_futures = ("175W09", 202609)
    system._fx_months = [("175W09", 202609), ("175W10", 202610)]
    system._apply_fx_price("175W09", 1390.0)
    system._apply_fx_quote("175W09", 1389.9, 1390.1)
    system._apply_fx_price("175W10", 1392.0)   # 차근은 저장만
    system._apply_fx_quote("175W10", 1391.9, 1392.1)
    near_theory = system.usdkrw_theory
    assert near_theory is not None and system.fx_futures_code() == "175W09"
    assert system.fx_futures_months() == [("175W09", 202609), ("175W10", 202610)]

    system.set_fx_futures_code("175W10")       # 차근으로 — 틱을 기다리지 않고 바로 반영
    assert system.fx_futures_code() == "175W10"
    assert system.usdkrw_futures == 1392.0
    assert system.usdkrw_theory is not None and system.usdkrw_theory > near_theory
    inside = datetime(2026, 9, 28, 10, 0)     # 우선시간 안 → 환진입가 = 고른 월물의 역산현물가
    assert system.fx_entry_rate(inside) == system.usdkrw_theory
    system._apply_fx_price("175W09", 1300.0)   # 이제 9월물 시세는 역산현물가에 안 먹인다
    assert system.usdkrw_futures == 1392.0

    system.set_fx_futures_code("175W08")       # 목록에 없는 코드(만기로 빠짐) → 최근월물
    assert system.fx_futures_code() == "175W09"
    system.set_fx_futures_code("175W10")
    system.set_fx_futures_code("")             # 빈 값 = 최근월물
    assert system.fx_futures_code() == "175W09"


def test_live_snapshot_exposes_fx_months_for_settings_combo() -> None:
    # 공통설정 콤보가 읽는 값(live.fx_futures): 월물 목록(근·차근 순)과 지금 쓰는 월물 코드.
    # 동시호가 창은 /manual_state의 fx_auction.code로 같은 월물을 본다.
    from kp_arb.core_server import live_snapshot, manual_snapshot
    from kp_arb.strategy_core import CoreState

    system, _, _ = _system([])
    system._fx_futures = ("175W09", 202609)
    system._fx_months = [("175W09", 202609), ("175W10", 202610)]
    system.set_fx_futures_code("175W10")
    fx = live_snapshot(CoreState(), system, None)["fx_futures"]
    assert fx["months"] == [{"code": "175W09", "ym": 202609}, {"code": "175W10", "ym": 202610}]
    assert fx["code"] == "175W10"
    assert manual_snapshot(system)["fx_auction"]["code"] == "175W10"


def test_set_fx_futures_code_without_price_is_uncomputable() -> None:
    # 고른 월물의 시세가 아직 없으면 역산현물가는 없음 — 옛 월물 값이 남아 있으면 안 된다.
    system, _, _ = _system([])
    system._fx_futures = ("175W09", 202609)
    system._fx_months = [("175W09", 202609), ("175W10", 202610)]
    system._apply_fx_price("175W09", 1390.0)
    system._apply_fx_quote("175W09", 1389.9, 1390.1)
    assert system.usdkrw_theory is not None
    system.set_fx_futures_code("175W10")
    assert system.usdkrw_theory is None and system.usdkrw_futures is None


def test_fx_theory_is_mean_of_last_and_top_quotes_or_none() -> None:
    # 사용자 확정 2026-09-15: 환율이론가 = (현재가 + 매수1호가 + 매도1호가)/3 × (1 + 연이자율 ×
    # 잔존일/365). 셋 중 하나라도 없으면 계산불가(None) → 판정 환율 없음 → 자동M 세트 중지.
    from kp_arb.theory import carry_theory, fx_theory_base_and_carry

    assert fx_theory_base_and_carry(1350.0, (1349.0, 1352.0), 30, 0.01) == carry_theory(
        1350.3333333333333, 30, 0.01)
    assert fx_theory_base_and_carry(None, (1349.0, 1352.0), 30, 0.01) is None
    assert fx_theory_base_and_carry(1350.0, None, 30, 0.01) is None
    assert fx_theory_base_and_carry(1350.0, (0.0, 1352.0), 30, 0.01) is None  # 빈 호가
    system, _, _ = _system([])
    system._fx_futures = ("175W09", 202609)
    system._fx_months = [("175W09", 202609)]
    system._apply_fx_quote("175W09", 1349.0, 1352.0)  # 호가만 → 계산불가
    assert system.usdkrw_theory is None
    system._apply_fx_price("175W09", 1350.0)
    assert system.usdkrw_theory is not None
    assert abs(system.usdkrw_theory / (1350.0 + 1349.0 + 1352.0) * 3 - 1.0) < 0.01  # 캐리만큼


async def test_ws_reconnect_triggers_resync() -> None:
    # Phase 8-4b — 재연결 훅이 OrderBook 재스냅샷(refresh_snapshot)을 백그라운드로 부른다.
    system, _, _ = _system([], deriv_frames=[])
    system._wire()  # on_reconnect 콜백 등록
    calls: list[object] = []

    async def spy(scope: object = None) -> None:
        calls.append(scope)

    system.refresh_snapshot = spy  # type: ignore[method-assign]
    system._stock_ws.on_reconnect[0]()  # 재연결 발화(동기) → 백그라운드 재동기 태스크
    for task in list(system._bg):
        await task
    assert calls == [{Account.KR_STOCK}]  # 끊긴 시장(주식 계좌)만 재동기(2026-09-09)


async def test_start_loads_snapshot_then_streams() -> None:
    intent = OrderIntent(venue=Venue.LS, underlying=SAMSUNG, instrument=Instrument.KR_STOCK,
                         side=Side.BUY, qty=10, order_type=OrderType.MARKET)
    system, connector, _ = _system([])
    oid = await system.place(intent)  # 주문 등록(track)
    await system.start()

    # 1) 최초 스냅샷이 OrderBook에 로드됨
    assert system.order_book.balance(Account.KR_STOCK) == 5_000_000
    assert system.order_book.position_qty(SAMSUNG, Instrument.KR_STOCK, Account.KR_STOCK) == 100
    assert system.order_book.order(oid) is not None
    await system.wait()  # 프레임 소진 → 정상 종료

    # 구독 등록 확인: 고정분(JIF+CUR+주식 체결통보)만 — 종목 시세는 계획(refresh_quote_plan, §9)이
    # 등록하므로 계획 없이는 없다 (선물 통보는 파생 WS 몫)
    trs = {json.loads(m)["body"]["tr_cd"] for m in connector.conn.sent}
    assert {"JIF", "CUR", "SC0", "SC1"} <= trs
    assert not trs & {"H1_", "UH1", "US3", "JH0"} and "O01" not in trs


async def test_prices_seeded_before_subscribe() -> None:
    # 사용자 원칙(2026-09-03): 실시간이 안 와도 현재가가 0/None이면 안 된다 →
    # WS 결선(구독) **전에** REST 조회로 채워져 있어야 한다.
    system, _, _ = _system([])
    system._gw.seed_last_price(SAMSUNG, Instrument.KR_STOCK, 71_000.0)  # type: ignore[attr-defined]
    seen: dict[str, dict[object, float]] = {}
    orig_wire = system._wire

    def wire() -> None:
        seen["at_wire"] = dict(system.trades)  # 결선 시점에 이미 채워져 있나
        orig_wire()

    system._wire = wire  # type: ignore[method-assign]
    await system.start()
    await system.wait()
    assert seen["at_wire"].get((SAMSUNG, Instrument.KR_STOCK, "krx")) == 71_000.0


async def test_startup_init_ok_leaves_no_error() -> None:
    # 시동 초기화 성공(종목·잔고·포지션·주문 전부 OK) → startup_load_error 없음 + 스냅샷 로드.
    system, _, _ = _system([])
    await system._startup_init()
    assert system.startup_load_error is None
    assert system.order_book.balance(Account.KR_STOCK) == 5_000_000


async def test_startup_init_marks_balance_step_on_failure() -> None:
    # 잔고 조회가 실패하면 "잔고"로 남기고 즉시 중단(예외를 던지지 않아 코어는 계속 산다).
    system, _, _ = _system([])

    async def boom(_account: Account) -> float:
        raise RuntimeError("조회 실패")

    system._gw.get_balance = boom  # type: ignore[method-assign]
    await system._startup_init()
    assert system.startup_load_error == "잔고"


async def test_startup_init_marks_order_step_after_earlier_ok() -> None:
    # 앞 단계(잔고·포지션)는 성공하고 주문(미체결) 조회만 실패하면 "주문"으로 남는다.
    system, _, _ = _system([])

    async def boom(_account: Account) -> list[object]:
        raise RuntimeError("조회 실패")

    system._gw.get_open_orders = boom  # type: ignore[method-assign]
    await system._startup_init()
    assert system.startup_load_error == "주문"


async def test_startup_init_short_circuits_on_symbol_error() -> None:
    # 종목 실패(근월물 누락)가 이미 잡혀 있으면 잔고 조회까지 가지 않고 그대로 멈춘다.
    system, _, _ = _system([])
    system.startup_load_error = "종목(주식선물 근월물 없음: 하이닉스)"
    called = {"balance": False}
    orig = system._gw.get_balance

    async def spy(account: Account) -> float:
        called["balance"] = True
        return await orig(account)

    system._gw.get_balance = spy  # type: ignore[method-assign]
    await system._startup_init()
    assert system.startup_load_error == "종목(주식선물 근월물 없음: 하이닉스)"
    assert called["balance"] is False  # 종목 실패로 뒤 단계는 아예 실행 안 함


async def test_startup_init_marks_instrument_info_step() -> None:
    # HL 종목정보(소수자릿수·레버리지) 조회 실패도 시동 필수 로드(사용자 확정 2026-09-03) —
    # "종목정보"로 남기고 중단해 메인창 팝업으로 이어진다.
    from kp_arb.gateways.mock_hl import MockHLGateway

    hl = MockHLGateway()

    async def boom() -> dict[Underlying, dict[str, object]]:
        raise RuntimeError("meta 조회 실패")

    hl.get_instrument_meta = boom  # type: ignore[method-assign]
    system = LiveSystem(
        gateway=MockLSGateway(),  # type: ignore[arg-type]
        order_book=OrderBook(), session=SessionService(),
        stock_ws=LSWebSocketClient(FakeConnector([])),
        hl_gateway=hl,  # hl_ws 불필요 — 시동 초기화(REST)만 검사
    )
    await system._startup_init()
    assert system.startup_load_error == "종목정보(HL 소수자릿수·레버리지)"


async def test_fill_frame_updates_order_book_realtime() -> None:
    intent = OrderIntent(venue=Venue.LS, underlying=SAMSUNG, instrument=Instrument.KR_STOCK,
                         side=Side.BUY, qty=10, order_type=OrderType.MARKET)
    system, _, _ = _system([_fill_frame("LS-1")])  # MockLSGateway의 첫 주문번호
    oid = await system.place(intent)  # start 전에 track(체결 프레임과의 race 방지)
    assert oid == "LS-1"
    await system.start()
    await system.wait()  # 프레임 재생 완료

    order = system.order_book.order("LS-1")
    assert order is not None and order.status is OrderStatus.FILLED
    assert system.order_book.position_qty(SAMSUNG, Instrument.KR_STOCK,
                                          Account.KR_STOCK) == 110  # 100(스냅샷)+10(체결)


async def test_session_init_env_seeds_phase(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from kp_arb.domain.enums import SessionPhase

    monkeypatch.setenv("KP_SESSION_INIT", "regular")
    system, _, _ = _system([])
    await system.start()
    await system.wait()
    assert system.session.phase_for(SAMSUNG) is SessionPhase.REGULAR


async def test_session_init_invalid_stays_dead(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from kp_arb.domain.enums import SessionPhase

    monkeypatch.setenv("KP_SESSION_INIT", "bogus")
    system, _, _ = _system([])
    await system.start()
    await system.wait()
    assert system.session.phase_for(SAMSUNG) is SessionPhase.DEAD  # 보수 유지


async def test_hl_slot_snapshot_marks_and_fills() -> None:
    # HL 슬롯: 스냅샷 포지션 합류 + 마크 fan-out + HL 체결 → OrderBook.
    import json as _json

    from kp_arb.gateways.hl_ws import HLWebSocketClient
    from kp_arb.gateways.mock_hl import MockHLGateway

    hl_gw = MockHLGateway()
    hl_gw.seed_position(Position(venue=Venue.HYPERLIQUID, instrument=Instrument.HL_PERP,
                                 underlying=SAMSUNG, side=Side.SELL, qty=0.1, avg_price=184.0))
    hl_fill = _json.dumps({"channel": "userFills", "data": {"fills": [
        {"coin": "xyz:SMSN", "px": "185.0", "sz": "0.2", "side": "A",
         "oid": 777, "tid": 1, "time": 1.0}]}})
    mark = _json.dumps({"channel": "activeAssetCtx",
                        "data": {"coin": "xyz:SMSN", "ctx": {"markPx": "184.5"}}})
    hl_ws = HLWebSocketClient(FakeConnector([mark, hl_fill]))

    gw = MockLSGateway()
    system = LiveSystem(
        gateway=gw,  # type: ignore[arg-type]
        order_book=OrderBook(),
        session=SessionService(),
        stock_ws=LSWebSocketClient(FakeConnector([])),
        hl_gateway=hl_gw,
        hl_ws=hl_ws,
    )
    hl_intent = OrderIntent(venue=Venue.HYPERLIQUID, underlying=SAMSUNG,
                            instrument=Instrument.HL_PERP, side=Side.SELL, qty=0.2,
                            order_type=OrderType.MARKET)
    marks: list[float] = []
    system.on_mark.append(lambda m: marks.append(m.price))
    system.order_book.track("777", hl_intent)  # HL 체결 매칭용
    await system.start()
    await system.wait()

    # 스냅샷: HL 포지션 합류 (숏 0.1)
    assert system.order_book.position_qty(SAMSUNG, Instrument.HL_PERP) == -0.1 - 0.2
    assert marks == [184.5]  # 마크 fan-out
    assert system.order_book.order("777").filled_qty == 0.2  # HL 체결 반영


async def test_hl_order_identified_by_cloid_before_place_returns() -> None:
    # DESIGN §HL cloid ①(실측 2026-09-11 10:18:35): 발주 응답(0.7~1.0초)보다 웹소켓 통보가 먼저
    # 오면 orderUpdates의 cloid로 oid를 식별해 즉시 장부에 등록·체결 반영·훅 통지. 응답이 뒤에
    # 오면 즉시체결 선반영은 이미 반영된 체결을 뺀 차이만(이중 반영 없음).
    import asyncio as _aio
    import json as _json

    from kp_arb.gateways.hl_ws import HLWebSocketClient
    from kp_arb.gateways.mock_hl import MockHLGateway

    CLOID = "0x" + "ab" * 16

    class SlowHL(MockHLGateway):
        def __init__(self) -> None:
            super().__init__()
            self.gate = _aio.Event()
            self.sent_cloid: str | None = None
            self._fill: tuple[float, float] | None = (0.2, 185.0)  # 응답에 실린 즉시체결

        def new_cloid(self) -> str | None:
            return CLOID

        async def place_order(self, intent: OrderIntent, cloid: str | None = None) -> str:
            self.sent_cloid = cloid
            await self.gate.wait()  # 응답 지연 — 그 사이 웹소켓 통보가 먼저 온다
            return "777"

        def pop_place_fill(self) -> tuple[float, float] | None:
            f, self._fill = self._fill, None
            return f

    hl_gw = SlowHL()
    open_upd = _json.dumps({"channel": "orderUpdates", "data": [
        {"order": {"coin": "xyz:SMSN", "side": "A", "limitPx": "185.0", "sz": "0.0",
                   "oid": 777, "timestamp": 1.0, "origSz": "0.2", "cloid": CLOID},
         "status": "open", "statusTimestamp": 1.0}]})
    hl_fill = _json.dumps({"channel": "userFills", "data": {"fills": [
        {"coin": "xyz:SMSN", "px": "185.0", "sz": "0.2", "side": "A",
         "oid": 777, "tid": 1, "time": 1.0}]}})
    # 실측 순서: 체결(userFills)이 orderUpdates보다 먼저 찍힘 — 체결은 보관됐다가 식별 때 반영
    system = LiveSystem(
        gateway=MockLSGateway(),  # type: ignore[arg-type]
        order_book=OrderBook(), session=SessionService(),
        stock_ws=LSWebSocketClient(FakeConnector([])),
        hl_gateway=hl_gw, hl_ws=HLWebSocketClient(FakeConnector([hl_fill, open_upd])),
    )
    identified: list[tuple[str, str]] = []
    system.on_hl_identified.append(lambda c, o: identified.append((c, o)))
    intent = OrderIntent(venue=Venue.HYPERLIQUID, underlying=SAMSUNG,
                         instrument=Instrument.HL_PERP, side=Side.SELL, qty=0.2,
                         order_type=OrderType.LIMIT, price=185.0)
    task = _aio.create_task(system.place(intent))
    for _ in range(3):
        await _aio.sleep(0)  # place가 cloid를 대기 목록에 넣고 응답을 기다리는 상태
    assert hl_gw.sent_cloid == CLOID
    await system.start()
    await system.wait()  # 웹소켓 프레임 소진 — 응답 전 식별
    order = system.order_book.order("777")
    assert order is not None and order.filled_qty == 0.2 and identified == [(CLOID, "777")]
    hl_gw.gate.set()
    assert await task == "777"
    # 응답의 즉시체결 0.2는 이미 반영분과 차이 0 → 이중 반영 없음
    assert system.order_book.order("777").filled_qty == 0.2
    assert system.order_book.position_qty(SAMSUNG, Instrument.HL_PERP) == -0.2


def _failing_hl_system(grace_s: float, hl_frames: list[str] | None = None,
                       ) -> tuple[LiveSystem, object, str, list[str]]:
    """발주 응답 유실(통신 오류) + cloid 조회 실패를 흉내 내는 HL 게이트웨이로 시스템 조립.
    hl_frames = HL WS가 흘려 줄 프레임(기본: open 통보 + 체결)."""
    from kp_arb.gateways.hl_ws import HLWebSocketClient
    from kp_arb.gateways.mock_hl import MockHLGateway

    CLOID = "0x" + "ef" * 16
    noted: list[str] = []

    class FailHL(MockHLGateway):
        lookup_oid: str | None = None  # 유예 끝 orderStatus(cloid) 조회 결과

        def new_cloid(self) -> str | None:
            return CLOID

        async def place_order(self, intent: OrderIntent, cloid: str | None = None) -> str:
            raise ConnectionError("Connection reset by peer")

        async def lookup_by_cloid(self, cloid: str) -> str | None:
            return self.lookup_oid

        def note_identified(self, oid: str, intent: OrderIntent) -> None:
            noted.append(oid)

    open_upd = json.dumps({"channel": "orderUpdates", "data": [
        {"order": {"coin": "xyz:SMSN", "side": "A", "limitPx": "185.0", "sz": "0.0",
                   "oid": 777, "timestamp": 1.0, "origSz": "0.2", "cloid": CLOID},
         "status": "open", "statusTimestamp": 1.0}]})
    hl_fill = json.dumps({"channel": "userFills", "data": {"fills": [
        {"coin": "xyz:SMSN", "px": "185.0", "sz": "0.2", "side": "A",
         "oid": 777, "tid": 1, "time": 1.0}]}})
    hl_gw = FailHL()
    system = LiveSystem(
        gateway=MockLSGateway(),  # type: ignore[arg-type]
        order_book=OrderBook(), session=SessionService(),
        stock_ws=LSWebSocketClient(FakeConnector([])),
        hl_gateway=hl_gw,
        hl_ws=HLWebSocketClient(FakeConnector(hl_frames if hl_frames is not None
                                              else [hl_fill, open_upd])),
    )
    system.hl_pending_grace_s = grace_s
    return system, hl_gw, CLOID, noted


_HL_INTENT = OrderIntent(venue=Venue.HYPERLIQUID, underlying=SAMSUNG,
                         instrument=Instrument.HL_PERP, side=Side.SELL, qty=0.2,
                         order_type=OrderType.LIMIT, price=185.0)


async def test_failed_hl_place_adopts_late_cloid_notice_within_grace() -> None:
    # 검토 2026-09-11 §A(예방): 발주가 통신 오류로 끝나고 cloid 조회도 실패했는데 주문은 들어가 있던
    # 경우 — 유예 안에 그 cloid의 통보가 오면 살아 있는 주문으로 등록·체결 반영·알람·훅 통지.
    import asyncio as _aio

    import pytest

    system, _, cloid, noted = _failing_hl_system(grace_s=5.0)
    identified: list[tuple[str, str]] = []
    system.on_hl_identified.append(lambda c, o: identified.append((c, o)))
    with pytest.raises(ConnectionError):
        await system.place(_HL_INTENT)
    assert cloid in system._hl_failed and system._hl_pending == {}
    await system.start()
    await system.wait()  # 유예 안에 orderUpdates(cloid)·userFills 도착
    order = system.order_book.order("777")
    assert order is not None and order.filled_qty == 0.2
    assert identified == [(cloid, "777")] and noted == ["777"] and system.error_seq == 1
    assert cloid not in system._hl_failed
    for t in list(system._bg):
        t.cancel()  # 유예 끝 재조회 작업 정리
    await _aio.sleep(0)


async def test_hl_reject_notice_for_failed_cloid_is_not_treated_as_alive() -> None:
    # 실측 2026-09-22 11:12: ALO 겹침 거부에도 HL은 주문번호를 붙여 badAloPxRejected 통보를 보냈고,
    # 코어는 유예 목록의 cloid를 "살아 있음"으로 오판 → 경고·에러 알람 + 주문리스트 거부 행 2줄.
    # 거부 통보는 죽었음의 확정 — 등록·알람 없이 발주 때 기록한 거부 한 줄만 남는다.
    import asyncio as _aio

    import pytest

    cloid = "0x" + "ef" * 16  # _failing_hl_system의 CLOID
    reject_upd = json.dumps({"channel": "orderUpdates", "data": [
        {"order": {"coin": "xyz:SMSN", "side": "B", "limitPx": "205.2", "sz": "1.0",
                   "oid": 552443504158, "timestamp": 1.0, "origSz": "1.0", "cloid": cloid},
         "status": "badAloPxRejected", "statusTimestamp": 1.0}]})
    system, _hl_gw, cloid, noted = _failing_hl_system(grace_s=5.0, hl_frames=[reject_upd])
    identified: list[tuple[str, str]] = []
    system.on_hl_identified.append(lambda c, o: identified.append((c, o)))
    with pytest.raises(ConnectionError):
        await system.place(_HL_INTENT)
    assert len(system.rejects) == 1  # 발주 응답의 거부 한 줄
    await system.start()
    await system.wait()  # 거부 통보 도착
    assert system.order_book.order("552443504158") is None  # 살아 있는 주문으로 등록 안 함
    assert identified == [] and noted == [] and system.error_seq == 0  # 알람·훅 없음
    assert cloid not in system._hl_failed  # 유예 목록에서 빠짐(재조회도 안 함)
    assert len(system.rejects) == 1 and len(system.cancels) == 0  # 두 줄째 없음
    for t in list(system._bg):
        t.cancel()
    await _aio.sleep(0)


async def test_failed_hl_place_rechecks_by_cloid_at_grace_end() -> None:
    # 웹소켓까지 끊겼으면 통보가 안 온다 — 유예 끝에 orderStatus(cloid)로 마지막 확인해 등록.
    import asyncio as _aio

    import pytest

    system, hl_gw, cloid, noted = _failing_hl_system(grace_s=0.02)
    hl_gw.lookup_oid = "888"
    with pytest.raises(ConnectionError):
        await system.place(_HL_INTENT)
    await _aio.sleep(0.1)  # 유예 지남 → 재조회
    order = system.order_book.order("888")
    assert order is not None and order.intent.qty == 0.2 and noted == ["888"]
    assert system.error_seq == 1 and cloid not in system._hl_failed
    # 조회에도 없으면 안 들어간 것으로 보고 조용히 끝(유예 뒤 통보는 무시)
    system2, _, cloid2, _ = _failing_hl_system(grace_s=0.02)
    with pytest.raises(ConnectionError):
        await system2.place(_HL_INTENT)
    await _aio.sleep(0.1)
    assert cloid2 not in system2._hl_failed and system2.error_seq == 0
    await system2.start()
    await system2.wait()
    assert system2.order_book.order("777") is None  # 유예 지난 통보 — 미아 보관(재동기가 안전망)


async def test_place_routes_hl_to_hl_gateway() -> None:
    from kp_arb.gateways.hl_ws import HLWebSocketClient
    from kp_arb.gateways.mock_hl import MockHLGateway

    hl_gw = MockHLGateway()
    system = LiveSystem(
        gateway=MockLSGateway(),  # type: ignore[arg-type]
        order_book=OrderBook(),
        session=SessionService(),
        stock_ws=LSWebSocketClient(FakeConnector([])),
        hl_gateway=hl_gw,
        hl_ws=HLWebSocketClient(FakeConnector([])),
    )
    await system.start()
    oid = await system.place(OrderIntent(venue=Venue.HYPERLIQUID, underlying=SAMSUNG,
                                         instrument=Instrument.HL_PERP, side=Side.SELL,
                                         qty=0.1, order_type=OrderType.MARKET))
    assert oid.startswith("HL-") and len(hl_gw.placed) == 1


async def test_hl_risk_limits_block_price_and_qty() -> None:
    # DESIGN-settings §1a — 리스크 한도(HL 주문 전용): 1회수량한도·오라클 대비 주문가격한도, 걸리면
    # 거부.
    # 오라클 미수신이면 거부(사용자 2026-10-20). 수동·전략 공통 길목(place)에서.
    from kp_arb.gateways.hl import Mark
    from kp_arb.gateways.hl_ws import HLWebSocketClient
    from kp_arb.gateways.mock_hl import MockHLGateway
    from kp_arb.limits import RiskLimitExceeded

    system = LiveSystem(
        gateway=MockLSGateway(),  # type: ignore[arg-type]
        order_book=OrderBook(),
        session=SessionService(),
        stock_ws=LSWebSocketClient(FakeConnector([])),
        hl_gateway=MockHLGateway(),
        hl_ws=HLWebSocketClient(FakeConnector([])),
    )
    await system.start()

    def _order(side: Side, qty: float, price: float) -> OrderIntent:
        return OrderIntent(venue=Venue.HYPERLIQUID, underlying=SAMSUNG,
                           instrument=Instrument.HL_PERP, side=side, qty=qty,
                           order_type=OrderType.LIMIT, price=price)

    system.set_hl_risk_limits(0.02, 100)
    with pytest.raises(RiskLimitExceeded, match="오라클"):   # 오라클 없음 → 거부
        await system.place(_order(Side.SELL, 1, 1500.0))
    system.hl_mark[SAMSUNG] = Mark(underlying=SAMSUNG, price=1500.0, oracle=1500.0)
    assert await system.place(_order(Side.SELL, 1, 1480.0))   # 1480 > 1470 통과
    with pytest.raises(RiskLimitExceeded, match="매도 주문가"):
        await system.place(_order(Side.SELL, 1, 1460.0))      # 1460 ≤ 1470 거부
    with pytest.raises(RiskLimitExceeded, match="매수 주문가"):
        await system.place(_order(Side.BUY, 1, 1540.0))       # 1540 ≥ 1530 거부
    with pytest.raises(RiskLimitExceeded, match="1회수량"):
        await system.place(_order(Side.BUY, 100, 1500.0))     # 100 ≥ 100 거부(한도 값부터)
    assert len(system.rejects) >= 4                            # 거부내역(주문 리스트 '거부' 행)
    system.set_hl_risk_limits(0.0, 0.0)                        # 0 = 없음
    assert await system.place(_order(Side.BUY, 101, 1540.0))
    await system.wait()


async def test_hl_daily_limit_blocks_over_limit() -> None:
    # DESIGN-settings §1 — place(길목)에서 당일 체결액 + 이 주문 금액 > 한도면 거부(수동·전략 공통).
    from kp_arb.gateways.hl_ws import HLWebSocketClient
    from kp_arb.gateways.mock_hl import MockHLGateway
    from kp_arb.limits import DailyLimitExceeded

    system = LiveSystem(
        gateway=MockLSGateway(),  # type: ignore[arg-type]
        order_book=OrderBook(),
        session=SessionService(),
        stock_ws=LSWebSocketClient(FakeConnector([])),
        hl_gateway=MockHLGateway(),
        hl_ws=HLWebSocketClient(FakeConnector([])),
    )
    await system.start()
    system.set_hl_daily_limit(1000.0)

    def _buy(qty: float) -> OrderIntent:
        return OrderIntent(venue=Venue.HYPERLIQUID, underlying=SAMSUNG,
                           instrument=Instrument.HL_PERP, side=Side.BUY, qty=qty,
                           order_type=OrderType.LIMIT, price=1500.0)

    assert await system.place(_buy(0.5))          # 0 + 750 ≤ 1000 → 통과
    with pytest.raises(DailyLimitExceeded):
        await system.place(_buy(1.0))             # 0 + 1500 > 1000 → 거부
    system.set_hl_daily_limit(0.0)                # 0 = 무제한
    assert await system.place(_buy(1.0))          # 이제 통과
    await system.wait()


async def test_amend_price_forbids_hl() -> None:
    # HL은 어떤 경우에도 정정 금지 — amend_price(유일 정정 라우팅)가 하드 거부한다.
    from kp_arb.gateways.hl_ws import HLWebSocketClient
    from kp_arb.gateways.mock_hl import MockHLGateway

    hl_gw = MockHLGateway()
    system = LiveSystem(
        gateway=MockLSGateway(),  # type: ignore[arg-type]
        order_book=OrderBook(),
        session=SessionService(),
        stock_ws=LSWebSocketClient(FakeConnector([])),
        hl_gateway=hl_gw,
        hl_ws=HLWebSocketClient(FakeConnector([])),
    )
    await system.start()
    oid = await system.place(OrderIntent(venue=Venue.HYPERLIQUID, underlying=SAMSUNG,
        instrument=Instrument.HL_PERP, side=Side.SELL, qty=0.1,
        order_type=OrderType.LIMIT, price=100.0))
    with pytest.raises(HLAmendForbidden):
        await system.amend_price(oid, 101.0)
    await system.wait()


async def test_attach_engine_uses_realtime_positions_and_place() -> None:
    # 엔진 연결: 포지션=OrderBook 실시간 값, 주문=place(등록 포함), 시세 콜백 연결.
    from collections.abc import Sequence as _Seq

    from kp_arb.domain.models import MarketState
    from kp_arb.strategy.base import Strategy

    captured: list[MarketState] = []

    class OneShotBuy(Strategy):
        """첫 호출에만 LS 매수 1건 — 이후 재주문 없음(중복 방지 확인용 아님, 단순화)."""

        def __init__(self) -> None:
            self.fired = False

        def evaluate(self, state: MarketState) -> _Seq[OrderIntent]:
            captured.append(state)
            if self.fired or state.underlying is not SAMSUNG:
                return []
            self.fired = True
            return [OrderIntent(venue=Venue.LS, underlying=SAMSUNG,
                                instrument=Instrument.KR_STOCK, side=Side.BUY,
                                qty=10, order_type=OrderType.MARKET)]

    system, _, _ = _system([_fill_frame("LS-1")])
    engine = system.attach_engine(OneShotBuy())
    await system.start()          # 일괄 조회: 삼성 100주 → OrderBook
    await system.place(OrderIntent(venue=Venue.LS, underlying=SAMSUNG,
                                   instrument=Instrument.KR_STOCK, side=Side.BUY,
                                   qty=10, order_type=OrderType.MARKET))  # "LS-1" 등록
    await system.wait()           # 체결 프레임 반영 → 110주

    await system.run_strategy_loop(engine, interval_s=0.0, max_cycles=1)

    # 엔진이 받은 MarketState의 포지션 = OrderBook 실시간 값(110주)
    samsung_states = [s for s in captured if s.underlying is SAMSUNG]
    assert samsung_states and samsung_states[0].positions[0].qty == 110
    # 전략 주문이 place 경유 → OrderBook에 자동 등록됨 ("LS-2")
    assert system.order_book.order("LS-2") is not None
    # 리스크 상태가 OrderBook의 "실시간" 잔고를 참조 — 체결(10주×70,000)이 즉시 차감됨
    assert engine.risk_state.account_available_funds[Account.KR_STOCK] == 5_000_000 - 700_000


async def test_strategy_loop_noop_places_nothing() -> None:
    from kp_arb.strategy.noop import NoopStrategy

    system, _, _ = _system([])
    engine = system.attach_engine(NoopStrategy())
    await system.start()
    await system.wait()
    await system.run_strategy_loop(engine, interval_s=0.0, max_cycles=3)
    assert system.order_book.open_orders() == []  # 주문 0건


async def test_same_ws_object_in_both_slots_wires_hooks_once() -> None:
    # 운영 사고 2026-10-12: xing은 한 객체가 주식·선물 두 자리에 들어오는데(DESIGN-ls-xing §2.2)
    # _wire가 두 자리에 각각 훅을 걸어 통보 하나가 두 번 처리됐다(부분체결 이중 반영 → HL 초과
    # 헤지). 같은 객체면 훅은 한 번만 — 선물 체결 C01 하나 = 장부 체결 한 번.
    gw = MockLSGateway()
    gw.seed_balance(Account.KR_DERIV, 50_000_000)
    c01 = json.dumps({"header": {"tr_cd": "C01"},
                      "body": {"ordno": "0000000001", "yakseq": "1", "chevol": "3",
                               "cheprice": "3000.00", "chetime": "103212739"}})
    ws = LSWebSocketClient(FakeConnector([c01]))
    system = LiveSystem(
        gateway=gw,  # type: ignore[arg-type]
        order_book=OrderBook(), session=SessionService(), stock_ws=ws, deriv_ws=ws,
    )
    seen_fills: list[str] = []
    system.order_book.track("1", OrderIntent(
        venue=Venue.LS, underlying=SAMSUNG, instrument=Instrument.KR_STOCK_FUTURE,
        side=Side.SELL, qty=10, order_type=OrderType.LIMIT, price=300_000.0,
        account=Account.KR_DERIV))
    await system.start()
    ws.on_fill.append(lambda f: seen_fills.append(f.fill_id))
    await system.wait()

    assert len(ws.on_fill) == 2 and len(ws.on_order_event) == 1    # 코어 훅 1(+시험 훅 1)
    assert len(ws.on_reconnect) == 1
    assert seen_fills == ["1"]
    order = system.order_book.order("1")
    assert order is not None and order.filled_qty == 3              # 한 번만 반영


async def test_hl_cancel_update_closes_by_remaining_sz() -> None:
    # 사용자 2026-10-13: "응답은 취소 주문이 잘 들어갔는지의 판단, 성공이면 취소 통보를 보고 판단."
    # 취소 통보(orderUpdates canceled)의 sz = 취소 시점 남은 수량. 장부 남은 수량(0.2)보다
    # 적으면(0.1)
    # 취소 직전 체결 0.1의 통보가 뒤따르는 중 — 열어 두고 기다렸다가 체결이 오면 닫는다(결정 69).
    from kp_arb.gateways.hl_ws import HLWebSocketClient

    cancel_upd = json.dumps({"channel": "orderUpdates", "data": [
        {"order": {"coin": "xyz:SMSN", "side": "A", "limitPx": "185.0", "sz": "0.1",
                   "oid": 777, "timestamp": 1.0, "origSz": "0.2"},
         "status": "canceled", "statusTimestamp": 1.0}]})
    hl_fill = json.dumps({"channel": "userFills", "data": {"fills": [
        {"coin": "xyz:SMSN", "px": "185.0", "sz": "0.1", "side": "A",
         "oid": 777, "tid": 1, "time": 1.0}]}})
    system = LiveSystem(
        gateway=MockLSGateway(),  # type: ignore[arg-type]
        order_book=OrderBook(), session=SessionService(),
        stock_ws=LSWebSocketClient(FakeConnector([])),
        hl_ws=HLWebSocketClient(FakeConnector([cancel_upd, hl_fill])),
    )
    system.order_book.track("777", _HL_INTENT)
    await system.start()
    await system.wait()
    order = system.order_book.order("777")
    assert order is not None and order.status is OrderStatus.CANCELLED
    assert order.filled_qty == 0.1 and order.cancelled_qty == 0.1 and not order.cancel_assumed


async def test_same_ws_object_reconnect_resyncs_both_ls_accounts() -> None:
    # 검토 2026-10-13 ★6: xing(같은 객체)은 "선물" 훅을 안 거니 재연결 재동기가 주식 계좌만 되던
    # 부작용(결정 68 ①) → 라벨 "xing"으로 두 계좌.
    ws = LSWebSocketClient(FakeConnector([]))
    system = LiveSystem(
        gateway=MockLSGateway(),  # type: ignore[arg-type]
        order_book=OrderBook(), session=SessionService(), stock_ws=ws, deriv_ws=ws,
    )
    scopes: list[Any] = []

    async def fake_refresh(scope: Any = None) -> None:
        scopes.append(scope)

    system.refresh_snapshot = fake_refresh  # type: ignore[method-assign]
    await system.start()
    assert len(ws.on_reconnect) == 1
    ws.on_reconnect[0]()
    await asyncio.sleep(0.05)
    assert scopes == [{Account.KR_STOCK, Account.KR_DERIV}]
    await system.wait()


async def test_stock_notice_with_same_number_does_not_touch_futures_order() -> None:
    # 운영 사고 2026-10-14 09:06(결정 73): 주식 계좌 HTS #4545 체결 8주(08:24, 미추적 보관) → 선물
    # 자동M
    # 선주문 #4545(09:06) 등록 때 재생돼 "8계약 체결" → HL 80계약 초과 헤지. 이제 통보는 계좌를 싣고
    # 장부는 (계좌, 번호)로 찾는다 — 주식 통보는 주식 주문에만, 선물 선주문은 그대로 0 체결.
    gw = MockLSGateway()
    gw.seed_balance(Account.KR_DERIV, 50_000_000)
    stock_fill = json.dumps({"header": {"tr_cd": "SC1"}, "body": {
        "accno": "20142871001", "ordno": "4545", "execno": "37246", "execqty": "8",
        "execprc": "1464000", "exectime": "082417137", "Isuno": "KR7000660001"}})
    stock_cancel = json.dumps({"header": {"tr_cd": "SC3"}, "body": {
        "accno": "20142871001", "ordno": "4514", "orgordno": "4508", "canccnfqty": "100"}})
    ws = LSWebSocketClient(FakeConnector([stock_fill, stock_cancel]), account_numbers={
        "20142871001": Account.KR_STOCK, "20142871002": Account.KR_DERIV})
    system = LiveSystem(
        gateway=gw,  # type: ignore[arg-type]
        order_book=OrderBook(), session=SessionService(), stock_ws=ws, deriv_ws=ws,
    )
    await system.start()
    await system.wait()  # 주식 통보 두 건이 미추적으로 보관됨
    for oid, price in (("4545", 1_475_000.0), ("4508", 1_474_000.0)):
        system.order_book.track(oid, OrderIntent(
            venue=Venue.LS, underlying=SAMSUNG, instrument=Instrument.KR_STOCK_FUTURE,
            side=Side.BUY, qty=1, order_type=OrderType.LIMIT, price=price,
            account=Account.KR_DERIV))
        system.order_book.replay_pending(oid)
    fut = system.order_book.order("4545", Account.KR_DERIV)
    assert fut is not None and fut.filled_qty == 0 and fut.is_open      # 주식 8주는 안 들어감
    fut2 = system.order_book.order("4508", Account.KR_DERIV)
    assert fut2 is not None and fut2.is_open and fut2.cancelled_qty == 0  # 주식 취소 100도 안 옴
    assert system.order_book.position_qty(SAMSUNG, Instrument.KR_STOCK_FUTURE,
                                          Account.KR_DERIV) == 0


async def test_deriv_ws_subscribes_futures_fills_only() -> None:
    system, _, deriv_connector = _system([], deriv_frames=[])
    await system.start()
    await system.wait()
    assert deriv_connector is not None
    trs = {json.loads(m)["body"]["tr_cd"] for m in deriv_connector.conn.sent}
    assert trs == {"O01", "C01", "H01"}  # 파생 WS는 선물 통보만
    types = {json.loads(m)["header"]["tr_type"] for m in deriv_connector.conn.sent}
    assert types == {"1"}  # 계좌 등록

def test_usdkrw_effective_priority_by_futures_window() -> None:
    # 판정용 환율(exec 결정 47, 사용자 확정 2026-09-28): 외환선물 우선시간(기본 08:45:00~15:45:00)
    # 안 = 선물 역산현물가만(현물이 있어도), 밖 = LS 현물환 → 역산현물가. 07:30 전은 계산불가.
    from datetime import datetime

    system, _, _ = _system([])
    inside, outside = datetime(2026, 7, 20, 10, 0), datetime(2026, 7, 20, 16, 0)
    assert system.usdkrw_effective(inside) == (None, "계산불가")     # 둘 다 없음
    system.usdkrw_theory = 1_500.0
    assert system.usdkrw_effective(inside) == (1_500.0, "선물역산")
    assert system.usdkrw_effective(outside) == (1_500.0, "선물역산")  # 밖이지만 현물 없음
    system.usdkrw_spot = 1_498.5
    assert system.usdkrw_effective(inside) == (1_500.0, "선물역산")   # 안 → 현물이 있어도 역산가
    assert system.usdkrw_effective(outside) == (1_498.5, "현물")      # 밖 → 현물 우선
    assert system.usdkrw_effective(datetime(2026, 7, 20, 7, 30)) == (1_498.5, "현물")
    # 안인데 역산가가 없으면 현물이 있어도 계산불가(사용자 확정: 우선시간 안 2순위 = 매매중단)
    system.usdkrw_theory = None
    assert system.usdkrw_effective(inside) == (None, "계산불가")
    assert system.usdkrw_effective(outside) == (1_498.5, "현물")
    # 07:30 전은 계산하지 않는다
    assert system.usdkrw_effective(datetime(2026, 7, 20, 7, 29, 59)) == (None, "계산불가")


def test_spot_source_hana_only_until_ls_cur_arrives() -> None:
    # 사용자 2026-10-14(exec 결정 70) + 2026-10-16 정정: 하나고시는 시동 뒤 LS CUR를 받기 전까지만.
    # CUR가 오면 09:00 전이라도 LS("9시 이전까지는 LS CUR가 들어올 때까지 하나고시를 사용하란
    # 거였지"). 한 번 LS면 계속 LS(하나고시 조회 종료). 옛 09:00 경계(FX_HANA_UNTIL)는 오독이라
    # 폐지.
    system, _, _ = _system([])
    assert system.hana_spot_needed()                       # 아직 LS가 출처가 된 적 없음
    system._resolve_spot()
    assert system.usdkrw_spot is None and system.usdkrw_spot_src is None
    system._apply_hana_spot(1_380.0)                       # 시동 직후 하나고시
    assert (system.usdkrw_spot, system.usdkrw_spot_src) == (1_380.0, "하나고시")
    assert system.hana_spot_needed()
    system._apply_fx_spot(1_381.5)                         # LS CUR 첫 수신(언제든) → 즉시 LS
    assert (system.usdkrw_spot, system.usdkrw_spot_src) == (1_381.5, "LS")
    assert not system.hana_spot_needed()                   # 조회 끝
    system._apply_hana_spot(1_379.0)                       # 뒤늦은 하나고시 값은 LS를 못 밀어냄
    assert system.usdkrw_spot_src == "LS"
    system._apply_fx_spot(1_381.7)                         # 이후 CUR 틱은 값만 갱신
    assert (system.usdkrw_spot, system.usdkrw_spot_src) == (1_381.7, "LS")
    # 하나고시 조회가 안 되는 상태라도 CUR가 있으면 LS
    other, _, _ = _system([])
    other._apply_fx_spot(1_382.0)
    assert (other.usdkrw_spot, other.usdkrw_spot_src) == (1_382.0, "LS")
    # 판정용(결정 47)·정산용은 그대로 usdkrw_spot을 본다 — 08:30은 우선시간(08:45~) 전 = "밖" → 현물
    from datetime import datetime

    early = datetime(2026, 10, 14, 8, 30)
    fresh, _, _ = _system([])
    fresh._apply_hana_spot(1_379.0)
    assert fresh.usdkrw_effective(early) == (1_379.0, "현물")
    assert fresh.fx_entry_rate(early) == 1_379.0


async def test_cancel_many_batches_hl_and_closes_by_order_update() -> None:
    # 일괄 취소(2026-09-28): HL은 게이트웨이 cancel_orders 한 번에 묶고(요청 한도). 실패 건은 사유를
    # 돌려주고 거부내역에 남긴다. 모르는 번호는 사유만. LS는 한 건씩. 성공 건은 응답으로 닫지 않고
    # 취소 통보(orderUpdates canceled, sz)로 닫는다(사용자 2026-10-13: 응답은 접수 확인, 판단은
    # 통보).
    from collections.abc import Sequence

    from kp_arb.gateways.mock_hl import MockHLGateway

    class BulkHL(MockHLGateway):
        def __init__(self) -> None:
            super().__init__()
            self.batches: list[list[str]] = []

        async def cancel_orders(self, order_ids: Sequence[str]) -> list[str | None]:
            self.batches.append(list(order_ids))
            return [None if oid != "H2" else "Order H2 was never placed" for oid in order_ids]

    hl = BulkHL()
    system, _, _ = _system([])
    system._hl = hl
    for oid in ("H1", "H2", "H3"):
        system.order_book.track(oid, OrderIntent(
            venue=Venue.HYPERLIQUID, underlying=SAMSUNG, instrument=Instrument.HL_PERP,
            side=Side.SELL, qty=1, price=1000.0))
    res = await system.cancel_many(["H1", "H2", "H3", "NOPE"])
    assert hl.batches == [["H1", "H2", "H3"]]                    # HL 세 건이 한 요청
    assert res[0] == ("H1", None) and res[2] == ("H3", None)
    assert res[1][0] == "H2" and res[1][1] is not None and "never placed" in res[1][1]
    assert res[3][0] == "NOPE" and res[3][1] is not None
    from kp_arb.gateways.hl_ws import OrderUpdate
    assert system.order_book.order("H1").is_open      # 응답만으로는 안 닫힘
    system._on_hl_order_update(OrderUpdate(oid="H1", coin="xyz:SMSN", status="canceled",
                                           side="A", sz=1.0, orig_sz=1.0, limit_px=1000.0))
    assert not system.order_book.order("H1").is_open  # 통보(sz=남은 전부) → 닫힘
    assert system.order_book.order("H3").is_open
    h2 = system.order_book.order("H2")
    assert h2 is not None and h2.is_open                         # 실패 건은 장부에 남음
    assert any(r.get("order_id") == "H2" for r in system.rejects)  # 거부내역에 기록


async def test_place_many_sends_one_request_and_handles_each_result() -> None:
    # 묶음 발주(exec §7D, 사용자 2026-09-30): HL 주문 여러 건을 게이트웨이 place_orders 한 번에.
    # 접수 건은 장부에 등록(즉시체결 포함), 거부 건은 거부내역에. 일일 한도는 주문마다(같은 묶음의
    # 앞 주문 금액을 더해서) — 한도에 걸린 주문은 보내지 않는다.
    from collections.abc import Sequence

    from kp_arb.gateways.base import PlaceResult
    from kp_arb.gateways.mock_hl import MockHLGateway

    class BulkHL(MockHLGateway):
        def __init__(self) -> None:
            super().__init__()
            self.batches: list[list[float]] = []

        async def place_orders(self, intents: Sequence[OrderIntent],
                               cloids: Sequence[str | None] | None = None
                               ) -> list[PlaceResult]:
            self.batches.append([float(i.price or 0) for i in intents])
            out = []
            for n, intent in enumerate(intents):
                if intent.price == 1002.0:
                    out.append(PlaceResult(None, error="HL order not accepted: margin"))
                elif intent.price == 1003.0:
                    out.append(PlaceResult(f"B{n}", fill=(0.4, 1003.0)))
                else:
                    out.append(PlaceResult(f"B{n}"))
            return out

    def intent(price: float) -> OrderIntent:
        return OrderIntent(venue=Venue.HYPERLIQUID, underlying=SAMSUNG,
                           instrument=Instrument.HL_PERP, side=Side.SELL, qty=1, price=price,
                           post_only=True)

    hl = BulkHL()
    system, _, _ = _system([])
    system._hl = hl
    res = await system.place_many([intent(1001.0), intent(1002.0), intent(1003.0)])
    assert hl.batches == [[1001.0, 1002.0, 1003.0]]            # 세 건이 한 요청, 보낸 순서 그대로
    assert [r.order_id for r in res] == ["B0", None, "B2"]
    assert res[1].error is not None and "margin" in res[1].error and not res[1].whole
    b0, b2 = system.order_book.order("B0"), system.order_book.order("B2")
    assert b0 is not None and b0.is_open and b0.filled_qty == 0
    assert b2 is not None and abs(b2.filled_qty - 0.4) < 1e-9  # 발주 즉시체결 선반영
    assert any("margin" in str(r.get("reason", "")) for r in system.rejects)
    # 일일 한도: 당일 0 + 1001 통과, 다음 1001은 누적 2002 > 한도 1500 → 그 건만 안 보냄
    system.set_hl_daily_limit(1500.0)
    res2 = await system.place_many([intent(1001.0), intent(1001.0)])
    assert hl.batches[-1] == [1001.0]
    assert res2[0].order_id == "B0" and res2[1].order_id is None
    assert res2[1].error is not None and "일일 한도" in res2[1].error
    # 게이트웨이가 통째로 실패 → 전부 결과 모름(whole), 예외는 밖으로 안 나간다
    async def boom(*_a: object, **_k: object) -> list[PlaceResult]:
        raise ConnectionError("reset")

    hl.place_orders = boom  # type: ignore[method-assign]
    system.set_hl_daily_limit(0.0)
    res3 = await system.place_many([intent(1001.0), intent(1004.0)])
    assert all(r.order_id is None and r.whole for r in res3)
    assert res3[0].error is not None and "ConnectionError" in res3[0].error


def test_ws_statuses_dedupes_shared_xing_client() -> None:
    # xing은 소켓 하나 — 주식·선물 자리에 같은 객체. 메인창 WS 표에 한 줄만(운영 PC 실측 2026-09-29:
    # 'LS xing'이 수신 건수까지 같은 채 두 줄로 보임).
    system, _, _ = _system([], deriv_frames=[])
    assert len(system.ws_statuses()) == 2          # 주식·선물이 다른 객체면 두 줄(OpenAPI)
    system._deriv_ws = system._stock_ws
    assert len(system.ws_statuses()) == 1          # 같은 객체면 한 줄(xing)


def test_disparity_board_computes_pairs() -> None:
    # DESIGN §6.1: HL 환산 disp vs 국내(SF/ETF) disp → 진입/청산 스프레드.
    from kp_arb.domain.enums import SessionPhase
    from kp_arb.domain.models import Quote
    from kp_arb.etf_theory import EtfTheoryInputs

    system, _, _ = _system([])
    system.futures_symbols[SAMSUNG] = "A1167000"
    system.futures_expiry[(SAMSUNG, Instrument.KR_STOCK_FUTURE)] = 202612  # 먼 만기 — 테스트 안정성
    system.etf_symbols[SAMSUNG] = "0193W0"
    system.usdkrw_theory = 1_500.0
    system.trades[(SAMSUNG, Instrument.KR_STOCK, "krx")] = 300_000.0  # 기초 현재가
    system.stock_change_pct[(SAMSUNG, "krx")] = 0.0  # 기초 등락률(drate) 0%
    system.session.seed_phase(SessionPhase.REGULAR)  # 정규장 공식 사용
    system.etf_theory[SAMSUNG] = EtfTheoryInputs(prev_nav=20_000.0, leverage=2.0)
    system.quotes[(SAMSUNG, Instrument.HL_PERP, "hl")] = Quote(
        underlying=SAMSUNG, instrument=Instrument.HL_PERP,
        bid=201.0, ask=202.0, ts=0.0, market="hl",
    )
    system.quotes[(SAMSUNG, Instrument.KR_STOCK_FUTURE, "krx")] = Quote(
        underlying=SAMSUNG, instrument=Instrument.KR_STOCK_FUTURE,
        bid=301_000.0, ask=302_000.0, ts=0.0,
    )
    system.quotes[(SAMSUNG, Instrument.KR_ETF, "krx")] = Quote(
        underlying=SAMSUNG, instrument=Instrument.KR_ETF,
        bid=20_000.0, ask=20_050.0, ts=0.0,
    )
    system.quotes[(SAMSUNG, Instrument.KR_STOCK, "krx")] = Quote(
        underlying=SAMSUNG, instrument=Instrument.KR_STOCK,
        bid=299_500.0, ask=300_500.0, ts=0.0,
    )
    # 기초가(stock_last)는 통합(uni) 1호가 가중값(10-27) — 잔량 없음 → 중간값 300,000
    system.quotes[(SAMSUNG, Instrument.KR_STOCK, "uni")] = Quote(
        underlying=SAMSUNG, instrument=Instrument.KR_STOCK,
        bid=299_500.0, ask=300_500.0, ts=0.0, market="uni",
    )

    board = system.disparity_board(1)  # 1호가만 있어 est=1호가로 축약(수치 동일)

    sf = board[(SAMSUNG, Instrument.KR_STOCK_FUTURE)]
    # HL 환산: bid 301,500 / ask 303,000, 기초 300,000 → disp +0.5% / +1.0%
    assert sf.hl.bid is not None and abs(sf.hl.bid - 0.005) < 1e-9
    assert sf.hl.ask is not None and abs(sf.hl.ask - 0.010) < 1e-9
    # SF 이론가 = 300,000 × (1 + 3.5% × 잔존일/365) > 300,000 → disp는 그 대비
    assert sf.kr.bid is not None and sf.spread.entry is not None
    # 국내 maker 기준(meme.xlsx): 진입 = HL매수d − 국내매수d / 청산 = HL매도d − 국내매도d
    assert sf.spread.entry == sf.hl.bid - sf.kr.bid
    assert sf.spread.exit == (sf.hl.ask or 0) - (sf.kr.ask or 0)

    etf = board[(SAMSUNG, Instrument.KR_ETF)]
    # ETF 이론가 = 20,000(기초 등락률 0) → ask 20,050 disp +0.25% (인프라 유지 확인용)
    assert etf.kr.ask is not None and abs(etf.kr.ask - 0.0025) < 1e-9
    assert etf.spread.exit == (etf.hl.ask or 0) - (etf.kr.ask or 0)

    st = board[(SAMSUNG, Instrument.KR_STOCK)]
    # 주식 쌍: 기준가 = 자기 현재가 300,000 (이론가 없음 — 옛 엑셀 현대차 AE62 패턴)
    assert st.kr.bid is not None and abs(st.kr.bid - (-500 / 300_000)) < 1e-12
    assert st.kr.ask is not None and abs(st.kr.ask - (500 / 300_000)) < 1e-12
    assert st.spread.entry == st.hl.bid - st.kr.bid  # 진입 공식 동일 (maker 기준)
    assert st.kr_last is not None and abs(st.kr_last) < 1e-12  # 현재가 괴리는 항상 0


def test_disparity_board_est_is_quantity_dependent() -> None:
    # 신호 = 발주 수량 기준 est-price. 큰 수량은 깊은 호가를 먹어 스프레드가 달라진다(§6.1-2).
    from kp_arb.domain.enums import SessionPhase
    from kp_arb.domain.models import Quote

    system, _, _ = _system([])
    system.futures_symbols[SAMSUNG] = "A1167000"
    system.futures_expiry[(SAMSUNG, Instrument.KR_STOCK_FUTURE)] = 202612
    system.usdkrw_theory = 1_500.0
    # 현재가 = 통합 1호가 가중값(2026-10-27) — 매수1=매도1=300,000으로 시드하면 그 값
    system.quotes[(SAMSUNG, Instrument.KR_STOCK, "uni")] = Quote(
        underlying=SAMSUNG, instrument=Instrument.KR_STOCK, bid=300_000.0, ask=300_000.0,
        ts=0.0, bid_qty=1.0, ask_qty=1.0, market="uni")
    system.stock_change_pct[(SAMSUNG, "krx")] = 0.0
    system.session.seed_phase(SessionPhase.REGULAR)
    # 1호가는 얕고(잔량 1), 2호가는 깊다(잔량 100) — 큰 수량이면 2호가까지 먹는다.
    system.quotes[(SAMSUNG, Instrument.HL_PERP, "hl")] = Quote(
        underlying=SAMSUNG, instrument=Instrument.HL_PERP, bid=201.0, ask=202.0,
        ts=0.0, market="hl", bids=[(201.0, 1.0), (200.0, 100.0)],
        asks=[(202.0, 1.0), (203.0, 100.0)])
    system.quotes[(SAMSUNG, Instrument.KR_STOCK_FUTURE, "krx")] = Quote(
        underlying=SAMSUNG, instrument=Instrument.KR_STOCK_FUTURE,
        bid=301_000.0, ask=302_000.0, ts=0.0,
        bids=[(301_000.0, 1.0), (300_000.0, 100.0)],
        asks=[(302_000.0, 1.0), (303_000.0, 100.0)])

    small = system.disparity_board(1)[(SAMSUNG, Instrument.KR_STOCK_FUTURE)]
    big = system.disparity_board(50)[(SAMSUNG, Instrument.KR_STOCK_FUTURE)]
    assert small.spread.entry is not None and big.spread.entry is not None
    assert small.spread.entry != big.spread.entry   # 수량 종속 = est 반영 증거
    assert small.spread.exit != big.spread.exit


def test_pair_signal_est_based() -> None:
    import pytest

    # 7-3a: 진입 = HL매수d(est) − 국내매수d / 청산 = HL매도d(est) − 국내매도d.
    # 주식 쌍(기준가=자기 현재가 300,000, 환율 1,500)으로 검산.
    from kp_arb.domain.models import Quote

    system, _, _ = _system([])
    system.usdkrw_theory = 1_500.0
    system.trades[(SAMSUNG, Instrument.KR_STOCK, "krx")] = 300_000.0
    # 기준가 = 통합(uni) 1호가 가중값(10-27) — 잔량 없음 → 중간값 300,000
    system.quotes[(SAMSUNG, Instrument.KR_STOCK, "uni")] = Quote(
        underlying=SAMSUNG, instrument=Instrument.KR_STOCK,
        bid=299_500.0, ask=300_500.0, ts=0.0, market="uni")
    system.quotes[(SAMSUNG, Instrument.HL_PERP, "hl")] = Quote(
        underlying=SAMSUNG, instrument=Instrument.HL_PERP,
        bid=201.0, ask=202.0, ts=0.0, market="hl",
        bids=[(201.0, 3.0), (200.0, 100.0)],
        asks=[(202.0, 3.0), (203.0, 100.0)])

    entry, exit_ = system.pair_signal(SAMSUNG, Instrument.KR_STOCK, 5, 5)
    # est(매수쪽, 5계약) = (201×3 + 200×2)/5 = 200.6 → 환산 300,900 → HL disp +0.003
    # 국내 매수d = (299,500−300,000)/300,000 = −1/600 → entry = 0.003 + 1/600
    assert entry == pytest.approx(0.003 + 1 / 600)
    # est(매도쪽) = (202×3 + 203×2)/5 = 202.4 → 303,600 → +0.012, 국내 매도d = +1/600
    assert exit_ == pytest.approx(0.012 - 1 / 600)

    # 수량이 커지면 est가 나빠져 진입 신호는 줄어든다 (2호가까지 파고듦)
    entry_big, _ = system.pair_signal(SAMSUNG, Instrument.KR_STOCK, 50, 50)
    assert entry_big is not None and entry is not None and entry_big < entry


async def test_fx_auction_places_hedge_on_new_stock_future() -> None:
    # 원달러선물 동시호가 대응: 삼성 주식선물 신규주문 접수(O01) → KR_FX 대응주문 발주.
    from kp_arb.fx_auction import FxAuctionSettings
    o01 = json.dumps({"header": {"tr_cd": "O01"}, "body": {
        "fnoIsuno": "A1169000", "bnstp": "2", "ordqty": "20",
        "ordprc": "142150", "ordno": "2224", "orgordno": "0"}})
    system, _, _ = _system([], deriv_frames=[o01])
    system.futures_symbols = {SAMSUNG: "A1169000"}  # 코드→종목 매칭용
    system.start_fx_auction(FxAuctionSettings(
        windows=(("00:00", "23:59"),), fx_code="175X9000",  # 항상 시간창 안
        price=1421.5, tick=10, hedge_ratio=0.5))
    await system.start()
    await system.wait()
    if system._bg:  # 백그라운드 발주 태스크 완료 대기
        await asyncio.gather(*list(system._bg))
    # 삼성 매수 20계약 @142150 → 원달러선물 매도 1계약 @1420.5
    assert system._gw.fx_placed == [("175X9000", Side.SELL, 1, 1420.5)]
    assert system.fx_hedges and system.fx_hedges[0]["status"] == "접수"


async def test_fx_auction_ignores_when_stopped_or_amend() -> None:
    # 실행 안 함 + 정정(orgordno≠0)이면 대응 안 함.
    new = json.dumps({"header": {"tr_cd": "O01"}, "body": {
        "fnoIsuno": "A1169000", "bnstp": "2", "ordqty": "20",
        "ordprc": "142150", "ordno": "2224", "orgordno": "0"}})
    amend = json.dumps({"header": {"tr_cd": "O01"}, "body": {
        "fnoIsuno": "A1169000", "bnstp": "2", "ordqty": "20",
        "ordprc": "142150", "ordno": "2232", "orgordno": "2224"}})  # 정정
    system, _, _ = _system([], deriv_frames=[new, amend])
    system.futures_symbols = {SAMSUNG: "A1169000"}
    # start_fx_auction 호출 안 함 → 실행중 아님
    await system.start()
    await system.wait()
    if system._bg:
        await asyncio.gather(*list(system._bg))
    assert system._gw.fx_placed == []  # 미실행이라 대응 없음


def test_set_carry_rates_replaces_theory_rates() -> None:
    # 공통설정 이자율 주입 — 환율(fx)·주식선물(eq) 연이자율이 이론가 계산에 반영된다.
    system, _, _ = _system([])
    system.set_carry_rates(fx=0.02, eq=0.04)
    assert system._carry.fx == 0.02
    assert system._carry.stock_futures == 0.04


def test_monitor_snapshot_structure() -> None:
    # 시세 모니터 스냅샷 — 코어가 LS/HL 표 + 괴리보드 + 환율·잔고·장운영을 조립(모니터는 렌더만).
    from kp_arb.core_server import monitor_snapshot

    assert monitor_snapshot(None, 1, 0.0, 0.0) == {"connected": False}
    system, _, _ = _system([])
    snap = monitor_snapshot(system, 1, 0.0, 0.0)
    assert snap["connected"] is True
    assert set(snap) >= {"fx", "phase", "balances", "ls", "hl", "board"}
    assert all("theory" in r and "disp" in r for r in snap["ls"])   # LS 행: 이론가·괴리
    assert all("mark" in r and "oracle" in r for r in snap["hl"])   # HL 행: 마크·오라클
    # 시세 화면 HL 호가단위 콤보용 — 종목별 적용값 + 숫자 틱 표(가격 미수신이면 빈 목록)
    assert set(snap["hl_merge"]) == {u.value for u in Underlying}
    assert set(snap["hl_merge_ticks"]) == {u.value for u in Underlying}
    assert all(v == [] for v in snap["hl_merge_ticks"].values())  # HL 시세 없음 → 빈 표


def test_monitor_snapshot_merges_krx_nxt() -> None:
    # HTS처럼 통합: 매수는 높은 쪽(NXT), 매도는 낮은 쪽(KRX)을 코어가 골라 내려준다.
    from kp_arb.core_server import monitor_snapshot
    from kp_arb.domain.models import Quote

    system, _, _ = _system([])
    system.quotes[(SAMSUNG, Instrument.KR_STOCK, "krx")] = Quote(
        underlying=SAMSUNG, instrument=Instrument.KR_STOCK,
        bid=292_500, ask=293_000, ts=1.0, bid_qty=100, ask_qty=50, market="krx")
    system.quotes[(SAMSUNG, Instrument.KR_STOCK, "nxt")] = Quote(
        underlying=SAMSUNG, instrument=Instrument.KR_STOCK,
        bid=292_550, ask=293_050, ts=1.0, bid_qty=30, ask_qty=20, market="nxt")

    stock = next(r for r in monitor_snapshot(system, 1, 0.0, 0.0)["ls"]
                 if r["underlying"] == "samsung" and r["instrument"] == "kr_stock")
    assert stock["ask"] == 293_000 and stock["ask_qty"] == 50   # 매도: KRX가 낮음
    assert stock["bid"] == 292_550 and stock["bid_qty"] == 30   # 매수: NXT가 높음


async def test_refresh_quote_plan_registers_only_plan_and_fx_on_deriv_channel() -> None:
    # DESIGN-ls-xing §9(2026-10-23): 종목·월물 시세는 계획(refresh_quote_plan)으로만 등록 — 주식
    # WS엔
    # 주식·선물 TR, 원달러(FC9/YF9)는 선물 토큰 WS가 따로 있으면 그쪽. 옛 전부 등록(H1_/UH1/S3_…)은
    # 없다. 다시 불러도 차이 없으면 아무것도 안 보낸다.
    from kp_arb.quote_plan import QuotePlanInput

    system, stock_conn, deriv_conn = _system([], deriv_frames=[])
    system.futures_symbols[SAMSUNG] = "A116B000"
    system.next_futures_symbols[SAMSUNG] = "A116C000"
    inp = QuotePlanInput(symbols_on=frozenset({SAMSUNG}),
                         futures_codes={(SAMSUNG, "near"): "A116B000",
                                        (SAMSUNG, "next"): "A116C000"},
                         fx_code="A756B000")
    wanted = await system.refresh_quote_plan(inp)
    assert system.quote_plan == wanted and ("FC9", "A756B000") in wanted
    await system.start()
    await system.wait()
    assert deriv_conn is not None
    stock_trs = {json.loads(m)["body"]["tr_cd"] for m in stock_conn.conn.sent}
    deriv_trs = {json.loads(m)["body"]["tr_cd"] for m in deriv_conn.conn.sent}
    assert {"UYS", "UH1", "VI_", "JH0", "YJC", "JIF", "SC1", "CUR"} <= stock_trs
    assert "US3" not in stock_trs  # 주식 체결은 안 받는다(2026-10-27)
    # 주식 호가는 통합 UH1 하나(10-27 오후) — 거래소별 H1_/NH1 없음
    assert not stock_trs & {"H1_", "NH1", "S3_", "NS3", "YS3", "JC0", "FC9", "DC0", "S2_", "NS2"}
    assert {"FC9", "YF9", "C01"} <= deriv_trs and "US3" not in deriv_trs
    keys = {json.loads(m)["body"]["tr_key"] for m in stock_conn.conn.sent
            if json.loads(m)["body"]["tr_cd"] == "JH0"}
    assert keys == {"A116B000"}  # 근월물만(종목 상태가 차근을 안 고름)
    # 선물 코드 대응은 구독과 무관하게 등록돼 있어 차근 프레임도 해석된다
    assert system._stock_ws._futures_underlying["A116C000"] == (
        SAMSUNG, Instrument.KR_STOCK_FUTURE_NEXT)


async def test_stock_trade_mirrors_to_uni_from_exchange_split_stream() -> None:
    # §9: 주식 체결(NS3, NXT 개장·동시호가가 켜진 동안만)은 trades에 남고 "통틀어 마지막"(uni)도
    # 거울로 만든다. stock_last는 체결이 아니라 1호가 가중값(사용자 2026-10-27)이라
    # 체결만으로는 None.
    from kp_arb.gateways.ls_ws import TradeTick

    system, _, _ = _system([])
    system._wire()
    fan = system._stock_ws.on_trade[-1]
    fan(TradeTick(underlying=SAMSUNG, instrument=Instrument.KR_STOCK, price=70_000.0, ts=0.0,
                  market="krx", change_pct=0.5))
    fan(TradeTick(underlying=SAMSUNG, instrument=Instrument.KR_STOCK, price=70_100.0, ts=0.0,
                  market="nxt"))
    assert system.trades[(SAMSUNG, Instrument.KR_STOCK, "krx")] == 70_000.0
    assert system.trades[(SAMSUNG, Instrument.KR_STOCK, "nxt")] == 70_100.0
    assert system.trades[(SAMSUNG, Instrument.KR_STOCK, "uni")] == 70_100.0
    assert system.stock_last(SAMSUNG) is None
    assert system.stock_change_pct[(SAMSUNG, "krx")] == 0.5
    fan(TradeTick(underlying=SAMSUNG, instrument=Instrument.HL_PERP, price=50.0, ts=0.0,
                  market="hl"))
    assert system.trades[(SAMSUNG, Instrument.KR_STOCK, "uni")] == 70_100.0  # HL은 안 섞임


def test_daily_logs_keep_whole_day_and_roll_at_midnight() -> None:
    # 사용자 확정 2026-09-16: 체결·취소내역은 시동 이후 당일치 전부(옛 최근 200건·화면 50건
    # 상한 폐지), 날짜가 바뀌면 비운다. 코어 스냅샷도 자르지 않는다.
    from collections import deque

    from kp_arb.bootstrap import roll_daily_logs

    fills: deque[dict[str, object]] = deque()
    cancels: deque[dict[str, object]] = deque()
    state: dict[str, str] = {}
    assert roll_daily_logs(state, "2026-09-16", fills, cancels) is True  # 첫 기록 — 날짜만 잡음
    for i in range(500):
        fills.appendleft({"i": i})
    assert roll_daily_logs(state, "2026-09-16", fills, cancels) is False and len(fills) == 500
    assert roll_daily_logs(state, "2026-09-17", fills, cancels) is True
    assert not fills and not cancels and state["day"] == "2026-09-17"


async def test_cancel_many_with_accounts_tells_same_number_apart() -> None:
    # 검토 2026-10-13 G2(결정 73 마무리): 주식 HTS 주문과 선물 선주문이 **같은 번호로 함께 열려**
    # 있으면(10-14 사고 조합) 번호만으로는 못 가려 "unknown"으로 건너뛰어 선주문이 LS에 남았다.
    # 계좌를 같이 넘기면 각각 제 계좌로 취소하고, 결과는 입력 순서대로 온다.
    from kp_arb.domain.enums import Account

    system, _, _ = _system([])
    sent: list[tuple[str, float | None, Account | None]] = []

    async def _cancel(order_id: str, qty: float | None = None,
                      account: Account | None = None) -> None:
        sent.append((order_id, qty, account))

    system._gw.cancel_order = _cancel  # type: ignore[method-assign]
    system.order_book.track("4545", OrderIntent(
        venue=Venue.LS, underlying=SAMSUNG, instrument=Instrument.KR_STOCK,
        side=Side.SELL, qty=8, price=80_000.0, account=Account.KR_STOCK))
    system.order_book.track("4545", OrderIntent(
        venue=Venue.LS, underlying=SAMSUNG, instrument=Instrument.KR_STOCK_FUTURE,
        side=Side.BUY, qty=10, price=80_000.0, account=Account.KR_DERIV))
    # 계좌 없이 — 둘 다 열려 있어 가릴 수 없음 → 보내지 않고 사유만
    res0 = await system.cancel_many(["4545"])
    assert res0[0][1] is not None and "unknown" in res0[0][1] and sent == []
    # 계좌와 함께 — 각각 제 계좌로 취소(수량은 그 주문의 남은 수량)
    res = await system.cancel_many(["4545", "4545"], [Account.KR_DERIV, Account.KR_STOCK])
    assert res == [("4545", None), ("4545", None)]
    assert sent == [("4545", 10.0, Account.KR_DERIV), ("4545", 8.0, Account.KR_STOCK)]
    import pytest
    with pytest.raises(ValueError, match="길이"):
        await system.cancel_many(["4545"], [None, None])


async def test_failed_hl_notice_right_after_grace_end_is_still_adopted() -> None:
    # 검토 2026-10-13 ★8(a): 유예가 지난 직후~재조회가 깨어나기 전 찰나에 온 통보 — 옛 코드는
    # pop만 하고
    # 버려 재조회가 "이미 식별됨"으로 끝나 살아 있는 주문이 영영 빠졌다. 통보가 왔다 = 살아 있다
    # → 등록.
    import asyncio as _aio
    import time as _t

    import pytest

    system, _, cloid, noted = _failing_hl_system(grace_s=5.0)
    with pytest.raises(ConnectionError):
        await system.place(_HL_INTENT)
    for t in list(system._bg):
        t.cancel()  # 유예 끝 재조회가 아직 안 깨어난 상태를 고정
    await _aio.sleep(0)
    intent, _ = system._hl_failed[cloid]
    system._hl_failed[cloid] = (intent, _t.monotonic() - 1.0)  # 유예는 이미 지남
    await system.start()
    await system.wait()  # orderUpdates(cloid)·userFills 도착
    order = system.order_book.order("777")
    assert order is not None and order.filled_qty == 0.2 and noted == ["777"]
    assert system.error_seq == 1 and cloid not in system._hl_failed


def test_code_kind_tells_stock_from_derivative() -> None:
    from kp_arb.bootstrap import code_kind

    assert code_kind("KR7005930003") == ("stock", "005930")   # SC1 Isuno(ISIN)
    assert code_kind("A005930") == ("stock", "005930")
    assert code_kind("005930") == ("stock", "005930")
    assert code_kind("A1167000") == ("future", "A1167000")    # 주식선물(테스트 표기)
    assert code_kind("111V9000") == ("future", "111V9000")
    assert code_kind("175X9000") == ("future", "175X9000")    # 원달러선물
    # 선물 체결 통보(C01) shcode는 ISIN(KR4+코드+검사숫자) — 10-19 실측 전엔 모르는 코드로
    # 통과돼 종목 대조가 비어 있었다
    assert code_kind("KR4A506B0002") == ("future", "A506B000")
    assert code_kind("") == (None, "") and code_kind("XYZ") == (None, "XYZ")


async def test_fill_symbol_check_rejects_other_kind_and_passes_unknown_same_kind() -> None:
    # 검토 2026-10-13 G3: 2차 방어(종목 대조)가 상품이 다른 바로 그 경우에 눈을 감았다 — 선물
    # 주문에 주식
    # 코드 체결(10-14 사고 모양)은 변환기가 모르는 코드라 통과. 이제 코드 종류를 먼저 가른다:
    # 종류가 다르면 거부, 같은 종류인데 모르는 월물이면 통과(+경고), 종목이 다르면 거부.
    system, _, _ = _system([])
    system.futures_symbols = {SAMSUNG: "A1167000", Underlying.SK_HYNIX: "A1168000"}
    system.order_book.track("9", OrderIntent(
        venue=Venue.LS, underlying=SAMSUNG, instrument=Instrument.KR_STOCK_FUTURE,
        side=Side.BUY, qty=1, order_type=OrderType.LIMIT, price=1_000.0, account=Account.KR_DERIV))
    system.order_book.track("8", OrderIntent(
        venue=Venue.LS, underlying=SAMSUNG, instrument=Instrument.KR_STOCK,
        side=Side.BUY, qty=10, order_type=OrderType.LIMIT, price=80_000.0,
        account=Account.KR_STOCK))

    def fill(oid: str, acct: Account, sym: str) -> Fill:
        return Fill(fill_id="x", order_id=oid, qty=1, price=1.0, ts=0, account=acct, symbol=sym,
                    venue=Venue.LS)

    ok = system._fill_symbol_ok
    assert ok(fill("9", Account.KR_DERIV, "KR7005930003")) is False   # 선물 주문 + 주식 ISIN → 거부
    assert ok(fill("9", Account.KR_DERIV, "A005930")) is False
    assert ok(fill("9", Account.KR_DERIV, "A1167000")) is True        # 제 월물
    assert ok(fill("9", Account.KR_DERIV, "A1199000")) is True        # 모르는 월물 — 통과(경고)
    assert ok(fill("9", Account.KR_DERIV, "A1168000")) is False       # 하이닉스 선물 → 거부
    assert ok(fill("8", Account.KR_STOCK, "A1167000")) is False       # 주식 주문 + 선물 코드 → 거부
    assert ok(fill("8", Account.KR_STOCK, "KR7005930003")) is True    # ISIN도 풀어서 대조
    assert ok(fill("8", Account.KR_STOCK, "KR7000660001")) is False   # 하이닉스 주식 → 거부
    assert ok(fill("8", Account.KR_STOCK, "")) is True                # 코드 없음 — 통과


async def test_refresh_snapshot_keeps_positions_of_account_whose_query_failed() -> None:
    # 검토 2026-10-13 10번 ②: 포지션 조회에 실패한 계좌의 포지션·잔고를 빈 값으로 덮지 않는다 —
    # 옛 코드는 scope=None이면 전부 비워 선물 계좌 조회가 한 번 실패하면 공매도 검증이 오거부.
    from kp_arb.gateways.ls_tr import RestError

    system, _, _ = _system([])
    system.order_book.load_snapshot(
        positions=[Position(venue=Venue.LS, instrument=Instrument.KR_STOCK_FUTURE,
                            underlying=SAMSUNG, side=Side.SELL, qty=3, avg_price=1_000.0,
                            account=Account.KR_DERIV)],
        balances={Account.KR_DERIV: 7_000_000.0})
    gw = system._gw
    orig = gw.get_positions

    async def _positions(account: Account) -> Any:
        if account is Account.KR_DERIV:
            raise RestError("500 server error")
        return await orig(account)

    gw.get_positions = _positions  # type: ignore[method-assign]
    await system.refresh_snapshot()
    ob = system.order_book
    assert ob.position_qty(SAMSUNG, Instrument.KR_STOCK_FUTURE, Account.KR_DERIV) == -3  # 유지
    assert ob.balance(Account.KR_DERIV) == 7_000_000.0                                   # 유지
    assert ob.position_qty(SAMSUNG, Instrument.KR_STOCK, Account.KR_STOCK) == 100        # 조회값


async def test_refresh_snapshot_requeries_once_when_fill_lands_during_round_trip() -> None:
    # 검토 2026-10-13 10번 ①: REST 왕복 중 체결이 장부에 들어오면 스냅샷(조회 시점 값)이 그 체결을
    # 품었는지 알 수 없다 — 경고 뒤 같은 범위를 한 번 더 조회한다(한 번만, 무한 반복 아님).
    system, _, _ = _system([])
    system.snapshot_retry_delay_s = 0.0
    system.order_book.track("77", OrderIntent(
        venue=Venue.LS, underlying=SAMSUNG, instrument=Instrument.KR_STOCK,
        side=Side.BUY, qty=10, order_type=OrderType.LIMIT, price=80_000.0,
        account=Account.KR_STOCK))
    gw = system._gw
    orig = gw.get_positions
    calls = [0]

    async def _positions(account: Account) -> Any:
        calls[0] += 1
        if calls[0] == 1:  # 첫 조회 왕복 중 체결 통보 도착 흉내
            system.order_book.on_fill(Fill(fill_id="f1", order_id="77", qty=10, price=80_000.0,
                                           ts=0, account=Account.KR_STOCK, venue=Venue.LS))
        return await orig(account)

    gw.get_positions = _positions  # type: ignore[method-assign]
    await system.refresh_snapshot(scope={Account.KR_STOCK})
    assert calls[0] == 2                                   # 한 번 더 조회(그 뒤는 안 함)
    assert system.order_book.position_qty(SAMSUNG, Instrument.KR_STOCK, Account.KR_STOCK) == 100


async def test_ls_place_replays_pending_with_account() -> None:
    # 검토 2026-10-19 §A: LS 발주 뒤 track 전 이벤트 되돌리기(replay_pending)는 라우팅 계좌를 넘겨야
    # 한다 — 같은 번호가 다른 계좌에 열려 있으면 장부가 계좌를 못 골라 선주문 체결이 유실된다.
    system, _, _ = _system([])
    calls: list[tuple[str, object, object]] = []
    orig = system.order_book.replay_pending

    def _spy(order_id: str, account: object = None, venue: object = None) -> None:
        calls.append((order_id, account, venue))
        orig(order_id, account=account, venue=venue)  # type: ignore[arg-type]

    system.order_book.replay_pending = _spy  # type: ignore[method-assign]
    oid = await system.place(OrderIntent(
        venue=Venue.LS, underlying=SAMSUNG, instrument=Instrument.KR_STOCK_FUTURE,
        side=Side.SELL, qty=1, order_type=OrderType.LIMIT, price=1_212_000.0))
    # 계좌 없이 보낸 intent도 라우팅 계좌로 채워 넘기고, 거래소도 같이(결정 92)
    assert calls == [(oid, Account.KR_DERIV, Venue.LS)]


def test_fan_quote_feeds_quote_lag_monitor(caplog: pytest.LogCaptureFixture) -> None:
    # LS 시세 지연 감시(DESIGN-quote-lag, 사용자 2026-12-02 — 옛 10분 줄을 대신함):
    # 주식 통합호가·주식선물 호가만 넣고(주식 KRX/NXT 벌·HL은 안 셈), 지연 시작은 로그 한 줄
    import time as _t

    system, _, _ = _system([])
    system.set_quote_lag_limit(2.0)
    base = _t.mktime((2026, 12, 2, 9, 0, 10, 0, 0, -1))

    def q(market: str, hotime: float, inst: Instrument = Instrument.KR_STOCK) -> Quote:
        return Quote(underlying=SAMSUNG, instrument=inst, bid=1.0, ask=2.0, ts=hotime,
                     market=market)

    with caplog.at_level("WARNING", logger="kp_arb.bootstrap"):
        for i in range(20):                                 # 바닥 표본 20건 — 지연 0.0~0.95초
            system._note_ls_quote_lag(q("uni", 90010.0), base + i * 0.05)
        system._note_ls_quote_lag(q("krx", 90000.0), base + 1.0)   # KRX 벌 — 안 셈
        system._note_ls_quote_lag(q("hl", 90000.0), base + 1.0)    # HL — 안 셈
        assert system.quote_lag.snapshot()["samsung"]["주식"]["late"] is False
        system._note_ls_quote_lag(q("uni", 90010.0), base + 3.0)   # 3초 늦음 → 지연 중
    snap = system.quote_lag.snapshot()["samsung"]
    assert set(snap) == {"주식"} and snap["주식"] == {
        "lag": 3.0, "floor": 0.0, "over": 3.0, "late": True}
    recs = [r.message for r in caplog.records if "시세 지연" in r.message]
    assert recs == ["시세 지연 시작 samsung 주식 — 지연 3.000s 바닥 0.000s (기준 2.000s)"]


def test_weighted_quote_price_formula() -> None:
    # 사용자 2026-10-27 식: 매수1 + (매도1 − 매수1) × 매수1잔량/(매도1잔량 + 매수1잔량)
    from kp_arb.theory import weighted_quote_price

    # 매수 잔량이 많으면 매도1 쪽으로
    assert weighted_quote_price(70_000.0, 70_100.0, 300.0, 100.0) == 70_075.0
    assert weighted_quote_price(70_000.0, 70_100.0, 100.0, 300.0) == 70_025.0
    assert weighted_quote_price(70_000.0, 70_100.0, 0.0, 0.0) == 70_050.0      # 잔량 없음 → 중간값
    assert weighted_quote_price(70_000.0, 70_100.0, None, None) == 70_050.0
    assert weighted_quote_price(0.0, 70_100.0, 1.0, 1.0) is None
    # 현재가 규칙(사용자 2026-10-28): ① 둘 다 없음 → None ② 한쪽만 → 그쪽 ③ 둘 다 → 가중값
    # 1원 반올림
    from kp_arb.theory import quote_price

    assert quote_price(0.0, 0.0, None, None) is None
    assert quote_price(70_000.0, 0.0, 10.0, 0.0) == 70_000.0
    assert quote_price(0.0, 70_100.0, 0.0, 10.0) == 70_100.0
    assert quote_price(70_000.0, 70_100.0, 200.0, 100.0) == 70_067.0   # 70,066.67 → 70,067
    assert quote_price(70_000.0, 70_100.0, 100.0, 200.0) == 70_033.0   # 70,033.33 → 70,033


async def test_stock_last_is_weighted_unified_quote() -> None:
    # stock_last = 통합(uni) 1호가 가중값(통합 호가 UH1, 10-27 오후) — 이론가·자동M·메인이 전부
    # 이걸 읽는다. 거래소별(krx/nxt) Quote는 체결쏴·동시호가 몫이라 현재가엔 안 쓴다.
    system, _, _ = _system([])
    system._wire()
    fan = system._stock_ws.on_quote[-1]
    assert system.stock_last(SAMSUNG) is None
    fan(Quote(underlying=SAMSUNG, instrument=Instrument.KR_STOCK, bid=70_200.0, ask=70_300.0,
              ts=0.0, bid_qty=100.0, ask_qty=100.0, market="nxt"))
    assert system.stock_last(SAMSUNG) is None
    fan(Quote(underlying=SAMSUNG, instrument=Instrument.KR_STOCK, bid=70_000.0, ask=70_100.0,
              ts=0.0, bid_qty=300.0, ask_qty=100.0, market="uni"))
    assert system.stock_last(SAMSUNG) == 70_075.0
    # 한쪽만 있으면 그쪽(규칙 ②), 둘 다 없으면 None(①)
    fan(Quote(underlying=SAMSUNG, instrument=Instrument.KR_STOCK, bid=0.0, ask=70_100.0,
              ts=0.0, bid_qty=0.0, ask_qty=5.0, market="uni"))
    assert system.stock_last(SAMSUNG) == 70_100.0
    fan(Quote(underlying=SAMSUNG, instrument=Instrument.KR_STOCK, bid=0.0, ask=0.0,
              ts=0.0, bid_qty=0.0, ask_qty=0.0, market="uni"))
    assert system.stock_last(SAMSUNG) is None
    # 동시호가(장전·장마감)·VI 중엔 그 직전의 가중값 유지(사용자 2026-10-28 "직전 가중값으로") —
    # 멈춘 동안 온 호가로는 갱신 안 함, 풀리면 다시 호가
    fan(Quote(underlying=SAMSUNG, instrument=Instrument.KR_STOCK, bid=70_000.0, ask=70_100.0,
              ts=0.0, bid_qty=1.0, ask_qty=1.0, market="uni"))
    system.vi_state[(SAMSUNG, "nxt")] = "1"  # 어느 거래소 VI든 가중값은 멈춘다(결정 89)
    assert system.stock_last(SAMSUNG) == 70_050.0
    fan(Quote(underlying=SAMSUNG, instrument=Instrument.KR_STOCK, bid=70_400.0, ask=70_500.0,
              ts=0.0, bid_qty=1.0, ask_qty=1.0, market="uni"))   # VI 중 호가 — 무시
    assert system.stock_last(SAMSUNG) == 70_050.0
    system.vi_state[(SAMSUNG, "nxt")] = "0"
    assert system.stock_last(SAMSUNG) == 70_450.0
    from kp_arb.gateways.ls_ws import MarketStatus
    system.session.on_market_status(MarketStatus(tr_key="0", body={"jangubun": "1",
                                                                     "jstatus": "31"}))
    assert system.session.stock_auction() and system.stock_last(SAMSUNG) == 70_450.0
    assert system.stock_futures_theory(SAMSUNG) is None or system.stock_futures_theory(SAMSUNG) > 0
    # 서킷브레이커(발동 61 ~ 회복 동시호가 종료 63)도 단일가라 멈춤(사용자 2026-10-28 "단일가 시
    # 호가로 가중값 계산하면 안 되지") — 62(호가접수개시)는 회복 동시호가라 아직 유지
    system.session.on_market_status(MarketStatus(tr_key="0", body={"jangubun": "1",
                                                                     "jstatus": "41"}))
    assert not system.session.stock_auction() and system.stock_last(SAMSUNG) == 70_450.0
    system.session.on_market_status(MarketStatus(tr_key="0", body={"jangubun": "1",
                                                                     "jstatus": "61"}))
    fan(Quote(underlying=SAMSUNG, instrument=Instrument.KR_STOCK, bid=60_000.0, ask=60_100.0,
              ts=0.0, bid_qty=1.0, ask_qty=1.0, market="uni"))   # 서킷 중 호가 — 무시
    assert system.stock_halted() and system.stock_last(SAMSUNG) == 70_450.0
    system.session.on_market_status(MarketStatus(tr_key="0", body={"jangubun": "1",
                                                                     "jstatus": "62"}))
    assert system.stock_halted() and system.stock_last(SAMSUNG) == 70_450.0
    system.session.on_market_status(MarketStatus(tr_key="0", body={"jangubun": "1",
                                                                     "jstatus": "63"}))
    assert not system.stock_halted() and system.stock_last(SAMSUNG) == 60_050.0


async def test_stock_last_seeded_from_snapshot_when_started_in_auction() -> None:
    # 코어를 동시호가·VI 중에 켜면 직전 가중값이 없다 → 시동 초기값의 현재가 조회(t1102 현재가 =
    # 마지막 체결가)를 직전 값으로(사용자 2026-10-28 "2번이 더 좋다"). 접속매매 호가가 오면 그쪽이
    # 덮고, 호가가 먼저 와 있었으면 조회값으로 덮지 않는다.
    from kp_arb.gateways.ls_ws import MarketStatus

    system, _, _ = _system([])
    system._wire()
    system._gw.seed_last_price(SAMSUNG, Instrument.KR_STOCK, 70_300.0)  # type: ignore[attr-defined]
    system.session.on_market_status(MarketStatus(tr_key="0", body={"jangubun": "1",
                                                                     "jstatus": "31"}))
    assert system.session.stock_auction() and system.stock_last(SAMSUNG) is None
    await system._seed_prices()
    assert system.stock_last(SAMSUNG) == 70_300.0
    fan = system._stock_ws.on_quote[-1]
    fan(Quote(underlying=SAMSUNG, instrument=Instrument.KR_STOCK, bid=70_000.0, ask=70_100.0,
              ts=0.0, bid_qty=1.0, ask_qty=1.0, market="uni"))   # 동시호가 중 호가 — 무시
    assert system.stock_last(SAMSUNG) == 70_300.0
    system.session.on_market_status(MarketStatus(tr_key="0", body={"jangubun": "1",
                                                                     "jstatus": "41"}))
    assert not system.session.stock_auction() and system.stock_last(SAMSUNG) == 70_050.0
    # 호가가 먼저 와 있었으면(직전 값 있음) 조회값은 안 덮는다
    system2, _, _ = _system([])
    system2._wire()
    system2._stock_ws.on_quote[-1](Quote(underlying=SAMSUNG, instrument=Instrument.KR_STOCK,
                                         bid=70_000.0, ask=70_100.0, ts=0.0, bid_qty=1.0,
                                         ask_qty=1.0, market="uni"))
    system2._gw.seed_last_price(SAMSUNG, Instrument.KR_STOCK, 70_300.0)  # type: ignore[attr-defined]
    await system2._seed_prices()
    system2.vi_state[(SAMSUNG, "krx")] = "1"
    assert system2.stock_last(SAMSUNG) == 70_050.0


async def test_price_limits_seeded_from_snapshot_and_updated_by_jx0() -> None:
    # 결정 91: 시동 초기값 조회(t1102/t8402)에서 상한가·하한가를 같이 받아 두고, 주식선물은 실시간
    # JX0(가격제한폭 확대)가 적용 상한가·하한가로 갱신한다. 엔진은 price_limits를 Signals로 받는다.
    from kp_arb.gateways.ls_ws import PriceLimitEvent

    system, _, _ = _system([])
    system._wire()
    system._gw.seed_last_price(SAMSUNG, Instrument.KR_STOCK, 70_300.0)  # type: ignore[attr-defined]
    system._gw.seed_price_limits(SAMSUNG, Instrument.KR_STOCK,  # type: ignore[attr-defined]
                                 91_300.0, 49_300.0)
    system._gw.seed_price_limits(SAMSUNG, Instrument.KR_STOCK_FUTURE,  # type: ignore[attr-defined]
                                 77_300.0, 63_300.0)  # 1단계 ±10%
    await system._seed_prices()
    assert system.trades[(SAMSUNG, Instrument.KR_STOCK, "krx")] == 70_300.0  # 가격은 종전대로
    lim = system.price_limits[(SAMSUNG, Instrument.KR_STOCK)]
    assert (lim.upper, lim.lower, lim.source) == (91_300.0, 49_300.0, "t1102")
    assert system.price_limits[(SAMSUNG, Instrument.KR_STOCK_FUTURE)].source == "t8402"
    system._stock_ws.on_price_limit[-1](PriceLimitEvent(
        underlying=SAMSUNG, instrument=Instrument.KR_STOCK_FUTURE, code="A1167000",
        upper=84_300.0, lower=56_300.0, up_step="2", dn_step="2"))
    lim = system.price_limits[(SAMSUNG, Instrument.KR_STOCK_FUTURE)]
    assert (lim.upper, lim.lower) == (84_300.0, 56_300.0) and "2/2" in lim.source
    assert system.price_limits[(SAMSUNG, Instrument.KR_STOCK)].upper == 91_300.0  # 주식은 그대로


async def test_hl_priority_fee_window_makes_strategy_orders_ioc_but_not_manual() -> None:
    # DESIGN-hl-priority-fee §1·§4(사용자 2026-11-17): 체크된 시간구간 안이면 전략 HL 주문은
    # tif Ioc + p(bp × 10,000; bp 0이면 IOC만), 일반주문창 출처는 제외, 구간 밖은 그대로(GTC).
    # 한 건(place)·묶음(place_many) 둘 다 같은 길
    from datetime import time as dtime

    from kp_arb.gateways.hl_ws import HLWebSocketClient
    from kp_arb.gateways.mock_hl import MockHLGateway
    from kp_arb.strategy_core import HlPriorityFee, PriorityWindow

    hl_gw = MockHLGateway()
    system = LiveSystem(
        gateway=MockLSGateway(),  # type: ignore[arg-type]
        order_book=OrderBook(),
        session=SessionService(),
        stock_ws=LSWebSocketClient(FakeConnector([])),
        hl_gateway=hl_gw,
        hl_ws=HLWebSocketClient(FakeConnector([])),
    )
    await system.start()
    fee = HlPriorityFee()
    fee.windows[0] = PriorityWindow(True, "08:00:00", "08:05:00", 2.0)
    fee.windows[1] = PriorityWindow(True, "09:00:00", "09:01:00", 0.0)
    system.set_hl_priority_fee(fee)
    clock = {"t": dtime(8, 1)}
    system._clock_time = lambda: clock["t"]  # type: ignore[method-assign]

    def intent(source: str) -> OrderIntent:
        return OrderIntent(venue=Venue.HYPERLIQUID, underlying=SAMSUNG,
                           instrument=Instrument.HL_PERP, side=Side.SELL, qty=1,
                           order_type=OrderType.LIMIT, price=1300.0, source=source)

    await system.place(intent("자동M"))
    assert (hl_gw.placed[-1].tif, hl_gw.placed[-1].priority_p) == ("Ioc", 20_000)
    await system.place(intent("일반주문창"))                      # 수동은 제외
    assert (hl_gw.placed[-1].tif, hl_gw.placed[-1].priority_p) == (None, None)
    clock["t"] = dtime(9, 0, 30)                                   # bp 0 구간 → IOC만
    await system.place(intent("NXT개장"))
    assert (hl_gw.placed[-1].tif, hl_gw.placed[-1].priority_p) == ("Ioc", None)
    clock["t"] = dtime(12, 0)                                      # 구간 밖 → 그대로
    await system.place(intent("자동M"))
    assert (hl_gw.placed[-1].tif, hl_gw.placed[-1].priority_p) == (None, None)
    clock["t"] = dtime(8, 4, 59)
    res = await system.place_many([intent("동시호가"), intent("일반주문창")])
    assert all(r.order_id for r in res)
    assert [(p.tif, p.priority_p) for p in hl_gw.placed[-2:]] == [("Ioc", 20_000), (None, None)]
    # 장부에도 바뀐 intent로 등록된다
    assert system.order_book.hl_order(res[0].order_id).intent.tif == "Ioc"  # type: ignore[union-attr]
    # 검토 2026-11-17 H2·H3: 메이커 전용(ALO)·걸어 두는 주문(priority_exempt)은 구간 안에서도 그대로
    clock["t"] = dtime(8, 1)
    await system.place(intent("자동M").model_copy(update={"post_only": True}))
    assert (hl_gw.placed[-1].tif, hl_gw.placed[-1].priority_p) == (None, None)
    await system.place(intent("NXT개장").model_copy(update={"priority_exempt": True}))
    assert (hl_gw.placed[-1].tif, hl_gw.placed[-1].priority_p) == (None, None)
    # 검토 M1: IOC는 호가창에 남지 않는다 — 응답 체결분(절반)을 반영한 뒤 남은 수량은 장부에서 바로
    # 닫힌다(취소 통보가 안 와도 열린 주문으로 남지 않음)
    hl_gw.pop_place_fill = lambda: (0.5, 1300.0)  # type: ignore[method-assign]  # 즉시체결 절반
    oid = await system.place(intent("자동M").model_copy(update={"qty": 1.0}))
    order = system.order_book.hl_order(oid)
    assert order is not None and not order.is_open and order.filled_qty == 0.5
    # 구간 밖 GTC는 남은 수량이 열린 채 남는다(기존 동작)
    clock["t"] = dtime(12, 0)
    oid2 = await system.place(intent("자동M").model_copy(update={"qty": 1.0}))
    order2 = system.order_book.hl_order(oid2)
    assert order2 is not None and order2.is_open and order2.filled_qty == 0.5


async def test_refresh_quote_plan_applies_checked_symbols_to_hl() -> None:
    # DESIGN-ls-xing §9(사용자 2026-11-19): 구독 계획을 맞출 때 HL 호가·체결(bbo·l2Book·trades)도
    # 같은 종목 체크로. 마크(activeAssetCtx)는 전 종목 그대로.
    from kp_arb.gateways.hl_ws import HLWebSocketClient
    from kp_arb.quote_plan import QuotePlanInput

    system, _, _ = _system([])
    hl_ws = HLWebSocketClient(FakeConnector([]))
    hl_ws.subscribe_marks()
    hl_ws.subscribe_bbo()
    hl_ws.subscribe_l2book()
    hl_ws.subscribe_trades()
    system._hl_ws = hl_ws

    await system.refresh_quote_plan(QuotePlanInput(symbols_on=frozenset({SAMSUNG})))

    by_type: dict[str, set[str]] = {}
    for sub in hl_ws._subs:
        by_type.setdefault(str(sub["type"]), set()).add(str(sub["coin"]))
    samsung = hl_ws._symbols[SAMSUNG]
    assert by_type["bbo"] == by_type["l2Book"] == by_type["trades"] == {samsung}
    assert by_type["activeAssetCtx"] == set(hl_ws._symbols.values())


def test_pair_signal_bbo_clip_only_when_asked() -> None:
    # exec 결정 95: 체결쏴만 hl_bbo_clip=True로 부른다 — 더 새로운 bbo가 지나간 호가를 뺀 호가창으로
    # est. 기본(다른 화면·판정)은 호가창 그대로.
    from kp_arb.domain.models import Quote

    system, _, _ = _system([])
    system.usdkrw_theory = 1_000.0
    for market in ("krx", "uni"):
        system.quotes[(SAMSUNG, Instrument.KR_STOCK, market)] = Quote(
            underlying=SAMSUNG, instrument=Instrument.KR_STOCK,
            bid=100_000.0, ask=100_000.0, ts=0.0, market=market)
    # 호가창(시각 1)의 매수1 101.0은 bbo(시각 2, 매수 100.0)가 이미 지나간 호가
    system.quotes[(SAMSUNG, Instrument.HL_PERP, "hl")] = Quote(
        underlying=SAMSUNG, instrument=Instrument.HL_PERP, bid=100.0, ask=102.0, ts=2.0,
        market="hl", bids=[(101.0, 50.0), (100.0, 50.0)], asks=[(102.0, 50.0)],
        bbo_bid=100.0, bbo_ask=102.0, bbo_ts=2.0, depth_ts=1.0)

    raw, _ = system.pair_signal(SAMSUNG, Instrument.KR_STOCK, 10, 10)
    clipped, _ = system.pair_signal(SAMSUNG, Instrument.KR_STOCK, 10, 10, hl_bbo_clip=True)

    assert raw is not None and clipped is not None
    # 주식 매수1 = 기준가라 국내 괴리 0 → 진입 = HL 매수 est 괴리: 그대로 101 → +1%, 거르면 100 → 0
    assert raw == pytest.approx(0.01) and clipped == pytest.approx(0.0)


async def test_refresh_quote_plan_keeps_last_hl_values_of_unsubscribed_symbol() -> None:
    # 구독을 뗀 종목의 마지막 HL 호가·체결 값은 LS처럼 지우지 않는다(사용자 2026-11-19 "모든 전략은
    # '적'을 눌러야 되는데, 그때 새로운 데이터들을 받기 때문에 굳이 안 지워도"). 새 값이 안 올 뿐.
    from kp_arb.domain.models import Quote
    from kp_arb.gateways.hl_ws import HLWebSocketClient
    from kp_arb.quote_plan import QuotePlanInput

    system, _, _ = _system([])
    hl_ws = HLWebSocketClient(FakeConnector([]))
    hl_ws.subscribe_bbo()
    hl_ws.subscribe_l2book()
    hl_ws.subscribe_trades()
    system._hl_ws = hl_ws
    hynix = Underlying.SK_HYNIX
    for u in (SAMSUNG, hynix):
        system.quotes[(u, Instrument.HL_PERP, "hl")] = Quote(
            underlying=u, instrument=Instrument.HL_PERP, bid=100.0, ask=101.0, ts=1.0, market="hl")
        system.trades[(u, Instrument.HL_PERP, "hl")] = 100.5

    await system.refresh_quote_plan(QuotePlanInput(symbols_on=frozenset({SAMSUNG})))

    assert Underlying.SK_HYNIX in hl_ws._quote_off  # 구독은 뗐다
    assert (hynix, Instrument.HL_PERP, "hl") in system.quotes
    assert system.trades[(hynix, Instrument.HL_PERP, "hl")] == 100.5
    assert (SAMSUNG, Instrument.HL_PERP, "hl") in system.quotes
    assert system.trades[(SAMSUNG, Instrument.HL_PERP, "hl")] == 100.5


async def test_hl_place_logs_send_book_before_sending(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # 발주 시점 HL 호가(DESIGN-hl-priority-fee §8): 한 건(place)·묶음(place_many) 모두 게이트웨이로
    # 보내기 **전에** 그 종목 호가를 hl_order 로그에 남긴다. 한도에 걸려 안 보낸 주문은 안 남긴다.
    import logging
    from collections.abc import Sequence

    from kp_arb.bootstrap import DailyLimitExceeded
    from kp_arb.gateways.base import PlaceResult
    from kp_arb.gateways.mock_hl import MockHLGateway

    seen: list[int] = []  # 게이트웨이가 불린 순간까지 찍힌 발주호가 줄 수

    def count() -> int:
        return sum(1 for r in caplog.records if r.getMessage().startswith("발주호가 "))

    class HL(MockHLGateway):
        async def place_order(self, intent: OrderIntent, *, cloid: str | None = None) -> str:
            seen.append(count())
            return "P1"

        async def place_orders(self, intents: Sequence[OrderIntent],
                               cloids: Sequence[str | None] | None = None
                               ) -> list[PlaceResult]:
            seen.append(count())
            return [PlaceResult(f"M{n}") for n, _ in enumerate(intents)]

    def intent(u: Underlying = SAMSUNG) -> OrderIntent:
        return OrderIntent(venue=Venue.HYPERLIQUID, underlying=u, instrument=Instrument.HL_PERP,
                           side=Side.BUY, qty=3, price=163.9)

    system, _, _ = _system([])
    system._hl = HL()
    system.quotes[(SAMSUNG, Instrument.HL_PERP, "hl")] = Quote(
        underlying=SAMSUNG, instrument=Instrument.HL_PERP, bid=163.4, ask=163.5, ts=1.0,
        market="hl", bids=[(163.4, 12.0)], asks=[(163.5, 7.0), (163.6, 20.0)],
        bbo_bid=163.4, bbo_ask=163.5, bbo_ts=2000.0, depth_ts=1000.0)
    with caplog.at_level(logging.INFO, logger="kp_arb.order.hl"):
        await system.place(intent(), cloid="0xaa")
        await system.place_many([intent(), intent(Underlying.SK_HYNIX)], ["0xbb", "0xcc"])
        assert seen == [1, 3]  # 보내기 전에 이미 찍혀 있다(한 건 1줄, 묶음은 2줄 더)
        msgs = [r.getMessage() for r in caplog.records
                if r.getMessage().startswith("발주호가 ")]
        assert msgs[0] == "발주호가 cloid=0xaa samsung buy 3 | bbo 163.4/163.5 | bbo시각 2000"
        assert msgs[1].startswith("발주호가 cloid=0xbb samsung buy 3 | bbo 163.4/163.5")
        assert msgs[2] == "발주호가 cloid=0xcc sk_hynix buy 3 | 호가 없음"  # 호가가 없는 종목
        # 일일 한도에 걸려 보내지 않은 주문은 발주호가도 없다
        system.hl_daily_limit_usdc = 1.0
        with pytest.raises(DailyLimitExceeded):
            await system.place(intent(), cloid="0xdd")
        assert count() == 3
