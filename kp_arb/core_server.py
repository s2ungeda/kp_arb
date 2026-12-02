"""전략 코어 프로세스 — 접속·판정·명령의 본체 (DESIGN §12 "코어 하나 + 여러 화면").

    코어 시작/안전종료는 메인 화면(main.bat)에서. 단독: python -m kp_arb.core_server

시동 시 LS/HL에 접속(LiveSystem)하고 판정 루프를 돌린다 — 자동T는 리허설(발주 없음),
자동M(auto_m_engine)·수동 주문·원달러선물 동시호가(fx_service)는 실제 발주한다.
접속 실패(키 없음 등)여도 API는 계속 떠서 화면 조작·입력은 가능("시세 없음" 표시).
로그는 콘솔 + logs/core_날짜.log(+ 주문·WS 원본·종목별 자동M 로그) 파일에 남는다.

화면은 모두 tkinter 별도 프로세스(웹 화면 없음)이고 코어 주소는 http://127.0.0.1:8787 이다.
- 실시간: 메인창만 ws://…/ws 채널(manual·state)에 붙어 공유 파일(mmap)로 다른 화면에 넘긴다
  (DESIGN §12.1). 화면은 공유 파일이 없거나 낡으면 아래 GET으로 폴백 조회한다.
- GET  /state        : CoreState 스냅샷 + live + autom_live(종목별) — 자동T/자동M·설정 화면
- GET  /manual_state : 잔고·호가·미체결(일반주문·주문리스트)
- GET  /monitor      : 시세 화면(괴리보드·est·환율·HL 호가단위)
- GET  /hl_trades    : HL 체결 창(종목의 최근 공개 체결 30건, ?underlying=)
- POST /command      : {"cmd": ...} — autoT는 apply_command, 자동M은 autom_*(underlying 필수),
                       수동 주문은 manual_*, 동시호가는 fx_auction_*, 환율 월물은 fx_*
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import os
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from aiohttp import web
from pydantic import ValidationError

from .balance_watch import BalanceWatcher, balance_watch_loop
from .domain.enums import Account, Instrument, OrderType, Side, Underlying, Venue
from .domain.models import OrderIntent, Quote
from .fx_auction import FxAuctionSettings
from .hl_merge import (
    fmt_tick,
    merge_active_dict,
    merge_band,
    merge_choice_for_tick,
    merge_tick_options,
    merge_tick_size,
)
from .logs import DailyFileHandler
from .manual_order import is_spot_stock, sellable_qty, short_sale_error
from .quote_plan import QuotePlanInput
from .routing import account_for
from .strategy_core import (
    QUOTE_SYMBOL_KEYS,
    Block,
    CoreState,
    ScreenKind,
    ScreenState,
    apply_auto_shutdown,
    apply_balance_watch,
    apply_disconnect_actions,
    apply_dividend,
    apply_hl_priority_fee,
    dividend_rate,
    parse_operating_hours,
    state_from_dict,
    validate_run,
)
from .ticks import tick_for

if TYPE_CHECKING:
    from .auction_order_engine import AuctionOrderEngine
    from .auto_m_engine import AutoMEngine
    from .bootstrap import LiveSystem
    from .core_engine import RehearsalEngine
    from .fx_service import FxReportService
    from .gateways.ls_ws import TradeTick
    from .nxt_open_engine import NxtOpenEngine
    from .order_book import TrackedOrder

HOST = "127.0.0.1"
DEFAULT_PORT = 8787

# 응답을 막지 않는 백그라운드 작업(manual_refresh 등)의 참조 보관 — 중간 GC 방지.
_BG_TASKS: set[asyncio.Task[None]] = set()
_olog = logging.getLogger("kp_arb.order")  # 수동 주문 발주·거부 기록 → logs/core_날짜.log


def _base_dir() -> Path:
    """상태·로그를 둘 기준 폴더 — logs.base_dir(배포판은 실행파일 옆)와 같다."""
    from .logs import base_dir

    return base_dir()


# 입력값 저장 파일 (§6.2-0 상태 저장) — gitignore, 명령마다 갱신
STATE_PATH = _base_dir() / "core_state.json"
# 화면 스냅샷(/manual_state·메인 채널)에 싣는 체결·취소·거부 행 수 = 한 화면 분량(사용자 2026-09-29:
# "한 화면 개수를 정하고 '이전' 버튼으로 이전 데이터를 가져오는 방식"). 그 이전은 GET /history.
BALANCE_QUERY_TIMEOUT_S = 30.0  # 잔고 조회 실조회 상한(DESIGN-balance-query §2), 화면은 40초 대기
SNAPSHOT_PAGE = 200
HISTORY_LIMIT_MAX = 1000


# --- LS 실시간 구독 계획(DESIGN-ls-xing §9, 2026-10-23 "전략이 쓰는 시세만") ---

def quote_plan_input(state: CoreState, system: Any) -> QuotePlanInput:
    """설정·종목 상태 → 구독 계획 재료(순수). 종목 = 공통설정 체크, 주식선물 월물 = 주식선물
    종목 상태의 월물(없으면 근월물), 원달러 = 공통설정이 고른 월물. 주식 호가는 통합(UH1)
    하나라 체결쏴 주식의 거래소는 계획과 무관(2026-10-27 오후). system에서는 선물 코드·원달러
    코드만 읽는다(없으면 빈 값)."""
    from .auto_m import LegStatus, book_key, parse_book_key

    checked = {u for u in Underlying if state.settings.quote_symbols.get(u.value, False)}
    # 체결쏴가 돌고 있는(실행 켜짐·주문이 걸렸거나 후주문 대기) 종목은 체크를 꺼도 구독을 유지한다
    # (2026-11-19 검토 지적: 실행 중 체크를 끄면 HL 호가가 멈춘 채 후주문 가격이 정해진다). 멈추면
    # 다음 따라잡기(2초)에서 해제.
    for key, am_book in state.autom.books.items():
        parsed = parse_book_key(key)
        if parsed is not None and any(
                leg.running or leg.status not in (LegStatus.IDLE, LegStatus.HALTED)
                for _rev, _i, s in am_book.all_sets() for leg in (s.entry, s.exit)):
            checked.add(parsed[0])
    on = frozenset(checked)
    months: dict[Underlying, frozenset[str]] = {}
    for u in Underlying:
        used = {bk.future_month for product in ("sf",)
                if (bk := state.autom.books.get(book_key(u, product))) is not None}
        # 동시호가 주문 화면의 월물도 합친다(2026-11-13 수정 — 10-26 동시호가를 만들 때 빠뜨려
        # 동시호가만 차근을 고르면 차근 시세가 등록되지 않았다; 사용자 "큰일날 뻔")
        auction_book = state.auction.books.get(u.value)
        if auction_book is not None:
            used.add(auction_book.month)
        if used:
            months[u] = frozenset(used)
    codes: dict[tuple[Underlying, str], str] = {}
    for u, code in (getattr(system, "futures_symbols", None) or {}).items():
        codes[(u, "near")] = code
    for u, code in (getattr(system, "next_futures_symbols", None) or {}).items():
        codes[(u, "next")] = code
    fx_fn = getattr(system, "fx_futures_code", None)
    fx_code = fx_fn() if callable(fx_fn) else None
    return QuotePlanInput(symbols_on=on, futures_codes=codes, futures_months=months,
                          fx_code=fx_code if isinstance(fx_code, str) else None)


async def sync_quote_plan(state: CoreState, system: Any) -> None:
    """지금 설정대로 LS 구독을 맞춘다(차이만 등록·해제). 가짜 시스템(테스트)은 건너뜀."""
    if system is None or not hasattr(system, "refresh_quote_plan"):
        return
    try:
        await system.refresh_quote_plan(quote_plan_input(state, system))
    except Exception:  # noqa: BLE001 - 구독 조정 실패로 명령 처리를 막지 않는다
        logging.getLogger("kp_arb.core").exception("LS 구독 계획 적용 실패")


async def closed_order_prune_loop(system: Any, engines: Sequence[Any],
                                  every_s: float = 60.0) -> None:
    """닫힌 주문 주기 정리(검토 2026-11-03 §5B): 장부에서 닫힌 지 CLOSED_ORDER_KEEP_S 넘은 닫힌
    주문을 빼고 LS 게이트웨이의 주문 문맥도 같이 버린다. 자동M 엔진이 추적 중인 번호는 남긴다."""
    lg = logging.getLogger("kp_arb.order")
    gw = getattr(system, "_gw", None)
    while True:
        await asyncio.sleep(every_s)
        try:
            protect: set[str] = set()
            for eng in engines:
                if eng is not None:
                    protect |= eng.tracked_order_ids()
            removed = system.order_book.prune_closed(time.monotonic(), protect=protect)
            for venue, account, oid in removed:  # 장부 키 (거래소, 계좌, 번호) — 결정 92
                if (venue is Venue.LS and account is not None and gw is not None
                        and hasattr(gw, "forget_order")):
                    gw.forget_order(account, oid)
            if removed:
                lg.debug("닫힌 주문 정리 %d건 (장부 %d건 남음)", len(removed),
                         len(system.order_book._orders))
        except Exception:  # noqa: BLE001 - 정리 실패가 코어를 흔들지 않게
            lg.exception("닫힌 주문 정리 실패")


async def loop_lag_loop(every_s: float = 0.1, report_s: float = 600.0) -> None:
    """이벤트 루프 지연 계측(검토 2026-12-02 §4-3) — 0.1초 타이머가 실제로 얼마나 늦게 깼는지를
    재서 10분마다 최대·평균·20ms 넘은 횟수 한 줄을 코어 로그에 남긴다. 루프를 붙드는 일(상태
    저장·화면용 본문 만들기)이 있으면 그만큼 늦는다.

    시계는 ``time.perf_counter``(검토 2026-12-02 §5): ``loop.time()``은 운영 파이썬(32비트 3.12)에서
    해상도 15.6ms라 12~18ms를 못 가린다. 읽는 법: 윈도우 타이머 박자 때문에 한가할 때도 5~10ms
    늦게 깬다(바닥) → "최대 − 10ms 안팎"이 루프가 붙들린 시간."""
    from .loop_lag import LoopLagMeter

    log = logging.getLogger("kp_arb.core")
    meter = LoopLagMeter()
    last_report = time.perf_counter()
    while True:
        t0 = time.perf_counter()
        await asyncio.sleep(every_s)
        now = time.perf_counter()
        meter.note(now - t0 - every_s)
        if now - last_report >= report_s:
            last_report = now
            text = meter.take()
            if text:
                log.info("%s", text)


async def quote_lag_loop(system: Any, log_dir: Path, every_s: float = 1.0) -> None:
    """LS 시세 지연 1분 리포트(DESIGN-quote-lag §6) — 1초마다 지난 분을 닫아 나온 줄을
    logs/quote_lag_날짜.csv에 덧붙인다. 파일 쓰기는 다른 스레드(루프를 막지 않게), 실패는 로그만."""
    import time as _time

    from .quote_lag import append_rows

    log = logging.getLogger("kp_arb.core")
    while True:
        await asyncio.sleep(every_s)
        monitor = getattr(system, "quote_lag", None)
        if monitor is None:
            return
        rows = monitor.roll(_time.time())
        if not rows:
            continue
        try:
            await asyncio.to_thread(append_rows, log_dir, rows)
        except OSError as exc:
            log.warning("시세 지연 리포트 쓰기 실패 — %s: %s", type(exc).__name__, exc)


async def quote_plan_loop(state: CoreState, system: Any, every_s: float = 2.0) -> None:
    """설정·거래소·월물이 어디서 바뀌든(주문가능시간 구간의 거래소 전환은 엔진 안에서 바뀐다)
    계획을 따라잡는 상시 루프 — 차이가 없으면 아무것도 안 한다. HL 호가단위(틱)도 같은 박자로
    가격대에 맞춘다(sync_hl_merge)."""
    while True:
        await asyncio.sleep(every_s)
        await sync_quote_plan(state, system)
        try:
            sync_hl_merge(state, system)
        except Exception:  # noqa: BLE001 - 머지 재적용 실패로 루프를 멈추지 않는다
            logging.getLogger("kp_arb.core").exception("HL 호가단위 재적용 실패")


def hl_ref_price(system: Any, u: Underlying) -> float | None:
    """HL 기준 가격(매도1, 없으면 매수1) — 호가단위 옵션·틱 환산의 가격대 기준. 시세 없으면 None."""
    hq = (getattr(system, "quotes", None) or {}).get((u, Instrument.HL_PERP, "hl"))
    if hq is None:
        return None
    ref = hq.ask or hq.bid
    return float(ref) if ref else None


def apply_hl_merge(system: Any, u: Underlying, tick: float,
                   price: float | None) -> tuple[float, int | None, int | None] | None:
    """고른 틱을 지금 가격대의 머지 인자(nSigFigs, mantissa)로 HL WS에 적용. 가격이 없으면 아직
    못 정하므로 None(2초 루프가 첫 가격에 적용). 돌려주는 값 = (적용 틱, nSigFigs, mantissa)."""
    if not price:
        return None
    choice = merge_choice_for_tick(price, tick)
    if choice is None:
        return None
    system.set_hl_aggregation(u, choice[1], choice[2])
    return choice


_merge_warned_band: dict[str, int] = {}  # 종목 → 경고한 가격대(없는 틱 대체는 가격대마다 한 번)


def sync_hl_merge(state: CoreState, system: Any) -> list[str]:
    """고른 틱(state.hl_merge)을 지금 HL 가격대의 머지 인자로 유지(사용자 2026-10-27 "원래 가격대
    별로 호가단위가 있어야 함" — 운영 실측: 하이닉스가 1,000달러를 넘자 저장된 nSigFigs 4가
    0.1→1달러 격자가 됐는데 화면은 옛 라벨 "0.1"). 가격이 자릿수를 넘어 인자가 달라지면 재구독하고
    INFO. 고른 틱이 이 가격대 옵션에 없으면 가장 가까운 것을 걸고 가격대마다 한 번 WARNING. 옛 형식
    ([nSigFigs, mantissa])은 첫 가격에 틱으로 바꾸고 WARNING(고른 틱이 맞는지 확인). HL WS·시세
    없음은 건너뜀. 돌려주는 값 = 남긴 로그 글(테스트·진단용)."""
    out: list[str] = []
    if system is None or not hasattr(system, "hl_merge_active"):
        return out
    log = logging.getLogger("kp_arb.core")
    for key, pair in list(state.hl_merge_legacy.items()):
        price = hl_ref_price(system, Underlying(key))
        if not price:
            continue
        tick = merge_tick_size(price, pair[0], pair[1])
        state.hl_merge[key] = tick
        del state.hl_merge_legacy[key]
        msg = (f"HL 호가단위 옛 형식 변환 — {key} nSigFigs {pair[0]} mantissa {pair[1]} → 틱 "
               f"{fmt_tick(tick)}(지금 가격 {price:,.6g} 기준) — 고른 틱이 맞는지 확인")
        log.warning(msg)
        out.append(msg)
    for key, tick in state.hl_merge.items():
        u = Underlying(key)
        price = hl_ref_price(system, u)
        if not price:
            continue
        choice = merge_choice_for_tick(price, tick)
        if choice is None:
            continue
        applied, nsf, mant = choice
        active = system.hl_merge_active(u)
        if active is None:  # HL WS 없음
            continue
        if abs(applied - tick) > tick * 1e-9:
            band = merge_band(price)
            if band is not None and _merge_warned_band.get(key) != band:
                _merge_warned_band[key] = band
                msg = (f"HL 호가단위 — {key} 고른 틱 {fmt_tick(tick)}은 지금 가격대"
                       f"({price:,.6g})에 없음 → {fmt_tick(applied)} 적용(가격대가 돌아오면 "
                       f"{fmt_tick(tick)}로)")
                log.warning(msg)
                out.append(msg)
        if tuple(active) == (nsf, mant):
            continue
        system.set_hl_aggregation(u, nsf, mant)
        msg = (f"HL 호가단위 재적용 — {key} 가격 {price:,.6g}: 틱 {fmt_tick(applied)} 유지 → "
               f"nSigFigs {nsf} mantissa {mant} (전 nSigFigs {active[0]} mantissa {active[1]})")
        log.info(msg)
        out.append(msg)
    return out


def auto_check_target(payload: dict[str, Any]) -> Underlying | None:
    """종목 자동 체크 대상 명령인가(§9, 사용자 2026-10-23 "적만 눌러도 체크돼야") — 자동M·NXT 개장
    명령 중 종목(underlying)을 다루는 것 전부(적·설정·세트·월물·실행 켬). 실행 끔(value False)·
    종목 없는 명령·종목 오류는 None. 화면이 그 종목을 보여 주려면 시세가 있어야 하므로 실행 전이라도
    켠다."""
    cmd = str(payload.get("cmd", ""))
    if not (cmd.startswith("autom_") or cmd.startswith("nxt_open_")
            or cmd.startswith("auction_")):
        return None
    if cmd.endswith("_run") and not payload.get("value"):
        return None
    # 개장매매 On/Off(§4d)는 멈추는 스위치 — 그 앞에 구독 맞춤(LS 등록)을 끼우지 않는다(검토
    # 2026-12-01 지적 4: 거기서 예외가 나면 Off 자체가 실행되지 않는다)
    if cmd == "nxt_open_enable":
        return None
    try:
        return Underlying(str(payload.get("underlying", "")))
    except ValueError:
        return None


def ensure_quote_symbol(state: CoreState, u: Underlying, who: str) -> bool:
    """전략 실행을 켤 때 그 종목이 구독 체크 안 돼 있으면 자동으로 켠다(§9 — 거부하지 않는다).
    바꿨으면 True(저장·재등록 필요)."""
    if state.settings.quote_symbols.get(u.value, False):
        return False
    state.settings.quote_symbols[u.value] = True
    logging.getLogger("kp_arb.core").info(
        "시세 구독 종목 %s 자동 켬 — %s 실행(DESIGN-ls-xing §9)", u.value, who)
    return True


def snapshot(state: CoreState) -> dict[str, Any]:
    """상태 스냅샷 — JSON 직렬화 가능한 dict (StrEnum은 값 문자열)."""
    return dataclasses.asdict(state)


def _dumps(obj: Any) -> str:
    return json.dumps(obj, default=str, ensure_ascii=False)


def _screen_of(state: CoreState, body: dict[str, Any]) -> ScreenState:
    return state.screens[ScreenKind(str(body["screen"]))]


def _ok(**extra: Any) -> dict[str, Any]:
    return {"ok": True, "errors": [], "warnings": [], **extra}


def _fail(errors: list[str]) -> dict[str, Any]:
    return {"ok": False, "errors": errors, "warnings": []}


def _ws_order_warning(system: LiveSystem | None) -> str | None:
    """현재 WS 건강 기준 발주 경고 사유(없으면 None). 수동은 **경고만** — 차단 안 함(§2).
    무데이터 임계는 env ``KP_WS_MAX_IDLE_S``(기본 10초)로 조정. 자동 발주는 같은 게이트로
    하드 차단(추후). Phase 8-6."""
    if system is None:
        return None
    import os
    import time as _time

    from .ws_status import order_block_reason

    try:
        max_idle = float(os.environ.get("KP_WS_MAX_IDLE_S", "10"))
    except ValueError:
        max_idle = 10.0
    return order_block_reason(system.ws_statuses(), _time.monotonic(), max_idle)


def apply_command(  # noqa: PLR0911 - 명령 분기표
    state: CoreState, body: dict[str, Any]
) -> dict[str, Any]:
    """명령 1건 적용 — 순수 로직(HTTP와 분리, 단위 테스트 대상).

    응답: {"ok", "errors", "warnings", ...}. 경고는 화면이 확인창으로 보여준다.
    """
    cmd = body.get("cmd")
    try:
        if cmd == "select":
            _screen_of(state, body).underlying = Underlying(str(body["underlying"]))
            return _ok()
        if cmd == "per_qty":  # 1회주문수량 — 진입/청산 별도 (block 지정)
            screen = _screen_of(state, body)
            qty = int(body["qty"])
            if Block(str(body["block"])) is Block.ENTRY:
                screen.entry_per_qty = qty
            else:
                screen.exit_per_qty = qty
            return _ok()
        if cmd == "ls_order":  # 세트별 LS주문 체크 — 해제 시 HL 주문만 (§6.2-2)
            screen = _screen_of(state, body)
            block = Block(str(body["block"]))
            screen.sets_of(block)[int(body["set"])].ls_order = bool(body["value"])
            return _ok()
        if cmd == "set_threshold":
            # 기준값은 자유 입력 (0 경고·±1% 한계 제거 — 사용자 확정 2026-07-24)
            screen = _screen_of(state, body)
            block = Block(str(body["block"]))
            raw = body["value"]
            screen.sets_of(block)[int(body["set"])].threshold = (
                None if raw is None else float(raw))
            return _ok()
        if cmd == "set_target":
            screen = _screen_of(state, body)
            block = Block(str(body["block"]))
            screen.sets_of(block)[int(body["set"])].target_qty = int(body["value"])
            return _ok()
        if cmd == "reset_fired":  # 세트 진입수량(발주 누적) 초기화 — 리허설 재시작용
            screen = _screen_of(state, body)
            block = Block(str(body["block"]))
            screen.sets_of(block)[int(body["set"])].fired_qty = 0
            return _ok()
        if cmd == "run":  # 실행 버튼 토글 — 켤 때 검증, 끄면 정지(취소는 결합 후)
            screen = _screen_of(state, body)
            block = Block(str(body["block"]))
            index = int(body["set"])
            value = bool(body["value"])
            if value:
                errors = validate_run(screen, block, index)
                if errors:
                    return _fail(errors)
            screen.sets_of(block)[index].running = value
            return _ok()
        if cmd == "settings":
            screen = _screen_of(state, body)
            if "future_month" in body:  # 자동M 선물 월물(근/차근) — §5.11
                month = str(body["future_month"]).strip()
                if month not in ("near", "next"):
                    return _fail([f"선물 월물 값 오류: {month!r} (near|next)"])
                screen.future_month = month
            s = screen.settings
            s.kr_margin_ticks = int(body.get("kr_margin_ticks", s.kr_margin_ticks))
            s.hl_margin_pct = float(body.get("hl_margin_pct", s.hl_margin_pct))
            s.delay_ms = int(body.get("delay_ms", s.delay_ms))
            s.pre_order_range_ticks = int(
                body.get("pre_order_range_ticks", s.pre_order_range_ticks))
            s.max_position = int(body.get("max_position", s.max_position))
            s.daily_limit_100m = float(body.get("daily_limit_100m", s.daily_limit_100m))
            if "operating_hours" in body:  # 운영시간 덮어쓰기 — 형식 검증 후 저장
                hours = str(body["operating_hours"]).strip()
                parse_operating_hours(hours)  # 틀리면 ValueError → 거부
                s.operating_hours = hours
            return _ok()
        if cmd == "settings_global":  # 전체 공통설정(일일 한도·이자율·알람) — DESIGN-settings §4
            g = state.settings
            g.hl_daily_limit_usdc = float(
                body.get("hl_daily_limit_usdc", g.hl_daily_limit_usdc))
            # 리스크 한도(§1a, 2026-10-21) — 키 없으면 기존 값, 음수는 거부
            pct = float(body.get("hl_price_limit_pct", g.hl_price_limit_pct))
            max_qty = float(body.get("hl_max_qty_per_order", g.hl_max_qty_per_order))
            if pct < 0 or max_qty < 0:
                raise ValueError("리스크 한도는 0 이상")
            g.hl_price_limit_pct, g.hl_max_qty_per_order = pct, max_qty
            g.fx_carry_rate = float(body.get("fx_carry_rate", g.fx_carry_rate))
            g.eq_carry_rate = float(body.get("eq_carry_rate", g.eq_carry_rate))
            # 외환선물 우선시간(HH:MM:SS~HH:MM:SS, exec 결정 47) — 형식 틀리면 ValueError → 거부
            from .theory import parse_hhmm

            fut_s = str(body.get("fx_fut_start", g.fx_fut_start)).strip()
            fut_e = str(body.get("fx_fut_end", g.fx_fut_end)).strip()
            parse_hhmm(fut_s)
            parse_hhmm(fut_e)
            # 2구간: 둘 다 비면 미사용, 하나만 비면 거부
            fut_s2 = str(body.get("fx_fut_start2", g.fx_fut_start2)).strip()
            fut_e2 = str(body.get("fx_fut_end2", g.fx_fut_end2)).strip()
            if fut_s2 or fut_e2:
                if not (fut_s2 and fut_e2):
                    raise ValueError("외환선물 우선시간 2구간은 시작·끝을 둘 다 넣거나 비우기")
                parse_hhmm(fut_s2)
                parse_hhmm(fut_e2)
            g.fx_fut_start, g.fx_fut_end = fut_s, fut_e
            g.fx_fut_start2, g.fx_fut_end2 = fut_s2, fut_e2
            # 환율 계산용 원달러선물 월물(2026-09-28) — 키 없으면 기존 값 유지, 빈 문자열 = 최근월물
            g.fx_futures_code = str(body.get("fx_futures_code", g.fx_futures_code)).strip()
            if "quote_probe" in body:  # 시세 원문 기록 켬/끔(기본 끔)
                g.quote_probe = bool(body["quote_probe"])
            if "quote_lag_limit_s" in body:  # 시세 지연 기준(DESIGN-quote-lag §4) — 틀리면 거부
                from .quote_lag import check_limit

                g.quote_lag_limit_s = check_limit(body["quote_lag_limit_s"])
            qs = body.get("quote_symbols")  # 시세 구독 종목(DESIGN-ls-xing §9) — 모르는 키 무시
            if isinstance(qs, dict):
                for key in QUOTE_SYMBOL_KEYS:
                    if key in qs:
                        g.quote_symbols[key] = bool(qs[key])
            for name, snd in (("sound_fill", g.sound_fill),
                              ("sound_error", g.sound_error), ("sound_ws", g.sound_ws)):
                raw = body.get(name)
                if isinstance(raw, dict):
                    snd.enabled = bool(raw.get("enabled", snd.enabled))
                    snd.path = str(raw.get("path", snd.path))
            # LS 끊김 때 할 일(DESIGN-settings §2a, 2026-10-14) — 키 없으면 기존 값 유지
            apply_disconnect_actions(g.ls_disconnect, body.get("ls_disconnect"))
            # 자동종료(§2b, 2026-11-10) — 켬인데 시각 형식이 틀리면 ValueError → 거부
            apply_auto_shutdown(g.auto_shutdown, body.get("auto_shutdown"))
            # 토탈잔고 감시(DESIGN-balance-watch §3) — 켬인데 배수 ≤ 0이면 ValueError → 거부
            apply_balance_watch(g.balance_watch, body.get("balance_watch"))
            # 주식선물 배당율(DESIGN-settings §2, 2026-11-13) — 음수·100% 이상이면 ValueError → 거부
            apply_dividend(g.dividend, body.get("dividend"))
            # HL 우선수수료(IOC) 시간구간(DESIGN-hl-priority-fee, 2026-11-17) — 틀리면 ValueError
            # → 거부
            apply_hl_priority_fee(g.hl_priority_fee, body.get("hl_priority_fee"))
            return _ok()
        if cmd == "fx_month":  # 환율 표시용 원달러선물 월물 (§6.2-7)
            choice = str(body["choice"])
            if choice not in ("near", "next"):
                return _fail([f"fx_month는 near/next: {choice!r}"])
            state.fx_month = choice
            return _ok()
        if cmd == "shutdown":
            # 안전종료 1단계: 전 세트 실행 해제. 미체결 전량 취소·기록 마무리는
            # LiveSystem 결합 때 이 자리에 채운다. 강제 킬 없음(§6.2-0).
            for screen in state.screens.values():
                for spread_set in screen.entry_sets + screen.exit_sets:
                    spread_set.running = False
            return _ok(note="전 세트 정지 — 프로세스 종료 예약")
    except (KeyError, ValueError, IndexError) as exc:
        return _fail([f"잘못된 명령 인자: {exc!r}"])
    return _fail([f"알 수 없는 명령: {cmd!r}"])


def save_state(path: Path, state: CoreState) -> None:
    """상태를 JSON 파일로 저장 — 바뀔 때만·원자적·세대 백업 5개(state_backup). 실패는 무시."""
    from .state_backup import write_if_changed

    write_if_changed(path, _dumps(snapshot(state)), generations=5)


def load_state(path: Path) -> CoreState:
    """저장 파일에서 복원 — 없거나 깨졌으면 기본값. 실행 상태는 복원 안 함."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return CoreState()
    return state_from_dict(data) if isinstance(data, dict) else CoreState()


