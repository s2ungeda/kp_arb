"""거래소별 주문 로그 — HL/LS 로거 라우팅·부분/전량 판정 (파일은 core 설정이 붙임)."""
import logging

import pytest

from kp_arb import order_log
from kp_arb.domain.enums import Instrument, OrderType, Side, Underlying, Venue
from kp_arb.domain.models import OrderIntent


def _hl(qty: float = 0.14) -> OrderIntent:
    return OrderIntent(venue=Venue.HYPERLIQUID, underlying=Underlying.SAMSUNG,
                       instrument=Instrument.HL_PERP, side=Side.BUY, qty=qty,
                       order_type=OrderType.LIMIT, price=163.45)


def _ls() -> OrderIntent:
    return OrderIntent(venue=Venue.LS, underlying=Underlying.SAMSUNG,
                       instrument=Instrument.KR_STOCK, side=Side.SELL, qty=10,
                       order_type=OrderType.MARKET)


def test_hl_order_goes_to_hl_logger(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger="kp_arb.order.hl"):
        order_log.order_placed(_hl(), "513537756381", {"status": "ok"})
    rec = [r for r in caplog.records if r.name == "kp_arb.order.hl"]
    assert rec and "발주" in rec[-1].message and "513537756381" in rec[-1].message


def test_ls_order_goes_to_ls_logger(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger="kp_arb.order.ls"):
        order_log.order_canceled(Venue.LS, "999")
    assert any(r.name == "kp_arb.order.ls" and "취소" in r.message for r in caplog.records)


def test_hl_and_ls_use_separate_loggers() -> None:
    # 거래소별 별도 파일로 갈리도록 로거 이름 자체가 분리돼야 한다.
    assert order_log.logger_for(Venue.HYPERLIQUID).name == "kp_arb.order.hl"
    assert order_log.logger_for(Venue.LS).name == "kp_arb.order.ls"


def test_ws_raw_routes_per_exchange(caplog: pytest.LogCaptureFixture) -> None:
    # WS 주문 원본은 거래소별 로거(ws_hl/ws_ls)로 갈려 각각 파일로 남아야 한다.
    with caplog.at_level(logging.INFO, logger="kp_arb.wsraw.hl"):
        order_log.ws_order_raw(Venue.HYPERLIQUID, '{"channel":"orderUpdates"}')
    with caplog.at_level(logging.INFO, logger="kp_arb.wsraw.ls"):
        order_log.ws_order_raw(Venue.LS, '{"header":{"tr_cd":"C01"}}')
    hl = [r for r in caplog.records if r.name == "kp_arb.wsraw.hl"]
    ls = [r for r in caplog.records if r.name == "kp_arb.wsraw.ls"]
    assert hl and "orderUpdates" in hl[-1].message
    assert ls and "C01" in ls[-1].message


def test_ws_raw_logger_names_separate() -> None:
    assert order_log.WS_HL_LOGGER == "kp_arb.wsraw.hl"
    assert order_log.WS_LS_LOGGER == "kp_arb.wsraw.ls"
    assert order_log.WS_HL_LOGGER != order_log.WS_LS_LOGGER


def test_fill_partial_then_full(caplog: pytest.LogCaptureFixture) -> None:
    # 0.14 주문에 0.054만 체결 → '부분', 누적/목표 함께 남겨 추적 가능.
    with caplog.at_level(logging.INFO, logger="kp_arb.order.hl"):
        order_log.order_filled(_hl(0.14), 0.054, 163.45, "F1", 0.054, order_id="777")
        order_log.order_filled(_hl(0.14), 0.086, 163.45, "F2", 0.14)
    msgs = [r.message for r in caplog.records if r.name == "kp_arb.order.hl"]
    assert "부분" in msgs[0] and "0.054/0.14" in msgs[0]
    assert " #777 [체결#F1]" in msgs[0]  # 주문번호도 체결 줄에(2026-09-16)
    assert "전량" in msgs[1] and "0.14/0.14" in msgs[1] and " #" not in msgs[1]


def _ls_manual() -> OrderIntent:
    return OrderIntent(venue=Venue.LS, underlying=Underlying.SAMSUNG,
                       instrument=Instrument.KR_STOCK, side=Side.BUY, qty=10,
                       order_type=OrderType.LIMIT, price=70_000, source="일반주문창")


def test_order_requested_logs_before_response(caplog: pytest.LogCaptureFixture) -> None:
    # 발주요청 — 보내기 직전 단계. 출처(일반주문창)가 로그에 함께 남는다.
    with caplog.at_level(logging.INFO, logger="kp_arb.order.ls"):
        order_log.order_requested(_ls_manual())
    rec = [r for r in caplog.records if r.name == "kp_arb.order.ls"]
    assert rec and "발주요청" in rec[-1].message and "[일반주문창]" in rec[-1].message


