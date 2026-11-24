"""거래소별 주문 로그 — HL/LS의 발주·응답·체결·취소·정정·거부를 **거래소별 별도 파일**에 남긴다.

로거: ``kp_arb.order.hl`` / ``kp_arb.order.ls``. 자정 롤오버 파일 핸들러
(``hl_order_날짜.log`` / ``ls_order_날짜.log``)와 ``propagate=False`` 부착은
core_server._setup_logging이 한다 — 이 모듈은 '어느 로거로 무엇을' 남길지만 정한다
(단위 테스트는 caplog로 확인, 파일 불필요).

발주는 **거래소 원응답**까지 함께 남긴다 — HL은 즉시 체결/대기(filled/resting)·체결수량이
응답에 들어와, "주문 수량과 잔고가 다른" 상황(부분체결·상계)을 나중에 로그로 재구성할 수 있다.
"""
from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any

from .domain.enums import Venue
from .domain.models import OrderIntent, Quote

HL_LOGGER = "kp_arb.order.hl"
LS_LOGGER = "kp_arb.order.ls"
WS_HL_LOGGER = "kp_arb.wsraw.hl"  # WS 주문 원본 — ws_hl_날짜.log
WS_LS_LOGGER = "kp_arb.wsraw.ls"  # WS 주문 원본 — ws_ls_날짜.log


def logger_for(venue: Venue) -> logging.Logger:
    """거래소별 주문 로거 — HL은 hl_order 파일, 그 외(LS)는 ls_order 파일."""
    return logging.getLogger(HL_LOGGER if venue is Venue.HYPERLIQUID else LS_LOGGER)


def ws_order_raw(venue: Venue, raw: str) -> None:
    """WS 주문 관련 원본 프레임을 거래소별 파일에 **가공 없이 그대로** 남긴다.

    체결·취소·주문상태 변화의 실제 수신 데이터를 사후 재구성하기 위한 것 — 파싱 전 원문.
    호가·마크 등 시세는 대상 아님(주문 관련만). 파일: ws_hl_날짜.log / ws_ls_날짜.log.
    """
    logging.getLogger(
        WS_HL_LOGGER if venue is Venue.HYPERLIQUID else WS_LS_LOGGER).info("%s", raw)


def _src(intent: OrderIntent) -> str:
    """발주 출처 표식 — 로그 앞머리 ``[일반주문창] `` 등. 미상이면 빈 문자열."""
    return f"[{intent.source}] " if intent.source else ""


def _fmt(intent: OrderIntent, *, with_price: bool = True) -> str:
    s = (f"{intent.underlying.value} {intent.instrument.value} "
         f"{intent.side.value} {intent.qty:g}")
    if with_price and intent.price is not None:
        s += f" @ {intent.price}"
    s += f"{' reduce' if intent.reduce_only else ''}{' post' if intent.post_only else ''}"
    if intent.tif == "Ioc":  # 우선수수료 구간(DESIGN-hl-priority-fee) — 사람이 읽는 줄에도 남긴다
        s += " ioc" + (f" p={intent.priority_p}" if intent.priority_p else "")
    return s


def order_requested(intent: OrderIntent, *, price: float | None = None) -> None:
    """발주요청 — 거래소로 **보내기 직전**(응답 전). 네트워크가 막혀 응답이 안 와도 '무엇을
    보냈는지'가 남아, 뒤따르는 발주응답·체결과 짝을 이뤄 한 주문의 단계를 추적할 수 있다.

    price는 게이트웨이가 실제 실어보낸 가격(HL 지정가 float 변환값 등) — intent.price가 없을 때만
    덧붙인다. (HL 시장가→IOC 대용 경로는 2026-09-14 삭제, HL은 지정가만.)
    """
    extra = f" @ {price}" if price is not None and intent.price is None else ""
    logger_for(intent.venue).info("발주요청 %s%s%s", _src(intent), _fmt(intent), extra)


def _num(v: float | None) -> str:
    return f"{v:.10g}" if v is not None else "-"  # 유효 10자리(%g의 6자리에서 깎이지 않게)