def live_snapshot(
    state: CoreState,
    system: LiveSystem | None,
    engine: RehearsalEngine | None,
) -> dict[str, Any]:
    """화면 표시용 실시간 수치 — 신호(est 스프레드)·현재가·환율·가상포지션 (7-3a)."""
    if system is None:
        return {"connected": False, "rehearsal": True, "screens": {}}
    fx, fx_src = system.usdkrw_effective()
    screens: dict[str, Any] = {}
    for kind, screen in state.screens.items():
        u = screen.underlying
        instrument = kind.counterpart
        entry, exit_ = system.pair_signal(
            u, instrument, screen.entry_per_qty, screen.exit_per_qty)
        if instrument is Instrument.KR_STOCK:
            kr_last = system.stock_last(u)
        else:
            kr_last = (system.trades.get((u, instrument, "uni"))
                       or system.trades.get((u, instrument, "krx")))
        runtime = engine.runtime.get(kind) if engine is not None else None
        screens[kind.value] = {
            "entry": entry,
            "exit": exit_,
            "kr_last": kr_last,
            "hl_last": system.trades.get((u, Instrument.HL_PERP, "hl")),
            "fx": fx,
            "fx_src": fx_src,
            "position": runtime.virtual_position if runtime is not None else 0,
        }
    # 공통설정 원달러선물 콤보용(2026-09-28) — 월물 목록(근·차근 순)과 지금 환율 계산에 쓰는 월물
    fx_next_ok, fx_next_why = (system.next_month_allowed(None, "USD")
                               if hasattr(system, "next_month_allowed") else (True, ""))
    fx_futures = {"months": [{"code": c, "ym": ym} for c, ym in system.fx_futures_months()],
                  "code": system.fx_futures_code(),
                  # 차근 선택 가능 여부·사유(결정 75) — 공통설정 콤보가 차근을 보일지 정한다
                  "next_allowed": fx_next_ok, "next_note": fx_next_why}
    return {"connected": True, "rehearsal": True, "screens": screens,
            "fx_futures": fx_futures}