def test_order_requested_market_shows_resolved_price(caplog: pytest.LogCaptureFixture) -> None:
    # 시장가(HL)는 intent.price가 없어, 실제 실어보낸 가격을 함께 남긴다.
    market = OrderIntent(venue=Venue.HYPERLIQUID, underlying=Underlying.SAMSUNG,
                         instrument=Instrument.HL_PERP, side=Side.BUY, qty=0.1,
                         order_type=OrderType.MARKET, source="일반주문창")
    with caplog.at_level(logging.INFO, logger="kp_arb.order.hl"):
        order_log.order_requested(market, price=163.5)
    rec = [r for r in caplog.records if r.name == "kp_arb.order.hl"]
    assert rec and "@ 163.5" in rec[-1].message


def test_source_tag_in_placed_and_fill(caplog: pytest.LogCaptureFixture) -> None:
    # 발주응답·체결 로그에도 출처가 함께 남아 한 주문의 단계를 출처와 묶어 추적.
    with caplog.at_level(logging.INFO, logger="kp_arb.order.ls"):
        order_log.order_placed(_ls_manual(), "555")
        order_log.order_filled(_ls_manual(), 10, 70_000, "F1", 10)
    msgs = [r.message for r in caplog.records if r.name == "kp_arb.order.ls"]
    assert all("[일반주문창]" in m for m in msgs)


def test_no_source_omits_tag(caplog: pytest.LogCaptureFixture) -> None:
    # 출처 미상(빈값)이면 표식을 붙이지 않는다(기존 로그 형태 유지).
    with caplog.at_level(logging.INFO, logger="kp_arb.order.ls"):
        order_log.order_requested(_ls())  # source="" 기본
    rec = [r for r in caplog.records if r.name == "kp_arb.order.ls"]
    assert rec and "[" not in rec[-1].message


def test_send_book_text_round_trips_through_block_tool_parser() -> None:
    # 발주호가 줄(DESIGN-hl-priority-fee §8) — 코어가 쓴 형식을 블록 조사 도구의 파서가 읽는다.
    # bbo(1호가)만 남긴다(사용자 2026-11-24 "5호가까지 남길 필요 없이 bbo만")
    from kp_arb.domain.models import Quote
    from kp_arb.hl_block_fees import parse_send_book

    q = Quote(underlying=Underlying.SAMSUNG, instrument=Instrument.HL_PERP, bid=163.4,
              ask=163.5, ts=1.0, market="hl",
              bids=[(163.4, 12.0), (163.3, 5.5)], asks=[(163.5, 7.0), (163.6, 20.0)],
              bbo_bid=163.45, bbo_ask=163.5, bbo_ts=1794870000100.0, depth_ts=1794870000012.0)
    text = order_log.send_book_text(_hl(30), "0xABCDEF", q)
    assert text == "cloid=0xABCDEF samsung buy 30 | bbo 163.45/163.5 | bbo시각 1794870000100"
    sb = parse_send_book("2026-11-23 09:01:36,588 INFO 발주호가 " + text)
    assert sb is not None and sb.cloid == "0xabcdef" and sb.side == "buy"
    assert (sb.bbo_bid, sb.bbo_ask, sb.bbo_ms) == (163.45, 163.5, 1794870000100)
    assert sb.name == "samsung" and sb.qty == 30 and sb.logged_ms is not None
    # 줄 머리에 시각이 없으면 찍은 시각은 모름
    bare = parse_send_book("x 발주호가 " + text)
    assert bare is not None and bare.logged_ms is None
    # bbo를 아직 못 받았거나 호가가 없으면 "호가 없음" — 도구는 건너뛴다. cloid 없음도 마찬가지
    no_bbo = Quote(underlying=Underlying.SAMSUNG, instrument=Instrument.HL_PERP, bid=163.4,
                   ask=163.5, ts=1.0, market="hl")
    for quote in (None, no_bbo):
        line = order_log.send_book_text(_hl(30), "0x01", quote)
        assert line.endswith("| 호가 없음") and parse_send_book("x 발주호가 " + line) is None
    assert parse_send_book("x 발주호가 " + order_log.send_book_text(_hl(30), None, q)) is None
    assert parse_send_book("2026-11-23 09:01:36,588 INFO 발주요청 [자동M] samsung") is None
    # 방향 칸이 buy/sell이 아니거나 시각이 숫자가 아니면 건너뛰거나 모름으로(도구가 죽지 않게)
    assert parse_send_book("x 발주호가 " + text.replace(" buy ", " hold ")) is None
    odd = parse_send_book("x 발주호가 " + text.replace("1794870000100", "inf"))
    assert odd is not None and odd.bbo_ms is None


def test_hl_send_book_logs_and_never_raises(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger="kp_arb.order.hl"):
        order_log.hl_send_book(_hl(30), "0x01", None)
        order_log.hl_send_book(_hl(30), "0x01", object())  # type: ignore[arg-type]  # 깨진 호가
    msgs = [r.message for r in caplog.records if r.name == "kp_arb.order.hl"]
    assert msgs[0].startswith("발주호가 cloid=0x01 samsung buy 30 | 호가 없음")
    assert "발주호가 기록 실패" in msgs[1]  # 예외를 삼키고 경고만 — 발주는 계속