def send_book_text(intent: OrderIntent, cloid: str | None, quote: Quote | None) -> str:
    """발주 시점 HL bbo 한 줄(순수, DESIGN-hl-priority-fee §8) — 블록 조사 도구가
    hl_block_fees.parse_send_book으로 읽는다. bbo(1호가)만(사용자 2026-11-24 "5호가까지 남길 필요
    없이 bbo만"), 시각은 거래소 시각(ms). bbo를 아직 못 받았으면 호가 없음."""
    head = (f"cloid={cloid or '-'} {intent.underlying.value} {intent.side.value} "
            f"{intent.qty:g}")
    if quote is None or (quote.bbo_bid is None and quote.bbo_ask is None):
        return f"{head} | 호가 없음"
    ts = str(int(quote.bbo_ts)) if quote.bbo_ts else "-"
    return f"{head} | bbo {_num(quote.bbo_bid)}/{_num(quote.bbo_ask)} | bbo시각 {ts}"


def hl_send_book(intent: OrderIntent, cloid: str | None, quote: Quote | None) -> None:
    """발주호가 — HL 주문을 보내기 직전의 그 종목 호가(§8). 기록 실패가 발주를 막지 않는다."""
    try:
        logging.getLogger(HL_LOGGER).info("발주호가 %s", send_book_text(intent, cloid, quote))
    except Exception:  # noqa: BLE001 - 로그 전용
        logging.getLogger(HL_LOGGER).warning("발주호가 기록 실패", exc_info=True)


def order_placed(intent: OrderIntent, order_id: str, response: Any = None) -> None:
    """발주 성공(응답 수신) — 요청 요약 + 거래소 원응답(체결/대기·체결수량 판별용)."""
    logger_for(intent.venue).info(
        "발주 %s%s → #%s%s", _src(intent), _fmt(intent), order_id,
        f" | resp={response!r}" if response is not None else "")


def order_rejected(intent: OrderIntent, error: object) -> None:
    """발주 거부/오류 — 게이트웨이 예외(사유 포함)."""
    logger_for(intent.venue).warning("발주거부 %s%s — %s", _src(intent), _fmt(intent), error)


def cancel_requested(venue: Venue, order_ids: Sequence[str]) -> None:
    """취소요청 — 보내기 직전(응답 전). 취소는 HL 블록에 벌점 없이 실리므로 요청→응답 왕복이
    "네트워크 + HL 경로" 바닥값이 되어, 주문 왕복과 견주면 테이커 벌점 몫이 갈린다(2026-11-10)."""
    logger_for(venue).info("취소요청 %s", " ".join(f"#{o}" for o in order_ids))


def order_canceled(venue: Venue, order_id: str) -> None:
    """취소 성공."""
    logger_for(venue).info("취소 #%s", order_id)


def order_amended(venue: Venue, order_id: str, new_id: str,
                  qty: float | None, price: float | None,
                  *, reduce_only: bool = False, post_only: bool = False) -> None:
    """정정(원주문 → 새 주문). 실제로 실어보낸 옵션(reduce/post)도 남긴다."""
    logger_for(venue).info(
        "정정 #%s → #%s qty=%s price=%s reduce=%s post=%s",
        order_id, new_id, qty, price, reduce_only, post_only)


def order_amend_rejected(venue: Venue, order_id: str, error: object,
                         *, qty: float | None = None, price: float | None = None,
                         reduce_only: bool = False, post_only: bool = False) -> None:
    """정정 거부/오류 — 게이트웨이 예외(사유 포함). 요청값·옵션(reduce/post) 함께 남긴다."""
    logger_for(venue).warning(
        "정정거부 #%s (요청 qty=%s price=%s reduce=%s post=%s) — %s",
        order_id, qty, price, reduce_only, post_only, error)


def order_filled(intent: OrderIntent, fill_qty: float, fill_price: float,
                 fill_id: str, cum_qty: float, order_id: str | None = None) -> None:
    """체결통보(WS) — 부분/전량 + 누적/목표 수량(주문이 어디로 갔는지 추적). 주문번호도
    같이(2026-09-16: 체결 줄만으로 LS 주문번호를 못 찾아 자동M 로그와 시각 대조를 해야 했음)."""
    kind = "전량" if cum_qty >= intent.qty - 1e-6 else "부분"  # 부동소수점 톨러런스
    oid = f" #{order_id}" if order_id else ""
    logger_for(intent.venue).info(
        "체결(%s) %s%s %g @ %s%s [체결#%s] 누적 %g/%g",
        kind, _src(intent), _fmt(intent, with_price=False), fill_qty, fill_price,
        oid, fill_id, cum_qty, intent.qty)