# 수동 주문창이 다루는 instrument와, 호가/현재가를 고를 시장 우선순위.
_MANUAL_INSTRUMENTS: tuple[Instrument, ...] = (
    Instrument.KR_STOCK, Instrument.KR_STOCK_FUTURE, Instrument.KR_STOCK_FUTURE_NEXT,
    Instrument.HL_PERP)
_MARKET_PREF: dict[Instrument, tuple[str, ...]] = {
    Instrument.KR_STOCK: ("uni", "krx", "nxt"),
    Instrument.KR_STOCK_FUTURE: ("krx", "uni", "nxt"),
    Instrument.KR_STOCK_FUTURE_NEXT: ("krx", "uni", "nxt"),  # 차근월물(§5.11)
    Instrument.HL_PERP: ("hl",),
}


def _first(mapping: dict[Any, Any], keys: list[Any]) -> Any:
    """keys 순서로 mapping을 훑어 처음 발견한 값(없으면 None)."""
    for k in keys:
        v = mapping.get(k)
        if v is not None:
            return v
    return None


def _ladder(quote: Quote | None, asks: bool) -> list[list[float]]:
    """Quote에서 호가창 [[가격, 잔량], ...] — 정렬(매도 오름/매수 내림)·중복가격 병합.

    HL 원시 피드가 정렬 안 되거나 같은 가격을 중복 제시할 수 있어, 여기서 가격별로
    잔량을 합치고 정렬한다(안 그러면 틱·현재가 강조가 틀어진다). 다단계 없으면 1호가로.
    """
    if quote is None:
        return []
    levels = quote.asks if asks else quote.bids
    if levels:
        merged: dict[float, float] = {}
        for p, q in levels:
            merged[p] = merged.get(p, 0.0) + q
        items = sorted(merged.items(), reverse=not asks)  # 매도 오름차순 / 매수 내림차순
        return [[p, q] for p, q in items]
    px = quote.ask if asks else quote.bid
    qty = (quote.ask_qty if asks else quote.bid_qty) or 0.0
    return [[px, qty]]


def _tick_size(
    instrument: Instrument, price: float | None, ladder: list[list[float]]
) -> float | None:
    """호가모드 ±틱용 틱 크기 — KR은 규칙(ticks.tick_for), HL/시세없음은 호가 간격 추정."""
    if instrument is not Instrument.HL_PERP and price:
        return float(tick_for(instrument, price))
    if len(ladder) >= 2:  # HL 등: 인접 두 호가 간격을 틱으로
        return abs(ladder[1][0] - ladder[0][0])
    return None


def sorted_open_orders(orders: list[TrackedOrder]) -> list[TrackedOrder]:
    """미체결을 **새 주문이 위**(접수시각 내림차순)로. 순수 로직.

    장부 dict 순서는 출처에 따라 다르다 — 이 프로세스가 낸 주문은 낸 순서, 시동 조회분은 거래소
    응답 순서(HL frontendOpenOrders는 최신 먼저; 실측 2026-09-11 화면이 거꾸로 보임). 접수시각
    (placed_epoch)으로 정렬하면 어느 쪽이든 같다. 시각을 모르는 주문(0)은 맨 뒤, 같은 시각은
    주문번호 큰 것(나중 주문)이 위."""
    def _key(o: TrackedOrder) -> tuple[float, float]:
        try:
            oid = float(o.order_id)
        except ValueError:
            oid = 0.0
        return (o.placed_epoch, oid)

    return sorted(orders, key=_key, reverse=True)


def hl_trades_snapshot(system: LiveSystem | None) -> dict[str, Any]:
    """trades 채널·/hl_trades 본문 — {"trades": {종목: [최신 체결 …]}} (HL 체결 창, 2026-09-15)."""
    from .bootstrap import hl_trade_rows

    if system is None:
        return {"trades": {}}
    return {"trades": {u.value: hl_trade_rows(rows) for u, rows in system.hl_trades.items()}}


def history_rows(rows: Sequence[dict[str, Any]], before: int | None,
                 limit: int) -> list[dict[str, Any]]:
    """'이전 N건' — 최신 우선 목록(rows)에서 seq < before인 행을 최신부터 limit개. before가
    None/0이면 맨 앞부터. seq가 없는 옛 행은 건너뛴다. 순수(사용자 2026-09-29 페이지 방식)."""
    limit = max(1, min(int(limit), HISTORY_LIMIT_MAX))
    out: list[dict[str, Any]] = []
    for r in rows:
        seq = r.get("seq")
        if not isinstance(seq, int):
            continue
        if before and seq >= before:
            continue
        out.append(r)
        if len(out) >= limit:
            break
    return out


def manual_snapshot(system: LiveSystem | None) -> dict[str, Any]:
    """수동 주문창용 스냅샷 — 취급 종목별 호가·포지션·매도가능·잔고 + 전체 미체결.

    화면(일반 주문창)이 폴링해 표시만. 조회 폴링 없이 OrderBook·quotes 메모리 읽기.
    """
    if system is None:
        return {"connected": False, "symbols": {}, "open_orders": [],
                "fills": [], "cancels": [], "rejects": []}
    ob = system.order_book
    pending_sell: dict[tuple[Underlying, Instrument], float] = {}
    open_orders: list[dict[str, Any]] = []
    for o in sorted_open_orders(ob.open_orders()):
        it = o.intent
        if it.side is Side.SELL:
            k = (it.underlying, it.instrument)
            pending_sell[k] = pending_sell.get(k, 0.0) + o.remaining_qty
        open_orders.append({
            "order_id": o.order_id, "underlying": it.underlying.value,
            "instrument": it.instrument.value, "side": it.side.value,
            "qty": it.qty, "remaining": o.remaining_qty,
            "cancelled": o.cancelled_qty,  # 부분 취소 확정 뒤 체결 대기(결정 69) — 리스트 상태 칸
            "price": it.price, "status": o.status.value,
            "time": o.placed_at,  # 접수 시각(HH:MM:SS) — 주문 리스트 '시각' 칸
            "source": it.source,  # 출처(자동M·일반주문창·따라가기) — 주문 리스트 '출처' 칸·필터
            "tag": it.tag,        # 세트 꼬리표(자동M "선정3진" 등) — 주문 리스트 '세트' 칸·필터
        })
    symbols: dict[str, Any] = {}
    for u in Underlying:
        for inst in _MANUAL_INSTRUMENTS:
            mkeys = [(u, inst, m) for m in _MARKET_PREF[inst]]
            quote = _first(system.quotes, mkeys)
            account = account_for(inst) if inst.venue is Venue.LS else None
            held = ob.position_qty(u, inst, account)
            avg = ob.avg_price(u, inst, account)
            last = _first(system.trades, mkeys)
            bids = _ladder(quote, asks=False)
            asks = _ladder(quote, asks=True)
            has_pos = last is not None and held != 0
            entry: dict[str, Any] = {
                "bids": bids, "asks": asks,
                "position": held, "avg_price": avg, "last": last,
                "pnl": (last - avg) * held if has_pos else 0.0,   # 평가손익
                "eval": abs(held) * last if has_pos else 0.0,     # 평가금액
                "tick": _tick_size(inst, last, asks or bids),
                "liq": None,  # HL 청산가 — 기본 None, HL은 아래 detail에서 채움
            }
            if inst is Instrument.HL_PERP:  # 잔고표 오른쪽(B) — 오라클·펀딩 + 상세
                mark = system.hl_mark.get(u)
                entry["oracle"] = mark.oracle if mark is not None else None
                entry["funding_rate"] = system.hl_funding_rate.get(u)
                detail = system.hl_detail.get(u) or {}
                entry["margin"] = detail.get("margin")
                entry["cum_funding"] = detail.get("cum_funding")
                entry["leverage"] = detail.get("leverage")            # D: 현재 배수
                entry["leverage_cross"] = detail.get("leverage_cross")  # 교차 여부
                # max_leverage: 포지션 있으면 clearinghouse, 없으면 종목정보(시동 조회)
                info = system.instruments.get((u, inst))
                entry["max_leverage"] = (
                    detail.get("max_leverage")
                    if detail.get("max_leverage") is not None
                    else (info.max_leverage if info is not None else None))
                if detail.get("liq") is not None:
                    entry["liq"] = detail["liq"]
                # 호가단위(틱) 옵션 — 가격 자릿수 기반(순수). '적' 전에도 화면 콤보가 채워짐.
                _ref = last if last is not None else (
                    (asks[0][0] if asks else None) or (bids[0][0] if bids else None))
                entry["merge_ticks"] = [
                    {"tick": s, "n_sig_figs": nsf, "mantissa": mant}
                    for s, nsf, mant in merge_tick_options(float(_ref))
                ] if _ref else []
                # 현재 적용 중인 머지(단일 진실=코어) — 새 창·다른 창이 콤보를 맞추는 기준.
                _ma = (system.hl_merge_active(u)
                       if hasattr(system, "hl_merge_active") else None)
                entry["merge_active"] = merge_active_dict(_ma, _ref)
            if is_spot_stock(inst):
                entry["sellable"] = sellable_qty(
                    held, pending_sell.get((u, inst), 0.0))
            if account is not None:
                entry["balance"] = ob.balance(account)
            symbols[f"{u.value}|{inst.value}"] = entry
    # 체결·취소·거부는 **최신 SNAPSHOT_PAGE건(한 화면 분량)**만 싣는다(사용자 2026-09-29). 코어 안
    # 보관(deque)은 당일 전부이고, 그 이전 행은 화면이 [이전 N건] 버튼으로 GET /history를 부른다.
    # (09-16 "당일치 전부"를 통째로 밀던 방식은 HL선 재역산 취소 7,000건+로 스냅샷이 MB급이 되어
    # 메인 채널이 1MiB 상한에 끊기고 코어가 바빠져 폐기.)
    fills = list(getattr(system, "fills", []))[:SNAPSHOT_PAGE]  # 최신 우선(코어 보관)
    cancels = list(getattr(system, "cancels", []))[:SNAPSHOT_PAGE]
    rejects = list(getattr(system, "rejects", []))[:SNAPSHOT_PAGE]  # 거부내역('거부' 행)
    # 원달러선물 동시호가 대응(§9.1) — 화면 콤보 코드·실행상태·발주내역.
    fx_codes = system.fx_futures_codes() if hasattr(system, "fx_futures_codes") else []
    fx_running = getattr(getattr(system, "fx_auction", None), "running", False)
    fx_hedges = list(getattr(system, "fx_hedges", []))[:50]
    return {"connected": True, "symbols": symbols, "open_orders": open_orders,
            "fills": fills, "cancels": cancels, "rejects": rejects,
            "fx_auction": {"running": fx_running, "codes": fx_codes,
                           # 지금 쓰는 월물(공통설정 선택, 2026-09-28) — 동시호가 창 표시용
                           "code": (system.fx_futures_code()
                                    if hasattr(system, "fx_futures_code") else None),
                           "hedges": fx_hedges}}


def _fx_command(fx_service: FxReportService | None, body: dict[str, Any]) -> dict[str, Any]:
    """FX 보고 감시 명령 (감시 화면 → 코어). fx_service 없으면 거부."""
    if fx_service is None:
        return _fail(["FX 보고 서비스 미가동 (코어 시세 미접속)"])
    cmd = body.get("cmd")
    if cmd == "fx_pause":
        fx_service.pause()
    elif cmd == "fx_resume":
        fx_service.resume()
    elif cmd == "fx_send_now":
        fx_service.request_send_now()
    elif cmd == "fx_clear_log":
        fx_service.clear_log()
    elif cmd == "fx_interval":
        fx_service.set_interval(float(body["seconds"]))
    else:
        return _fail([f"알 수 없는 FX 명령: {cmd!r}"])
    return _ok()

def _autom_set_from_body(target: Any, body: dict[str, Any]) -> None:
    """세트 설정 창 값 → AutoMSet(입력값). 없는 키는 그대로 둔다."""
    from .auto_m import _opt_float

    if "target_qty" in body:
        target.target_qty = int(body["target_qty"])
    if "per_qty" in body:
        target.per_qty = int(body["per_qty"])
    if "switch_delay_s" in body:
        target.switch_delay_s = int(body["switch_delay_s"])
    if "pre_tick" in body:  # 선주문 주문단위(원, 세트별 2026-09-16) — 0이면 공통설정 종목값
        pre_tick = int(body["pre_tick"] or 0)
        if pre_tick < 0:
            raise ValueError(f"주문단위는 0 이상이어야 함: {pre_tick}")
        target.pre_tick = pre_tick
    if "price_offset" in body:  # 주문가 시작호가(원, 2026-09-15) — 음수는 거부, 상한은 화면·G6에서
        offset = int(body["price_offset"] or 0)
        if offset < 0:
            raise ValueError(f"시작호가는 0 이상이어야 함: {offset}")
        target.price_offset = offset
    for key in ("en_sf", "en_s", "ex_sf"):
        if key in body:
            setattr(target, key, _opt_float(body[key]))
    if "credit" in body:  # 주식 신용 세트(결정 40) — 주식선물 세트는 화면이 안 보냄
        target.credit = bool(body["credit"])
    if body.get("rt_manual") is not None:  # RT 진입수량 수동 입력
        rt = int(body["rt_manual"])
        # 부호는 방향을 따른다(§7A, 2026-09-15): 정방향 RT ≥ 0, 역방향 RT ≤ 0(보유 −n).
        # 어긋나면 거부(ValueError → 화면에 "잘못된 자동M 인자").
        if getattr(target, "reverse", False) and rt > 0:
            raise ValueError(f"역방향 RT는 0 또는 음수여야 함: {rt}")
        if not getattr(target, "reverse", False) and rt < 0:
            raise ValueError(f"정방향 RT는 0 이상이어야 함: {rt}")
        target.rt = rt
    if body.get("clear_diff"):
        target.fill_diff = 0
        target.sf_net, target.hl_net = 0, 0.0


async def _auction_command(engine: AuctionOrderEngine | None, state: CoreState,
                           body: dict[str, Any]) -> dict[str, Any]:
    """동시호가 주문 명령(DESIGN-auction-order §6) — auction_rows(16행 설정) · auction_settings
    (설정·월물) · auction_run(예약실행 proc fx|hl) · auction_amend/auction_cancel(HL 행 a~d).
    행·설정은 엔진 없이도 저장되고, 실행·정정·취소는 엔진이 있어야 한다."""
    from .auction_order import HL_ROWS, apply_rows, settings_from_dict

    cmd = body.get("cmd")
    try:
        u = Underlying(str(body["underlying"]))
    except (KeyError, ValueError):
        return _fail(["underlying 필요"])
    book = state.auction.book(u.value)
    alog = logging.getLogger("kp_arb.auction")
    if cmd == "auction_rows":
        errors = apply_rows(book, body)
        if errors:
            return _fail(errors)
        alog.info("[동시호가] %s 행 저장: 매수 %s 매도 %s", u.value,
                  [(r.spread, r.qty, r.on) for r in book.buy],
                  [(r.spread, r.qty, r.on) for r in book.sell])
        return _ok()
    if cmd == "auction_settings":
        merged = {**dataclasses.asdict(book.settings),
                  **{k: v for k, v in body.items() if k not in ("cmd", "underlying", "month")}}
        book.settings = settings_from_dict(merged)
        if "month" in body:
            month = str(body["month"]).strip()
            if month not in ("near", "next"):
                return _fail([f"월물 값 오류: {month!r} (near|next)"])
            book.month = month
        alog.info("[동시호가] %s 설정 저장: 월물 %s %s", u.value, book.month,
                  dataclasses.asdict(book.settings))
        return _ok()
    if engine is None:
        return _fail(["코어 시세 미접속 — 실행 불가"])
    if cmd == "auction_run":
        proc = str(body.get("proc", ""))
        if proc not in ("fx", "hl", "test"):
            return _fail([f"proc은 fx|hl|test: {proc!r}"])
        engine.set_run(u, proc, bool(body.get("value", False)))
        return _ok()
    if cmd == "auction_test_order":  # §7a 시험용 가상 체결(실주문 없음) → 3단계 HL, 2026-10-28
        try:
            side = Side(str(body.get("side", "buy")))
            qty = int(body.get("qty", 10))
        except ValueError as exc:
            return _fail([f"잘못된 시험 주문 인자: {exc}"])
        if qty <= 0:
            return _fail(["수량은 1 이상"])
        try:
            oid = await engine.test_order(u, side, qty)
        except Exception as exc:  # noqa: BLE001 - 호가 없음·거부 사유를 화면에
            return _fail([f"시험 주문 실패: {exc}"])
        return _ok(order_id=oid)
    if cmd in ("auction_amend", "auction_cancel"):
        name = str(body.get("row", ""))
        if name not in HL_ROWS:
            return _fail([f"row는 a~d: {name!r}"])
        why = await (engine.amend(u, name) if cmd == "auction_amend" else engine.cancel(u, name))
        if why:  # 거부 사유는 상태줄뿐 아니라 로그에도(10-28 "정정이 안 되네" 조사 때 흔적 없음)
            logging.getLogger("kp_arb.auction").warning(
                "[동시호가] %s HL %s %s 거부 — %s", u.value, name,
                "정정" if cmd == "auction_amend" else "취소", why)
            return _fail([why])
        return _ok()
    return _fail([f"알 수 없는 명령: {cmd}"])


def _nxt_open_command(engine: NxtOpenEngine | None, state: CoreState,
                      body: dict[str, Any]) -> dict[str, Any]:
    """오전 NXT 개장 매매 명령(DESIGN-nxt-open.md §6) — nxt_open_settings(종목 설정 저장) ·
    nxt_open_run(실행 켜기/끄기 — block entry|exit) · nxt_open_enable(개장매매 On/Off, §4d).
    설정은 엔진 없이도 저장되고, 실행은 엔진이 있어야 한다."""
    from .nxt_open import (
        apply_settings,
        filter_settings_error,
        run_block_error,
        stop_settings_error,
    )

    cmd = body.get("cmd")
    try:
        u = Underlying(str(body["underlying"]))
    except (KeyError, ValueError):
        return _fail(["underlying 필요"])
    st = state.nxt_open.of(u)
    if cmd == "nxt_open_settings":
        open_before = st.open_hms
        picked = {k: v for k, v in body.items()
                  if k in ("start_s", "end_s", "open_hms", "ref_qty", "entries", "exits",
                           "hl_base_hms", "range_limit", "sum5_qty", "exclude_qty",
                           "min_spread", "stop_price_rate")}
        sz_dec = engine.sz_decimals(u) if engine else None
        # 실행 중인 세트는 저장 때도 켜기 가드를 다시 본다 — 실행 중 채운 단이 목수률 없이(또는
        # 손절가율 없이 손절률만) 판정에 들어가는 길을 막는다(§4c-1·2, 검토 2026-11-25 지적 10).
        # 사본에 먼저 넣어 보고 통과할 때만 실제 설정에 반영한다
        if st.run_entry or st.run_exit:
            import copy

            trial = copy.deepcopy(st)
            if not apply_settings(trial, picked, sz_decimals=sz_dec):
                for on, tiers, label in ((st.run_entry, trial.entries, "진입"),
                                         (st.run_exit, trial.exits, "청산")):
                    why = (run_block_error(tiers, label) or stop_settings_error(trial)) if on \
                        else None
                    if why:
                        return _fail([f"{why} — 실행 중엔 저장 안 함"])
        errors = apply_settings(st, picked, sz_decimals=sz_dec)
        if errors:
            return _fail(errors)
        if engine is not None and st.open_hms != open_before:
            engine.reset_day(u)  # 개장 시각이 바뀌면 오늘 상태 다시(사용자 2026-10-21)
        # 단 = (스프레드, 수량, 주문가, 목표수익률, 손절률) — 기준수량·HL기준·범위·손절가율·호가
        # 필터도 같이(2026-10-30, 운영 로그 역추적용; 손절 칸은 2026-11-25 §4c)
        logging.getLogger("kp_arb.nxt_open").info(
            "[NXT개장] %s 설정 저장: 창 +%.1f~+%.1f초 개장 %s 기준수량 %g HL기준 %s 범위 %g%% "
            "손절가율 %s 5호가합 %s 호가제외수량 %s 최소호가스프레드 %s 진입 %s 청산 %s",
            u.value, st.start_s, st.end_s, st.open_hms, st.ref_qty, st.hl_base_hms,
            st.range_limit * 100,  # 손절가율·필터 3칸은 비면 None — "-"로
            f"{st.stop_price_rate * 100:g}%" if st.stop_price_rate is not None else "-",
            f"{st.sum5_qty:g}" if st.sum5_qty is not None else "-",
            f"{st.exclude_qty:g}" if st.exclude_qty is not None else "-",
            f"{st.min_spread * 100:g}%" if st.min_spread is not None else "-",
            # 2026-12-01(§4d): 뒤 두 값 = Dly(초)·'손절' 체크
            [(t.spread, t.qty, t.price_spread, t.target_profit, t.stop_rate, t.stop_delay_s,
              t.stop_on) for t in st.entries],
            [(t.spread, t.qty, t.price_spread, t.target_profit, t.stop_rate, t.stop_delay_s,
              t.stop_on) for t in st.exits])
        return _ok()
    if cmd == "nxt_open_enable":
        # 개장매매 On/Off(§4d, 사용자 2026-12-01) — 종목마다. Off면 엔진이 실행을 끄고 감시를 끝내고
        # 열린 주문을 취소한다. 엔진이 없으면(시세 미접속) 표시만 바꾼다(나간 주문이 있을 수 없다)
        if not isinstance(body.get("value"), bool):  # 값이 빠진 명령이 "전부 취소"가 되지 않게
            return _fail(["value(true|false) 필요"])
        value = bool(body["value"])
        if engine is not None:
            engine.set_process(u, value)
        else:
            st.enabled = value
            if not value:
                st.run_entry = st.run_exit = False
        return _ok()
    if cmd == "nxt_open_run":
        if engine is None:
            return _fail(["코어 시세 미접속 — 실행 불가"])
        value = bool(body.get("value", False))
        block = str(body.get("block", "entry"))
        if block not in ("entry", "exit"):
            return _fail([f"block은 entry|exit: {block!r}"])
        if value and not st.enabled:  # 개장매매 Off(§4d) — 화면 버튼도 잠겨 있지만 코어도 막는다
            return _fail(["개장매매 Off — On으로 바꾼 뒤 켜세요"])
        tiers = st.entries if block == "entry" else st.exits
        why = run_block_error(tiers, "진입" if block == "entry" else "청산") if value else None
        if why:
            return _fail([why])
        why = filter_settings_error(st) if value else None  # 호가 필터 3칸 필수(§1a, 답 6 "가")
        if why:
            return _fail([why])
        why = stop_settings_error(st) if value else None  # 손절률을 적었으면 손절가율도(§4c-2)
        if why:
            return _fail([why])
        over = engine.chance_over(u) if value else None
        if over:  # 기회가 지난 뒤 켜면 켜 둔 채 남으므로 거부(사용자 2026-10-21)
            return _fail([f"{over} — 개장 시각을 고치거나 내일 켜세요"])
        engine.set_enabled(u, block, value)
        return _ok()
    return _fail([f"알 수 없는 명령: {cmd!r}"])


async def _autom_command(
    engine: AutoMEngine | dict[str, AutoMEngine | None] | None, state: CoreState,
    body: dict[str, Any],
) -> dict[str, Any]:
    """자동M 명령(화면 → 코어) — DESIGN-auto-m-exec. 실행/정지는 엔진이 있어야 한다.

    종목별 명령(``underlying`` 필수, 2026-09-08): autom_set(세트 설정) · autom_run(실행 토글) ·
    autom_release(중지 해제) · autom_clear_acc(누적 clear) · autom_ref_qty(기준수량) ·
    autom_month(월물) · autom_stop_all(그 종목 전 세트 정지, underlying 없으면 전 종목).
    공통: autom_settings(체결쏴 설정 + 리스크방지).
    """
    from .auto_m import parse_hms

    cmd = body.get("cmd")
    am = state.autom
    # 상품(exec §7C, 2026-09-17): "sf" 주식선물(기본) / "stock" 주식 — 종목 상태·설정·엔진이 따로
    from .auto_m import PRODUCTS

    product = str(body.get("product", "sf"))
    if product not in PRODUCTS:
        return _fail([f"알 수 없는 상품: {product!r}"])
    if isinstance(engine, dict):  # 상품별 엔진 묶음 → 이 명령의 엔진
        engine = engine.get(product)
    # 방향(exec §7A·§7B, 2026-09-14): "fwd"(기본) = 정방향 sets, "rev" = 역방향 rev_sets
    reverse = str(body.get("direction", "fwd")) == "rev"

    def _book() -> Any:
        return am.book(Underlying(str(body["underlying"])), product)

    def _sets() -> Any:
        return _book().sets_of(reverse)

    try:
        if cmd == "autom_set":
            _autom_set_from_body(_sets()[int(body["set"])], body)
            if engine is not None:  # 바뀐 설정값을 종목 로그에(정산 보고서 '주문Sprd' 열)
                engine.log_set(Underlying(str(body["underlying"])), int(body["set"]), reverse)
            return _ok()
        if cmd == "autom_month":  # 선물 월물(근/차근) — 종목별(exec §11.9)
            month = str(body["month"]).strip()
            if month not in ("near", "next"):
                return _fail([f"월물 값 오류: {month!r}"])
            if month == "next":  # 차근은 최근월물 만기 5영업일 전부터(결정 75)
                system = getattr(engine, "_system", None)
                check = getattr(system, "next_month_allowed", None)
                if callable(check):
                    ok, why = check(Underlying(str(body["underlying"])), "EQ")
                    if not ok:
                        return _fail([why])
            _book().future_month = month
            return _ok()
        if cmd == "autom_settings":
            st = am.settings_for(product)
            if "slots" in body:  # 주식 4구간(결정 80) — 사용 구간 겹침·시각 오류면 저장 거부
                from .auto_m import slot_conflicts, slots_from_dicts

                slots = slots_from_dicts(list(body["slots"]))
                problems = slot_conflicts(slots)
                if problems:
                    return _fail(problems)
                st.slots = slots
            if "windows" in body:
                wins = tuple((str(a), str(b)) for a, b in body["windows"])
                for a, b in wins:
                    parse_hms(a)
                    parse_hms(b)
                st.windows = wins
            if "pre_tick" in body:
                st.pre_tick = {Underlying(str(k)): int(v) for k, v in body["pre_tick"].items()}
            for key in ("pre_delay_ms", "resume_delay_s", "rel_buy", "rel_sell"):
                if key in body:
                    setattr(st, key, int(body[key]))
            if "pre_range" in body:
                st.pre_range = float(body["pre_range"])
            for key in ("hl_margin_buy", "hl_margin_sell"):  # 후주문 지정가 여유(소수)
                if key in body:
                    setattr(st, key, float(body[key]))
            if "hl_trade_trigger" in body:  # HL 체결 수신도 판정 계기로(결정 63)
                st.hl_trade_trigger = bool(body["hl_trade_trigger"])
            for key in ("risk_fwd_en", "risk_fwd_ex", "risk_fwd_gap",
                        "risk_rev_en", "risk_rev_ex", "risk_rev_gap"):
                if key in body:  # 주식은 정방향 리스크값을 주식 칸(risk_stock_*)에
                    if product == "stock" and key.startswith("risk_rev"):
                        continue
                    target_key = (key.replace("risk_fwd", "risk_stock") if product == "stock"
                                  else key)
                    setattr(am, target_key, float(body[key]))
            # 설정 변경은 코어 로그에 남긴다 — "왜 그때 주문이 나갔/막혔나"를 따질 근거
            # (실측 2026-09-08: 주문가능시간을 줄인 순간 걸린 선주문이 취소됐는데 기록이 없었음).
            logging.getLogger("kp_arb.autom").info(
                "[자동M] 체결쏴 설정 변경: 주문가능시간 %s 선주문딜레이 %dms 재개 %ds 범위 %.3f%% "
                "상대호가 매수%d/매도%d 후주문HP 매수%.2f%%/매도%.2f%% HL체결판정 %s 주문단위 %s "
                "리스크 정 %s/%s/%s 역 %s/%s/%s",
                ([(sl.enabled, sl.start, sl.end, sl.market) for sl in st.slots] if st.slots
                 else st.windows), st.pre_delay_ms, st.resume_delay_s, st.pre_range * 100,
                st.rel_buy, st.rel_sell, st.hl_margin_buy * 100, st.hl_margin_sell * 100,
                "켬" if st.hl_trade_trigger else "끔",
                {u.value: t for u, t in st.pre_tick.items()},
                am.risk_fwd_en, am.risk_fwd_ex, am.risk_fwd_gap,
                am.risk_rev_en, am.risk_rev_ex, am.risk_rev_gap)
            return _ok()
        if cmd == "autom_clear_acc":
            # set 생략 또는 "all" = 그 방향 전 세트를 한 번에(2026-09-15: 세트마다 따로 보내면
            # 그 사이 스냅샷이 반쯤 지워진 합계를 실어 화면이 깜빡였다)
            idx = body.get("set")
            targets = list(_sets()) if idx in (None, "all") else [_sets()[int(str(idx))]]
            for target in targets:
                target.leg(Block(str(body["block"]))).acc.clear()
            return _ok()
        if cmd == "autom_ref_qty":  # 상단 기준수량 — 모니터 3칸 est 계산 수량(종목별)
            _book().ref_qty = max(0, int(body["qty"]))
            return _ok()
        if engine is None:
            return _fail(["코어 시세 미접속 — 자동M 실행 불가"])
        if cmd == "autom_run":
            u = Underlying(str(body["underlying"]))
            index, block = int(body["set"]), Block(str(body["block"]))
            value = bool(body["value"])
            target = am.book(u, product).sets_of(reverse)[index]
            if value:
                errors: list[str] = []
                if target.per_qty <= 0:
                    errors.append("1회주문수량을 입력하세요")
                if target.target_qty <= 0:
                    errors.append("목표수량을 입력하세요")
                need_sf = product != "stock"  # 주식은 진입(S) 칸 하나
                if block is Block.ENTRY and ((need_sf and target.en_sf is None)
                                             or target.en_s is None):
                    errors.append("진입SF·진입S 기준값을 입력하세요" if need_sf
                                  else "진입 기준값을 입력하세요")
                if block is Block.EXIT and target.ex_sf is None:
                    errors.append("청산 기준값을 입력하세요")
                # 중지는 세트 단위(exec §2) — 진입·청산 어느 쪽이 중지든 그 세트는 해제 전엔 못 켠다
                # (실측 2026-09-15: 역방향 청산 중지인 채 진입을 켜 검은 행 위에서 진입이 돌았음)
                halted = [b for b in (Block.ENTRY, Block.EXIT)
                          if target.leg(b).status.value == "halted"]
                if halted:
                    names = "·".join("진입" if b is Block.ENTRY else "청산" for b in halted)
                    errors.append(f"세트 중지 상태({names}) — 먼저 해제하세요")
                if errors:
                    return _fail(errors)
            engine.set_running(u, index, block, value, reverse)
            return _ok()
        if cmd == "autom_release":
            engine.release(Underlying(str(body["underlying"])), int(body["set"]),
                           Block(str(body["block"])), reverse)
            return _ok()
        if cmd == "autom_stop_all":  # 창 닫기 = 그 창의 종목만 정지, 안전종료 = 전 종목
            raw_u = body.get("underlying")
            engine.stop_all(Underlying(str(raw_u)) if raw_u else None)
            return _ok()
    except (KeyError, ValueError, TypeError, IndexError) as exc:
        return _fail([f"잘못된 자동M 인자: {exc!r}"])
    return _fail([f"알 수 없는 자동M 명령: {cmd!r}"])


def _account_from_body(body: dict[str, Any]) -> Account | None:
    """화면이 보낸 상품(instrument) → LS 계좌(결정 73). HL·없음·모르는 값이면 None."""
    inst_raw = body.get("instrument")
    if not isinstance(inst_raw, str) or not inst_raw:
        return None
    try:
        inst = Instrument(inst_raw)
    except ValueError:
        return None
    return account_for(inst) if inst is not Instrument.HL_PERP else None


def _venue_from_body(body: dict[str, Any]) -> Venue | None:
    """화면이 보낸 상품(instrument) → 거래소(주문 키의 첫 칸, 결정 92). 없음·모르는 값이면 None
    (장부 찾기)."""
    inst_raw = body.get("instrument")
    if not isinstance(inst_raw, str) or not inst_raw:
        return None
    try:
        return Instrument(inst_raw).venue
    except ValueError:
        return None


async def _manual_command(
    system: LiveSystem | None, body: dict[str, Any], state: CoreState | None = None
) -> dict[str, Any]:
    """수동 주문 명령 (일반 주문창 → 코어). DESIGN-manual-order.md §6.3.

    system(라이브) 없으면 거부. 공매도(국내 현물 매도 초과)는 OrderBook 잔고로 막고,
    나머지 검증(수량>0·가격·라우팅)은 OrderIntent가 한다. 실패 사유는 화면에 전달.
    """
    if system is None:
        return _fail(["코어 시세 미접속 — 수동 주문 불가"])
    cmd = body.get("cmd")
    if cmd == "manual_hl_merge":  # HL 호가단위(종목별) — 고른 틱 저장 + 지금 가격대 인자로 재구독
        try:
            underlying = Underlying(str(body["underlying"]))
            nsf = body.get("n_sig_figs")
            mant = body.get("mantissa")
            n_sig_figs = int(nsf) if nsf is not None else None
            mantissa = int(mant) if mant is not None else None
            tick_raw = body.get("tick")
            tick = (float(str(tick_raw).replace(",", "")) if tick_raw is not None
                    and str(tick_raw).strip() else None)
        except (KeyError, ValueError) as exc:
            return _fail([f"잘못된 머지 인자: {exc}"])
        price = hl_ref_price(system, underlying)
        if tick is None:  # 틱 없이 인자만 온 옛 화면 — 지금 가격대로 틱을 센다
            if not price:
                return _fail(["HL 시세 없음 — 호가단위를 틱으로 못 바꿈"])
            tick = merge_tick_size(price, n_sig_figs, mantissa)
        if tick <= 0:
            return _fail(["호가단위 틱은 0보다 커야 함"])
        if state is not None:  # 코어 재시동 때 복원(단일 진실=코어) — 틱(USD)으로
            state.hl_merge[underlying.value] = tick
            state.hl_merge_legacy.pop(underlying.value, None)
        choice = apply_hl_merge(system, underlying, tick, price)
        if choice is None and price is None:  # 가격 전 — 인자가 왔으면 우선 그대로 걸고 루프가
            # 가격대에 맞춘다
            system.set_hl_aggregation(underlying, n_sig_figs, mantissa)
        return _ok()
    if cmd == "manual_fx_futures":  # 원달러선물 1건 직접 발주(KR_FX, 진단용 — 사용자 2026-10-26
        # "원달러선물 주문 직접 내 봐, 어떤 거부가 나는지"). 월물·가격을 안 주면 공통설정 월물·
        # 현재가.
        try:
            fx_side = Side(str(body.get("side", "buy")))
            fx_qty = int(body.get("qty", 1))
            fx_code = str(body.get("code") or (system.fx_futures_code() or ""))
            price_raw = body.get("price")
            fx_px = (float(price_raw) if price_raw is not None
                     else float(system.fx_futures_price.get(fx_code) or 0.0))
        except (TypeError, ValueError) as exc:
            return _fail([f"잘못된 인자: {exc}"])
        if not fx_code or fx_px <= 0 or fx_qty <= 0:
            return _fail([f"월물·가격·수량 확인: code={fx_code!r} price={fx_px} qty={fx_qty}"])
        try:
            oid = await system.place_fx_futures(fx_code, fx_side, fx_qty, fx_px, src="수동(진단)")
        except Exception as exc:  # noqa: BLE001 - 거부 사유를 그대로 화면·호출자에게
            logging.getLogger("kp_arb.core").error("수동 원달러선물 발주 거부 %s %s %d @ %s — %s",
                                                   fx_code, fx_side.value, fx_qty, fx_px, exc)
            return _fail([f"{type(exc).__name__}: {exc}"[:300]])
        return _ok(order_id=oid, code=fx_code, price=fx_px)
    if cmd == "manual_refresh":  # 잔고/포지션 재조회 → OrderBook 재동기 ('적' 버튼)
        # refresh_snapshot은 LS/HL REST라 느려, 응답을 막으면 화면 core_request가
        # 타임아웃나 '코어 미접속'으로 뜬다. 백그라운드로 돌리고 즉시 OK — 결과는 폴링 반영.
        async def _bg_refresh() -> None:
            try:
                await system.refresh_snapshot()
            except Exception:  # noqa: BLE001 - 실패해도 화면은 계속(로그만)
                logging.getLogger("kp_arb.core").warning("수동 새로고침 실패", exc_info=True)

        task = asyncio.create_task(_bg_refresh())
        _BG_TASKS.add(task)  # 참조 유지(중간 GC 방지)
        task.add_done_callback(_BG_TASKS.discard)
        return _ok()
    if cmd == "manual_cancel":
        order_id = body.get("order_id")
        if not order_id:
            return _fail(["order_id 필요"])
        # 화면이 행의 상품(instrument)을 같이 보내면 거래소·계좌로 풀어 같은 번호의 다른 주문을
        # 건드리지 않는다(결정 73·92). 안 보내면 찾기(HL 먼저 → 번호가 한 LS 계좌뿐일 때만)
        acct = _account_from_body(body)
        try:
            await system.cancel(str(order_id), account=acct, venue=_venue_from_body(body))
        except Exception as exc:  # noqa: BLE001 - 실패 사유를 화면에 그대로 전달
            _olog.warning("수동주문 취소 실패: #%s — %s", order_id, exc)  # #3 실패 로그
            return _fail([f"취소 실패: {exc}"])
        return _ok()
    if cmd == "manual_cancel_all":  # 일반주문창 [일괄 취소] — 그 종목·상품 미체결 전부(2026-09-28)
        try:
            underlying = Underlying(str(body["underlying"]))
            instrument = Instrument(str(body["instrument"]))
        except (KeyError, ValueError) as exc:
            return _fail([f"잘못된 일괄 취소 인자: {exc}"])
        side_raw = str(body.get("side") or "")  # 매수/매도 한쪽만(일반주문창 라디오, 2026-09-29)
        try:
            side = Side(side_raw) if side_raw else None
        except ValueError:
            return _fail([f"잘못된 side: {side_raw}"])
        picked = [o for o in system.order_book.open_orders()
                  if o.intent.underlying is underlying and o.intent.instrument is instrument
                  and (side is None or o.intent.side is side)]
        targets = [o.order_id for o in picked]
        # 거른 주문의 계좌를 번호와 같이 넘긴다 — 같은 번호가 다른 계좌에도 열려 있으면 번호만으로는
        # 못 가려 건너뛰었다(검토 10-13 G2, 결정 73 마무리)
        accounts = [system.order_book.account_of(o.intent) for o in picked]
        venues = [o.intent.venue for o in picked]  # 주문 키의 거래소(결정 92)
        # HL은 cancel 액션 하나에 묶어 한 요청(요청 한도 절약), LS는 한 건씩 — cancel_many가 가른다.
        # 하나가 실패해도 나머지는 계속(실패는 세어서 보고).
        results = await system.cancel_many(targets, accounts, venues) if targets else []
        cancelled = sum(1 for _oid, err in results if err is None)
        failed = [f"#{oid}: {err}" for oid, err in results if err is not None]
        for item in failed:
            _olog.warning("일괄 취소 실패: %s", item)
        _olog.info("일괄 취소 [일반주문창] %s %s — 대상 %d건, 취소 %d건, 실패 %d건",
                   underlying.value, instrument.value, len(targets), cancelled, len(failed))
        if failed:
            return _fail([f"일괄 취소 {cancelled}/{len(targets)}건 — 실패: {'; '.join(failed)}"])
        return {"ok": True, "cancelled": cancelled, "failed": 0}
    if cmd == "manual_leverage":  # 레버리지·마진모드 변경(주문과 별개, §1-3)
        try:
            underlying = Underlying(str(body["underlying"]))
            leverage = int(body["leverage"])
            is_cross = bool(body["is_cross"])
        except (KeyError, ValueError) as exc:
            return _fail([f"잘못된 레버리지 인자: {exc}"])
        try:
            await system.update_leverage(underlying, leverage, is_cross=is_cross)
        except Exception as exc:  # noqa: BLE001 - 거부 사유(상한·증거금)를 화면에 전달
            _olog.warning("레버리지 변경 실패: %s %dx cross=%s — %s",  # #3 실패 로그
                          underlying.value, leverage, is_cross, exc)
            return _fail([f"레버리지 변경 실패: {exc}"])
        return _ok()
    if cmd == "manual_amend":
        order_id = body.get("order_id")
        raw = body.get("price")
        if not order_id or raw is None:
            return _fail(["order_id·price 필요"])
        # HL 정정 금지(DESIGN-manual-order 2026-08-11 — 크로싱 정정 시 주문 소실). 화면
        # 차단(order_list)에 더해 코어에서도 방어 — 다른 경로로 들어와도 modify가 안 나간다.
        acct = _account_from_body(body)  # 상품 → 계좌(결정 73, manual_cancel과 같음)
        venue = _venue_from_body(body)   # 상품 → 거래소(결정 92)
        target = system.order_book.order(str(order_id), acct, venue)
        if target is not None and target.intent.venue is Venue.HYPERLIQUID:
            return _fail(["HL은 정정 미지원 — 취소 후 신규 주문하세요"])
        reduce_only = bool(body.get("reduce_only", False))  # 정정 화면 체크(HL 전용)
        post_only = bool(body.get("post_only", False))
        try:
            new_id = await system.amend_price(
                str(order_id), float(raw),
                reduce_only=reduce_only, post_only=post_only, account=acct, venue=venue)
        except Exception as exc:  # noqa: BLE001 - 실패 사유를 화면에 그대로 전달
            _olog.warning("수동주문 정정 실패: #%s @ %s — %s", order_id, raw, exc)  # #3
            return _fail([f"정정 실패: {exc}"])
        return _ok(order_id=new_id)
    if cmd == "manual_order":
        try:
            instrument = Instrument(str(body["instrument"]))
            underlying = Underlying(str(body["underlying"]))
            side = Side(str(body["side"]))
            order_type = OrderType(str(body.get("order_type", "limit")))
            qty = float(body["qty"])
            raw_price = body.get("price")
            price = float(raw_price) if raw_price is not None else None
            reduce_only = bool(body.get("reduce_only", False))
            post_only = bool(body.get("post_only", False))
        except (KeyError, ValueError) as exc:
            return _fail([f"잘못된 주문 인자: {exc}"])
        # 공매도 검증 — 국내 현물 매도만(선물·HL은 양방향)
        account = account_for(instrument) if instrument.venue is Venue.LS else None
        if is_spot_stock(instrument) and side is Side.SELL:
            held = system.order_book.position_qty(underlying, instrument, account)
            pending = sum(
                o.remaining_qty for o in system.order_book.open_orders()
                if o.intent.underlying == underlying
                and o.intent.instrument == instrument
                and o.intent.side is Side.SELL
            )
            err = short_sale_error(instrument, side, qty, sellable_qty(held, pending))
            if err:
                _olog.warning("수동주문 거부(공매도): %s %s %s %g @ %s — %s",
                              underlying.value, instrument.value, side.value, qty, price, err)
                return _fail([err])
        try:
            intent = OrderIntent(
                venue=instrument.venue, underlying=underlying, instrument=instrument,
                side=side, qty=qty, order_type=order_type, price=price,
                reduce_only=reduce_only, post_only=post_only, source="일반주문창")
        except ValidationError as exc:
            _olog.warning("수동주문 거부(검증): %s %s %s %g @ %s — %s",
                          underlying.value, instrument.value, side.value, qty, price,
                          exc.errors()[0]["msg"])
            return _fail([f"주문 검증 실패: {exc.errors()[0]['msg']}"])
        _desc = (f"{underlying.value} {instrument.value} {side.value} {qty:g} @ {price}"
                 f"{' reduce' if reduce_only else ''}{' post' if post_only else ''}")
        try:
            order_id = await system.place(intent)
        except Exception as exc:  # noqa: BLE001 - 게이트웨이 거부/오류를 화면에 전달
            _olog.warning("수동주문 거부(발주): %s — %s", _desc, exc)
            system.bump_error()  # 알람용 — 메인창이 에러 사운드 재생(DESIGN-settings §2)
            return _fail([f"주문 실패: {exc}"])
        warn = _ws_order_warning(system)  # 수동은 경고만(§2) — 발주는 됨
        _olog.info("수동주문 접수: %s → #%s%s", _desc, order_id,
                   f" (경고: {warn})" if warn else "")
        return _ok(order_id=order_id, warnings=[warn] if warn else [])
    if cmd == "fx_auction_start":  # 원달러선물 동시호가 대응 감시 시작(§9.1)
        try:
            windows = tuple((str(a), str(b)) for a, b in (body.get("windows") or []))
            settings = FxAuctionSettings(
                windows=windows,
                fx_code=str(body["fx_code"]),
                price=float(body["price"]),
                tick=int(body["tick"]),
                hedge_ratio=float(body["hedge_ratio"]) / 100.0)  # % → 비율
        except (KeyError, ValueError, TypeError) as exc:
            return _fail([f"잘못된 대응주문 설정: {exc}"])
        system.start_fx_auction(settings)
        return _ok()
    if cmd == "fx_auction_stop":
        system.stop_fx_auction()
        return _ok()
    return _fail([f"알 수 없는 수동 명령: {cmd!r}"])


_LS_MON_INSTS = (Instrument.KR_STOCK, Instrument.KR_STOCK_FUTURE,
                 Instrument.KR_STOCK_FUTURE_NEXT)  # 차근월물 행(§5.11)


def _disp_pct(price: float | None, base: float | None) -> float | None:
    """(가격 − 기준) ÷ 기준 × 100. 입력 없거나 기준 0이면 None."""
    if price is None or base is None or base == 0:
        return None
    return (price - base) / base * 100.0


def monitor_snapshot(
    system: LiveSystem | None, kr_qty: int, en_thr: float, ex_thr: float
) -> dict[str, Any]:
    """시세 모니터 화면용 스냅샷 — LS/HL 표 + 괴리보드(est 포함) + 환율·잔고·장운영.

    est(진입/청산 예상체결·주문가)는 화면 입력(수량·기준%)을 코어가 받아 계산 —
    로직(est_pair_prices)을 코어에 한 벌만 둔다. 모니터는 이 스냅샷을 렌더만 한다.
    """
    if system is None:
        return {"connected": False}
    from .domain.enums import Account

    fx_used, fx_src = system.usdkrw_effective()
    merges: dict[str, Any] = {}  # 종목별 현재 적용 HL 호가단위 — 시세 화면 콤보가 따라감
    # 종목별 호가단위(틱) 옵션 — 일반주문창·자동M과 같은 표(가격 자릿수 기반, §5.10). 시세 화면
    # 콤보도 '원시/2배'가 아니라 숫자 틱으로(사용자 2026-09-07: 헷갈림).
    merge_ticks: dict[str, list[dict[str, Any]]] = {}
    if hasattr(system, "hl_merge_active"):
        for u in Underlying:
            active = system.hl_merge_active(u)
            hq = system.quotes.get((u, Instrument.HL_PERP, "hl"))
            ref = (hq.ask or hq.bid) if hq is not None else None
            merges[u.value] = merge_active_dict(active, ref)
            merge_ticks[u.value] = ([{"tick": s, "n_sig_figs": nsf, "mantissa": mant}
                                     for s, nsf, mant in merge_tick_options(float(ref))]
                                    if ref else [])
    out: dict[str, Any] = {
        "connected": True,
        "hl_merge": merges,
        "hl_merge_ticks": merge_ticks,
        "fx": {"used": fx_used, "src": fx_src, "futures": system.usdkrw_futures,
               # 상태줄에 셋을 나란히(엑셀 시세!N11·N12 배치) — 현물 출처(LS뿐, 결정 47)도 함께
               "spot": system.usdkrw_spot, "theory": system.usdkrw_theory,
               "spot_src": system.usdkrw_spot_src},
        "phase": system.session.phase_for(Underlying.SAMSUNG).value,
        "halt": {"stock": system.session.halt_for("1"),
                 "futures": system.session.halt_for("5")},  # §8 정지 사유(없으면 null)
        "balances": {"stock": system.order_book.balance(Account.KR_STOCK),
                     "deriv": system.order_book.balance(Account.KR_DERIV)},
        "ls": [], "hl": [], "board": [],
    }

    def _merged(u: Underlying, inst: Instrument) -> tuple[Any, Any, Any, Any]:
        cands = [q for m in ("uni", "krx", "nxt")
                 if (q := system.quotes.get((u, inst, m))) is not None]
        if not cands:
            return None, None, None, None
        ba = min(cands, key=lambda q: q.ask)   # 매도는 낮은 쪽, 매수는 높은 쪽
        bb = max(cands, key=lambda q: q.bid)
        return ba.ask, ba.ask_qty, bb.bid, bb.bid_qty

    for u in Underlying:
        for inst in _LS_MON_INSTS:
            ask, ask_qty, bid, bid_qty = _merged(u, inst)
            last = (system.trades.get((u, inst, "uni"))
                    or system.trades.get((u, inst, "krx")))
            theory = (system.stock_futures_theory(u, inst)
                      if inst.is_stock_future else None)
            out["ls"].append({
                "underlying": u.value, "instrument": inst.value,
                "ask": ask, "ask_qty": ask_qty, "bid": bid, "bid_qty": bid_qty,
                "last": last, "expected": system.expected_prices.get((u, inst)),
                "theory": theory, "disp": _disp_pct(last, theory)})
        hq = system.quotes.get((u, Instrument.HL_PERP, "hl"))
        mk = system.hl_mark.get(u)
        hl_last = system.trades.get((u, Instrument.HL_PERP, "hl"))
        oracle = mk.oracle if mk is not None else None
        mark = mk.price if mk is not None else None
        out["hl"].append({
            "underlying": u.value,
            "ask": hq.ask if hq else None, "bid": hq.bid if hq else None,
            "last": hl_last, "oracle": oracle, "mark": mark,
            "last_vs_oracle": _disp_pct(hl_last, oracle),  # (현재가−오라클)/오라클
            "mark_vs_oracle": _disp_pct(mark, oracle),
            "funding_prev": system.hl_funding_prev.get(u),
            "funding_next": system.hl_funding_rate.get(u)})

    for (u, inst), p in system.disparity_board(kr_qty).items():
        est_bid, est_ask, px_en, px_ex = system.est_pair_prices(
            u, inst, kr_qty, en_thr, ex_thr)
        out["board"].append({
            "underlying": u.value, "instrument": inst.value,
            "entry": p.spread.entry, "exit": p.spread.exit,
            "hl_last_d": p.hl_last, "kr_last_d": p.kr_last,
            "est_bid": est_bid, "est_ask": est_ask,
            "px_entry": px_en, "px_exit": px_ex})
    return out


class WsHub:
    """코어→화면 실시간 채널(DESIGN §12.1) — 접속자(메인창)에게 manual 스냅샷을 이벤트 즉시 푸시.

    시세·마크·현재가·체결·주문 변화 훅은 dirty 깃발만 세우고, 전송 루프가 100ms 안에 몰린 것을
    1번으로 묶어 스냅샷 1번 만들어 접속자 전원에게 보낸다(초당 최대 ~10회). 조용하면 1초마다
    하트비트 — 화면이 "데이터 없음"과 "연결 끊김"을 구분한다. 페이로드는 /manual_state와 동일.
    """

    CHANNELS = ("manual", "state", "trades")

    def __init__(self, system: LiveSystem | None, *, coalesce_s: float = 0.1,
                 heartbeat_s: float = 1.0,
                 state_provider: Callable[[], dict[str, Any]] | None = None) -> None:
        self._system = system
        self._coalesce_s = coalesce_s
        self._heartbeat_s = heartbeat_s
        # 접속 → 구독 채널 집합. 접속 직후 기본 manual(구버전 메인 호환), 구독 메시지로 추가.
        self._subs: dict[web.WebSocketResponse, set[str]] = {}
        self._dirty = asyncio.Event()
        # trades 채널(3차, 2026-09-15) — HL 공개 체결이 왔을 때만 밀어준다(HL 체결 창).
        # HTTP 0.3초 폴링으로는 홈페이지 체결 탭보다 0.5초쯤 늦어 보였다(사용자 실측 09-15).
        # manual/state의 100ms 묶음과 따로 20ms 묶음으로 보낸다(본문이 작아 자주 보내도 됨) —
        # 100ms 묶음으로도 "살짝 느리다"(사용자 09-15).
        self._trades_event = asyncio.Event()
        self.trades_coalesce_s = 0.02
        # state 채널(/state와 동일 페이로드) — 자동T·자동M·설정창·동시호가창용. make_app이 넣는다.
        # 시세 틱마다 보내면 낭비라 **내용이 바뀌었을 때만** 보낸다(마지막 본문과 비교).
        self.state_provider = state_provider
        self._last_state_body = ""
        self.pushes = 0       # 스냅샷 푸시 횟수(진단·테스트, 채널 합산)
        self.heartbeats = 0   # 하트비트 횟수(진단·테스트)
        if system is not None:  # 모든 훅은 코어 이벤트 루프 안에서 불린다 → Event.set 안전
            system.on_quote.append(lambda _q: self.mark())
            system.on_mark.append(lambda _m: self.mark())
            system.on_trade.append(self._on_trade)
            system.order_book.on_change.append(self.mark)

    def mark(self) -> None:
        """밀어줄 게 생겼다 — 전송 루프가 묶어서 보낸다."""
        self._dirty.set()

    def _on_trade(self, tick: TradeTick) -> None:
        if tick.market == "hl":
            self._trades_event.set()
        self.mark()

    async def _trades_loop(self) -> None:
        """trades 채널 전송 루프 — HL 체결이 오면 20ms 묶어 구독자에게(하트비트는 run()이)."""
        while True:
            await self._trades_event.wait()
            await asyncio.sleep(self.trades_coalesce_s)
            self._trades_event.clear()
            subs = self._subs_of("trades")
            if subs:
                await self._broadcast(self._trades_text(), subs)
                self.pushes += 1

    def _trades_text(self) -> str:
        """trades 채널 본문 — 종목별 HL 최근 체결(최신이 위). /hl_trades(종목 없음)와 같은 모양."""
        return _dumps({"channel": "trades", "ts": int(time.time() * 1000),
                       "data": hl_trades_snapshot(self._system)})

    @property
    def subscribers(self) -> int:
        return len(self._subs)

    def _subs_of(self, channel: str) -> list[web.WebSocketResponse]:
        return [ws for ws, chans in self._subs.items() if channel in chans]

    def _manual_text(self) -> str:
        return _dumps({"channel": "manual", "ts": int(time.time() * 1000),
                       "data": manual_snapshot(self._system)})

    def _state_body(self) -> str:
        data = self.state_provider() if self.state_provider is not None else {}
        return _dumps(data)

    def _state_text(self, body: str) -> str:
        return f'{{"channel":"state","ts":{int(time.time() * 1000)},"data":{body}}}'

    async def _push_state(self, *, force: bool = False) -> None:
        """state 채널 — 본문이 바뀐 경우(또는 force)에만 구독자에게 전송."""
        subs = self._subs_of("state")
        if not subs:
            return
        body = self._state_body()
        if not force and body == self._last_state_body:
            return
        self._last_state_body = body
        await self._broadcast(self._state_text(body), subs)
        self.pushes += 1

    async def run(self) -> None:
        """전송 루프 — dirty면 100ms 묶어 스냅샷, 조용하면 1초 하트비트(채널별).
        trades 채널은 별도 루프(20ms 묶음)."""
        trades_task = asyncio.create_task(self._trades_loop())
        try:
            await self._run_main()
        finally:
            trades_task.cancel()

    async def _run_main(self) -> None:
        while True:
            try:
                await asyncio.wait_for(self._dirty.wait(), timeout=self._heartbeat_s)
            except TimeoutError:
                if self._subs:
                    # 조용해도 설정·잔고·WS 상태는 바뀔 수 있다 → state는 1초마다 변화 확인
                    await self._push_state()
                    ts = int(time.time() * 1000)
                    for ch in self.CHANNELS:
                        subs = self._subs_of(ch)
                        if subs:
                            await self._broadcast(
                                _dumps({"channel": ch, "heartbeat": True, "ts": ts}), subs)
                    self.heartbeats += 1
                continue
            await asyncio.sleep(self._coalesce_s)  # 몰린 이벤트 묶기
            self._dirty.clear()
            manual_subs = self._subs_of("manual")
            if manual_subs:
                await self._broadcast(self._manual_text(), manual_subs)
                self.pushes += 1
            await self._push_state()

    async def _broadcast(self, text: str, subs: list[web.WebSocketResponse]) -> None:
        for ws in subs:
            try:
                await ws.send_str(text)
            except Exception:  # noqa: BLE001 - 죽은 접속은 목록에서 제거(다음 접속에 영향 없음)
                self._subs.pop(ws, None)

    async def _send_snapshot(self, ws: web.WebSocketResponse, channel: str) -> None:
        if channel == "manual":
            await ws.send_str(self._manual_text())
        elif channel == "state":
            body = self._state_body()
            self._last_state_body = body
            await ws.send_str(self._state_text(body))
        elif channel == "trades":
            await ws.send_str(self._trades_text())

    async def handle(self, request: web.Request) -> web.WebSocketResponse:
        """GET /ws — 접속 즉시 manual 스냅샷 1회, 이후 푸시. `{"subscribe":["state"]}`로 채널 추가
        (추가된 채널은 즉시 스냅샷 1회)."""
        ws = web.WebSocketResponse(heartbeat=None)
        await ws.prepare(request)
        self._subs[ws] = {"manual"}
        logging.getLogger("kp_arb.core").info("WS 화면 접속 — 접속자 %d", len(self._subs))
        try:
            await self._send_snapshot(ws, "manual")
            async for msg in ws:
                if msg.type != web.WSMsgType.TEXT:
                    if msg.type in (web.WSMsgType.ERROR, web.WSMsgType.CLOSE):
                        break
                    continue
                try:
                    req = json.loads(msg.data)
                except json.JSONDecodeError:
                    continue
                if not isinstance(req, dict):
                    continue
                if req.get("unsubscribe"):
                    break
                for ch in req.get("subscribe") or []:
                    if ch in self.CHANNELS and ch not in self._subs.get(ws, set()):
                        self._subs.setdefault(ws, set()).add(ch)
                        await self._send_snapshot(ws, ch)
        finally:
            self._subs.pop(ws, None)
            logging.getLogger("kp_arb.core").info(
                "WS 화면 접속 종료 — 접속자 %d", len(self._subs))
        return ws


def make_app(
    state: CoreState,
    on_shutdown: Callable[[], None] | None = None,
    save: Callable[[], None] | None = None,
    system: LiveSystem | None = None,
    engine: RehearsalEngine | None = None,
    fx_service: FxReportService | None = None,
    boot_errors: list[str] | None = None,
    hub: WsHub | None = None,
    autom: AutoMEngine | None = None,
    autom_stock: AutoMEngine | None = None,  # 주식 체결쏴 엔진(exec §7C, 2026-09-17)
    nxt_open: NxtOpenEngine | None = None,  # 오전 NXT 개장 매매 엔진(DESIGN-nxt-open, 2026-10-20)
    auction: AuctionOrderEngine | None = None,  # 동시호가 주문 엔진(DESIGN-auction-order, 10-26)
    balance: BalanceWatcher | None = None,  # 토탈잔고 감시(DESIGN-balance-watch, 11-11) — 기준·현재
) -> web.Application:
    """API 앱 조립 — 화면이 붙는 유일한 창구. on_shutdown = 종료 훅, save = 저장 훅.

    boot_errors: 코어 조립 단계(bootstrap_live/start) 자체가 예외로 실패한 경우의 사유 —
    system이 없어도 /state의 load_errors로 실어 메인창이 "재접속하세요" 팝업을 띄운다.
    """
    boot_errors = list(boot_errors or [])
    if system is not None:  # 저장된 공통설정을 시동 시 LiveSystem에 주입
        system.set_hl_daily_limit(state.settings.hl_daily_limit_usdc)
        if hasattr(system, "set_hl_risk_limits"):  # 테스트용 가짜 시스템엔 없다
            system.set_hl_risk_limits(state.settings.hl_price_limit_pct,
                                      state.settings.hl_max_qty_per_order)
        # 시세 원문 기록(공통설정, 기본 끔) — 테스트용 가짜 시스템엔 없다
        if hasattr(system, "set_quote_probe"):
            system.set_quote_probe(state.settings.quote_probe)
        if hasattr(system, "set_quote_lag_limit"):  # 시세 지연 기준(DESIGN-quote-lag)
            system.set_quote_lag_limit(state.settings.quote_lag_limit_s)
        system.set_carry_rates(state.settings.fx_carry_rate, state.settings.eq_carry_rate)
        if hasattr(system, "set_hl_priority_fee"):  # HL 우선수수료(IOC) 구간 — 테스트 가짜엔 없다
            system.set_hl_priority_fee(state.settings.hl_priority_fee)
        system.set_fx_fut_window(state.settings.fx_fut_start, state.settings.fx_fut_end,
                                  state.settings.fx_fut_start2, state.settings.fx_fut_end2)
        system.set_fx_futures_code(state.settings.fx_futures_code)

    def state_payload() -> dict[str, Any]:
        """/state 본문 — HTTP와 WS `state` 채널(§12.1)이 같은 함수를 쓴다."""
        payload = snapshot(state)
        payload["live"] = live_snapshot(state, system, engine)
        # 주식시장 장운영 단계(pre_open 등) — 체결쏴 화면의 진입S 초록(결정 57)이 여기서 읽는다.
        # 09-30엔 monitor_snapshot(시세 모니터)에만 실려 화면이 늘 None을 봤다(실측 2026-10-16
        # 15:20: 코어는 31 → pre_open인데 초록이 안 켜짐).
        payload["phase"] = (system.session.phase_for(Underlying.SAMSUNG).value
                            if system is not None else None)
        payload["fx"] = (fx_service.snapshot() if fx_service is not None
                         else {"connected": False})
        payload["ws"] = ([s.to_dict() for s in system.ws_statuses()]
                         if system is not None else [])  # WS 세션 현황(Phase 8-3)
        # 알람용 이벤트 카운터 + 당일 HL 체결액(메인창 사운드·설정창 표시) — DESIGN-settings §4.
        payload["fill_seq"] = system.fill_seq if system is not None else 0
        payload["error_seq"] = system.error_seq if system is not None else 0
        payload["hl_daily_filled"] = (
            system.hl_daily_filled_today() if system is not None else 0.0)
        # 시동 실패 — 코어 조립 실패(boot_errors) + 순차 로드 실패(종목/종목정보/잔고/포지션/
        # 주문) + WS 채널 죽음. 있으면 메인창이 "…재접속하세요" 팝업 후 종료.
        payload["pid"] = os.getpid()  # 메인이 코어를 Job Object에 묶는 데 씀(2겹, 2026-09-29)
        # 오늘 시장 시간표·특별 개장일(DESIGN-market-hours §4) — 메인이 시동 때 팝업
        from datetime import date as _date

        payload["market_day"] = (system.calendar.snapshot(_date.today())
                                 if system is not None else None)
        payload["load_errors"] = boot_errors + (
            [system.startup_load_error]
            if system is not None and system.startup_load_error else [])
        # 자동M 실시간 상태(세트별 상태·RT·체결차·누적 Sprd) — 엔진 없으면 빈 값
        payload["autom_live"] = {
            **(autom.live_snapshot() if autom is not None else {}),
            **(autom_stock.live_snapshot() if autom_stock is not None else {})}
        # 오전 NXT 개장 매매 실시간(괴리·창·판정 결과) — 설정은 payload["nxt_open"](CoreState)
        payload["nxt_open_live"] = nxt_open.live_snapshot() if nxt_open is not None else {}
        # LS 시세 지연(DESIGN-quote-lag §4) — 종목·시세 종류별 방금 지연·바닥·지연 중 여부
        lag_mon = getattr(system, "quote_lag", None)
        payload["quote_lag"] = lag_mon.snapshot() if lag_mon is not None else {}
        # 동시호가 주문 실시간(예상주문가·발주 결과·환·HL 행) — 설정은 payload["auction"]
        payload["auction_live"] = auction.live_snapshot() if auction is not None else {}
        # 토탈잔고(DESIGN-balance-watch §3) — 메인 창 '기준 N  잔고 : M'. 시동 전·실패면 None
        payload["balance"] = {"baseline": balance.baseline if balance is not None else None,
                              "total": balance.total if balance is not None else None}
        return payload

    if hub is not None and hub.state_provider is None:
        hub.state_provider = state_payload

    balance_query_lock = asyncio.Lock()  # 잔고 조회 화면(DESIGN-balance-query): 겹침 조회 방지

    async def get_state(_request: web.Request) -> web.Response:
        return web.json_response(state_payload(), dumps=_dumps)

    async def post_command(request: web.Request) -> web.Response:
        try:
            body = await request.json()
        except json.JSONDecodeError:
            return web.json_response(
                {"ok": False, "errors": ["JSON 본문 필요"]}, status=400, dumps=_dumps)
        payload = body if isinstance(body, dict) else {}
        cmd = payload.get("cmd")

        async def _auto_check_symbol(body_: dict[str, Any], who: str) -> None:
            u = auto_check_target(body_)
            if u is None:
                return  # 종목 없음·실행 끔·종목 오류(명령 처리가 거부)
            if ensure_quote_symbol(state, u, who) and save:
                save()
            await sync_quote_plan(state, system)  # 차이 없으면 아무것도 안 함

        if cmd == "balance_query":  # 잔고 조회 화면(DESIGN-balance-query §2) — 보기 전용 실조회
            if system is None:
                return web.json_response(_fail(["코어 미접속"]), dumps=_dumps)
            if balance_query_lock.locked():
                return web.json_response(_fail(["조회 중 — 잠시 뒤 다시"]), dumps=_dumps)
            async with balance_query_lock:
                try:  # 상한 — LS 느림·한도 재시도가 겹쳐도 잠금을 오래 쥐지 않게(조회라 끊어도 됨)
                    result = await asyncio.wait_for(system.balance_query(),
                                                    BALANCE_QUERY_TIMEOUT_S)
                except TimeoutError:
                    logging.getLogger("kp_arb.core").warning("잔고 조회 시간 초과(%.0f초)",
                                                             BALANCE_QUERY_TIMEOUT_S)
                    result = _fail([f"조회 시간 초과({BALANCE_QUERY_TIMEOUT_S:.0f}초)"])
                except Exception as exc:  # noqa: BLE001 - 조회 실패는 사유로만(장부 무관)
                    logging.getLogger("kp_arb.core").warning("잔고 조회 실패", exc_info=True)
                    result = _fail([f"{type(exc).__name__}: {exc}"[:200]])
            return web.json_response(result, dumps=_dumps)
        # fx_auction_* 는 fx_* 보다 **먼저** 검사(둘 다 "fx_"로 시작 — 순서 중요).
        if isinstance(cmd, str) and (cmd.startswith("manual_")
                                     or cmd.startswith("fx_auction_")):
            result = await _manual_command(system, payload, state)
            if cmd == "manual_hl_merge" and result.get("ok") and save:
                save()  # HL 호가단위 저장 — 코어 재시동 때 복원
            return web.json_response(result, dumps=_dumps)
        if isinstance(cmd, str) and cmd.startswith("fx_"):
            result = _fx_command(fx_service, payload)
            return web.json_response(result, dumps=_dumps)
        if isinstance(cmd, str) and cmd.startswith("auction_"):
            await _auto_check_symbol(payload, "동시호가")
            result = await _auction_command(auction, state, payload)
            if result.get("ok") and cmd == "auction_settings" and "month" in payload:
                await sync_quote_plan(state, system)  # 월물 바뀜 → 차근 등록·해제(§9, 2026-11-13)
            if result.get("ok") and save:
                save()  # 행·설정·HL 행↔주문번호 저장(예약실행은 저장 안 함)
            return web.json_response(result, dumps=_dumps)
        if isinstance(cmd, str) and cmd.startswith("nxt_open_"):
            await _auto_check_symbol(payload, "NXT 개장")
            result = _nxt_open_command(nxt_open, state, payload)
            if result.get("ok") and save:
                save()  # 종목 설정 저장(실행 켜짐은 저장돼도 복원 안 함)
            return web.json_response(result, dumps=_dumps)
        if isinstance(cmd, str) and cmd.startswith("autom_"):
            sent_at = payload.get("sent_at")  # 화면이 보낸 시각 — 전송·대기 지연 계측(2026-10-14)
            if isinstance(sent_at, int | float):
                lag_ms = (time.time() - float(sent_at)) * 1000.0
                logging.getLogger("kp_arb.core").log(
                    logging.WARNING if lag_ms > 500 else logging.INFO,
                    "자동M 명령 %s 세트 %s %s value=%s — 화면 전송 뒤 %.0fms", cmd,
                    payload.get("set", "-"), payload.get("block", "-"),
                    payload.get("value", "-"), lag_ms)
            await _auto_check_symbol(payload, "자동M")
            result = await _autom_command({"sf": autom, "stock": autom_stock}, state, payload)
            if result.get("ok") and save:
                save()  # 세트 설정·공통설정·RT 저장
            if result.get("ok") and cmd in ("autom_month", "autom_settings"):
                await sync_quote_plan(state, system)  # 월물·주문가능시간(거래소) 바뀜 → 구독 맞춤
            return web.json_response(result, dumps=_dumps)
        if (cmd == "settings_global" and system is not None
                and hasattr(system, "next_month_allowed") and payload.get("fx_futures_code")):
            # 원달러선물 차근은 최근월물 만기 5영업일 전부터(결정 75) — 밖이면 저장 거부
            months = system.fx_futures_months()
            if len(months) > 1 and str(payload["fx_futures_code"]) == months[1][0]:
                ok_next, why_next = system.next_month_allowed(None, "USD")
                if not ok_next:
                    return web.json_response({"ok": False, "errors": [why_next]}, dumps=_dumps)
        result = apply_command(state, payload)
        if result.get("ok") and save:
            save()  # 입력값 저장 — 재시작 시 복원 (§6.2-0)
        if payload.get("cmd") == "settings_global" and result.get("ok") and system:
            system.set_hl_daily_limit(state.settings.hl_daily_limit_usdc)  # 한도 즉시 반영
            if hasattr(system, "set_hl_risk_limits"):
                system.set_hl_risk_limits(state.settings.hl_price_limit_pct,
                                          state.settings.hl_max_qty_per_order)
            system.set_carry_rates(  # 이자율 즉시 반영(이론가 재계산에 반영)
                state.settings.fx_carry_rate, state.settings.eq_carry_rate)
            if hasattr(system, "set_quote_lag_limit"):  # 시세 지연 기준 즉시 반영
                system.set_quote_lag_limit(state.settings.quote_lag_limit_s)
            if hasattr(system, "set_hl_priority_fee"):  # 우선수수료 구간 즉시 반영
                system.set_hl_priority_fee(state.settings.hl_priority_fee)
            system.set_fx_fut_window(  # 외환선물 우선시간(2구간) 즉시 반영
                state.settings.fx_fut_start, state.settings.fx_fut_end,
                state.settings.fx_fut_start2, state.settings.fx_fut_end2)
            # 환율 계산용 원달러선물 월물 즉시 반영(역산현물가 재계산)
            system.set_fx_futures_code(state.settings.fx_futures_code)
            if hasattr(system, "set_quote_probe"):
                system.set_quote_probe(state.settings.quote_probe)  # 시세 원문 기록 즉시 반영
            await sync_quote_plan(state, system)  # 구독 종목·원달러 월물 바뀜 → 등록·해제(§9)
        if payload.get("cmd") == "shutdown" and result.get("ok") and on_shutdown:
            # 응답을 먼저 보내고 잠시 뒤 종료 (화면이 결과를 받을 시간)
            asyncio.get_running_loop().call_later(0.2, on_shutdown)
        return web.json_response(result, dumps=_dumps)

    async def get_manual_state(_request: web.Request) -> web.Response:
        # 수동 주문창 전용 폴링(호가·미체결·포지션·잔고) — /state를 무겁게 안 하려 분리.
        return web.json_response(manual_snapshot(system), dumps=_dumps)

    async def get_monitor(request: web.Request) -> web.Response:
        # 시세 모니터 전용 — est 입력(수량·기준%)을 쿼리로 받아 괴리보드 est까지 계산.
        try:
            qty = int(request.query.get("qty", "1"))
            en = float(request.query.get("en", "0")) / 100.0
            ex = float(request.query.get("ex", "0")) / 100.0
        except ValueError:
            qty, en, ex = 1, 0.0, 0.0
        return web.json_response(monitor_snapshot(system, qty, en, ex), dumps=_dumps)

    async def get_hl_trades(request: web.Request) -> web.Response:
        # HL 체결 창(hl_trades) — 코어가 HL WS trades로 받아 종목별 30건 보관(LiveSystem.hl_trades).
        # 종목 없이 부르면 전 종목(trades 채널과 같은 모양 — 창의 HTTP 폴백용), 종목을 주면 그
        # 종목 행만. 시스템 없음/종목 오류면 빈 목록.
        from .bootstrap import hl_trade_rows

        raw = str(request.query.get("underlying", ""))
        if not raw:
            return web.json_response(hl_trades_snapshot(system), dumps=_dumps)
        rows: list[dict[str, Any]] = []
        try:
            u = Underlying(raw)
        except ValueError:
            u = None
        if system is not None and u is not None:
            rows = hl_trade_rows(system.hl_trades.get(u, ()))
        return web.json_response({"underlying": u.value if u else None, "rows": rows},
                                 dumps=_dumps)

    app = web.Application()
    async def get_history(request: web.Request) -> web.Response:
        # 주문리스트 [이전 N건](사용자 2026-09-29): 스냅샷엔 최신 SNAPSHOT_PAGE건만 실리고, 그 이전
        # 행은 여기로. kind=fills|cancels|rejects, before=<seq>(그보다 오래된 것), limit(기본 PAGE).
        kind = str(request.query.get("kind", ""))
        if system is None or kind not in ("fills", "cancels", "rejects"):
            return web.json_response({"kind": kind, "rows": []}, dumps=_dumps)
        try:
            before = int(request.query.get("before", "0") or 0)
            limit = int(request.query.get("limit", str(SNAPSHOT_PAGE)) or SNAPSHOT_PAGE)
        except ValueError:
            return web.json_response({"kind": kind, "rows": [], "error": "before/limit 정수"},
                                     dumps=_dumps)
        rows = history_rows(list(getattr(system, kind, [])), before or None, limit)
        return web.json_response({"kind": kind, "rows": rows}, dumps=_dumps)

    app.router.add_get("/state", get_state)
    app.router.add_get("/history", get_history)
    app.router.add_get("/manual_state", get_manual_state)
    if hub is not None:  # 실시간 채널(DESIGN §12.1) — 메인창이 붙는 WebSocket
        app.router.add_get("/ws", hub.handle)
    app.router.add_get("/monitor", get_monitor)
    app.router.add_get("/hl_trades", get_hl_trades)
    app.router.add_post("/command", post_command)
    return app


# 자정 롤오버 파일 핸들러 — kp_arb.logs로 옮김(자동M 종목별 로그와 공용). 이름은 그대로 둔다.
_DailyFileHandler = DailyFileHandler


def _setup_logging() -> logging.Logger:
    """콘솔 + logs/core_날짜.log 파일 로그 (7-3a — 판정·발주 추적용). 자정 롤오버(Phase 8)."""
    import sys

    from .logs import QueuedHandler, has_file_handler

    # 파일 핸들러는 전부 큐 뒤에 둔다(logs.QueuedHandler) — 파일 쓰기가 이벤트 루프를 잡지 않게.
    # 포맷터는 큐가 아니라 파일 핸들러에 단다(큐 핸들러의 포맷터는 무시됨).
    log_dir = _base_dir() / "logs"
    core_fmt = "%(asctime)s %(levelname)s %(name)s %(message)s"
    try:
        log_dir.mkdir(exist_ok=True)
        core_file = _DailyFileHandler(log_dir)
        core_file.setFormatter(logging.Formatter(core_fmt))
        file_handler: logging.Handler = QueuedHandler(core_file)
    except OSError:
        file_handler = logging.NullHandler()
    handlers: list[logging.Handler] = [file_handler]
    # 콘솔 없이(pythonw·CREATE_NO_WINDOW) 돌면 sys.stderr가 None이라 StreamHandler가
    # 터진다 — 콘솔이 있을 때만 콘솔 출력, 없으면 파일 로그만.
    if sys.stderr is not None:
        handlers.insert(0, logging.StreamHandler())
    logging.basicConfig(level=logging.INFO, format=core_fmt, handlers=handlers)
    # 거래소별 주문 로그 — HL/LS 각각 별도 파일(hl_order_날짜.log / ls_order_날짜.log),
    # 자정 롤오버. root로 전파 안 함(propagate=False) → core.log·콘솔과 분리(중복 없음).
    for name, prefix in (("kp_arb.order.hl", "hl_order"), ("kp_arb.order.ls", "ls_order")):
        olg = logging.getLogger(name)
        olg.setLevel(logging.INFO)
        olg.propagate = False
        if not has_file_handler(olg, _DailyFileHandler):
            try:
                oh = _DailyFileHandler(log_dir, prefix=prefix)
                # 시각 필수 — 발주요청→응답→체결 순서·간격 추적(없으면 순서 재구성 불가).
                oh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
                olg.addHandler(QueuedHandler(oh))
            except OSError:
                pass
    # WS 주문 원본 로그 — 거래소별(ws_hl/ws_ls), 수신 시각 필요 → 타임스탬프 포매터.
    for name, prefix in (("kp_arb.wsraw.hl", "ws_hl"), ("kp_arb.wsraw.ls", "ws_ls")):
        wlg = logging.getLogger(name)
        wlg.setLevel(logging.INFO)
        wlg.propagate = False
        if not has_file_handler(wlg, _DailyFileHandler):
            try:
                wh = _DailyFileHandler(log_dir, prefix=prefix)
                wh.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
                wlg.addHandler(QueuedHandler(wh))
            except OSError:
                pass
    return logging.getLogger("kp_arb.core")


async def _serve() -> None:
    import aiohttp

    log = _setup_logging()
    from . import since_start

    # 시동 계측(2026-09-14): 프로세스 시작(패키지 첫 임포트) 기준 — exe 기동·임포트에 쓴 시간.
    log.info("코어 프로세스 시작 — 임포트·로그 준비까지 %.1fs", since_start())
    try:
        from dotenv import load_dotenv

        # exe 옆(_base_dir)의 .env를 명시적으로 읽는다 — 배포판은 cwd가 exe 폴더가
        # 아닐 수 있어 인자 없는 load_dotenv()로는 못 찾을 수 있다. 파일 없으면 조용히 무시.
        load_dotenv(_base_dir() / ".env")
    except ImportError:
        pass
    state = load_state(STATE_PATH)  # 마지막 입력값 복원 (실행 상태는 항상 꺼짐)
    stop = asyncio.Event()
    async with aiohttp.ClientSession() as http:
        # LS/HL 접속 — 실패해도 API는 계속(화면 조작·입력 가능, 시세만 없음)
        system = None
        engine = None
        fx_service = None
        autom_engine = None
        autom_engine_stock = None
        nxt_open_engine = None
        auction_engine = None
        balance_watcher: BalanceWatcher | None = None
        tasks: list[asyncio.Task[None]] = []
        boot_errors: list[str] = []  # 코어 조립 실패 사유 → /state load_errors → 메인창 팝업
        try:
            from .bootstrap import bootstrap_live
            from .core_engine import RehearsalEngine
            from .fx_service import FxReportService

            system = await bootstrap_live(http)
            await system.start()
            # 저장된 HL 호가단위 복원 — 틱은 첫 HL 가격이 온 뒤 2초 루프(sync_hl_merge)가 가격대에
            # 맞는 인자로 구독을 맞춘다. 옛 형식([nSigFigs, mantissa])은 우선 그대로 걸고(WS 접속 전
            # 이라 희망 구독 상태만) 가격이 오면 틱으로 바꾼다.
            for key, pair in state.hl_merge_legacy.items():
                system.set_hl_aggregation(Underlying(key), pair[0], pair[1])
            if state.hl_merge or state.hl_merge_legacy:
                log.info("HL 호가단위 복원: 틱 %s, 옛 형식 %s",
                         {k: fmt_tick(v) for k, v in state.hl_merge.items()},
                         state.hl_merge_legacy)
            engine = RehearsalEngine(state, system)
            # FX 노출 보고 자동 송신 — .env KP_FX_AUTO_SEND=0이면 일시정지로 시작(테스트 기간)
            fx_auto = os.environ.get("KP_FX_AUTO_SEND", "1").strip().lower()
            fx_service = FxReportService(
                system, auto_send=fx_auto not in ("0", "false", "off", "no"))
            from functools import partial

            from . import alert as _tg  # 텔레그램 알림(미설정이면 조용히 무시)

            # 세트 중지 알림 — 지금 텔레그램으로 받는 유일한 종류(alert.MUTED_CATEGORIES 참고)
            halt_alert = partial(_tg.notify, category="halt")
            from .auto_m_engine import AutoMEngine as _AutoMEngine

            autom_engine = _AutoMEngine(  # 자동M 실행(정방향) — 실행은 화면 버튼
                state, system, log_dir=_base_dir() / "logs",
                save=lambda: save_state(STATE_PATH, state),  # 체결마다 RT·체결차 저장
                alert=halt_alert)  # 세트 중지 → 텔레그램(2026-09-21)
            autom_engine_stock = _AutoMEngine(  # 주식 체결쏴(exec §7C) — 같은 골격, 상품만 다름
                state, system, log_dir=_base_dir() / "logs",
                save=lambda: save_state(STATE_PATH, state), product="stock",
                alert=halt_alert)
            # 오전 NXT 개장 매매(DESIGN-nxt-open.md) — 이벤트 주도라 별도 태스크 없음
            from .nxt_open_engine import NxtOpenEngine as _NxtOpenEngine

            nxt_open_engine = _NxtOpenEngine(
                state.nxt_open, system, save=lambda: save_state(STATE_PATH, state))
            # 동시호가 주문(DESIGN-auction-order.md) — 20ms 틱 타이머 태스크
            from .auction_order_engine import AuctionOrderEngine as _AuctionEngine

            auction_engine = _AuctionEngine(
                state.auction, system, save=lambda: save_state(STATE_PATH, state),
                # 행 스프레드에 더할 월물 배당율(DESIGN-auction-order §2, 2026-11-13)
                dividend_of=lambda u, month: dividend_rate(state.settings.dividend, u.value, month))
            tasks.append(asyncio.create_task(auction_engine.run()))
            tasks.append(asyncio.create_task(engine.run()))
            tasks.append(asyncio.create_task(fx_service.run()))
            tasks.append(asyncio.create_task(autom_engine.run()))
            tasks.append(asyncio.create_task(autom_engine_stock.run()))
            # 쌍 대조 로그(결정 83, 2026-10-16): 국내 포지션 ↔ HL 포지션 ↔ 세트 장부를 1분마다 재고
            # 바뀌면(또는 10분마다) 코어 로그에 — 잔고 쌍이 어긋난 시각·세트를 로그로 짚기 위해
            from .pair_check import pair_check_loop

            tasks.append(asyncio.create_task(pair_check_loop(
                system.order_book.positions, lambda: state.autom.books)))
            # 토탈잔고 감시(DESIGN-balance-watch, 사용자 2026-11-11): 1초마다 장부로 재고 배수
            # 선을 넘으면 텔레그램(종류 balance). 종목 = config symbols(= 주식선물 코드가 있는
            # 종목 전부).
            balance_watcher = BalanceWatcher()
            tasks.append(asyncio.create_task(balance_watch_loop(
                system.order_book.positions, list(system.futures_symbols),
                lambda: (state.settings.balance_watch.enabled,
                         float(state.settings.balance_watch.step)),
                balance_watcher, partial(_tg.notify, category="balance"))))
            # 텔레그램 수신(2026-09-21, 수신만) — 봇에 온 글을 로그에 남기고 "수신: …" 답장.
            # 명령 실행은 아직 없다. 토큰·chat_id 미설정이면 바로 끝난다.
            from .telegram_rx import TelegramReceiver, log_and_ack

            tasks.append(asyncio.create_task(TelegramReceiver(log_and_ack).run()))
            log.info("LiveSystem 결합 완료 — 리허설 판정 + FX 보고 시작 (발주 없음)")
        except Exception as exc:  # noqa: BLE001 - 키 없음/네트워크 등
            log.exception("LiveSystem 시동 실패 — API만 운영 (시세 없음)")
            # 코어는 떠 있지만 거래 기능이 없다 — 메인창 팝업으로 알린다(사용자 확정 2026-09-03).
            boot_errors.append(f"시동(코어 조립 실패: {type(exc).__name__}: {exc})"[:200])

        # access_log=None: 화면 폴링(GET /state 1초)이 로그를 도배하지 않게
        hub = WsHub(system)  # 실시간 채널 — system이 없어도 접속은 받는다(연결 표시용)
        tasks.append(asyncio.create_task(hub.run()))
        runner = web.AppRunner(make_app(
            state, on_shutdown=stop.set,
            save=lambda: save_state(STATE_PATH, state),
            system=system, engine=engine, fx_service=fx_service,
            boot_errors=boot_errors, hub=hub, autom=autom_engine,
            autom_stock=autom_engine_stock,
            nxt_open=nxt_open_engine, auction=auction_engine, balance=balance_watcher),
            access_log=None)
        await runner.setup()
        if system is not None:  # LS 구독 계획(§9) — 저장된 설정(종목 체크·월물)대로 등록
            await sync_quote_plan(state, system)
            tasks.append(asyncio.create_task(quote_plan_loop(state, system)))
            tasks.append(asyncio.create_task(  # LS 시세 지연 1분 리포트(DESIGN-quote-lag §6)
                quote_lag_loop(system, _base_dir() / "logs")))
        tasks.append(asyncio.create_task(loop_lag_loop()))  # 루프 지연 계측(검토 12-02 §4-3)
        if system is not None:  # 닫힌 주문 주기 정리(검토 2026-11-03 §5B)
            tasks.append(asyncio.create_task(closed_order_prune_loop(
                system, (autom_engine, autom_engine_stock))))
        site = web.TCPSite(runner, HOST, DEFAULT_PORT)
        await site.start()
        log.info("코어 시동: http://%s:%s (안전종료는 메인 화면에서)", HOST, DEFAULT_PORT)
        # 3겹(2026-09-29): 메인이 사라지면 코어 스스로 안전종료, 10초 안에 안 끝나면 os._exit.
        # 별도 스레드라 코어 본체(이벤트 루프·COM 스레드)가 막혀도 강제 종료까지는 간다.
        from .parent_watch import start_parent_watch

        _loop = asyncio.get_running_loop()

        def _request_stop() -> None:
            _loop.call_soon_threadsafe(stop.set)

        start_parent_watch(_request_stop)
        await stop.wait()
        if autom_engine is not None:
            # 안전종료 1단계 — 자동M 전 종목 정지 + 미체결 선주문 취소가 **끝날 때까지**(최대 3초)
            # 기다린다. 0.3초만 기다리던 때 취소가 한도에 걸려 선주문이 LS에 남았다(실측 09-08).
            await autom_engine.shutdown()
        if autom_engine_stock is not None:
            await autom_engine_stock.shutdown()
        if auction_engine is not None:  # 동시호가 예약·예약실행 끔(메인 종료 = 모든 자동주문 끔)
            await auction_engine.shutdown()
        if system is not None:
            await system.stop()  # WS(_guarded_ws)·시동 태스크 명시 취소 — 종료 중 재접속 방지
        for task in tasks:
            task.cancel()
        await runner.cleanup()
        log.info("코어 안전종료 완료")  # 미체결 전량 취소는 7-3b에서 이 앞에
        from .logs import stop_queued_logging

        stop_queued_logging()  # 큐에 남은 로그를 파일에 다 쓰고 종료(atexit도 있으나 명시)


def main() -> None:
    """코어 단독 시동. 종료는 메인 화면의 안전종료(또는 Ctrl+C)."""
    try:
        asyncio.run(_serve())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
