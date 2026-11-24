"""부트스트랩 — 시스템 시동 절차 (DESIGN.md §5.9 운영 모델).

시동 순서:
1) 계좌·비밀 로드(keyring/env) → 계좌별 게이트웨이 생성
2) t8401 마스터로 **선물 최근월물 코드 자동 조회**(만기 롤오버 대응)
3) **최초 REST 스냅샷 1회**: 잔고(주식/선물)·포지션·미체결 → OrderBook 초기화
3-2) **구독 전 현재가 초기값**(주식·주식선물·원달러선물·현물환율) — 실시간이 안 와도 빈칸 방지
4) WS 결선: 시세(H1_/JIF)+체결통보(SC*/O01·C01·H01) → OrderBook·SessionService
   — 이후는 실시간 이벤트가 기본(체결 대기 폴링 없음)
같은 스냅샷(`refresh_snapshot`)은 온디맨드(추후 UI 조회 버튼)로 재호출 가능.

계좌 통보는 접속 토큰의 계좌 것만 오므로 **계좌별 WS 2개**(주식/선물옵션)를 쓴다(실측).
HL 게이트웨이는 슬롯만 예비(라이브 결선 시 추가).

수동 실행(모의 시동 확인): ``python -m kp_arb.bootstrap [초]``
"""
from __future__ import annotations

import asyncio
import os
import re
from collections import deque
from collections.abc import Callable, Coroutine, Iterable, Mapping, Sequence
from datetime import date, datetime, time
from typing import Any

from . import order_log
from .config import CarryRates, FeeRates, LSAccounts
from .disparity import (
    PairBoard,
    bbo_clip,
    disp,
    est_price,
    est_side_disp,
    maker_price_for_spread,
    net_entry,
    net_exit,
    pair_spread,
)
from .domain.enums import Account, Instrument, Side, Underlying, Venue
from .domain.models import InstrumentInfo, OrderIntent, Position, PriceLimits, Quote
from .engine import ArbEngine
from .etf_theory import EtfTheoryInputs, theory_after, theory_regular
from .fx_auction import FxAuctionController, FxAuctionSettings, HedgeAction
from .gateways.base import HLGateway, PlaceResult
from .gateways.hl import Mark
from .gateways.hl_ws import HLWebSocketClient, OrderUpdate
from .gateways.hl_ws_post import HLWsPostClient
from .gateways.ls import LSApiGateway, OrderGoneError
from .gateways.ls_tr import RestError
from .gateways.ls_ws import (
    ExpectedPrice,
    Fill,
    LSWebSocketClient,
    OrderEvent,
    TradeTick,
)
from .limits import (
    DailyFilled,
    DailyLimitExceeded,
    RiskLimitExceeded,
    price_limit_error,
    qty_limit_error,
    would_exceed_daily_limit,
)
from .market_hours import MarketCalendar
from .order_book import OrderBook, OrderKey, TrackedOrder
from .quote_plan import FX_EXPECTED_TR, FX_NIGHT_TRADE_TR, FX_TRADE_TR, QuotePlanInput, plan
from .risk import RiskManager, RiskState
from .routing import account_for
from .session import reference_instrument
from .session_service import FUTURES_MARKET, STOCK_MARKET, SessionService
from .strategy.base import Strategy
from .strategy_core import MANUAL_ORDER_SOURCE, HlPriorityFee, priority_p, priority_window_for
from .theory import (
    carry_theory,
    days_to_expiry,
    fx_theory_base_and_carry,
    in_time_window,
    is_rolled,
    parse_hhmm,
    pick_fx_futures,
    quote_price,
    select_usd_futures_months,
)
from .ticks import ceil_to_tick, floor_to_tick, maker_cap, tick_for
from .ws_status import WsStatus

# 차근월물 선택 제한(결정 75) 임시 해제 스위치 — 사용자 2026-11-13 배당율 시험 때 True로 풀었다가
# 같은 날 원복. 평소엔 False(시험이 필요할 때만 켜고, 켠 채 커밋·빌드하지 않는다).
NEXT_MONTH_OPEN_TEMP = False
# 원달러선물 채널로 가는 계획 TR(야간 DC0 포함 — 2026-11-04 복원)
FX_PLAN_TRS = frozenset({FX_TRADE_TR, FX_NIGHT_TRADE_TR, FX_EXPECTED_TR})

# HL 발주가 통신 오류로 끝난 뒤 cloid를 기억해 두는 유예(초) — 살아 있는 주문의 늦은 통보를 받아
# 주고, 끝에 orderStatus(cloid)로 한 번 더 확인한다(DESIGN §HL cloid ③, 검토 2026-09-11 §A).
HL_PENDING_GRACE_S = 30.0
SNAPSHOT_RETRY_DELAY_S = 1.0  # 재동기 왕복 중 체결이 끼면 한 번 더 조회하기까지(검토 10번)

_STOCK_CODE = re.compile(r"^A?\d{6}$")
_STOCK_ISIN = re.compile(r"^KR7\d{9}$")        # 주식 통보(SC1) Isuno는 ISIN
_FUTURE_CODE = re.compile(r"^A?[1-4][0-9A-Z]{6,7}$")  # 파생 코드(1 선물·2/3 옵션·4 스프레드)
# 파생 통보(C01) shcode/expcode는 ISIN "KR4" + 종목코드 8자 + 검사숫자(실측 2026-10-19 KR4A506B0002)
_FUTURE_ISIN = re.compile(r"^KR4([A-Z0-9]{8})\d$")


def code_kind(code: str) -> tuple[str | None, str]:
    """LS 종목코드의 종류 — ("stock"|"future"|None, 조회용 코드). 주식은 6자리("A" 접두 무관)
    또는 ISIN(KR7+종목코드+3), 파생은 1~4로 시작하는 7~8자. 모르면 (None, 원문).
    검토 2026-10-13 G3: 선물 주문에 주식 통보가 붙는 바로 그 경우(상품이 다름)를 종류로 먼저
    가른다."""
    c = code.strip()
    if _STOCK_ISIN.match(c):
        return "stock", c[3:9]
    fut_isin = _FUTURE_ISIN.match(c)
    if fut_isin:  # 선물 체결 통보의 ISIN — 전엔 모르는 코드라 종목 대조 없이 반영됐다(10-19 실측)
        return "future", fut_isin.group(1)
    if _STOCK_CODE.match(c):
        return "stock", c.lstrip("A")
    if _FUTURE_CODE.match(c):
        return "future", c
    return None, c


def select_near_month(
    rows: list[dict[str, object]],
) -> dict[Underlying, tuple[str, int]]:
    """t8401 마스터 행에서 underlying별 **최근월물** (shcode, 만기 YYYYMM). 순수 로직.

    행: {hname: "삼성전자   F 202607", shcode: "A1167000", basecode: "A005930"}.
    스프레드(" SP ") 제외, hname 끝의 YYYYMM 최소(=최근월물) 선택.
    만기는 캐리 이론가 잔존일 계산에 쓴다(DESIGN §6.1).
    """
    base_to_underlying = {f"A{u.krx_code}": u for u in Underlying}
    best: dict[Underlying, tuple[str, str]] = {}  # underlying -> (yyyymm, shcode)
    for row in rows:
        underlying = base_to_underlying.get(str(row.get("basecode", "")))
        hname = str(row.get("hname", ""))
        parts = hname.split()
        if underlying is None or len(parts) < 3 or parts[-2] != "F":
            continue  # 대상 아님 또는 스프레드(SP)
        yyyymm = parts[-1]
        if not (len(yyyymm) == 6 and yyyymm.isdigit()):
            continue
        shcode = str(row.get("shcode", ""))
        if underlying not in best or yyyymm < best[underlying][0]:
            best[underlying] = (yyyymm, shcode)
    return {u: (shcode, int(ym)) for u, (ym, shcode) in best.items()}


def select_near_month_futures(rows: list[dict[str, object]]) -> dict[Underlying, str]:
    """underlying별 최근월물 주식선물 **코드만** (기존 호환)."""
    return {u: shcode for u, (shcode, _) in select_near_month(rows).items()}


def select_months(
    rows: list[dict[str, object]], close_time: time | None, count: int = 2,
    now: datetime | None = None,
) -> dict[Underlying, list[tuple[str, int]]]:
    """t8401 마스터 행에서 underlying별 **근·차근 월물**(만기 오름차순 count개) — [(코드, YYYYMM)].

    §5.11(2026-09-03): 롤 지난 월물(최종거래일 거래종료 이후)은 제외한다 — 기존 select_near_month는
    이 필터가 없어 만기일 저녁 재시동 시 만기월물을 "근"으로 잡았다. 원달러선물
    select_usd_futures_months와 같은 모양. 순수 로직(now 주입). close_time = 주식선물 그날 마감
    (config market_hours, DESIGN-market-hours §3) — 코드 기본값 없음.
    """
    moment = now if now is not None else datetime.now()
    base_to_underlying = {f"A{u.krx_code}": u for u in Underlying}
    found: dict[Underlying, dict[int, str]] = {}
    for row in rows:
        underlying = base_to_underlying.get(str(row.get("basecode", "")))
        parts = str(row.get("hname", "")).split()
        if underlying is None or len(parts) < 3 or parts[-2] != "F":
            continue  # 대상 아님 또는 스프레드(SP)
        yyyymm = parts[-1]
        if not (len(yyyymm) == 6 and yyyymm.isdigit()):
            continue
        ym = int(yyyymm)
        if is_rolled(ym, "EQ", moment, close_time):
            continue  # 만기 지난 월물
        found.setdefault(underlying, {}).setdefault(ym, str(row.get("shcode", "")))
    return {u: [(code, ym) for ym, code in sorted(months.items())][:count]
            for u, months in found.items()}


# 환율 계산 시작 시각(exec 결정 47, 2026-09-28)은 config `fx_calc_start`(필수 항목) —
# LiveSystem.calendar.fx_calc_start(DESIGN-market-hours §3, 옛 FX_CALC_START 상수 2026-11-10 이동).
# 하나은행 고시환율(네이버 경유)은 시동 뒤 LS CUR를 받기 전까지만 현물환으로 쓴다(결정 70 —
# 사용자 2026-10-16 정정: "LS CUR가 들어오면 9시 이전이라도 LS". 옛 09:00 경계 FX_HANA_UNTIL은
# 오독이라 폐지)
FX_HANA_POLL_S = 10.0  # 하나고시가 현물환 출처인 동안의 조회 간격(사용자 2026-10-14: 10초)


def roll_daily_logs(state: dict[str, str], today: str, *logs: deque[dict[str, Any]]) -> bool:
    """체결·취소내역은 시동 이후 **당일치만** 보관(사용자 확정 2026-09-16) — 날짜(today,
    YYYY-MM-DD)가 보관분의 날짜와 다르면 전부 비우고 True. 같은 날이면 False. 순수 로직."""
    if state.get("day") == today:
        return False
    state["day"] = today
    for lg in logs:
        lg.clear()
    return True
HL_TRADES_KEEP = 30  # HL 체결 창에 보여 줄 최근 공개 체결 건수(사용자 2026-09-15: 30줄)


def hl_trade_row(tick: TradeTick) -> dict[str, Any]:
    """HL 공개 체결 1건 → 체결 창 행(체결시각·매도/매수·체결가·체결수량). 시각은 HL epoch ms를
    로컬 시각 HH:MM:SS.mmm 으로. (순수 함수)"""
    stamp = datetime.fromtimestamp(tick.ts / 1000.0) if tick.ts else None
    return {
        "time": stamp.strftime("%H:%M:%S.%f")[:-3] if stamp else "-",
        "ts": tick.ts,
        "side": tick.side or "",         # "buy" | "sell" | ""
        "price": tick.price,
        "qty": tick.qty or 0.0,
    }


def hl_trade_rows(trades: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """보관 순서(오래된 것부터) → 화면 순서(최신이 위). (순수 함수)"""
    return list(reversed(list(trades)))


class LagMeter:
    """수신 지연 집계 — 거래소 체결 시각(HL epoch ms) 대비 코어 수신 시각. 창(window_s)마다
    건수·평균·최대를 돌려주고 비운다. HL 체결 창이 홈페이지보다 늦어 보인 원인이 코어 수신
    자체의 지연인지 그 뒤(채널·화면)인지 가르기 위한 계측(사용자 2026-09-15). 순수 로직."""

    def __init__(self, window_s: float = 10.0) -> None:
        self.window_s = window_s
        self._start: float | None = None
        self.count = 0
        self.total_ms = 0.0
        self.max_ms = 0.0

    def add(self, lag_ms: float, now: float) -> tuple[int, float, float] | None:
        """지연 1건 반영. 창이 찼으면 (건수, 평균 ms, 최대 ms)를 돌려주고 새 창을 연다."""
        if self._start is None:
            self._start = now
        self.count += 1
        self.total_ms += lag_ms
        self.max_ms = max(self.max_ms, lag_ms)
        if now - self._start < self.window_s:
            return None
        out = (self.count, self.total_ms / self.count, self.max_ms)
        self._start, self.count, self.total_ms, self.max_ms = now, 0, 0.0, 0.0
        return out


def tod_seconds(now: float) -> float:
    """epoch 초 → 그 PC 지역시각의 자정 기준 초(소수 포함)."""
    import time as _t

    lt = _t.localtime(now)
    return lt.tm_hour * 3600 + lt.tm_min * 60 + lt.tm_sec + (now - int(now))


def ls_quote_lag_ms(hotime: float, now_tod_s: float) -> float | None:
    """LS 호가 수신 지연(ms) — 거래소 호가시각 hotime(HHMMSS, 초 단위) 대비 수신 시각(자정 기준
    초). hotime이 없거나(0) HHMMSS 범위 밖이면 None. 초 단위라 ±1초는 시계 오차 범위.
    DESIGN-ls-xing §9 시세 지연 진단(사용자 2026-10-27). 순수."""
    if hotime <= 0 or hotime >= 240000:
        return None
    h = int(hotime)
    sec = (h // 10000) * 3600 + (h // 100 % 100) * 60 + h % 100
    if sec >= 86400:
        return None
    return (now_tod_s - sec) * 1000.0


def _bump_row_seq(obj: Any) -> int:
    """체결·취소·거부 행 일련번호(전체 공용, 최신일수록 큼) — obj의 `_row_seq`를 1 올려 돌려준다.
    테스트가 SimpleNamespace를 self로 쓰는 경로도 있어 속성이 없으면 0에서 시작."""
    seq = int(getattr(obj, "_row_seq", 0)) + 1
    obj._row_seq = seq
    return seq


def snapshot_failure_note(stage: str) -> str:
    """계좌 스냅샷(잔고→포지션→미체결 순차 조회)이 ``stage``에서 실패했을 때 장부에 무엇이
    남고 무엇이 안 바뀌는지 한 줄로. 로그 문구용 순수 함수 — "이 계좌 없이 계속"처럼
    계좌 전체를 뺀 듯 읽히지 않게, 실패 단계 앞까지는 받았음을 명시한다."""
    if stage == "잔고":
        return "잔고 0으로 표시, 포지션·미체결은 이전 장부 유지"
    if stage == "포지션":
        return "잔고는 갱신, 포지션·미체결은 이전 장부 유지"
    return "잔고·포지션은 갱신, 미체결은 이전 장부 유지(유령 정리 안 함)"


def startup_symbol_error(
    expected: Iterable[Underlying],
    futures_symbols: Mapping[Underlying, str],
    fx_months: Sequence[tuple[str, int]],
    next_futures_symbols: Mapping[Underlying, str],
) -> str | None:
    """시동 '종목' 로드 판정 — 취급 종목마다 주식선물 **근·차근 월물이 모두** 있고, 원달러선물
    월물도 있어야 한다(없으면 선물 시세·FX 대응주문이 조용히 안 나감). 차근 누락도 실패
    (사용자 정정 2026-09-03, §5.11). 실패 작업명 또는 None. 순수 로직."""
    problems: list[str] = []
    missing = [u for u in expected if u not in futures_symbols]
    if missing:
        problems.append("주식선물 근월물 없음: " + ", ".join(u.value for u in missing))
    missing_next = [u for u in expected if u not in next_futures_symbols]
    if missing_next:
        problems.append("주식선물 차근월물 없음: " + ", ".join(u.value for u in missing_next))
    if not fx_months:
        problems.append("원달러선물 월물 없음")
    if not problems:
        return None
    return "종목(" + "; ".join(problems) + ")"


class HLAmendForbidden(RuntimeError):
    """HL 정정 금지 — 취소 후 신규로 대체한다.

    HL의 원자적 modify는 크로싱 시 원주문을 잃을 수 있어(취소는 되고 신규는 거부),
    어떤 경우에도 HL 주문은 정정하지 않는다(수동·peg·전략 전부). amend_price가 유일한
    정정 라우팅 지점이라 여기서 HL을 하드 거부하면 어느 경로로 와도 막힌다.
    """


class LiveSystem:
    """조립된 부품(게이트웨이·WS·OrderBook·세션)의 시동/결선/온디맨드 조회."""

    def __init__(
        self,
        *,
        gateway: LSApiGateway,
        order_book: OrderBook,
        session: SessionService,
        stock_ws: LSWebSocketClient,
        deriv_ws: LSWebSocketClient | None = None,
        hl_gateway: HLGateway | None = None,
        hl_ws: HLWebSocketClient | None = None,
        hl_ws_post: HLWsPostClient | None = None,
        futures_symbols: dict[Underlying, str] | None = None,
        etf_symbols: dict[Underlying, str] | None = None,
        futures_expiry: dict[tuple[Underlying, Instrument], int] | None = None,
        next_futures_symbols: dict[Underlying, str] | None = None,
        fx_futures: tuple[str, int] | None = None,
        fx_months: list[tuple[str, int]] | None = None,
        carry_rates: CarryRates | None = None,
        fees: FeeRates | None = None,
        fx_fut_window: tuple[str, str] = ("08:45:00", "15:45:00"),
        board_ref_qty: int = 1,
        calendar: MarketCalendar | None = None,
    ) -> None:
        self._gw = gateway
        # 시장 시간표(config market_hours/special_days, DESIGN-market-hours) — 옛 하드코딩 대신.
        # 안 주면 config.yaml에서 읽는다(코드 안에 기본 시각 없음 — 사용자 2026-11-10).
        self.calendar = calendar if calendar is not None else MarketCalendar.load()
        # 취급 종목코드 (공개 — UI/도구가 상품 가용성 판단에 사용. 예: 현대차 ETF 없음)
        self.futures_symbols = dict(futures_symbols or {})            # 주식선물 근월물 코드
        self.next_futures_symbols = dict(next_futures_symbols or {})  # 차근월물 코드(§5.11)
        self.etf_symbols = dict(etf_symbols or {})
        # 만기 YYYYMM (캐리 잔존일용) — (종목, 근|차근)별
        self.futures_expiry: dict[tuple[Underlying, Instrument], int] = dict(futures_expiry or {})
        # 원달러선물 (shcode, 만기YYYYMM) — 최근월물(환율이론가 기준, bootstrap_live 조회).
        self._fx_futures = fx_futures
        # 구독할 원달러선물 월물 전체(근·차근, §9.1) — 없으면 최근월물 하나로 폴백.
        self._fx_months = list(fx_months) if fx_months else (
            [fx_futures] if fx_futures is not None else [])
        if self._fx_futures is None and self._fx_months:
            self._fx_futures = self._fx_months[0]
        self.fx_futures_price: dict[str, float] = {}  # 월물코드 → 최근 현재가(근·차근)
        self.fx_futures_expected: dict[str, float] = {}  # 월물코드 → 예상체결가(YF9, 동시호가)
        self.quote_plan: list[tuple[str, str]] = []  # 마지막으로 적용한 LS 구독 계획(§9)
        # 월물코드 → (매수1호가, 매도1호가) — 자동M 환진입가(§9a: 진입 −환은 매수1호가)
        self.fx_futures_quote: dict[str, tuple[float, float]] = {}
        # 캐리 이론가 연이자율·왕복 수수료 — config.yaml 조정 대상
        self._carry = carry_rates if carry_rates is not None else CarryRates()
        self._fees = fees if fees is not None else FeeRates()
        self._board_ref_qty = board_ref_qty  # CSV 분포 기록 기준 수량(화면 없을 때 est용)
        # 환율이론가(원달러선물 현물환산, DESIGN §6.1) — WS(FC9/DC0) 실시간 + 예비 조회 갱신.
        self.usdkrw_theory: float | None = None
        self.usdkrw_futures: float | None = None  # 원달러선물 현재가 원값(표시용)
        # 외환현물 — 지금 쓰는 값(usdkrw_spot)과 출처(usdkrw_spot_src "LS"|"하나고시"). LS CUR 최종
        # 체결가는 유효기간 없이 현재가(exec 결정 47). 하나고시(네이버 경유 하나은행 고시 매매
        # 기준율)는 시동 직후 LS CUR를 받기 전에만 쓴다(사용자 2026-10-14 결정 70, 10-16 정정: CUR가
        # 오면 09:00 전이라도 LS — 09-28 폐지했다가 복원).
        # 두 원천은 따로 들고(_spot_ls·_spot_hana) _resolve_spot이 수신 여부로 고른다
        self.usdkrw_spot: float | None = None
        self._fx_spot_ts = 0.0  # 마지막 LS 현물환율(CUR) 수신 시각(로그·진단용)
        self.usdkrw_spot_src: str | None = None
        self._spot_ls: float | None = None    # LS CUR 최종 체결가(시동 뒤 받은 것)
        self._spot_hana: float | None = None  # 하나고시 마지막 조회값
        # LS가 한 번 출처가 되면 그 뒤론 하나고시를 안 쓰고 조회도 안 한다
        self._spot_ls_took_over = False
        # 외환선물 우선시간 — 1~2구간(공통설정이 시동 때 덮어씀). 어느 구간이든 안이면 "안".
        # 원소 = (시작 time, 끝 time)
        self._fx_fut_windows: list[tuple[Any, Any]] = [
            (parse_hhmm(fx_fut_window[0]), parse_hhmm(fx_fut_window[1]))]
        self._hl = hl_gateway
        self._hl_ws = hl_ws
        self._hl_ws_post = hl_ws_post  # 주문 전송용 WS(DESIGN-hl-ws-post) — run()은 _start_ws에서
        # HL cloid → 발주 의도(응답 대기 중). 응답보다 먼저 온 orderUpdates의 cloid로 oid를 식별해
        # 즉시 장부에 등록한다(DESIGN §HL cloid ①). 식별 시 (cloid, oid)를 아래 훅에 알린다.
        self._hl_pending: dict[str, OrderIntent] = {}
        self.on_hl_identified: list[Callable[[str, str], None]] = []
        # 발주가 통신 오류로 끝났지만 주문이 들어갔을 수 있는 cloid → (의도, 만료 monotonic).
        # 유예 안에 그 cloid의 통보가 오면 살아 있는 주문으로 등록(§HL cloid ③, 검토 09-11 §A).
        self._hl_failed: dict[str, tuple[OrderIntent, float]] = {}
        self.hl_pending_grace_s = HL_PENDING_GRACE_S  # 테스트에서 줄인다
        self.snapshot_retry_delay_s = SNAPSHOT_RETRY_DELAY_S  # 재동기 왕복 중 체결 → 재조회 간격
        self.order_book = order_book
        self.session = session
        self._stock_ws = stock_ws
        self._deriv_ws = deriv_ws
        # 최신 호가판 보관소 — 주식 10호가·선물 5호가 등 다단계 포함(Quote.bids/asks).
        # 키: (underlying, instrument, market["krx"|"nxt"|"hl"]). 모니터·페깅·전략이 공유.
        self.quotes: dict[tuple[Underlying, Instrument, str], Quote] = {}
        # 최신 체결가 보관소 — 시장별(krx/nxt/hl/uni). ETF 이론가의 기초가(KRX)에도 사용.
        self.trades: dict[tuple[Underlying, Instrument, str], float] = {}
        # HL 마크(+오라클)·펀딩률 최신값 — 수동주문창 잔고표(B). WS로 실시간 갱신.
        self.hl_mark: dict[Underlying, Mark] = {}
        self.hl_funding_rate: dict[Underlying, float] = {}  # 예정(다음) 펀딩률
        self.hl_funding_prev: dict[Underlying, float] = {}  # 직전 확정 펀딩률(REST 조회)
        # HL 공개 체결 최근 30건(종목별, 오래된 것부터) — HL 체결 창(사용자 2026-09-15)
        self.hl_trades: dict[Underlying, deque[dict[str, Any]]] = {}
        # HL 체결 수신 지연 집계 — 10분 창(사용자 2026-09-29: 10초마다 찍히면 로그가 넘침)
        self._hl_lag = LagMeter(window_s=600.0)
        # LS 호가 수신 지연 집계(거래소 호가시각 hotime 대비) — 같은 10분 창(사용자 2026-10-27)
        self._ls_lag = LagMeter(window_s=600.0)
        # 배경 상시 태스크(괴리 CSV 등) — wait()가 기다리는 스트리밍 태스크와 분리, stop()이 취소.
        self._aux_tasks: list[asyncio.Task[None]] = []
        # 안전종료 때 같이 닫을 것(xing COM 세션 등, DESIGN-ls-xing.md) — bootstrap_live가 넣는다
        self.closers: list[Callable[[], None]] = []
        # HL 포지션 상세(마진·누적펀딩·청산가·레버리지) — clearinghouseState에서 refresh 때 채움.
        self.hl_detail: dict[Underlying, dict[str, Any]] = {}
        # 잔고 조회 창 '기준' 행 — 시동 로드 뒤 실조회 1회의 문자열 복사본(DESIGN-balance-query §2).
        # 장부 아님·판정에 안 씀. 실패면 None.
        self.balance_baseline: dict[str, Any] | None = None
        # 종목정보(틱·승수·szDecimals·maxLeverage·만기) — 시동 시 1회 조회·보관 (§5.10).
        self.instruments: dict[tuple[Underlying, Instrument], InstrumentInfo] = {}
        # 시동 초기화(종목→잔고→포지션→주문) 중 실패한 작업명 — 있으면 /state로 알려
        # 메인창이 "…재접속하세요" 팝업 후 종료시킨다. None=전부 정상.
        self.startup_load_error: str | None = None
        # 기초 주식 등락률(%, drate) — ETF 이론가의 핵심 입력 (ETF 이론가.md §2).
        self.stock_change_pct: dict[tuple[Underlying, str], float] = {}
        # 예상체결가(동시호가) — (underlying, instrument)별. 기초 주식의 예상등락률 포함.
        self.expected_prices: dict[tuple[Underlying, Instrument], float] = {}
        self.stock_exp_change_pct: dict[Underlying, float] = {}
        # ETF 이론가 고정 입력(전일NAV·배율·기초 전일종가) — 시동 시 1회 조회.
        self.etf_theory: dict[Underlying, EtfTheoryInputs] = {}
        self.on_quote: list[Callable[[Quote], None]] = []  # 호가(LS 주식/선물/ETF + HL bbo)
        self.on_mark: list[Callable[[Mark], None]] = []    # HL 마크
        self.on_trade: list[Callable[[TradeTick], None]] = []        # 체결(현재가)
        self.on_expected: list[Callable[[ExpectedPrice], None]] = []  # 예상체결가
        # 판정 환율 시세 수신(현물환율 CUR · 원달러선물 체결) — 자동M 판정 계기(exec §4, 사용자
        # 2026-10-01). 원달러선물 호가는 값 계산에만 쓰고 여기로 알리지 않는다.
        self.on_fx: list[Callable[[], None]] = []
        self.on_funding: list[Callable[[Underlying, float], None]] = []  # HL 예정 펀딩률
        self.on_fill: list[Callable[[Fill], None]] = []  # 체결통보 (OrderBook 반영 후 호출)
        # 체결·취소내역(최신 우선, 주문리스트) — 시동 이후 **당일치 전부**(사용자 확정 2026-09-16:
        # 옛 최근 200건·화면 50건 상한으로 09:08 이전 체결이 안 보였음). 날짜가 바뀌면 비운다.
        self.fills: deque[dict[str, Any]] = deque()
        self.cancels: deque[dict[str, Any]] = deque()
        # 취소내역에 이미 넣은 주문 키 (거래소, 계좌, 번호)(통보 중복 방지, 결정 92)
        self._cancel_recorded: set[OrderKey] = set()
        # 거부내역(주문리스트 '거부' 행, 사용자 2026-09-18) — 발주 거부(LS REST·HL)·취소 거부·
        # 응답 없음. 당일치 전부(fills·cancels와 같이 날짜 바뀌면 비움)
        self.rejects: deque[dict[str, Any]] = deque()
        # 체결·취소·거부 행 일련번호(전체 공용) — 화면 '이전 N건' 조회 기준(2026-09-29)
        self._row_seq = 0
        # 종목 VI 상태(vi_gubun, "0" = 해제) — LS 실시간 VI_(exec §8, 체결쏴 주식 정지)
        # 종목 VI 상태 — (종목, 거래소 "krx"|"nxt") → vi_gubun(결정 89, 2026-11-09: VI는 거래소마다)
        self.vi_state: dict[tuple[Underlying, str], str] = {}
        # 가격제한폭(상한가·하한가, exec 결정 91) — 주식 t1102(하루 고정)·주식선물 t8402 초기값 +
        # 실시간 JX0(단계 확대) 갱신. 없으면 엔진이 관문을 건너뛴다
        self.price_limits: dict[tuple[Underlying, Instrument], PriceLimits] = {}
        # 주식 동시호가·VI 직전의 현재가(통합 1호가 가중값) — 호가가 멈춘 동안 이 값을 쓴다(사용자
        # 2026-10-28 "직전 가중값으로"). 동시호가·VI가 아닐 때 통합 호가가 올 때마다 갱신.
        self._stock_last_before_pause: dict[Underlying, float] = {}
        self._daylog_state: dict[str, str] = {}  # roll_daily_logs — 보관분의 날짜
        # 원달러선물 동시호가 대응주문(§9.1, DESIGN-fx-auction) — 감시 컨트롤러 + 발주 로그.
        self.fx_hedges: deque[dict[str, Any]] = deque(maxlen=200)
        self.fx_auction = FxAuctionController(
            resolve_underlying=self._resolve_fut_code, now=self._now_hms,
            targets={Underlying.SAMSUNG, Underlying.SK_HYNIX})
        self._hl_filled = DailyFilled()  # HL 당일 체결액(USDC) — 일일 한도용(DESIGN-settings §1)
        self.hl_daily_limit_usdc = 0.0   # HL 일일 한도(USDC, 0=무제한) — 코어가 설정에서 주입
        # HL 우선수수료(IOC) 시간구간(DESIGN-hl-priority-fee) — 코어가 설정에서 주입, 발주 길에서
        # 적용
        self.hl_priority_fee: HlPriorityFee = HlPriorityFee()
        # 리스크 한도(DESIGN-settings §1a) — 주문가격한도 x(소수)·1회수량한도(HL 수량). 0 = 없음
        self.hl_price_limit_pct = 0.0
        self.hl_max_qty_per_order = 0.0
        # 알람용 이벤트 카운터(메인창이 증가 감지 → 사운드) — DESIGN-settings §2·4.
        self.fill_seq = 0    # 체결마다 +1
        self.error_seq = 0   # 발주 거부·실패마다 +1
        # 체결내역·당일누적·seq는 **실제 체결 적용 시점**(order_book.on_fill_applied)에 1회씩.
        # 통보(on_fill) 시점이면 taker 즉시체결은 통보가 track보다 빨라 누락(실증 2026-08-20).
        order_book.on_fill_applied.append(self._record_fill)
        order_book.on_fill_applied.append(self._accumulate_hl_fill)
        order_book.on_fill_applied.append(lambda _o, _q, _p, _fid: self._bump_fill_seq())
        self._tasks: list[asyncio.Task[None]] = []
        self._bg: set[asyncio.Task[None]] = set()  # 재연결 재동기 등 백그라운드 작업(GC 방지)
        self._hl_refresh_pending = False  # 체결 후 HL 재조회 예약 여부(디바운스 코얼레싱)

    async def balance_query(self) -> dict[str, Any]:
        """잔고 조회 화면(DESIGN-balance-query) — 게이트웨이 실조회를 문자열 표로만. 장부·
        hl_detail·재동기 경로는 건드리지 않는다(보기 전용). 기준 행(시동 복사본)을 같이 싣는다."""
        from .balance_query import query_balance

        return await query_balance(self._gw, self._hl, baseline=self.balance_baseline)

    async def load_balance_baseline(self) -> None:
        """잔고 조회 '기준' 행(DESIGN-balance-query §1·§2) — 시동 로드 뒤 같은 실조회 1회를 문자열
        표로 떠 둔다. 장부가 아니라 복사본이고 판정에 안 쓴다. 실패·일부 실패면 로그 + 없음(재시도
        없음, 다음 시동 때)."""
        import logging

        from .balance_query import query_balance

        log = logging.getLogger("kp_arb.bootstrap")
        try:
            got = await query_balance(self._gw, self._hl)
        except Exception:  # noqa: BLE001 - 기준 행은 보기용, 시동을 막지 않는다
            log.warning("잔고 조회 기준 행 실패 — 이번 시동엔 기준 없음", exc_info=True)
            return
        if got.get("errors"):
            log.warning("잔고 조회 기준 행 일부 실패 %s — 이번 시동엔 기준 없음", got["errors"])
            return
        self.balance_baseline = {"rows": got["rows"], "sum": got["sum"]}
        log.info("잔고 조회 기준 행 적재(시동 실조회) %s", got["ts"])

    # --- 스냅샷 (최초 실행 + 온디맨드/UI 조회 버튼) ---

    async def refresh_snapshot(self, scope: set[Account | None] | None = None, *,
                               _retry: bool = False) -> None:
        """거래소 실제값(REST)으로 장부 재동기. scope=None이면 전체(시동·수동 '적'),
        지정하면 그 계좌(HL은 None)만 조회·갱신 — 재연결은 끊긴 시장만(사용자 2026-09-09).
        검토 2026-10-13 10번: ① 포지션 조회에 실패한 계좌의 포지션·잔고는 지우지 않는다(옛 코드는
        scope=None이면 전부 비워 공매도 검증이 오거부). ② REST 왕복 **중** 체결이 끼면 스냅샷이 그
        체결을 품었는지 알 수 없어 잠깐 뒤 같은 범위를 한 번 더 조회한다(한 번만)."""
        import logging

        positions: list[Position] = []
        balances: dict[Account, float] = {}
        open_orders: list[TrackedOrder] = []
        reconciled: set[Account | None] = set()  # 조회 성공한 계좌만 phantom 정리 대상
        pos_ok: set[Account | None] = set()      # 포지션 조회 성공 계좌(그 계좌만 갈아 끼움)
        failed: list[Account] = []
        fills_meanwhile: list[str] = []          # 왕복 중 장부에 적용된 체결(이번 범위)

        def _note_fill(order: TrackedOrder, _qty: float, _price: float, fill_id: str) -> None:
            acct = self.order_book.account_of(order.intent)
            if scope is None or acct in scope:
                fills_meanwhile.append(f"#{order.order_id}/{fill_id}")

        self.order_book.on_fill_applied.append(_note_fill)
        try:
            await self._query_snapshot(scope, positions, balances, open_orders, reconciled,
                                       pos_ok, failed)
        finally:
            self.order_book.on_fill_applied.remove(_note_fill)
        eff_scope = scope
        if scope is None and failed:
            eff_scope = pos_ok  # 실패 계좌의 포지션·잔고는 그대로(빈 값으로 덮지 않음)
            logging.getLogger("kp_arb.bootstrap").warning(
                "재동기: %s 계좌 포지션 조회 실패 — 그 계좌 장부는 옛 값 유지",
                ", ".join(a.value for a in failed))
        # scope가 있으면 그 계좌의 포지션·잔고만 갈아 끼운다(다른 시장 장부는 그대로).
        self.order_book.load_snapshot(
            positions=positions, balances=balances, open_orders=open_orders,
            reconcile_accounts=reconciled, scope=eff_scope,
        )
        if fills_meanwhile and not _retry:
            logging.getLogger("kp_arb.bootstrap").warning(
                "재동기 왕복 중 체결 %d건(%s) — 스냅샷이 품었는지 알 수 없어 %.0f초 뒤 한 번 더"
                " 조회",
                len(fills_meanwhile), " ".join(fills_meanwhile[:5]), self.snapshot_retry_delay_s)
            await asyncio.sleep(self.snapshot_retry_delay_s)
            await self.refresh_snapshot(scope, _retry=True)

    async def _query_snapshot(
        self, scope: set[Account | None] | None, positions: list[Position],
        balances: dict[Account, float], open_orders: list[TrackedOrder],
        reconciled: set[Account | None], pos_ok: set[Account | None], failed: list[Account],
    ) -> None:
        """재동기 REST 조회 부분 — 결과는 인자로 받은 그릇에 채운다(refresh_snapshot 전용)."""
        import logging

        ls_accounts = [a for a in (Account.KR_STOCK, Account.KR_DERIV)
                       if scope is None or a in scope]
        for account in ls_accounts:
            # 실계좌 환경 편차(선물 계좌 없음, 형식 거부 등)·LS 간헐 500으로 한 계좌 조회가
            # 실패해도 시동을 멈추지 않는다 — 실패한 단계부터 빼고 계속. 어느 단계에서
            # 실패했고 무엇을 유지하는지 로그에 남긴다(실측 2026-09-14: 선물 미체결(t0434)만
            # 500인데 "이 계좌 없이 계속"이라 적혀 계좌 전체를 뺀 것처럼 읽혔다).
            stage = "잔고"
            try:
                balances[account] = await self._gw.get_balance(account)
                stage = "포지션"
                positions.extend(await self._gw.get_positions(account))
                pos_ok.add(account)
                stage = "미체결"
                open_orders.extend(await self._gw.get_open_orders(account))
                # 실제 조회가 되는 계좌만 유령 정리 대상. 선물 미체결 TR은 미확인이라 빈 결과가
                # 오는데, 이를 "조회 성공"으로 보고 걸린 선주문(#20851)을 지웠다(실측 2026-09-09) —
                # 그 뒤 체결 통보가 미아가 되고 자동M은 없는 주문 취소를 되풀이했다.
                if self._gw.open_orders_supported(account):
                    reconciled.add(account)
            except RestError as exc:
                logging.getLogger("kp_arb.bootstrap").warning(
                    "%s 계좌 스냅샷: %s 조회 실패 — %s (%s)",
                    account.value, stage, snapshot_failure_note(stage), exc,
                )
                if account not in pos_ok:
                    failed.append(account)
                    balances.pop(account, None)  # 잔고도 옛 값 유지(0으로 덮지 않음)
        if self._hl is not None and (scope is None or None in scope):
            hl_pos, self.hl_detail = await self._hl.get_positions_and_details()  # 1회 조회
            positions.extend(hl_pos)
            open_orders.extend(await self._hl.get_open_orders())
            reconciled.add(None)  # HL 주문(계좌 없음) 조회 성공
            pos_ok.add(None)
            # 미보유 종목은 clearinghouse가 레버리지를 안 줘 캡션이 기본값(5x)에 멈춘다 —
            # activeAssetData로 계좌 설정 레버리지를 읽어 보정(보유 종목 값은 유지). §D
            for u, lev in (await self._hl.get_leverage_settings()).items():
                d = self.hl_detail.setdefault(u, {})
                d.setdefault("leverage", lev["leverage"])
                d.setdefault("leverage_cross", lev["leverage_cross"])

    def _record_fill(self, order: TrackedOrder, qty: float, price: float,
                     fill_id: str) -> None:
        """체결내역 보관(주문 리스트 표시용) — **실제 체결 적용 시점**에 1회.

        order_book.on_fill_applied에서 불린다 — 즉시체결(apply_place_fill)·대기체결 모두
        이 지점을 지나고, 흡수된 재통보는 안 지난다 → 정확히 1회, taker도 타이밍 경합 없음.
        """
        import time as _t

        it = order.intent
        roll_daily_logs(getattr(self, "_daylog_state", {}), _t.strftime("%Y-%m-%d"),
                        self.fills, getattr(self, "cancels", deque()),
                        getattr(self, "rejects", deque()))
        self.fills.appendleft({
            "seq": _bump_row_seq(self),             # 행 일련번호('이전 N건' 조회 기준)
            "time": _t.strftime("%H:%M:%S"),        # 체결시각
            "order_id": order.order_id,             # 주문번호(주문리스트 표시)
            "accept_time": order.placed_at,         # 접수시각(원주문)
            "underlying": it.underlying.value, "instrument": it.instrument.value,
            "side": it.side.value,
            "qty": qty, "price": price,                     # 체결량·체결가
            "order_qty": it.qty, "order_price": it.price,   # 원주문 수량·주문가
            "source": it.source,                            # 출처(주문 리스트 '출처' 칸·필터)
            "tag": it.tag,                                  # 세트 꼬리표(자동M, 2026-09-16)
        })

    def _fill_symbol_ok(self, fill: Fill) -> bool:
        """LS 체결 통보의 종목코드가 장부 주문의 종목과 맞는가(결정 73: 계좌·번호로 찾고 종목은
        대조). 코드가 없거나 장부에 그 주문이 없으면 통과(장부가 알아서).
        ① 코드 **종류**(주식/파생)가 주문 상품과 다르면 거부 + 에러 — 10-14 사고처럼 상품이 다른
        바로 그 경우(검토 2026-10-13 G3; 옛 코드는 모르는 코드라며 통과시켰다).
        ② 같은 종류인데 종목을 못 풀면(롤오버 직후 모르는 월물 등) 통과 + 경고 — 거부하면 헤지가
        빠진다.
        ③ 종목이 풀렸는데 다르면 거부 + 에러."""
        if not fill.symbol or fill.account is None:
            return True
        order = self.order_book.order(fill.order_id, fill.account, fill.venue)
        if order is None:
            return True
        intent = order.intent
        want = "future" if intent.instrument.is_stock_future else "stock"
        kind, code = code_kind(fill.symbol)
        log = order_log.logger_for(Venue.LS)
        if kind is not None and kind != want:
            log.error("체결 통보 #%s(계좌 %s) 종목코드 %s는 %s 코드인데 장부 주문은 %s(%s) — "
                      "반영 안 함, 포지션 확인", fill.order_id, fill.account.value, fill.symbol,
                      "주식" if kind == "stock" else "파생", intent.instrument.value,
                      intent.underlying.value)
            return False
        if want == "future":
            u = self._resolve_fut_code(code)
        else:
            resolve = getattr(self._gw, "_resolve_spot", None)  # ETF 코드까지 아는 쪽
            pair = resolve(code) if resolve is not None else None
            u = pair[1] if pair is not None else Underlying.from_krx_code(code)
        if u is None:
            log.warning("체결 통보 #%s(계좌 %s) 종목코드 %s — 종목을 못 풀어 대조 없이 반영(%s %s)",
                        fill.order_id, fill.account.value, fill.symbol,
                        intent.instrument.value, intent.underlying.value)
            return True
        if u == intent.underlying:
            return True
        log.error("체결 통보 #%s(계좌 %s) 종목 %s는 장부 주문 종목(%s)과 다름 — 반영 안 함, 포지션"
                  " 확인",
                  fill.order_id, fill.account.value, fill.symbol, intent.underlying.value)
        return False

    def _record_cancel(self, order: TrackedOrder) -> None:
        """취소내역 보관(주문 리스트 '취소' 행) — 원주문 정보 기준(주문번호·주문가·주문수량·
        접수시각). 취소시각(time)은 보관하되 현재 열엔 미표시.

        HL 주문상태 통보와 LS 취소·거부 통보(SC3/SC4/H01) 양쪽에서 불린다(2026-09-17 전엔 HL만
        연결돼 자동M 선주문의 LS 취소가 주문리스트에 한 건도 안 보였음). 같은 주문번호는 1회만 —
        정정으로 소멸한 원주문은 장부에서 먼저 취소된 뒤 통보가 또 오므로 통보 쪽 1회로 남긴다."""
        import time as _t

        seen: set[OrderKey] | None = getattr(self, "_cancel_recorded", None)
        if seen is None:
            seen = set()
            self._cancel_recorded = seen
        key = OrderBook.key_of(order.intent, order.order_id)  # (거래소, 계좌, 번호) — 결정 92
        if key in seen:
            return
        it = order.intent
        if roll_daily_logs(getattr(self, "_daylog_state", {}), _t.strftime("%Y-%m-%d"),
                           getattr(self, "fills", deque()), self.cancels,
                           getattr(self, "rejects", deque())):
            seen.clear()  # 날짜가 바뀌어 보관분을 비웠으면 중복 방지 기록도 같이
        seen.add(key)
        self.cancels.appendleft({
            "seq": _bump_row_seq(self),             # 행 일련번호('이전 N건' 조회 기준)
            "time": _t.strftime("%H:%M:%S"),        # 취소시각(현재 열엔 미표시)
            "order_id": order.order_id,             # 주문번호
            "status": order.status.value,           # cancelled/rejected — 화면 상태 칸(취소/거부)
            "accept_time": order.placed_at,         # 접수시각
            "underlying": it.underlying.value, "instrument": it.instrument.value,
            "side": it.side.value, "qty": it.qty, "price": it.price,  # 주문수량·주문가
            "source": it.source,                    # 출처(주문 리스트 '출처' 칸·필터)
            "tag": it.tag,                          # 세트 꼬리표(자동M, 2026-09-16)
        })

    def _record_reject(self, intent: OrderIntent, reason: str, *, kind: str = "발주",
                       order_id: str = "") -> None:
        """거부내역 보관(주문리스트 '거부' 행, 사용자 2026-09-18) — 발주가 REST에서 거부되면 주문
        자체가 생기지 않아 주문리스트에 안 남고 상태줄엔 마지막 한 건만 보였다. kind: 발주/취소/
        응답없음. 접수 뒤 거부 통보(SC4/H01)는 취소내역(status rejected)으로 남아 같은 '거부'
        유형에 보인다."""
        import time as _t

        roll_daily_logs(getattr(self, "_daylog_state", {}), _t.strftime("%Y-%m-%d"),
                        getattr(self, "fills", deque()), getattr(self, "cancels", deque()),
                        self.rejects)
        text = " ".join(str(reason).split())
        self.rejects.appendleft({
            "seq": _bump_row_seq(self),             # 행 일련번호('이전 N건' 조회 기준)
            "time": _t.strftime("%H:%M:%S"),        # 거부 시각(주문리스트 접수시각 칸에)
            "kind": kind,                            # 발주 / 취소 / 응답없음
            "order_id": order_id,                    # 취소 거부면 원주문번호, 발주 거부는 없음
            "underlying": intent.underlying.value, "instrument": intent.instrument.value,
            "side": intent.side.value, "qty": intent.qty, "price": intent.price,
            "source": intent.source, "tag": intent.tag,
            "reason": text if len(text) <= 300 else text[:299] + "…",
        })

    # --- 원달러선물 동시호가 대응주문 (§9.1, DESIGN-fx-auction) ---

    def _now_hms(self) -> str:
        import time
        return time.strftime("%H:%M:%S")

    def _today(self) -> str:
        import time
        return time.strftime("%Y%m%d")  # 로컬 자정 기준 — 날짜 바뀌면 당일 누적 리셋

    def hl_daily_filled_today(self) -> float:
        """HL 당일 체결액(USDC) — 스냅샷·표시용."""
        return self._hl_filled.total(self._today())

    def _note_ls_quote_lag(self, hotime: float, now: float | None = None) -> None:
        """LS 호가 1건의 수신 지연을 10분 창에 넣고, 창이 차면 한 줄 남긴다(최대 3초 이상이면
        WARNING). DESIGN-ls-xing §9 시세 지연 진단 — 큐 카운트가 못 잡는 '서버·망에서 늦게 옴'."""
        import logging as _lg
        import time as _t

        now = _t.time() if now is None else now
        lag = ls_quote_lag_ms(hotime, tod_seconds(now))
        if lag is None:
            return
        summary = self._ls_lag.add(lag, now)
        if summary is None:
            return
        n, avg, mx = summary
        _lg.getLogger("kp_arb.bootstrap").log(
            _lg.WARNING if mx >= 3000 else _lg.INFO,
            "LS 호가 수신 지연 — 10분 %d건 평균 %.1fs 최대 %.1fs "
            "(거래소 호가시각 HHMMSS 대비, 초 단위·PC 시계 오차 포함)",
            n, avg / 1000.0, mx / 1000.0)

    def set_hl_risk_limits(self, price_pct: float, max_qty: float) -> None:
        """리스크 한도 주입(공통설정 저장·시동 때) — DESIGN-settings §1a."""
        self.hl_price_limit_pct = max(0.0, price_pct)
        self.hl_max_qty_per_order = max(0.0, max_qty)

    def _hl_risk_error(self, intent: OrderIntent) -> str | None:
        """HL 주문 하나의 리스크 한도 위반 사유(없으면 None) — 1회수량 → 주문가격(오라클 대비).
        시장가(가격 없음)는 마크가로 판정. 오라클은 HL WS activeAssetCtx로 받은 최신값."""
        err = qty_limit_error(intent.qty, self.hl_max_qty_per_order)
        if err:
            return err
        mark = self.hl_mark.get(intent.underlying)
        price = intent.price if intent.price is not None else (mark.price if mark else None)
        return price_limit_error(intent.side, price, mark.oracle if mark else None,
                                 self.hl_price_limit_pct)

    def set_hl_daily_limit(self, usdc: float) -> None:
        """HL 일일 체결액 한도(USDC) 반영 — 코어가 설정 변경·시동 시 호출."""
        self.hl_daily_limit_usdc = max(0.0, usdc)

    def set_hl_priority_fee(self, fee: HlPriorityFee) -> None:
        """HL 우선수수료(IOC) 시간구간 주입(공통설정 저장·시동 때) — DESIGN-hl-priority-fee §2."""
        self.hl_priority_fee = fee

    def _priority_intent(self, intent: OrderIntent) -> OrderIntent:
        """HL 주문에 우선수수료 구간 적용(DESIGN-hl-priority-fee §1·§4): 지금 시각이 체크된 구간
        안이면 tif "Ioc" + p(bp 0이면 IOC만). 일반주문창 출처는 제외(사용자 2026-11-17). 구간 밖이면
        그대로(GTC/ALO)."""
        if intent.venue is not Venue.HYPERLIQUID:
            return intent
        if intent.source == MANUAL_ORDER_SOURCE:
            return intent
        # 메이커 전용(ALO, post_only)·걸어 두는 주문(priority_exempt — NXT 자동청산 익절)은 IOC로
        # 바꾸면 뜻이 없어 그대로(검토 2026-11-17 H2·H3 — 스펙 §1, 사용자 확인 대상)
        if intent.post_only or intent.priority_exempt:
            return intent
        win = priority_window_for(self._clock_time(), self.hl_priority_fee.windows)
        if win is None:
            return intent
        return intent.model_copy(update={"tif": "Ioc", "priority_p": priority_p(win.bp)})

    def _clock_time(self) -> time:
        """지금 벽시계 시각(datetime.time) — 우선수수료 구간 판정용. 테스트가 바꿔 끼운다."""
        return datetime.now().time()

    def set_carry_rates(self, fx: float, eq: float) -> None:
        """이론가 연이자율 반영(환율=fx / 주식선물=eq) — 코어가 공통설정에서 주입.

        이후 환율이론가(usdkrw_theory)·주식선물 이론가가 이 값으로 계산된다.
        """
        self._carry = CarryRates(stock_futures=eq, fx=fx)
        # 환율이론가는 선물가 수신 때 계산해 둔 값이라, 금리만 바뀌면 다음 선물 틱까지 옛 금리로
        # 남는다(2026-09-03 실측: 설정 0.4%로 바꿔도 16시 이후 1.0% 값 유지, 엑셀과 0.40원 차이).
        # 저장된 최근월물 가격으로 즉시 다시 계산한다. (주식선물 이론가는 호출 때 계산하므로 무관)
        self._recompute_fx_theory()

    def set_quote_probe(self, enabled: bool) -> None:
        """시세 원문 기록 켬/끔(공통설정, DESIGN-settings §3·DESIGN-ls-xing §8) — xing 경로에만."""
        import logging

        probe = getattr(self._stock_ws, "_probe", None)
        if probe is None:
            return
        if probe.enabled != enabled:
            logging.getLogger("kp_arb.bootstrap").info(
                "시세 원문 기록 %s — %s", "켬" if enabled else "끔", probe.directory)
        probe.enabled = enabled

    def set_fx_futures_code(self, code: str) -> None:
        """환율 계산(역산현물가·환진입가)·동시호가 대응주문에 쓸 원달러선물 월물 반영 — 코어가
        공통설정에서 주입(DESIGN-settings §3, 사용자 2026-09-28). 빈 문자열·목록에 없는 코드는
        최근월물.

        월물을 바꾸면 저장해 둔 그 월물의 현재가·1호가로 역산현물가를 바로 다시 계산한다
        (값이 아직 없으면 없음 — 다음 수신 때 채워진다).
        """
        import logging

        picked = pick_fx_futures(self._fx_months, code)
        log = logging.getLogger("kp_arb.bootstrap")
        if (picked is not None and len(self._fx_months) > 1 and picked[0] == self._fx_months[1][0]):
            ok_next, why_next = self.next_month_allowed(None, "USD")
            if not ok_next:  # 저장된 차근이 오늘은 구간 밖(결정 75) — 최근으로
                log.warning("공통설정 원달러선물 차근 %s → 최근월물 %s — %s", picked[0],
                            self._fx_months[0][0], why_next)
                picked = self._fx_months[0]
                code = picked[0]
        if code and (picked is None or picked[0] != code):
            log.warning("공통설정 원달러선물 %s 은 월물 목록에 없음(만기 등) — 최근월물 %s 사용",
                        code, picked[0] if picked is not None else "없음")
        if picked == self._fx_futures:
            return
        log.info("환율 계산 원달러선물 월물 변경: %s → %s",
                 self._fx_futures[0] if self._fx_futures is not None else "없음",
                 picked[0] if picked is not None else "없음")
        self._fx_futures = picked
        self.usdkrw_futures = (self.fx_futures_price.get(picked[0])
                               if picked is not None else None)
        self._recompute_fx_theory()

    def next_month_allowed(self, u: Underlying | None = None, product: str = "EQ",
                           today: date | None = None) -> tuple[bool, str]:
        """차근월물 선택 가능?(결정 75, 사용자 2026-10-14: 영업일 기준 잔존만기 3일 전부터).
        product "EQ" = 그 종목 주식선물 최근월물 만기 / "USD" = 원달러선물 최근월물 만기.
        만기를 모르면(시동 조회 실패 등) 막지 않는다 — 사유에 적는다."""
        from .theory import next_month_window

        if product == "USD":
            ym = self._fx_months[0][1] if self._fx_months else None
        else:
            ym = self.futures_expiry.get((u, Instrument.KR_STOCK_FUTURE)) if u else None
        if not ym:
            return True, "최근월물 만기 정보 없음 — 제한 못 함"
        if NEXT_MONTH_OPEN_TEMP:  # 임시 해제(사용자 2026-11-13 배당율 시험) — 완료되면 False로 원복
            return True, "차근 선택 제한 임시 해제(시험)"
        return next_month_window(int(ym), product, today or date.today())

    def fx_futures_months(self) -> list[tuple[str, int]]:
        """구독 중인 원달러선물 월물 (코드, 만기YYYYMM) 근·차근 순 — 공통설정 콤보용."""
        return list(self._fx_months)

    def fx_futures_code(self) -> str | None:
        """지금 환율 계산·동시호가 대응주문에 쓰는 원달러선물 월물 코드(없으면 None)."""
        return self._fx_futures[0] if self._fx_futures is not None else None

    def _apply_fx_quote(self, code: str, bid: float, ask: float) -> None:
        """원달러선물 1호가 수신 → 저장(환진입가용) + 최근월물이면 환율이론가 재계산(2026-09-15)."""
        self.fx_futures_quote[code] = (bid, ask)
        if self._fx_futures is not None and code == self._fx_futures[0]:
            self._recompute_fx_theory()

    def _recompute_fx_theory(self) -> None:
        """환율이론가(판정용 야간·현물 없음 대체) = 최근월물 (현재가 + 매도1호가 + 매수1호가)/3
        × (1 + 연이자율 × 잔존일/365) — 사용자 확정 2026-09-15(옛 식은 현재가만). 셋 중 하나라도
        없으면 **계산불가(None)** — 자동M은 판정 환율이 없으면 세트를 중지한다(exec §4 G0)."""
        from datetime import date

        if self._fx_futures is None:
            self.usdkrw_theory = None
            return
        code, ym = self._fx_futures
        price = self.fx_futures_price.get(code)
        quote = self.fx_futures_quote.get(code)
        self.usdkrw_theory = fx_theory_base_and_carry(
            price, quote, days_to_expiry(ym, "USD", date.today()), self._carry.fx)

    def futures_halted(self) -> bool:
        """선물시장(5) 정지 오버레이(사이드카·서킷) 여부 — 자동M 판정용(exec §8)."""
        return self.session.halt_for(FUTURES_MARKET) is not None

    def stock_halted(self) -> bool:
        """주식시장(1) 정지 오버레이 여부 — 주식 체결쏴 판정용(exec §7C, 사용자 확정 2026-09-17)."""
        return self.session.halt_for(STOCK_MARKET) is not None

    def stock_auction(self) -> bool:
        """주식시장 동시호가 중인가 — 체결쏴 주식선물·HL선이 S괴리 필터를 건너뛴다(exec 결정 57)."""
        return self.session.stock_auction()

    def stock_vi(self, underlying: Underlying, market: str | None = None) -> bool:
        """종목 VI 발동 중인가(LS 실시간 UVI/VI_, exec §8·결정 89). market "krx"|"nxt"면 그 거래소만
        (체결쏴 주식은 자기 거래소 VI만 본다), None이면 어느 거래소든(가중값 '직전 값' 규칙용)."""
        markets = ("krx", "nxt") if market is None else (market,)
        return any(self.vi_state.get((underlying, m), "0") not in ("", "0") for m in markets)

    def _on_price_limit(self, ev: Any) -> None:
        """JX0 수신(exec 결정 91) → 그 선물의 적용 상한가·하한가 갱신 + 경고 로그(단계 확대는 드문
        사건이라 전부 남긴다)."""
        import logging

        self.price_limits[(ev.underlying, ev.instrument)] = PriceLimits(
            upper=ev.upper, lower=ev.lower, source=f"JX0 단계 {ev.up_step}/{ev.dn_step}")
        logging.getLogger("kp_arb.core").warning(
            "주식선물 가격제한폭 확대 %s %s(%s) 단계 상 %s/하 %s → 하한 %s 상한 %s",
            ev.underlying.value, ev.instrument.value, ev.code, ev.up_step, ev.dn_step,
            f"{ev.lower:,.0f}", f"{ev.upper:,.0f}")

    def _on_vi(self, ev: Any) -> None:
        """UVI/VI_ 수신 → (종목, 거래소)별 vi_gubun 보관 + 로그(발동/해제 모두 — 거래소명·발동가·
        기준가까지, 사용자 2026-10-29). 대조 기간엔 VI_와 UVI의 KRX 쪽이 같은 칸에 두 번 쓰여도
        값이 같아 무해(결정 89). 코드표는 Res 확인."""
        import logging

        self.vi_state[(ev.underlying, getattr(ev, "market", "krx") or "krx")] = ev.gubun
        logging.getLogger("kp_arb.core").warning(
            "VI %s %s 구분 %s(0 해제·1 정적·2 동적·3 둘) %s 거래소 %r 발동가 %s 기준가 %s/%s",
            "해제" if not ev.active else "발동", ev.underlying.value, ev.gubun, ev.time,
            getattr(ev, "exchange", ""), getattr(ev, "trigger_price", ""),
            getattr(ev, "static_base", ""), getattr(ev, "dynamic_base", ""))

    async def query_credit_loans(self, underlying: Underlying) -> Sequence[tuple[str, float]]:
        """신용융자 (대출일, 수량) 조회 — 주식 신용 세트의 상환 선주문 LoanDt용(2026-09-18)."""
        return await self._gw.get_credit_loans(underlying)

    def fx_entry_rate(self, now: datetime | None = None) -> float | None:
        """자동M 정산용 환진입가(§10, exec 결정 47 — 사용자 확정 2026-09-28). HL 방향과 무관하게
        한 값: 외환선물 우선시간 **안** = 선물 역산현물가 → LS 현물환, **밖** = LS 현물환 → 선물
        역산현물가. 07:30 전은 계산하지 않음. 둘 다 없으면 None(그 체결은 환 없이 쌓임)."""
        moment = now if now is not None else datetime.now()
        if moment.time() < self.calendar.fx_calc_start:
            return None
        first, second = ((self.usdkrw_theory, self.usdkrw_spot)
                         if self.in_fx_fut_window(moment.time())
                         else (self.usdkrw_spot, self.usdkrw_theory))
        return first if first is not None else second

    def set_fx_fut_window(self, start: str, end: str, start2: str = "",
                          end2: str = "") -> None:
        """외환선물 우선시간 반영("HH:MM:SS") — 코어가 공통설정에서 주입. 2구간(start2·end2)은
        둘 다 있을 때만 추가 — 비우면 1구간. usdkrw_effective·fx_entry_rate가 다음 호출부터
        이 창을 쓴다. 형식 오류는 ValueError."""
        windows = [(parse_hhmm(start), parse_hhmm(end))]
        if start2.strip() and end2.strip():
            windows.append((parse_hhmm(start2), parse_hhmm(end2)))
        self._fx_fut_windows = windows

    def in_fx_fut_window(self, t: Any) -> bool:
        """지금 시각이 외환선물 우선시간(1~2구간) 안인가."""
        return any(in_time_window(t, s, e) for s, e in self._fx_fut_windows)

    def _hl_order_notional(self, intent: OrderIntent) -> float:
        """HL 주문 금액(USDC) = |수량| × 가격. 시장가(가격 없음)는 마크가로 추정."""
        px = intent.price
        if px is None:
            mark = self.hl_mark.get(intent.underlying)
            px = mark.price if mark is not None else 0.0
        return abs(intent.qty) * (px or 0.0)

    def _accumulate_hl_fill(self, order: TrackedOrder, qty: float, price: float,
                            fill_id: str) -> None:
        """HL 체결이면 당일 체결액(USDC)에 |수량|×체결가 누적 — 실제 적용 시점 1회(한도용)."""
        if order.intent.venue is Venue.HYPERLIQUID:
            self._hl_filled.add(self._today(), abs(qty) * price)

    def _bump_fill_seq(self) -> None:
        self.fill_seq += 1  # 알람용 — 메인창이 증가를 감지해 체결 사운드 재생

    def bump_error(self) -> None:
        """발주 거부·실패 알림 — 메인창이 증가를 감지해 에러 사운드 재생(DESIGN-settings §2)."""
        self.error_seq += 1

    @property
    def futures_codes(self) -> dict[tuple[Underlying, Instrument], str]:
        """(종목, 근|차근) → 주식선물 코드 — 근·차근 두 표를 한 눈에(§5.11)."""
        out = {(u, Instrument.KR_STOCK_FUTURE): c for u, c in self.futures_symbols.items()}
        out.update({(u, Instrument.KR_STOCK_FUTURE_NEXT): c
                    for u, c in self.next_futures_symbols.items()})
        return out

    def _resolve_fut_code(self, code: str) -> Underlying | None:
        """주식선물 종목코드 → Underlying(감시 대상 판정). 근·차근 코드 모두 매칭 —
        동시호가 원달러 대응주문은 차근 신규주문도 헤지 대상(§5.11)."""
        for (u, _inst), sh in self.futures_codes.items():
            if sh == code:
                return u
        return None

    def fx_futures_codes(self) -> list[str]:
        """구독 중인 원달러선물 월물 코드(근·차근 순) — 화면 콤보용."""
        return [code for code, _ in self._fx_months]

    def start_fx_auction(self, settings: FxAuctionSettings) -> None:
        """대응주문 감시 시작(화면 실행)."""
        self.fx_auction.start(settings)

    def stop_fx_auction(self) -> None:
        """대응주문 감시 정지(화면 중지)."""
        self.fx_auction.stop()

    async def place_fx_futures(self, code: str, side: Side, qty: int, price: float,
                               src: str = "") -> str:
        """원달러선물 발주(KR_FX 전용 경로, OrderBook 밖) + 주문 리스트용 기록(fx_hedges). 동시호가
        주문 엔진(DESIGN-auction-order §4)이 부른다. 실패는 기록을 남기고 예외로 올린다."""
        rec = {"time": self._now_hms(), "code": code, "side": side.value, "qty": qty,
               "price": price, "src": src}
        try:
            oid = await self._gw.place_fx_futures(code, side, qty, price)
        except Exception as exc:
            self.fx_hedges.appendleft(
                {**rec, "order_id": "", "status": "실패", "err": str(exc)[:120]})
            raise
        self.fx_hedges.appendleft({**rec, "order_id": oid, "status": "접수"})
        return oid

    async def _place_fx_hedge(self, action: HedgeAction) -> None:
        """대응주문 실제 발주(KR_FX) + 화면용 로그. 발주 실패해도 감시는 계속."""
        import logging
        rec = {"time": self._now_hms(), "code": action.fx_code,
               "side": action.side.value, "qty": action.qty, "price": action.price,
               "src": action.source_order_id}
        try:
            oid = await self._gw.place_fx_futures(
                action.fx_code, action.side, action.qty, action.price)
        except Exception as exc:  # noqa: BLE001 - 발주 실패/거부는 로그만, 감시 지속
            # 거부 사유(rsp_cd/rsp_msg)를 한 줄에 인라인(트레이스백은 그 아래).
            logging.getLogger("kp_arb.fx_auction").exception(
                "원달러선물 대응주문 실패/거부 %s — %s", action, exc)
            self.fx_hedges.appendleft(
                {**rec, "order_id": "", "status": "실패", "err": str(exc)[:120]})
            return
        self.fx_hedges.appendleft({**rec, "order_id": oid, "status": "접수"})

    _HL_FILL_DEBOUNCE_S = 0.5  # 몰린 체결을 합쳐 조회 1회로 (사용자 확정)

    def _schedule_hl_refresh(self) -> None:
        """HL 체결 발생 → HL 파생값(마진·청산가·펀딩·포지션) 재조회 예약(디바운스).

        이미 예약돼 있으면 무시 — 체결이 폭주해도 창(0.5s)당 조회 1회로 합친다(코얼레싱).
        잔고·평단·PNL은 on_fill이 이미 즉시 갱신하고, 여기선 조회로만 얻는 값만 보정.
        """
        if self._hl is None or self._hl_refresh_pending:
            return
        self._hl_refresh_pending = True
        task = asyncio.create_task(self._refresh_hl_after_fill())
        self._bg.add(task)
        task.add_done_callback(self._bg.discard)

    async def _refresh_hl_after_fill(self) -> None:
        import logging

        try:
            await asyncio.sleep(self._HL_FILL_DEBOUNCE_S)
        finally:
            self._hl_refresh_pending = False  # 조회 전에 풀어, 조회 중 온 체결은 재예약
        if self._hl is None:
            return
        try:
            hl_pos, self.hl_detail = await self._hl.get_positions_and_details()
            self.order_book.replace_positions(hl_pos, instrument=Instrument.HL_PERP)
        except Exception:  # noqa: BLE001 - 조회 실패가 수신 루프를 죽이지 않게
            logging.getLogger("kp_arb.core").warning(
                "체결 후 HL 재조회 실패 — 다음 체결/적에 재시도", exc_info=True)

    def _on_hl_order_update(self, upd: OrderUpdate) -> None:
        """HL 주문상태 변화 → OrderBook 실시간 정합. 취소·거부 계열만 반영(체결은 userFills).

        외부(홈페이지) 취소·자동취소(post-only/reduce-only/마진부족 등)도 즉시 반영돼,
        조회(get_open_orders) 없이 호가창 유령 주문표시가 안 생긴다.
        """
        self._identify_hl_order(upd)  # 응답 전 통보면 cloid로 먼저 등록(아래 취소 처리가 주인을 앎)
        if not upd.is_terminal_cancel:
            return  # open/triggered(살아있음)·filled(userFills 담당)은 여기서 처리 안 함
        # 취소는 **통보로** 판단한다(사용자 2026-10-13: "응답은 취소 주문이 잘 들어갔는지의 판단,
        # 성공이면 취소 통보를 보고 판단").
        # 통보의 sz = 취소 시점 남은 수량(취소 직전 체결은 이미 빠져 있음) → 장부 남은 수량과 대조해
        # 닫는다(결정 69). 장부가 더 많으면 그 차이의 체결 통보(userFills)가 뒤따르는 중 — 기다린다
        order = (self.order_book.on_reject(upd.oid, venue=Venue.HYPERLIQUID) if upd.is_rejected
                 else self.order_book.on_cancel(upd.oid, qty=upd.sz, venue=Venue.HYPERLIQUID))
        log = order_log.logger_for(Venue.HYPERLIQUID)
        if order is not None:
            if upd.ended_with_remainder:  # 거래소가 잔량을 버리고 끝냄(증거금 한도 등, 실측 09-07)
                log.warning("주문종료(filled, 잔량 %g 버림) #%s — 거래소가 끝냄, 미체결분 정리",
                            upd.sz, upd.oid)
            else:
                log.info("주문종료(%s) #%s — OrderBook 제거(실시간)", upd.status, upd.oid)
            self._record_cancel(order)  # 취소내역(주문 리스트 '취소' 행)
        else:
            # 아직 track 전(발주 응답보다 WS가 먼저) — OrderBook이 보관했다가 track 뒤 replay로 반영
            log.info("주문종료(%s, 잔량 %g) #%s — 추적 전 도착, 발주 처리 뒤 반영(또는 외부 주문)",
                     upd.status, upd.sz, upd.oid)

    def _identify_hl_order(self, upd: OrderUpdate) -> None:
        """응답 전 식별(DESIGN §HL cloid ①) — 통보의 cloid가 발주 응답을 기다리는 우리 주문이면
        oid를 즉시 장부에 등록하고, 훅(자동M 등)에 알린 뒤 먼저 온 체결(userFills)을 반영한다.
        실측 2026-09-11 10:18:35: 잔량 버림 종료 통보가 응답보다 49ms 먼저 와 자동M이 놓쳤다.
        발주 실패로 처리했던 cloid(유예 중)의 통보면 살아 있는 주문 — 경고·알람과 함께 등록(③)."""
        import time as _t

        if not upd.cloid or self.order_book.hl_order(upd.oid) is not None:
            return
        if upd.is_rejected:
            # 거부 통보(badAloPxRejected 등)는 "죽었음"의 확정 — 살아 있는 주문으로 등록하지 않는다.
            # 실측 2026-09-22 11:12: ALO 겹침 거부에도 HL이 주문번호를 붙여 통보를 보내, 발주 실패
            # 유예 목록의 cloid가 "살아 있음"으로 오판돼 경고·에러 알람이 울렸다. 거부내역은 발주
            # 응답 때 이미 기록됐다(_record_reject).
            if self._hl_failed.pop(upd.cloid, None) is not None or upd.cloid in self._hl_pending:
                order_log.logger_for(Venue.HYPERLIQUID).info(
                    "HL 거부 통보(%s) #%s ← cloid %s — 발주 실패 확정(살아 있는 주문 아님)",
                    upd.status, upd.oid, upd.cloid)
            return
        intent = self._hl_pending.get(upd.cloid)
        if intent is not None:
            self._adopt_identified(upd.cloid, upd.oid, intent, late=False, how=upd.status)
            return
        failed = self._hl_failed.pop(upd.cloid, None)
        if failed is None:
            return  # 유예 끝 재조회가 이미 정리한 cloid — 재동기(재연결·'적'·재시동)가 안전망
        intent, expiry = failed
        # 유예가 지났어도 목록에 아직 있으면(재조회가 깨어나기 전 찰나) 등록한다 — 통보가 왔다는
        # 것이
        # 곧 살아 있다는 뜻. 옛 코드는 여기서 버려 재조회가 "이미 식별됨"으로 끝나 살아 있는 주문이
        # 영영 빠졌다(검토 2026-10-13 ★8(a))
        how = upd.status if _t.monotonic() <= expiry else f"{upd.status}, 유예 지난 직후"
        self._adopt_identified(upd.cloid, upd.oid, intent, late=True, how=how)

    def _adopt_identified(self, cloid: str, oid: str, intent: OrderIntent, *,
                          late: bool, how: str) -> None:
        """cloid로 식별된 주문을 장부에 등록 — 취소 문맥 선등록, 훅 통지, 보관된 체결 재생."""
        assert self._hl is not None
        self.order_book.track(oid, intent)
        self._hl.note_identified(oid, intent)  # 응답 전 취소가 'unknown order_id'가 되지 않게
        log = order_log.logger_for(Venue.HYPERLIQUID)
        if late:
            log.warning("HL 발주 실패로 처리했던 주문 #%s(cloid %s)가 살아 있음(%s) — 장부에 등록. "
                        "자동M 장부(체결차)·체결 내역 확인 필요", oid, cloid, how)
            self.error_seq += 1  # 메인창 알람
        else:
            log.info("HL 주문 식별(응답 전) #%s ← cloid %s (%s)", oid, cloid, how)
        for cb in self.on_hl_identified:
            cb(cloid, oid)
        self.order_book.replay_pending(oid, venue=Venue.HYPERLIQUID)

    def _hold_failed_hl(self, cloid: str, intent: OrderIntent) -> None:
        """발주 실패(통신 오류·조회 실패)한 cloid를 유예 목록에 두고, 유예 끝에 다시 조회한다."""
        import time as _t

        self._hl_failed[cloid] = (intent, _t.monotonic() + self.hl_pending_grace_s)
        order_log.logger_for(Venue.HYPERLIQUID).info(
            "HL 발주 실패 cloid %s — %.0f초 유예(통보가 오면 살아 있는 주문으로 등록, 끝에 재조회)",
            cloid, self.hl_pending_grace_s)
        task = asyncio.create_task(self._late_hl_recheck(cloid))
        self._bg.add(task)
        task.add_done_callback(self._bg.discard)

    async def _late_hl_recheck(self, cloid: str) -> None:
        """유예 끝 — 통보가 안 왔으면 orderStatus(cloid)로 마지막 확인(웹소켓까지 끊겼던 경우)."""
        await asyncio.sleep(self.hl_pending_grace_s)
        failed = self._hl_failed.pop(cloid, None)
        if failed is None or self._hl is None:
            return  # 이미 통보로 식별됨
        intent, _ = failed
        try:
            oid = await self._hl.lookup_by_cloid(cloid)
        except Exception as exc:  # noqa: BLE001 - 조회 실패면 안 들어간 것으로 본다(재동기가 안전망)
            order_log.logger_for(Venue.HYPERLIQUID).warning(
                "HL 유예 끝 재조회 실패 cloid %s — %s", cloid, exc)
            return
        if oid is None:
            order_log.logger_for(Venue.HYPERLIQUID).info(
                "HL 유예 끝 cloid %s — 통보·조회 모두 없음(주문 안 들어간 것으로 봄)", cloid)
            return
        if self.order_book.hl_order(oid) is None:
            self._adopt_identified(cloid, oid, intent, late=True, how="유예 끝 orderStatus 조회")

    def _on_ws_reconnect(self, label: str) -> None:
        """WS 재연결 후(동기 콜백) — 끊긴 동안 놓친 체결/외부거래를 반영하러 OrderBook을
        거래소 실제값으로 재동기(백그라운드). 수신 루프를 막지 않게 태스크로 던진다. Phase 8-4."""
        import logging

        logging.getLogger("kp_arb.core").warning(
            "%s WS 재연결 — 그 시장만 포지션/잔고 재동기", label)
        task = asyncio.create_task(self._resync_after_reconnect(label))
        self._bg.add(task)
        task.add_done_callback(self._bg.discard)

    # 재연결 채널 → 재동기 범위(계좌; HL은 None). 끊긴 시장만 다시 조회한다 — HL 재연결이
    # LS 장부까지 갈아 끼우다 선물 선주문을 지웠던 사고(2026-09-09) 방지.
    _RECONNECT_SCOPE: dict[str, set[Account | None]] = {
        "주식": {Account.KR_STOCK}, "선물": {Account.KR_DERIV}, "HL": {None},
        "xing": {Account.KR_STOCK, Account.KR_DERIV}}  # 한 객체가 두 계좌(검토 10-13 ★6)

    async def _resync_after_reconnect(self, label: str) -> None:
        import asyncio as _asyncio
        import logging

        from . import alert

        try:
            await self.refresh_snapshot(scope=self._RECONNECT_SCOPE.get(label))
        except Exception:  # noqa: BLE001 - 재동기 실패가 수신 루프를 죽이지 않게
            logging.getLogger("kp_arb.core").warning(
                "%s 재연결 재동기 실패", label, exc_info=True)
            return
        # 알림은 블로킹(HTTP)이라 별도 스레드로 — 미설정이면 조용히 무시. 종류 "ws"는 지금 꺼 둠
        # (alert.MUTED_CATEGORIES, 사용자 2026-09-21: 당분간 자동주문 중지만 받는다).
        await _asyncio.to_thread(
            lambda: alert.notify(f"{label} WS 재연결·재동기 완료", "warn", category="ws"))

    async def price_snapshots(self) -> dict[tuple[Underlying, Instrument], float]:
        """취급 전 종목 현재가 1회 조회(창 오픈 시 초기 표시용 — 마감 후엔 종가)."""
        return await self._gw.get_price_snapshots()

    # --- 주문 (등록까지 한 번에 — 이후 상태는 이벤트로만) ---

    def new_hl_cloid(self) -> str | None:
        """HL 클라이언트 주문번호 — 호출자가 발주 전에 만들어 두고 place(cloid=)로 넘긴다."""
        return self._hl.new_cloid() if self._hl is not None else None

    async def place(self, intent: OrderIntent, *, cloid: str | None = None) -> str:
        """venue 라우팅 주문 + OrderBook 등록. 이후 상태는 이벤트로만.

        HL은 발주 즉시체결(크로싱)이면 응답에 이미 체결이 실려온다 — userFills를 놓쳐도
        미체결로 남지 않게 그 체결을 바로 반영한다(중복은 OrderBook 초과체결 가드가 무시).
        HL cloid(없으면 여기서 생성)는 응답 전 통보로 주문번호를 식별하는 데 쓴다(§HL cloid).
        """
        if intent.venue is Venue.LS:
            try:
                order_id = await self._gw.place_order(intent)
            except Exception as exc:  # 거부·응답 없음 → 거부내역(주문리스트 '거부' 행)
                from .gateways.ls_tr import RestTimeoutError

                self._record_reject(
                    intent, str(exc),
                    kind="응답없음" if isinstance(exc, RestTimeoutError) else "발주")
                raise
            if intent.account is None:  # 장부 키 (계좌, 번호) — 라우팅 계좌를 채워 둔다(결정 73)
                intent = intent.model_copy(update={"account": account_for(intent.instrument)})
            self.order_book.track(order_id, intent)
            # track 전에 온 이벤트 반영(역전 대비) — **거래소·계좌를 넘긴다**(검토 2026-10-19 §A,
            # 결정 92): 같은 번호가 다른 계좌에 열려 있으면 장부가 계좌를 못 골라 보관 체결이 유실됨
            self.order_book.replay_pending(order_id, account=intent.account, venue=Venue.LS)
            return order_id
        if self._hl is None:
            raise RuntimeError("HL gateway not configured")
        # HL 일일 체결액 한도(DESIGN-settings §1) — 모든 HL 주문(수동·전략) 공통 하드블록.
        notional = self._hl_order_notional(intent)
        filled = self._hl_filled.total(self._today())
        if would_exceed_daily_limit(filled, notional, self.hl_daily_limit_usdc):
            limit_msg = (f"HL 일일 한도 초과 — 당일 {filled:,.0f} + 주문 {notional:,.0f} "
                         f"> 한도 {self.hl_daily_limit_usdc:,.0f} USDC")
            self._record_reject(intent, limit_msg)
            raise DailyLimitExceeded(limit_msg)
        risk_msg = self._hl_risk_error(intent)  # 리스크 한도(§1a) — 모든 HL 주문, 걸리면 거부
        if risk_msg:
            self._record_reject(intent, risk_msg)
            raise RiskLimitExceeded(risk_msg)
        intent = self._priority_intent(intent)  # 우선수수료 구간이면 IOC + p(일반주문창 제외)
        if cloid is None:
            cloid = self._hl.new_cloid()
        if cloid:
            self._hl_pending[cloid] = intent
        self._log_hl_send_book(intent, cloid)  # 발주 시점 호가(priority-fee §8)
        try:
            order_id = await self._hl.place_order(intent, cloid=cloid)
        except Exception as exc:
            self._record_reject(intent, str(exc))  # HL 발주 거부·통신 오류 → 거부내역
            if cloid:
                self._hl_pending.pop(cloid, None)
                # 거부가 확실한 경우도 섞여 있지만 구분이 어렵다 — 유예 안에 통보가 오면 그때 안다.
                self._hold_failed_hl(cloid, intent)
            raise
        if cloid:
            self._hl_pending.pop(cloid, None)
        # 발주 즉시체결 (수량, 평균가) | None — 응답 직후 바로 꺼낸다(다른 발주가 끼기 전)
        self._adopt_hl_order(order_id, intent, self._hl.pop_place_fill())
        return order_id

    def _log_hl_send_book(self, intent: OrderIntent, cloid: str | None) -> None:
        """HL 주문을 보내기 직전, 그 종목의 HL bbo(1호가)와 그 거래소 시각을 hl_order 로그에 한 줄
        (DESIGN-hl-priority-fee §8 — 블록 조사에서 체결가와 맞대어 본다). 로그 전용."""
        order_log.hl_send_book(
            intent, cloid, self.quotes.get((intent.underlying, Instrument.HL_PERP, "hl")))

    def _adopt_hl_order(self, order_id: str, intent: OrderIntent,
                        place_fill: tuple[float, float] | None) -> None:
        """접수된 HL 주문을 장부에 등록 — 한 건 발주(place)와 묶음 발주(place_many) 공용."""
        order = self.order_book.hl_order(order_id)
        if order is None:
            order = self.order_book.track(order_id, intent)
        else:  # 응답보다 먼저 온 통보(cloid)로 이미 등록·체결 반영됨 — 그대로 잇는다
            order_log.logger_for(Venue.HYPERLIQUID).info(
                "HL 발주 응답 #%s — 응답 전 식별로 이미 등록(체결 %g)", order_id, order.filled_qty)
        if place_fill is not None:
            sz, px = place_fill
            # 응답 전 식별로 이미 반영된 체결(userFills)은 뺀 차이만 선반영 — 이중 반영 방지
            delta = sz - order.filled_qty
            if delta > 1e-9:
                fill = Fill(fill_id=f"place-{order_id}", order_id=order_id,
                            qty=delta, price=px, ts=0.0, venue=Venue.HYPERLIQUID)
                # 주문 체결처리 + 포지션만 반영(미체결 잔류 방지). apply_place_fill은 선반영
                # 수량을 기록해 뒤이어 오는 userFills 재통보를 그 수량만큼 흡수한다(부분 즉시
                # 체결도 이중 반영 안 됨). 체결내역 기록·엔진 통지는 userFills가 전담.
                self.order_book.apply_place_fill(fill)
            self._schedule_hl_refresh()
        # apply_place_fill **뒤**에 replay — track 전에 온 이벤트(체결·취소 등) 반영. 겹친
        # 체결은 provisional_filled가 흡수해 이중 반영 없음(주문 역전 대비, LS·HL 공용).
        self.order_book.replay_pending(order_id, venue=Venue.HYPERLIQUID)
        # IOC(우선수수료 구간)는 호가창에 남지 않는다 — 응답의 체결분을 반영한 뒤 남은 수량은
        # 거래소가 이미 취소한 것이므로 장부에서 바로 닫는다(취소 통보가 안 와도 열린 주문으로 남지
        # 않게 — 검토 2026-11-17 M1). 뒤늦은 취소 통보는 닫힌 주문에 와도 무해
        if intent.tif == "Ioc" and order.is_open and order.remaining_qty > 1e-9:
            order_log.logger_for(Venue.HYPERLIQUID).info(
                "IOC 남은 수량 %g 장부 닫음 #%s(체결 %g) — 거래소가 즉시 취소", order.remaining_qty,
                order_id, order.filled_qty)
            self.order_book.on_cancel(order_id, venue=Venue.HYPERLIQUID)

    async def place_many(self, intents: Sequence[OrderIntent],
                         cloids: Sequence[str | None] | None = None) -> list[PlaceResult]:
        """HL 주문 여러 건을 **한 요청**으로(exec §7D 묶음 전송, 사용자 2026-09-30) → 건별 결과
        (보낸 순서). 검사·등록·거부내역은 한 건 발주(place)와 같다: HL 일일 한도는 주문마다(같은
        묶음의 앞 주문 금액을 더해서), 접수된 주문은 장부에 등록, 거부는 거부내역에.
        예외를 던지지 않는다 — 실패는 결과의 error로 돌려준다."""
        if self._hl is None:
            return [PlaceResult(None, error="HL gateway not configured", whole=True)
                    for _ in intents]
        # 우선수수료 구간이면 IOC + p(일반주문창 제외) — 등록·거부내역도 바뀐 intent로
        intents = [self._priority_intent(it) for it in intents]
        out: list[PlaceResult | None] = [None] * len(intents)
        send_idx: list[int] = []
        send_cloids: list[str | None] = []
        filled = self._hl_filled.total(self._today())
        queued = 0.0  # 이 묶음에서 앞서 통과한 주문 금액
        for i, intent in enumerate(intents):
            if intent.venue is not Venue.HYPERLIQUID:
                out[i] = PlaceResult(None, error="묶음 발주는 HL 주문만")
                continue
            notional = self._hl_order_notional(intent)
            if would_exceed_daily_limit(filled + queued, notional, self.hl_daily_limit_usdc):
                limit_msg = (f"HL 일일 한도 초과 — 당일 {filled + queued:,.0f} + 주문 "
                             f"{notional:,.0f} > 한도 {self.hl_daily_limit_usdc:,.0f} USDC")
                self._record_reject(intent, limit_msg)
                out[i] = PlaceResult(None, error=limit_msg)
                continue
            risk_msg = self._hl_risk_error(intent)  # 리스크 한도(§1a)
            if risk_msg:
                self._record_reject(intent, risk_msg)
                out[i] = PlaceResult(None, error=risk_msg)
                continue
            queued += notional
            cloid = (cloids[i] if cloids is not None else None) or self._hl.new_cloid()
            if cloid:
                self._hl_pending[cloid] = intent
            send_idx.append(i)
            send_cloids.append(cloid)
        if not send_idx:
            return [r if r is not None else PlaceResult(None, error="no result") for r in out]
        picked = [intents[i] for i in send_idx]
        for intent, cloid in zip(picked, send_cloids, strict=True):
            self._log_hl_send_book(intent, cloid)  # 발주 시점 호가(priority-fee §8)
        try:
            results = await self._hl.place_orders(picked, send_cloids)
        except Exception as exc:  # noqa: BLE001 - 게이트웨이가 통째로 실패 → 전부 결과 모름
            results = [PlaceResult(None, error=f"{type(exc).__name__}: {exc}", whole=True)
                       for _ in picked]
        for i, cloid, res in zip(send_idx, send_cloids, results, strict=True):
            intent = intents[i]
            out[i] = res
            if cloid:
                self._hl_pending.pop(cloid, None)
            if res.order_id is None:
                self._record_reject(intent, res.error or "")
                if cloid:  # 유예 안에 통보가 오면 살아 있는 주문으로 등록(place와 같음)
                    self._hold_failed_hl(cloid, intent)
                continue
            self._adopt_hl_order(res.order_id, intent, res.fill)
        return [r if r is not None else PlaceResult(None, error="no result") for r in out]

    async def amend_price(
        self, order_id: str, price: float, *,
        reduce_only: bool = False, post_only: bool = False,
        account: Account | None = None, venue: Venue | None = None,
    ) -> str:
        """가격 정정 (LS 전용) — 새 주문번호를 등록하고 원주문은 취소 처리. venue·account = 주문
        키(결정 92) — 아는 쪽은 넘긴다.

        **HL은 어떤 경우에도 정정 금지**(원자적 modify가 크로싱 시 원주문 소실) —
        HL 주문이 오면 HLAmendForbidden으로 거부한다. HL은 취소 후 신규로 대체한다
        (peg는 그렇게 동작, 수동은 화면·코어에서도 차단). 이 메서드가 유일한 정정 라우팅
        지점이라 여기서 막으면 어느 경로로 와도 HL modify가 나가지 않는다.
        LS는 CSPAT00701/CFOAT00200. 수량은 **잔량 기준** — 부분체결 후 원수량 정정 거부(01442).
        """
        order = self.order_book.order(order_id, account, venue)
        if order is None:
            raise ValueError(f"unknown order {order_id}")
        if order.intent.venue is not Venue.LS:  # HL 등 — 정정 금지, 취소 후 신규로
            raise HLAmendForbidden(f"HL 정정 금지 — 취소 후 신규 (order {order_id})")
        qty = order.remaining_qty
        if qty <= 0:
            raise OrderGoneError(f"order {order_id} has no remaining qty")
        try:
            new_id = await self._gw.amend_order(order_id, qty=qty, price=price,
                                                account=order.intent.account)
        except Exception as exc:  # 정정 거부/오류도 거래소별 파일에 남긴다(실린 옵션 포함)
            order_log.order_amend_rejected(
                order.intent.venue, order_id, exc, qty=qty, price=price,
                reduce_only=reduce_only, post_only=post_only)
            raise
        new_intent = order.intent.model_copy(
            update={"price": price, "qty": qty,
                    "reduce_only": reduce_only, "post_only": post_only})
        self.order_book.track(new_id, new_intent)
        # 새 주문번호로 track 전에 온 이벤트 반영 — 거래소·계좌 명시(검토 2026-10-19 §A, 결정 92)
        self.order_book.replay_pending(new_id, account=new_intent.account, venue=Venue.LS)
        if new_id != order_id:
            self.order_book.on_cancel(order_id, account=order.intent.account,
                                      venue=Venue.LS)  # 원주문 소멸
        return new_id

    async def cancel(self, order_id: str, account: Account | None = None,
                     venue: Venue | None = None) -> None:
        """venue 라우팅 취소. (venue, account) = 주문 키(결정 73·92 — 번호가 계좌·거래소마다 겹치니
        아는 쪽은 넘긴다; 둘 다 None이면 찾기: HL 먼저 → 번호가 한 LS 계좌뿐일 때만). HL 장부는 취소
        통보가 닫는다."""
        order = self.order_book.order(order_id, account, venue)
        if order is None:
            raise ValueError(f"unknown order {order_id}")
        if order.intent.venue is Venue.LS:
            # 취소수량은 장부의 남은 수량 — 원주문 수량이면 부분체결 뒤 01443 거부(실측 09-09).
            # 남은 수량이 0(체결 통보가 먼저 반영됨)이면 보내지 않는다 — 0으로 보내면 LS가
            # 02897 "취소수량을 잘못 입력"으로 거부(운영 실측 2026-09-14 #6548 재시도 2·3회째).
            if order.remaining_qty <= 0:
                raise OrderGoneError(f"order {order_id} has no remaining qty")
            try:
                await self._gw.cancel_order(order_id, qty=order.remaining_qty,
                                            account=order.intent.account)  # 상태는 통보로
            except Exception as exc:  # 취소 거부·응답 없음 → 거부내역(원주문번호와 함께)
                self._record_reject(order.intent, str(exc), kind="취소", order_id=order_id)
                raise
        else:
            assert self._hl is not None
            try:
                await self._hl.cancel_order(order_id)
            except Exception as exc:
                self._record_reject(order.intent, str(exc), kind="취소", order_id=order_id)
                raise
            # 응답 "success"는 취소 주문이 잘 들어갔다는 확인일 뿐 — 장부는 취소 통보(orderUpdates
            # canceled, 남은 수량 sz)로 닫는다(사용자 2026-10-13: "응답은 취소 주문이 잘 들어갔는지
            # 의 판단, 성공이면 취소 통보를 보고").
            # 통보가 응답보다 먼저 와도 통보가 곧 취소라 그대로 처리된다. 옛 즉시 닫기는 취소 직전
            # 체결의 늦은 통보를 "닫힌 주문의 체결"로 만들던 원인(검토 10-13 B)

    async def cancel_many(
        self, order_ids: Sequence[str], accounts: Sequence[Account | None] | None = None,
        venues: Sequence[Venue | None] | None = None,
    ) -> list[tuple[str, str | None]]:
        """여러 건 취소 → (주문번호, 실패 사유|None) 목록(입력 순서). HL은 게이트웨이
        cancel_orders로 **한 요청**에 묶고(요청 한도, 사용자 2026-09-28), LS는 한 건씩(cancel).
        모르는 번호는 사유만. HL 성공 건도 응답으로 닫지 않고 취소 통보(sz)로 닫는다(cancel과 같음).
        accounts = 번호별 LS 계좌(결정 73 — 같은 번호가 계좌마다 겹치므로 아는 쪽은 넘긴다;
        HL·모름은 None). 안 넘기면 번호가 한 계좌에만 열려 있을 때만 찾는다(검토 10-13 G2: 주식
        HTS 주문과 선물 선주문이 같은 번호로 함께 열려 있으면 둘 다 "unknown"으로 건너뛰던 길)."""
        if accounts is not None and len(accounts) != len(order_ids):
            raise ValueError("cancel_many: accounts 길이가 order_ids와 다름")
        if venues is not None and len(venues) != len(order_ids):
            raise ValueError("cancel_many: venues 길이가 order_ids와 다름")
        errs: list[str | None] = [None] * len(order_ids)
        hl_ids: list[str] = []
        hl_pos: dict[str, int] = {}
        for i, oid in enumerate(order_ids):
            acct = accounts[i] if accounts is not None else None
            venue = venues[i] if venues is not None else None  # 주문 키의 거래소(결정 92)
            order = self.order_book.order(oid, acct, venue)
            if order is None:
                errs[i] = f"unknown order {oid}"
            elif order.intent.venue is Venue.LS:
                try:
                    await self.cancel(oid, account=self.order_book.account_of(order.intent),
                                      venue=Venue.LS)
                except Exception as exc:  # noqa: BLE001 - 건별 사유
                    errs[i] = str(exc)
            else:
                hl_ids.append(oid)
                hl_pos[oid] = i
        if hl_ids:
            assert self._hl is not None
            errors = await self._hl.cancel_orders(hl_ids)
            for oid, err in zip(hl_ids, errors, strict=True):
                errs[hl_pos[oid]] = err
                order = self.order_book.hl_order(oid)
                if err is not None and order is not None:  # 성공 건은 취소 통보(sz)가 닫는다
                    self._record_reject(order.intent, err, kind="취소", order_id=oid)
        return list(zip(order_ids, errs, strict=True))

    async def update_leverage(
        self, underlying: Underlying, leverage: int, *, is_cross: bool
    ) -> None:
        """HL 레버리지·마진모드 변경 — 수동주문창 §1-3. 성공 후 상세 재조회로 캡션 갱신."""
        if self._hl is None:
            raise RuntimeError("HL gateway not configured")
        await self._hl.update_leverage(underlying, leverage, is_cross=is_cross)
        self.hl_detail = await self._hl.get_position_details()  # 새 값 반영(포지션 있으면)

    # --- 시동 ---

    def _seed_session_from_env(self) -> None:
        """장중 재시작용 초기 세션(KP_SESSION_INIT=regular 등). JIF 수신 시 항상 JIF 우선.

        LS REST에는 '현재 장상태' 조회 TR이 없다 — 표준 운영은 **개장 전 시동**
        (JIF 카운트다운을 자연 수신). 미설정/미지 값이면 보수적 DEAD 유지.
        """
        from .domain.enums import SessionPhase

        raw = os.environ.get("KP_SESSION_INIT", "").strip().lower()
        if not raw:
            return
        try:
            self.session.seed_phase(SessionPhase(raw))
        except ValueError:
            import logging

            # 오타면 발주가 막힌 채 이유를 모른다 — 반드시 남긴다(DEAD 유지는 그대로).
            logging.getLogger("kp_arb.bootstrap").warning(
                "KP_SESSION_INIT=%r 알 수 없는 값 — 무시(세션 DEAD 유지, 발주 차단)", raw)

    def _mark_ws_dead(self, name: str) -> None:
        """WS 채널이 예외로 영구 중단됨 → 시동 실패와 같은 등급으로 /state에 실어 팝업.

        시세·체결통보가 끊긴 채 코어가 계속 돌면 판단·장부가 조용히 틀어진다(사용자 확정
        2026-09-03). 먼저 기록된 실패가 있으면 덮지 않는다.
        """
        if self.startup_load_error is None:
            self.startup_load_error = f"WS 채널({name}) 중단"

    def _wire(self) -> None:
        def fan_quote(quote: Quote) -> None:
            # 최신 호가판 보관(다단계 포함) 후 콜백 전달.
            self.quotes[(quote.underlying, quote.instrument, quote.market)] = quote
            if quote.instrument is Instrument.KR_STOCK and quote.market == "uni":
                self._note_stock_last(quote)
            # LS 호가 지연 계측 — UH1 한 건이 Quote 셋(uni/krx/nxt)으로 갈라져 오므로 주식은 uni만
            if quote.market != "hl" and not (
                    quote.instrument in (Instrument.KR_STOCK, Instrument.KR_ETF)
                    and quote.market != "uni"):
                self._note_ls_quote_lag(quote.ts)
            for handler in self.on_quote:
                handler(quote)

        def fan_trade(tick: TradeTick) -> None:
            self.trades[(tick.underlying, tick.instrument, tick.market)] = tick.price
            if tick.instrument is Instrument.KR_STOCK and tick.change_pct is not None:
                self.stock_change_pct[(tick.underlying, tick.market)] = tick.change_pct
            if tick.instrument in (Instrument.KR_STOCK, Instrument.KR_ETF) and tick.market in (
                    "krx", "nxt"):
                # 통합 체결(US3) 한 스트림이 거래소명으로 krx/nxt로 갈려 온다(DESIGN-ls-xing §9) —
                # "통틀어 마지막"(uni)은 어느 거래소든 가장 최근 체결
                self.trades[(tick.underlying, tick.instrument, "uni")] = tick.price
            if tick.market == "hl":
                self.hl_trades.setdefault(tick.underlying, deque(maxlen=HL_TRADES_KEEP)).append(
                    hl_trade_row(tick))
                if tick.ts:  # 수신 지연 계측(2026-09-15) — 10초마다 한 줄, 최대 0.3초 넘으면 경고
                    import logging as _lg
                    import time as _t

                    now = _t.time()
                    summary = self._hl_lag.add(now * 1000.0 - tick.ts, now)
                    if summary is not None:
                        n, avg, mx = summary
                        lvl = _lg.WARNING if mx > 300 else _lg.INFO
                        _lg.getLogger("kp_arb.bootstrap").log(
                            lvl, "HL 체결 수신 지연 — 10분 %d건 평균 %.0fms 최대 %.0fms "
                            "(거래소 체결시각 대비, PC 시계 오차 포함)", n, avg, mx)
            for handler in self.on_trade:
                handler(tick)

        def fan_expected(expected: ExpectedPrice) -> None:
            self.expected_prices[(expected.underlying, expected.instrument)] = expected.price
            if (expected.instrument is Instrument.KR_STOCK
                    and expected.change_pct is not None):
                self.stock_exp_change_pct[expected.underlying] = expected.change_pct
            for handler in self.on_expected:
                handler(expected)

        def apply_fill(fill: Fill) -> None:
            if not self._fill_symbol_ok(fill):
                return  # 종목이 장부 주문과 다른 통보 — 반영 안 함(위에서 에러 로그)
            self.order_book.on_fill(fill)
            for handler in self.on_fill:  # OrderBook 반영 뒤라 상태 조회가 안전
                handler(fill)

        def apply_event(event: OrderEvent) -> None:
            order = self.order_book.on_order_event(event)
            if event.kind in ("cancel", "reject") and order is not None:
                self._record_cancel(order)  # LS 취소·거부 통보 → 취소내역(주문 리스트 '취소' 행)
            elif event.kind == "cancel_reject":
                # 취소가 거부됨 = 원주문이 그새 체결(또는 이미 취소)됐다 — 상태는 체결 통보가 정리.
                # 운영 실측 2026-09-30 #3908: 이걸 취소 확정으로 읽어 헤지가 빠졌었다
                order_log.logger_for(Venue.LS).warning(
                    "취소 거부 통보 #%s (원주문 #%s) — 원주문은 그대로(이미 체결·취소), "
                    "체결 통보로 정리. rejcode=%s", event.order_id, event.org_order_id or "-",
                    event.body.get("rejcode", "-"))
            # 원달러선물 동시호가 대응 — 주식선물 신규주문이면 대응주문 발주(실행중일 때만).
            action = self.fx_auction.decide(
                kind=event.kind, org_order_id=event.org_order_id, body=event.body)
            if action is not None:
                import logging as _lg2
                _lg2.getLogger("kp_arb.fx_auction").info("대응 발주 결정 %s", action)
                task = asyncio.create_task(self._place_fx_hedge(action))
                self._bg.add(task)
                task.add_done_callback(self._bg.discard)

        # 종목·월물 시세(주식 US3·UYS·호가 1·VI_, 주식선물 JH0·YJC, 원달러 FC9·YF9)는 전략이 쓰는
        # 것만 refresh_quote_plan(DESIGN-ls-xing §9, 2026-10-23)이 등록·해제한다. 여기서는 프레임
        # 해석용 선물 코드 대응과 종목과 무관한 고정분(JIF·통보·CUR)만.
        self._stock_ws.register_futures_codes(self.futures_symbols)
        self._stock_ws.register_futures_codes(
            self.next_futures_symbols, instrument=Instrument.KR_STOCK_FUTURE_NEXT)
        self._stock_ws.subscribe_market_status()
        self._stock_ws.subscribe_stock_fills()
        if self._fx_months:
            # 원달러선물 체결(FC9, 1호가 포함) — 공통설정이 고른 월물 하나만(§9). 구 FC0는
            # 2026-06-23 폐지돼 8/7~9/3 거부(10002)됐었음 — 선물계좌 토큰 WS(파생 그룹)로 등록한다.
            fx_ws = self._fx_ws()
            fx_ws.on_fx_price.append(self._apply_fx_price)
            fx_ws.on_fx_quote.append(self._apply_fx_quote)  # 1호가 — 자동M 환진입가
            fx_ws.on_fx_expected.append(self._apply_fx_expected)  # YF9 — 동시호가 주문
        # 원달러 현물환율(CUR) 실시간 — 주간 HL 환산 본선(엑셀 LS현물CUR). Naver는 백업.
        self._stock_ws.subscribe_fx_spot()
        self._stock_ws.on_fx_spot.append(self._apply_fx_spot)
        self._stock_ws.on_quote.append(fan_quote)
        self._stock_ws.on_trade.append(fan_trade)
        self._stock_ws.on_expected.append(fan_expected)
        self._stock_ws.on_market_status.append(self.session.on_market_status)
        self._stock_ws.on_vi.append(self._on_vi)
        self._stock_ws.on_price_limit.append(self._on_price_limit)  # JX0(결정 91)
        self._stock_ws.on_fill.append(apply_fill)
        self._stock_ws.on_order_event.append(apply_event)
        # xing(같은 객체가 두 자리)은 재연결 재동기도 두 계좌 — "선물" 훅을 안 거니 라벨로 범위를
        # 넓힌다(검토 2026-10-13 ★6: 결정 68 ①의 부작용으로 선물 계좌 재동기가 빠졌었음)
        same = self._deriv_ws is self._stock_ws
        self._stock_ws.on_reconnect.append(
            lambda: self._on_ws_reconnect("xing" if same else "주식"))
        if self._deriv_ws is not None:
            self._deriv_ws.subscribe_futures_fills()
            # xing은 한 객체가 주식·선물 두 자리에 들어온다(§2.2) — 훅을 또 걸면 통보 하나가 두 번
            # 처리된다(운영 사고 2026-10-12: 부분체결이 이중 반영돼 HL 약 80계약 초과 헤지). 같은
            # 객체면 주식 자리에 건 훅이 선물 통보도 받으니 여기서는 걸지 않는다.
            if self._deriv_ws is not self._stock_ws:
                self._deriv_ws.on_fill.append(apply_fill)
                self._deriv_ws.on_order_event.append(apply_event)
                self._deriv_ws.on_reconnect.append(lambda: self._on_ws_reconnect("선물"))
        if self._hl_ws is not None:
            def fan_mark(mark: Mark) -> None:
                for handler in self.on_mark:
                    handler(mark)

            def fan_funding(underlying: Underlying, rate: float) -> None:
                for handler in self.on_funding:
                    handler(underlying, rate)

            self._hl_ws.subscribe_marks()
            self._hl_ws.subscribe_bbo()     # 최우선호가+잔량 → on_quote(HL_PERP)
            self._hl_ws.subscribe_l2book()  # 호가창 다단계(2호가~) — 페깅 N호가용
            self._hl_ws.subscribe_trades()  # 공개 체결(현재가) — 마크(1초)보다 빠름
            def store_mark(mark: Mark) -> None:  # 마크+오라클 저장(B — 잔고표)
                self.hl_mark[mark.underlying] = mark

            def store_funding(underlying: Underlying, rate: float) -> None:  # 펀딩률 저장(B)
                self.hl_funding_rate[underlying] = rate

            self._hl_ws.on_mark.append(fan_mark)
            self._hl_ws.on_mark.append(store_mark)
            self._hl_ws.on_quote.append(fan_quote)
            self._hl_ws.on_trade.append(fan_trade)
            self._hl_ws.on_funding.append(fan_funding)
            self._hl_ws.on_funding.append(store_funding)
            self._hl_ws.on_fill.append(apply_fill)  # HL 체결 → OrderBook (oid로 매칭)
            # 체결 후 마진·청산가·펀딩·(외부)포지션은 조회로만 얻음 → 디바운스 재조회(§실시간 A)
            self._hl_ws.on_fill.append(lambda _f: self._schedule_hl_refresh())
            self._hl_ws.on_order_update.append(self._on_hl_order_update)  # 취소 등 실시간
            self._hl_ws.on_reconnect.append(lambda: self._on_ws_reconnect("HL"))

    async def load_instruments(self) -> None:
        """종목정보 조회·보관 — 시동 1회 (§5.10). HL 조회 실패는 **예외로 올린다**
        (시동 필수 로드 — 사용자 확정 2026-09-03: 소수자릿수 없이는 HL 주문 수량이 어긋남).

        HL: metaAndAssetCtxs → szDecimals·maxLeverage·code (포지션 없어도 앎).
        주식선물: 코드·만기(t8401 기조회) + 승수 10 / 주식: 승수 1.
        """
        hl_meta: dict[Underlying, dict[str, Any]] = {}
        if self._hl is not None:
            hl_meta = dict(await self._hl.get_instrument_meta())
        for u in Underlying:
            m = hl_meta.get(u, {})
            self.instruments[(u, Instrument.HL_PERP)] = InstrumentInfo(
                underlying=u, instrument=Instrument.HL_PERP,
                code=str(m.get("code", "")), multiplier=1.0,
                sz_decimals=m.get("sz_decimals"), max_leverage=m.get("max_leverage"))
            for (fu, inst), code in self.futures_codes.items():  # 근·차근(§5.11)
                if fu is u:
                    self.instruments[(u, inst)] = InstrumentInfo(
                        underlying=u, instrument=inst, code=code, multiplier=10.0,
                        expiry=self.futures_expiry.get((u, inst)))
            self.instruments[(u, Instrument.KR_STOCK)] = InstrumentInfo(
                underlying=u, instrument=Instrument.KR_STOCK, multiplier=1.0)

    async def _startup_init(self) -> None:
        """시동 초기화 — 종목→종목정보→잔고→포지션→주문 **순차**. 한 작업이라도 실패하면 그 작업명을
        ``self.startup_load_error``에 남기고 즉시 중단한다(예외는 던지지 않음 — 코어는 살아
        /state로 실패를 알리고, 메인창이 "…재접속하세요" 팝업 후 종료).

        온디맨드 재조회는 ``refresh_snapshot``(재연결 경로) — 이쪽은 시동 1회 전용.
        """
        import logging
        import time as _t

        log = logging.getLogger("kp_arb.bootstrap")
        t_stage = _t.perf_counter()  # 시동 계측: 단계마다 걸린 초를 로그에(2026-09-14)

        def took() -> str:
            nonlocal t_stage
            now = _t.perf_counter()
            s = f"{now - t_stage:.1f}s"
            t_stage = now
            return s

        # 1) 종목 — 근월물 누락은 bootstrap_live가 미리 판정(startup_load_error 설정).
        if self.startup_load_error is not None:
            log.error("시동 로드 실패: %s", self.startup_load_error)
            return
        log.info("시동 로드 OK: 종목 (주식선물 근월물 %d종, 차근월물 %d종)",
                 len(self.futures_symbols), len(self.next_futures_symbols))
        # 1-2) 종목정보 — HL 소수자릿수·최대레버리지(없으면 HL 주문 수량 반올림이 어긋남).
        try:
            await self.load_instruments()
            log.info("시동 로드 OK: 종목정보 (HL %s) %s",
                     "조회됨" if self._hl is not None else "미사용", took())
        except Exception:  # noqa: BLE001 - 실패는 기록만 하고 중단(팝업 유도)
            self.startup_load_error = "종목정보(HL 소수자릿수·레버리지)"
            log.error("시동 로드 실패: 종목정보", exc_info=True)
            return

        accounts = (Account.KR_STOCK, Account.KR_DERIV)
        positions: list[Position] = []
        balances: dict[Account, float] = {}
        open_orders: list[TrackedOrder] = []
        # 유령 정리 대상은 미체결 조회가 실제로 된 계좌만(refresh_snapshot과 같은 규칙, 2026-09-09)
        reconciled: set[Account | None] = set()
        # 2) 잔고
        try:
            for account in accounts:
                balances[account] = await self._gw.get_balance(account)
            log.info("시동 로드 OK: 잔고 (%d계좌) %s", len(balances), took())
        except Exception:  # noqa: BLE001 - 실패는 기록만 하고 중단(팝업 유도)
            self.startup_load_error = "잔고"
            log.error("시동 로드 실패: 잔고", exc_info=True)
            return
        # 3) 포지션
        try:
            for account in accounts:
                positions.extend(await self._gw.get_positions(account))
            if self._hl is not None:
                hl_pos, self.hl_detail = await self._hl.get_positions_and_details()
                positions.extend(hl_pos)
                reconciled.add(None)  # HL(계좌 없음) 정리 대상
                for u, lev in (await self._hl.get_leverage_settings()).items():
                    d = self.hl_detail.setdefault(u, {})
                    d.setdefault("leverage", lev["leverage"])
                    d.setdefault("leverage_cross", lev["leverage_cross"])
            log.info("시동 로드 OK: 포지션 (%d건) %s", len(positions), took())
        except Exception:  # noqa: BLE001
            self.startup_load_error = "포지션"
            log.error("시동 로드 실패: 포지션", exc_info=True)
            return
        # 4) 주문(미체결)
        try:
            for account in accounts:
                open_orders.extend(await self._gw.get_open_orders(account))
                if self._gw.open_orders_supported(account):
                    reconciled.add(account)
            if self._hl is not None:
                open_orders.extend(await self._hl.get_open_orders())
            log.info("시동 로드 OK: 주문 (미체결 %d건) %s", len(open_orders), took())
        except Exception:  # noqa: BLE001
            self.startup_load_error = "주문"
            log.error("시동 로드 실패: 주문", exc_info=True)
            return

        self.order_book.load_snapshot(
            positions=positions, balances=balances, open_orders=open_orders,
            reconcile_accounts=reconciled,
        )
        log.info("시동 로드 완료 — 종목·잔고·포지션·주문 전부 OK")

    async def start(self) -> None:
        """최초 스냅샷 → 세션 초기값(옵션) → WS 결선 → 실시간 수신 시작(재연결 포함)."""
        import logging
        import time as _t

        from . import since_start

        t0 = _t.perf_counter()
        await self._startup_init()  # 종목→종목정보→잔고→포지션→주문 순차(실패 시 load_error)
        if self.startup_load_error is not None:
            # 로드 실패 — WS 결선·상시 조회 생략(사용자가 곧 재접속). 서버는 /state로 실패 알림.
            return
        t_load = _t.perf_counter() - t0
        self._seed_session_from_env()
        await self._seed_initial_prices()  # 구독 **전** 현재가 초기값 — 실시간이 안 와도 빈칸 방지
        # 시동 계측(2026-09-14): 어느 구간이 느린지 한 줄로 — 로드(LS·HL REST)/초기값/프로세스 기준
        logging.getLogger("kp_arb.bootstrap").info(
            "시동 소요 — 로드 %.1fs + 초기값 %.1fs = %.1fs (프로세스 시작 후 %.1fs)",
            t_load, _t.perf_counter() - t0 - t_load, _t.perf_counter() - t0, since_start())
        self._wire()
        # 시동 REST 조회들은 **순차 실행** — 동시에 나가면 서버 계정당 초당 한도에
        # 걸려 일부(t1901 등)가 실패한다(운영 실측). 환율 폴링은 그 뒤에 시작.
        self._tasks = [asyncio.create_task(self._startup_queries())]
        # 무한 배경 기록/조회 — wait()(스트리밍 소진 대기) 대상이 아니라 aux로 둔다.
        # 괴리 CSV(1초 기록)는 2026-10-23 중단(DESIGN-ls-xing §9) — LS 호가창을 더 받지 않는다
        self._aux_tasks = [asyncio.create_task(self._prev_funding_loop())]
        if self._fx_futures is not None:  # 라이브 구성 — 하나고시 현물환 조회(결정 70)
            self._aux_tasks.append(asyncio.create_task(self._hana_spot_loop()))
        # run 자체가 아니라 **팩토리(.run)**를 넘긴다 — 재시작 때 새 코루틴을 만들어야 하므로.
        self._tasks.append(asyncio.create_task(
            self._guarded_ws("주식", self._stock_ws.run, self._mark_ws_dead)))
        # xing은 한 객체가 두 자리(§2.2) — 같은 객체면 주식 자리에서 이미 돌고 있다(훅도 _wire에서
        # 한 번만, 2026-10-12)
        if self._deriv_ws is not None and self._deriv_ws is not self._stock_ws:
            self._tasks.append(
                asyncio.create_task(
                    self._guarded_ws("선물", self._deriv_ws.run, self._mark_ws_dead))
            )
        if self._hl_ws is not None:
            self._tasks.append(asyncio.create_task(
                self._guarded_ws("HL", self._hl_ws.run, self._mark_ws_dead)))
        if self._hl_ws_post is not None:
            # 주문 WS가 영구 중단돼도 시동 실패 등급은 아니다 — HTTP로 계속 보내므로 on_dead 없음
            self._tasks.append(asyncio.create_task(
                self._guarded_ws("HL 주문", self._hl_ws_post.run)))

    def usdkrw_effective(self, now: datetime | None = None) -> tuple[float | None, str]:
        """판정용 환율(HL 환산·실시간 Sprd·역산가)과 출처 — exec 결정 47(사용자 확정 2026-09-28).
        · 07:30 전: (None, "계산불가") — 계산 자체를 안 한다.
        · 외환선물 우선시간 **안**: 선물 역산현물가("선물역산")만. 없으면 계산불가(현물이 있어도).
        · **밖**: LS 현물환("현물") → 선물 역산현물가("선물역산") → 계산불가.
        계산불가면 자동M은 주문만 안 낸다(세트 중지 아님, exec §4 G0)."""
        moment = now if now is not None else datetime.now()
        if moment.time() < self.calendar.fx_calc_start:
            return None, "계산불가"
        in_window = self.in_fx_fut_window(moment.time())
        if not in_window and self.usdkrw_spot is not None:
            return self.usdkrw_spot, "현물"
        if self.usdkrw_theory is not None:
            return self.usdkrw_theory, "선물역산"
        return None, "계산불가"

    def _fx_ws(self) -> LSWebSocketClient:
        """원달러선물 실시간이 붙는 채널 — 선물 토큰 WS가 따로 있으면 그쪽, 아니면 주식(xing은 한
        객체)."""
        return self._deriv_ws if self._deriv_ws is not None else self._stock_ws

    async def refresh_quote_plan(self, inp: QuotePlanInput) -> list[tuple[str, str]]:
        """LS 실시간 구독을 계획(DESIGN-ls-xing §9)에 맞춘다 — 차이만 등록·해제. 돌려주는 값 =
        지금 계획 전체. 원달러선물(FC9/YF9)은 그 채널이 따로면 그쪽에."""
        wanted = plan(inp)
        if self._hl_ws is not None:
            # HL 호가·체결(bbo·l2Book·trades)도 같은 종목 체크로(§9, 사용자 2026-11-19). LS 적용이
            # 실패해도 HL은 맞도록 먼저. 뗀 종목의 마지막 호가·체결 값은 LS처럼 지우지 않는다
            # (사용자 2026-11-19: 전략은 '적'을 눌러야 돌고 그때 새 데이터를 받는다).
            self._hl_ws.apply_symbols(inp.symbols_on)
        fx_ws = self._fx_ws()
        if fx_ws is self._stock_ws:
            await self._stock_ws.apply_plan(wanted)
        else:
            await self._stock_ws.apply_plan([sub for sub in wanted if sub[0] not in FX_PLAN_TRS])
            await fx_ws.apply_plan([sub for sub in wanted if sub[0] in FX_PLAN_TRS])
        self.quote_plan = wanted
        return wanted

    def _apply_fx_expected(self, code: str, price: float) -> None:
        """원달러선물 예상체결가(YF9) 수신 → 월물별 보관(동시호가 주문이 읽는다)."""
        if price > 0:
            self.fx_futures_expected[code] = price

    def _apply_fx_price(self, code: str, price: float) -> None:
        """원달러선물 현재가 수신 → 월물별 저장 + **최근월물만** 환율이론가(현물환산) 갱신.
        차근월물은 저장만 한다(§9.1 — 헤지 월물 선택용). WS(FC9/DC0)·예비 조회 공용.
        이론가는 현재가·1호가 셋의 평균이 바탕(2026-09-15) — 호가가 아직 없으면 계산불가."""
        if price <= 0:
            return
        self.fx_futures_price[code] = price  # 근·차근 모두 최신가 보관
        if self._fx_futures is None or code != self._fx_futures[0]:
            return  # 차근월물 등은 환율이론가에 안 먹인다(최근월물 기준 유지)
        self.usdkrw_futures = price
        self._recompute_fx_theory()
        for handler in self.on_fx:
            handler()

    def _apply_fx_spot(self, rate: float) -> None:
        """원달러 현물환율(CUR) 실시간 수신 → HL 환산 본선 환율. Naver 백업은 이걸로 억제."""
        import time as _t

        if rate <= 0:
            return
        if self._spot_ls is None:  # 첫 수신만 기록 — 틱마다 X
            import logging

            logging.getLogger("kp_arb.bootstrap").info(
                "LS 현물환율(CUR) 수신 시작 %.2f (이전 출처: %s)", rate,
                self.usdkrw_spot_src or "없음")
        self._spot_ls = rate
        self._fx_spot_ts = _t.monotonic()
        self._resolve_spot()
        for handler in self.on_fx:
            handler()

    def _apply_hana_spot(self, rate: float) -> None:
        """하나고시 조회값 저장 → 출처 재판정(결정 70)."""
        if rate <= 0:
            return
        self._spot_hana = rate
        self._resolve_spot()
        for handler in self.on_fx:
            handler()

    def _resolve_spot(self) -> None:
        """현물환 출처 고르기(사용자 2026-10-14 exec 결정 70, 2026-10-16 정정): 시동 뒤 LS CUR를
        받기 전까지 = 하나고시, **CUR를 받는 순간부터 LS — 09:00 전이라도**. 한 번 LS로 넘어가면 그
        뒤로는 계속 LS(하나고시 조회도 끝). 둘 다 없으면 없음. 출처가 바뀔 때만 로그.
        (옛 "09:00 전엔 CUR를 받아도 하나고시"는 결정 70 ①의 오독 — 사용자: "9시 이전까지는 LS CUR가
        들어올 때까지 하나고시를 사용하란 거였지".)"""
        if self._spot_ls is not None:
            self._spot_ls_took_over = True
            value, src = self._spot_ls, "LS"
        elif self._spot_hana is not None:
            value, src = self._spot_hana, "하나고시"
        else:
            value, src = None, None
        if src != self.usdkrw_spot_src:
            import logging

            logging.getLogger("kp_arb.bootstrap").info(
                "현물환 출처 %s → %s (%s)", self.usdkrw_spot_src or "없음", src or "없음",
                f"{value:.2f}" if value is not None else "-")
        self.usdkrw_spot, self.usdkrw_spot_src = value, src

    def hana_spot_needed(self) -> bool:
        """지금 하나고시를 조회해야 하는가 — LS가 아직 출처가 된 적 없을 때(결정 70)."""
        return not self._spot_ls_took_over

    async def _hana_spot_loop(self) -> None:
        """하나고시 조회 루프(결정 70) — 시동 직후 한 번, 그 뒤 하나고시가 출처인 동안 10초마다.
        LS가 출처가 되면(CUR 첫 수신) 조회를 그만두고 끝난다(사용자: "LS로 넘어가면 하나고시
        조회는 하지 않는다" — 재시동 전까지 다시 안 씀). 조회 실패는 첫 번만 기록."""
        import logging

        from .gateways.fx_spot import fetch_usdkrw_spot

        log = logging.getLogger("kp_arb.bootstrap")
        failed = False
        while True:
            self._resolve_spot()  # LS 전환은 CUR 틱에서 — 여기선 "이미 LS면 조회 종료" 판정만
            if not self.hana_spot_needed():
                log.info("현물환 출처가 LS로 넘어감 — 하나고시 조회 종료")
                return
            spot = await fetch_usdkrw_spot()
            if spot is None:
                if not failed:
                    log.warning("하나고시 현물환 조회 실패(네이버) — 재시도 계속, 그동안 %s",
                                "LS 값" if self._spot_ls is not None else "현물환 없음")
                failed = True
            else:
                failed = False
                self._apply_hana_spot(spot)
            await asyncio.sleep(FX_HANA_POLL_S)

    async def _fx_loop(self) -> None:
        """환율 예비 갱신 — 시동 직후 초기값 + 30초 간격 확인 조회(t2111).

        본선은 WS(주간 FC9 / 야간 DC0 — FC0는 2026-06 폐지) 실시간이고, 이 루프는
        WS가 조용할 때(체결 없음·미실측 필드 불일치)의 안전망이다. 주간(08~16시)만 —
        통화선물 주간장 08:45~15:45를 넉넉히 감싼 조회 창(사용자 확인 2026-09-14).
        """
        import logging
        from datetime import datetime

        if self._fx_futures is None:
            return
        log = logging.getLogger("kp_arb.bootstrap")
        failures = 0
        # (옛 2초 대기 삭제 2026-09-14: t2111이 한도 표에 없어 근거 없는 기본 2회에 막혔던 것.
        #  공식 한도 10회를 표에 넣어 시동 초기값(월물 2건) 직후 바로 조회해도 안 걸린다.)
        # (하나고시 현물환은 _hana_spot_loop가 따로 — 결정 70, 2026-10-14.)
        while True:
            now = datetime.now()
            # 주간장 밖(시장 시간표 fx_futures, 특별일 덮어쓰기 포함) — 마지막 값 유지
            if not self.calendar.is_open("fx_futures", now):
                await asyncio.sleep(60.0)
                continue
            try:
                # 월물은 돌 때마다 다시 읽는다 — 공통설정에서 도중에 바뀔 수 있다(2026-09-28)
                picked = self._fx_futures
                if picked is not None:  # 통화선물 주간장 예비 갱신(고른 월물)
                    price = await self._gw.get_fx_futures_price(picked[0])
                    if price is not None:
                        self._apply_fx_price(picked[0], price)
                failures = 0
            except Exception:  # noqa: BLE001
                failures += 1
                if failures == 1:  # 반복 실패는 첫 번째만 기록
                    log.warning("원달러선물 시세(t2111) 조회 실패 — 재시도 계속",
                                exc_info=True)
            await asyncio.sleep(30.0)

    # --- 괴리 보드 (DESIGN §6.1 — 모니터·전략 공용) ---

    def stock_futures_theory(
        self, underlying: Underlying,
        instrument: Instrument = Instrument.KR_STOCK_FUTURE,
    ) -> float | None:
        """주식선물 이론가 = 기초 주식 현재가 × (1 + r × 잔존일/365), r = 공통설정 주식선물 이자율
        (기본 3.0%), 배당 무시. 월물(근|차근)별 만기(둘째 목요일).

        기초가는 **통합(uni, NXT 포함) 우선, 없으면 KRX** — 엑셀(RTD)과 동일 기준.
        (ETF 이론가의 기초는 KRX 전용 유지 — 거래소 iNAV 기준과 일치시키기 위함.)
        """
        from datetime import date

        base = self.stock_last(underlying)
        ym = self.futures_expiry.get((underlying, instrument))
        if base is None or ym is None:
            return None
        return carry_theory(
            base, days_to_expiry(ym, "EQ", date.today()), self._carry.stock_futures
        )

    def _best_quote(
        self, underlying: Underlying, instrument: Instrument
    ) -> tuple[float | None, float | None]:
        """통합(uni)·KRX·NXT 중 최우선호가 (매도가, 매수가) — 실제 체결 가능한 호가."""
        candidates = [
            q for m in ("uni", "krx", "nxt")
            if (q := self.quotes.get((underlying, instrument, m))) is not None
        ]
        if not candidates:
            return None, None
        return (min(q.ask for q in candidates), max(q.bid for q in candidates))

    def stock_last(self, underlying: Underlying) -> float | None:
        """기초 주식 "현재가" = **통합 1호가 가중값**(사용자 2026-10-27 — 주식 체결 구독을 끊어
        시세 지연을 막음; 오후 "통합호가 하나로", DESIGN-ls-xing §9). 통합 호가(UH1, market "uni"
        — KRX+NXT 합친 1호가와 통합 잔량)에서 `매수1 + (매도1 − 매수1) × 매수1잔량/(매도1잔량 +
        매수1잔량)`을 1원 반올림(theory.quote_price — 한쪽 호가만 있으면 그쪽, 둘 다 없으면 None).
        **주식 동시호가(장전·장마감, CB 포함)나 그 종목 VI 중엔 그 직전의 가중값**(사용자 2026-10-28
        "직전 가중값으로 수정" — 처음 표의 "예상체결가 사용"을 바꿈) — 직전 값이 없으면(시동 직후)
        None. 호가가 없으면 None(체결 때 남던 마지막 값은 더 없다 — 이론가·판정 보류)."""
        if self._stock_paused(underlying):
            return self._stock_last_before_pause.get(underlying)
        q = self.quotes.get((underlying, Instrument.KR_STOCK, "uni"))
        if q is None:
            return None
        v = quote_price(q.bid, q.ask, q.bid_qty, q.ask_qty)
        if v is not None:  # 멈추기 직전 값 — 수신 때뿐 아니라 읽을 때도 최신으로
            self._stock_last_before_pause[underlying] = v
        return v

    def _stock_paused(self, underlying: Underlying) -> bool:
        """주식 호가가 멈춘(단일가) 구간 — 주식 시장 동시호가(장전·장마감), 서킷브레이커(발동~회복
        동시호가 종료 = 주식 시장 정지 표시, §8) 또는 그 종목 VI. 단일가 호가로 가중값을 내면 안
        된다(사용자 2026-10-28 — 전엔 서킷이 빠져 있었음)."""
        return (self.session.stock_auction() or self.stock_halted()
                or self.stock_vi(underlying))

    def _note_stock_last(self, quote: Quote) -> None:
        """통합 호가 수신 때 "직전 가중값" 갱신 — 동시호가·VI 중에 온 호가는 안 쓴다(그 직전 값
        유지)."""
        if self._stock_paused(quote.underlying):
            return
        v = quote_price(quote.bid, quote.ask, quote.bid_qty, quote.ask_qty)
        if v is not None:
            self._stock_last_before_pause[quote.underlying] = v

    def stock_last_market(self, underlying: Underlying, market: str) -> float | None:
        """주식 종목 상태(체결쏴 주식, 결정 80)의 "현재가" = **그 거래소(krx/nxt) 1호가 가중값** —
        통합 호가(UH1)가 거래소별 잔량을 실어 와 Quote 셋(uni/krx/nxt)으로 갈라지므로 그 거래소
        Quote에 stock_last와 같은 식을 쓴다. 호가가 멈춘(동시호가·VI) 구간엔 통합 직전 가중값.
        그 거래소 호가가 없으면(마감 뒤 KRX 등) None. (2026-11-04 — 10-27 주식 체결 구독 중단 뒤
        거래소별 체결가를 읽던 자리를 바꿈, DESIGN-auto-m-exec §7C.)"""
        if market == "uni":
            return self.stock_last(underlying)
        if self._stock_paused(underlying):
            return self._stock_last_before_pause.get(underlying)
        q = self.quotes.get((underlying, Instrument.KR_STOCK, market))
        if q is None:
            return None
        return quote_price(q.bid, q.ask, q.bid_qty, q.ask_qty)

    @staticmethod
    def _levels(
        quote: Quote | None,
    ) -> tuple[list[tuple[float, float]], list[tuple[float, float]]]:
        """Quote에서 (매수호가창, 매도호가창) — 다단계 없으면 1호가 단일 단계로 축약."""
        if quote is None:
            return [], []
        bids = list(quote.bids) if quote.bids else [(quote.bid, quote.bid_qty or 1.0)]
        asks = list(quote.asks) if quote.asks else [(quote.ask, quote.ask_qty or 1.0)]
        return bids, asks

    def _ls_depth_quote(
        self, underlying: Underlying, instrument: Instrument
    ) -> Quote | None:
        """국내 호가창 Quote — 통합(uni, NXT 포함) 우선 → KRX → NXT."""
        for m in ("uni", "krx", "nxt"):
            q = self.quotes.get((underlying, instrument, m))
            if q is not None:
                return q
        return None

    def set_hl_aggregation(
        self, u: Underlying, n_sig_figs: int | None, mantissa: int | None = None
    ) -> None:
        """HL 호가단위 머지 변경 — WS 구독 취소 후 재구독 (시세 화면 콤보에서 호출).

        머지 중엔 est-pr·호가창이 머지 호가 기준이 된다(1호가 표시는 bbo 원시 유지).
        """
        if self._hl_ws is not None:
            self._hl_ws.set_l2_aggregation(u, n_sig_figs, mantissa)

    def hl_merge_active(self, u: Underlying) -> tuple[int | None, int | None] | None:
        """HL 현재 적용 호가단위 머지(nSigFigs, mantissa) — 스냅샷용. HL WS 없으면 None."""
        return None if self._hl_ws is None else self._hl_ws.l2_aggregation(u)

    def ls_feed_ok(self) -> bool:
        """LS 채널(주식·선물 WS 또는 xing 세션)이 연결 상태인가 — 자동M G0-1(2026-09-29 운영 사고:
        xing COM 스레드가 멈춰 LS 조회·주문·실시간이 전부 섰는데 HL선이 계속 발주). 끊김·COM 정지
        (xing_ws 심장박동 감시가 '처리 멈춤'으로 표시 — 끊김과 구분, 사용자 2026-10-23)면 False.
        무데이터 유휴는 보지 않는다(점심·한산 구간 오판 방지)."""
        clients = [c for c in (self._stock_ws, self._deriv_ws) if c is not None]
        return bool(clients) and all(c.status.usable for c in clients)

    def hl_feed_ok(self) -> bool:
        """HL 채널(WS)이 연결 상태인가 — 자동M G0-1(사용자 2026-10-01: 어느 한쪽이라도 끊기면 나가
        있는 선주문 취소 후 대기). LS와 같이 연결 여부만 본다."""
        return self._hl_ws is not None and self._hl_ws.status.connected

    def ws_statuses(self) -> list[WsStatus]:
        """살아있는 WS 채널들의 현황(메인창 표·주문 안전차단 Phase 8-6용).

        LS 주식·LS 선물·HL 순. 없는 채널(키 미설정 등)은 건너뛴다. xing은 소켓이 하나라 주식·선물
        자리에 같은 객체가 들어가므로 **같은 객체는 한 줄만**(운영 PC 실측 2026-09-29: 'LS xing'이
        수신 건수까지 같은 채 두 줄로 보임).
        """
        clients = [self._stock_ws, self._deriv_ws, self._hl_ws, self._hl_ws_post]
        seen: set[int] = set()
        out: list[WsStatus] = []
        for c in clients:
            if c is None or id(c) in seen:
                continue
            seen.add(id(c))
            out.append(c.status)
        return out

    def pair_signal(
        self, u: Underlying, instrument: Instrument,
        entry_qty: int, exit_qty: int, *, hl_bbo_clip: bool = False,
    ) -> tuple[float | None, float | None]:
        """est 기반 진입/청산 스프레드(소수) — 주문 화면 표시·판정 루프 공용 (§6.2).

        hl_bbo_clip=True(체결쏴만 켠다 — exec 결정 95): HL 호가창에서 더 새로운 bbo가 이미 지나간
        호가를 걸러 낸 뒤 est(`disparity.bbo_clip`). 기본은 호가창 그대로.

        진입 = HL매수d(est) − 국내매수d(1호가 maker) / 청산 = HL매도d(est) − 국내매도d.
        est는 각 블록 수량(국내 단위)을 HL 계약으로 환산(주식 1:1, 선물 1:10)해 산정 —
        진입은 entry_qty, 청산은 exit_qty(1회주문수량 진입/청산 분리, 사용자 확정).
        국내 기준가: 선물 = 선물이론가, 주식 = 자기 현재가 (§6.1).
        """
        quote = self.quotes.get((u, Instrument.HL_PERP, "hl"))
        if quote is None:
            return None, None
        ratio = 10.0 if instrument.is_stock_future else 1.0
        hl_bids: Sequence[tuple[float, float]] = quote.bids or []
        hl_asks: Sequence[tuple[float, float]] = quote.asks or []
        if hl_bbo_clip:
            hl_bids, hl_asks = bbo_clip(hl_bids, hl_asks, quote.bbo_bid, quote.bbo_ask,
                                        quote.depth_ts, quote.bbo_ts)
        est_bid = (est_price(hl_bids, entry_qty * ratio)
                   if entry_qty > 0 else None)
        est_ask = (est_price(hl_asks, exit_qty * ratio)
                   if exit_qty > 0 else None)
        fx, _ = self.usdkrw_effective()
        stock = self.stock_last(u)
        base = (self.stock_futures_theory(u, instrument)
                if instrument.is_stock_future else stock)
        if fx is None or stock is None or base is None:
            return None, None
        kr_ask, kr_bid = self._best_quote(u, instrument)
        hl_bid_d = disp(est_bid * fx if est_bid is not None else None, stock)
        hl_ask_d = disp(est_ask * fx if est_ask is not None else None, stock)
        kr_bid_d = disp(kr_bid, base)
        kr_ask_d = disp(kr_ask, base)
        entry = (hl_bid_d - kr_bid_d
                 if hl_bid_d is not None and kr_bid_d is not None else None)
        exit_ = (hl_ask_d - kr_ask_d
                 if hl_ask_d is not None and kr_ask_d is not None else None)
        return entry, exit_

    def est_pair_prices(
        self,
        u: Underlying,
        instrument: Instrument,
        kr_qty: int,
        entry_threshold: float,
        exit_threshold: float,
    ) -> tuple[float | None, float | None, float | None, float | None]:
        """est-pr(HL taker가)와 역산 LS maker 주문가 — 보드 표시용 (DESIGN §6.2-4).

        kr_qty는 **국내 수량**(주식 쌍=주, 선물 쌍=계약 — 주문 화면 1회주문수량과
        같은 의미). HL 환산: 주식 1:1, 선물 1계약=10계약 (§6.2-3).
        진입은 HL 매도라 매수 호가창, 청산은 매도 호가창.
        반환: (HL est 진입, HL est 청산 [USD], LS 주문가 진입, LS 주문가 청산 [원]).
        기준값은 소수(0.0006 = 0.06%).
        """
        quote = self.quotes.get((u, Instrument.HL_PERP, "hl"))
        if quote is None or kr_qty <= 0:
            return None, None, None, None
        hl_qty = float(kr_qty) * (
            10.0 if instrument.is_stock_future else 1.0)
        est_bid = est_price(quote.bids or [], hl_qty)   # 진입: HL 매도 → 매수호가
        est_ask = est_price(quote.asks or [], hl_qty)   # 청산: HL 매수 → 매도호가
        fx, _ = self.usdkrw_effective()
        stock = self.stock_last(u)
        base = (self.stock_futures_theory(u, instrument)
                if instrument.is_stock_future else stock)
        px_entry = px_exit = None
        if fx is not None and stock is not None and base is not None:
            hl_bid_d = disp(est_bid * fx if est_bid is not None else None, stock)
            hl_ask_d = disp(est_ask * fx if est_ask is not None else None, stock)
            kr_ask, kr_bid = self._best_quote(u, instrument)  # maker 보정용 1호가
            if hl_bid_d is not None:
                raw = maker_price_for_spread(base, hl_bid_d, entry_threshold)
                tick = tick_for(instrument, raw)
                px_entry = maker_cap(Side.BUY, floor_to_tick(raw, tick),
                                     kr_ask, kr_bid, tick)
            if hl_ask_d is not None:
                raw = maker_price_for_spread(base, hl_ask_d, exit_threshold)
                tick = tick_for(instrument, raw)
                px_exit = maker_cap(Side.SELL, ceil_to_tick(raw, tick),
                                    kr_ask, kr_bid, tick)
        return est_bid, est_ask, px_entry, px_exit

    def disparity_board(
        self, kr_qty: int
    ) -> dict[tuple[Underlying, Instrument], PairBoard]:
        """HL vs 국내 상대별 괴리·진입/청산 스프레드 (DESIGN §6.1). 신호는 **est-price 기반**.

        kr_qty = 발주 국내 수량(주식=주/선물=계약). HL 수량 = kr_qty × (SF 10 / 주식 1).
        진입/청산 = HL 쪽은 그 수량만큼 호가창을 쓸어담은 est가, 국내 쪽은 **1호가**(2026-10-23부터
        LS 호가는 1호가만 받는다 — DESIGN-ls-xing §9)의 괴리차. 수량 0이면 스프레드 None.
        """
        board: dict[tuple[Underlying, Instrument], PairBoard] = {}
        fx, _ = self.usdkrw_effective()
        fees = {
            Instrument.KR_STOCK: self._fees.stock,
            Instrument.KR_STOCK_FUTURE: self._fees.stock_future,
            Instrument.KR_STOCK_FUTURE_NEXT: self._fees.stock_future,  # 차근 동일 수수료
            Instrument.KR_ETF: self._fees.etf,
        }
        for u in Underlying:
            stock = self.stock_last(u)
            hl_bids, hl_asks = self._levels(self.quotes.get((u, Instrument.HL_PERP, "hl")))
            # HL 현재가(체결) 괴리 — 엑셀 시세!AD열(메인 I22)
            hl_px = self.trades.get((u, Instrument.HL_PERP, "hl"))
            hl_last = disp(
                hl_px * fx if hl_px is not None and fx is not None else None, stock)
            # 주식 쌍의 기준가 = 자기 현재가 (HL disp가 이미 주식 현재가 대비 —
            # 옛 엑셀 현대차 행 AE62/AF62 패턴). 방향은 A(주식 매수+HL 숏) 전용(공매도 금지).
            targets: list[tuple[Instrument, float | None]] = [
                (Instrument.KR_STOCK, stock),
            ]
            if u in self.futures_symbols:
                targets.append((Instrument.KR_STOCK_FUTURE, self.stock_futures_theory(u)))
            if u in self.next_futures_symbols:  # 차근 행 — 진입·청산·est 모두 차근 기준(§5.11)
                targets.append((Instrument.KR_STOCK_FUTURE_NEXT, self.stock_futures_theory(
                    u, Instrument.KR_STOCK_FUTURE_NEXT)))
            if u in self.etf_symbols:
                targets.append((Instrument.KR_ETF, self.etf_theory_price(u)))
            for instrument, base in targets:
                mult = 10.0 if instrument.is_stock_future else 1.0
                hl = est_side_disp(hl_bids, hl_asks, kr_qty * mult, stock, fx)
                kr_bids, kr_asks = self._levels(self._ls_depth_quote(u, instrument))
                kr = est_side_disp(kr_bids, kr_asks, float(kr_qty), base)
                kr_last_px = (self.trades.get((u, instrument, "uni"))
                              or self.trades.get((u, instrument, "krx")))
                spread = pair_spread(hl, kr)
                board[(u, instrument)] = PairBoard(
                    hl=hl, kr=kr, spread=spread,
                    hl_last=hl_last, kr_last=disp(kr_last_px, base),
                    net_entry=net_entry(spread, fees[instrument]),
                    net_exit=net_exit(spread),
                )
        return board

    async def _seed_initial_prices(self) -> None:
        """구독 **전** 현재가 초기값 채우기 (사용자 원칙 2026-09-03).

        실시간은 장 종료 후 재시동·구독 거부·피드 장애로 안 올 수 있다. 그렇다고 현재가를
        0/None으로 두면 괴리·est·주문가가 전부 빈칸이 된다. 그래서 WS 결선 전에 REST로 마지막
        가격을 먼저 채운다: 주식·주식선물(t1102/t8402) → 원달러선물 근·차근(t2111, 시간대 무관 —
        밤 재시동도 마지막 체결가로 시작) → 현물환율(하나은행 고시, 실시간 CUR 오기 전 임시).
        실패는 로그만 남기고 계속(실시간이 오면 채워진다). 순차 호출 — 초당 한도 보호.
        """
        import logging
        import time as _t

        log = logging.getLogger("kp_arb.bootstrap")
        t0 = _t.perf_counter()
        await self._seed_prices()  # 주식·주식선물·ETF 현재가 → self.trades (실패 시 자체 경고)
        t_prices = _t.perf_counter() - t0
        fx_filled = 0
        for code, _ym in self._fx_months:
            try:
                price = await self._gw.get_fx_futures_price(code)
            except Exception:  # noqa: BLE001 - 초기값 실패는 기록만(실시간·예비 조회가 채움)
                log.warning("시동 초기값: 원달러선물 %s 현재가(t2111) 조회 실패", code,
                            exc_info=True)
                continue
            if price is not None and price > 0:
                self._apply_fx_price(code, price)
                fx_filled += 1
        if self._fx_futures is not None and self._spot_ls is None:  # 라이브 구성 — 시동 초기값
            try:
                from .gateways.fx_spot import fetch_usdkrw_spot

                spot = await fetch_usdkrw_spot()
            except Exception:  # noqa: BLE001 - 조회 실패는 루프가 다시
                spot = None
            if spot is not None:
                self._apply_hana_spot(spot)
        log.info("시동 초기값 채움 — 현재가 %d종, 원달러선물 %d/%d월물, 현물환율 %s "
                 "(현재가 %.1fs, 전체 %.1fs)",
                 len(self.trades), fx_filled, len(self._fx_months),
                 self.usdkrw_spot_src or "없음", t_prices, _t.perf_counter() - t0)

    async def _seed_prices(self) -> None:
        """장중 체결이 오기 전(개장 전·애프터·한산 종목) 현재가 초기값 — 스냅샷 1회.

        합성 체결(market="krx")로 흘려서 모니터·이론가가 같은 경로로 받는다.
        실시간 체결이 이미 온 종목은 덮지 않는다. (현대차처럼 체결이 뜸한 종목의
        이론가 기초가 확보 — 운영 실측에서 나온 보강)
        """
        import logging

        try:
            infos = await self._gw.get_price_infos()
        except Exception:  # noqa: BLE001 - 초기값 없이도 실시간은 정상
            logging.getLogger("kp_arb.bootstrap").warning(
                "초기 가격 스냅샷 실패 — 실시간 체결만 사용", exc_info=True
            )
            return
        snapshot = {k: v.price for k, v in infos.items() if v.price is not None and v.price > 0}
        # 가격제한폭(상한가·하한가, 결정 91)은 같은 응답에서 — 주식은 하루 고정, 선물은 JX0가 갱신
        futures = (Instrument.KR_STOCK_FUTURE, Instrument.KR_STOCK_FUTURE_NEXT)
        for (u, inst), info in infos.items():
            if info.upper and info.lower:
                self.price_limits[(u, inst)] = PriceLimits(
                    upper=info.upper, lower=info.lower,
                    source="t8402" if inst in futures else "t1102")
        if self.price_limits:
            logging.getLogger("kp_arb.bootstrap").info(
                "시동 초기값: 가격제한폭(하한~상한) %s",
                {f"{u.value}/{i.value}": f"{lim.lower:,.0f}~{lim.upper:,.0f}"
                 for (u, i), lim in self.price_limits.items()})
        for (u, inst), price in snapshot.items():
            if inst is Instrument.KR_STOCK:
                # 동시호가·VI 중에 켜면 "직전 가중값"이 없다 — 조회한 현재가(마지막 체결가)를
                # 직전 값으로(사용자 2026-10-28 "2번이 더 좋다"). 접속매매 호가가 이미 왔으면 그쪽.
                self._stock_last_before_pause.setdefault(u, price)
            key = (u, inst, "krx")
            if key in self.trades:
                continue  # 실시간이 먼저 왔으면 그쪽 우선
            self.trades[key] = price
            tick = TradeTick(underlying=u, instrument=inst, price=price,
                             ts=0.0, market="krx")
            for handler in self.on_trade:
                handler(tick)

    async def _load_etf_refs(self) -> bool:
        """ETF 이론가 고정 입력 조회 1회 시도. 전부 확보되면 True."""
        import logging

        try:
            self.etf_theory.update(await self._gw.get_etf_refs())
        except Exception:  # noqa: BLE001 - 이론가 없이도 나머지는 정상
            logging.getLogger("kp_arb.bootstrap").warning(
                "ETF 이론가 입력 조회 실패", exc_info=True
            )
        return not (set(self.etf_symbols) - set(self.etf_theory))

    async def _etf_refs_retry_loop(self) -> None:
        """미확보 ETF 이론가 입력을 30초 간격으로 재시도 — t1901 간헐 500 대응(실측).

        시동 1차 시도에서 실패한 종목이 있으면 하루 종일 이론가가 비는 대신,
        확보될 때까지(최대 약 10분) 다시 조회한다.
        """
        import logging

        for attempt in range(1, 21):
            await asyncio.sleep(30.0)
            if await self._load_etf_refs():
                logging.getLogger("kp_arb.bootstrap").info(
                    "ETF 이론가 입력 확보 완료 (재시도 %d회째)", attempt
                )
                return

    def etf_theory_price(self, underlying: Underlying) -> float | None:
        """ETF 이론가(ETF 이론가.md §1) — 모니터·전략 공용. 시간대는 세션으로 판단.

        - 정규장/장전: 전일NAV × (1 + 배율 × 기초 KRX 등락률[drate, §2]) — KRX 기준(§4-1)
        - 그 외(애프터·시간외): 당일종가NAV × (1 + 배율 × 애프터 등락률) —
          애프터 현재가는 통합(uni, NXT) 체결, 당일종가는 KRX 마지막 체결.
        """
        from .domain.enums import SessionPhase

        inputs = self.etf_theory.get(underlying)
        rate_krx = self.stock_change_pct.get((underlying, "krx"))
        phase = self.session.phase_for(underlying)
        if phase is SessionPhase.PRE_OPEN:
            # 동시호가: 체결이 없으므로 기초 **예상등락률**(UYS) 우선 (문서 §1 동시이론가)
            exp_rate = self.stock_exp_change_pct.get(underlying)
            return theory_regular(inputs, exp_rate if exp_rate is not None else rate_krx)
        if phase is SessionPhase.REGULAR:
            return theory_regular(inputs, rate_krx)
        base_close = self.trades.get((underlying, Instrument.KR_STOCK, "krx"))
        base_after = self.trades.get((underlying, Instrument.KR_STOCK, "uni"))
        return theory_after(inputs, rate_krx, base_close, base_after)

    async def _prev_funding_loop(self) -> None:
        """직전 확정 펀딩률을 15분 간격 REST 조회 — 모니터 '펀딩전' 표시용(코어 보관)."""
        hl = self._hl
        if hl is None or not hasattr(hl, "get_prev_funding"):
            return  # 목/HL 미연결 — 펀딩전 없음
        while True:
            for u in Underlying:
                try:
                    self.hl_funding_prev[u] = await hl.get_prev_funding(u)
                except Exception:  # noqa: BLE001 - 표시용, 실패해도 계속
                    pass
            await asyncio.sleep(900.0)  # 펀딩 주기(1시간)의 1/4

    async def _startup_queries(self) -> None:
        """시동 일괄 조회를 순서대로 — ETF 이론가 입력 → 초기 가격 → 상시 루프.

        순차 실행은 서버 계정당 초당 한도 충돌 방지(실측). 이후 환율 예비 조회와
        미확보 ETF 재시도는 병행 루프로.
        """
        complete = await self._load_etf_refs()
        # 잔고 조회 '기준' 행 — 시동 실조회 1회(LS 2건·HL 1건, 같은 순차 줄에서). 보기용 복사본.
        await self.load_balance_baseline()
        # 현재가 초기값은 start()가 구독 전에 이미 채웠다(_seed_initial_prices).
        if complete:
            await self._fx_loop()
        else:
            await asyncio.gather(self._fx_loop(), self._etf_refs_retry_loop())

    @staticmethod
    async def _guarded_ws(
        name: str, make_run: Callable[[], Coroutine[Any, Any, None]],
        on_dead: Callable[[str], None] | None = None,
    ) -> None:
        """WS 하나가 죽어도 전체를 멈추지 않고, **run()이 정상 반환하면 재시작(재연결)**한다.

        run() 내부는 예외 끊김만 재연결하고, **서버 graceful close(async for 정상 종료)는
        반환**한다 — HL은 배포·유휴로 graceful close가 흔해 그대로 두면 영구 끊김. 그 경우를
        여기서 재시작으로 이어붙인다(백오프 2초). **예외로 죽으면**(설정·인증 등) 원래대로 그
        채널만 포기한다(재시작 안 함 — 무한 재시도·폭주 방지). shutdown(취소)도 재시작 안 함.
        """
        import logging

        from .gateways.ls_ws import WSClosed

        log = logging.getLogger("kp_arb.bootstrap")
        while True:
            try:
                await make_run()
            except asyncio.CancelledError:
                raise  # 종료(shutdown) — 재시작 안 함
            except WSClosed:
                return  # 커넥터 명시 종료(테스트/셧다운) — 재시작 안 함
            except Exception:  # noqa: BLE001 - 채널 단위 격리(설정·인증 오류 등)
                log.exception("%s WS 중단 — 해당 채널 없이 계속", name)
                if on_dead is not None:
                    on_dead(name)  # 시세·체결통보가 끊긴 채 돌면 안 됨 → 팝업(재접속하세요)
                return
            # run() 정상 반환 = 서버 graceful close(끊김) → 재연결 위해 재시작
            log.warning("%s WS 끊김(정상종료) — 재연결", name)
            await asyncio.sleep(2.0)

    # --- 엔진 연결 (실시간 시세·포지션·잔고 → 전략 판단) ---

    def attach_engine(self, strategy: Strategy, *, risk: RiskManager | None = None) -> ArbEngine:
        """전략 엔진을 실시간 데이터에 연결해 돌려준다.

        - 포지션: OrderBook 실시간 값 (반복 조회 없음)
        - 주문: self.place (주문 등록 포함, venue 라우팅)
        - 시세: 국내 호가(on_quote)·HL 마크(on_mark)가 엔진 시장 상태로 흘러감
        """
        engine = ArbEngine(
            session=self.session,
            strategy=strategy,
            risk=risk,
            positions_provider=self.order_book.positions,
            place_fn=self.place,
        )
        self.on_quote.append(engine.on_quote)
        self.on_mark.append(engine.on_mark)
        return engine

    def _refresh_risk_state(self, engine: ArbEngine) -> None:
        """리스크 판단 상태를 실시간 값으로 갱신(레퍼런스 유무·계좌 잔고)."""
        engine.risk_state = RiskState(
            reference_available={
                u: reference_instrument(self.session.session_for(u)) is not None
                for u in Underlying
            },
            account_available_funds={
                a: self.order_book.balance(a)
                for a in (Account.KR_STOCK, Account.KR_DERIV)
            },
            hl_margin_ratio=None,  # HL 마진비율은 안 쓴다(사용자 2026-09-09) — 옛 전략 루프 관문용
        )

    async def run_strategy_loop(
        self, engine: ArbEngine, *, interval_s: float = 1.0, max_cycles: int | None = None
    ) -> None:
        """전략을 주기적으로 실행. 매 주기: 리스크 상태 갱신 → 3종목 판단·주문."""
        cycles = 0
        while max_cycles is None or cycles < max_cycles:
            self._refresh_risk_state(engine)
            await engine.run_once()
            cycles += 1
            await asyncio.sleep(interval_s)

    async def wait(self) -> None:
        await asyncio.gather(*self._tasks)

    async def stop(self) -> None:
        for task in (*self._tasks, *self._aux_tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, *self._aux_tasks, return_exceptions=True)
        self._tasks = []
        self._aux_tasks = []
        for close in self.closers:  # xing COM 스레드 종료 등
            try:
                close()
            except Exception:  # noqa: BLE001 - 종료 중 오류는 로그만
                import logging

                logging.getLogger("kp_arb.bootstrap").warning("종료 정리 실패", exc_info=True)


async def bootstrap_live(
    session: object, *, config_path: str | None = None
) -> LiveSystem:
    """라이브(모의/실전) 조립 — 취급 종목은 config.yaml, 비밀은 keyring/env.

    HL 비밀 미등록 시 LS-only로 동작.
    """
    from .config import ConfigError, default_secrets, load_config
    from .gateways.hl_live import HLSdkGateway
    from .gateways.hl_ws import HLWebSocketConnector

    config = load_config(config_path) if config_path else load_config()
    etf_symbols = config.etf_symbols()
    accounts = LSAccounts.load()
    import logging as _logging

    _blog = _logging.getLogger("kp_arb.bootstrap")
    # 시장 시간표(DESIGN-market-hours) — 특별 개장일이면 시동 로그에 한 줄(메인은 /state로 팝업)
    calendar = MarketCalendar.from_config(config)
    _today = date.today()
    if calendar.special_name(_today):
        _blog.warning("특별 개장일 %s — %s (사용자 입력 시각은 자동으로 안 바뀜)",
                      calendar.special_name(_today), calendar.describe(_today))
    # LS 접근은 xingAPI 하나(DESIGN-ls-xing.md): COM 세션 하나(로그인은 여기서 1회, 끊기면
    # XingRealClient가 ensure_login으로 다시). OpenAPI REST/WS 경로·KP_LS_API 스위치는
    # 2026-11-09 제거(사용자 "REST 쓰는 곳 없으면 제거해").
    import time as _time_mod
    from pathlib import Path

    from .config import XingCredentials
    from .gateways.xing import XingGateway
    from .gateways.xing_com import Win32ComFactory, XingSession

    xing_creds = XingCredentials.load()
    # 설치 폴더를 DLL 탐색 경로에(실서버 공동인증 모듈 — 운영 PC 2006 실측 2026-09-28)
    xing_session = XingSession(Win32ComFactory(xing_creds.path),
                               Path(xing_creds.path) / "Res")
    await xing_session.start()
    _t_login = _time_mod.perf_counter()
    xing_accounts = await xing_session.login(
        xing_creds.host, xing_creds.port, xing_creds.user_id, xing_creds.password,
        xing_creds.cert_password, xing_creds.server_type)
    _blog.info("xing 로그인 %.2fs — 계좌 %d개 %s", _time_mod.perf_counter() - _t_login,
               len(xing_accounts), [a[:4] + "…" for a in xing_accounts])
    gateway: LSApiGateway = XingGateway.from_session(
        xing_session, accounts, res_dir=Path(xing_creds.path) / "Res")
    # 주식선물 근·차근 월물 자동 조회(만기 롤오버 대응, §5.11) 후 게이트웨이 재조립.
    # 조회 실패·월물 누락은 아래 startup_symbol_error가 "종목" 로드 실패로 판정한다.
    try:
        import time as _time

        from . import since_start as _since

        _t_master = _time.perf_counter()
        _fut_rows = await gateway.fetch_futures_master()
        # 조회 원본(진단) + 시동 계측: 토큰 발급 + 마스터 수신에 걸린 초, 프로세스 기준 초
        _blog.info("t8401 주식선물 마스터 %d행 수신 (%.1fs, 프로세스 시작 후 %.1fs)",
                   len(_fut_rows), _time.perf_counter() - _t_master, _since())
        months = select_months(
            _fut_rows, calendar.close_time("stock_futures", _today), count=2)
    except Exception:  # noqa: BLE001 - 조회 실패는 종목 로드 실패(팝업)로 이어진다
        _blog.warning("주식선물 월물(t8401) 조회 실패", exc_info=True)
        months = {}
    futures_symbols: dict[Underlying, str] = {}
    next_futures_symbols: dict[Underlying, str] = {}
    futures_expiry: dict[tuple[Underlying, Instrument], int] = {}
    for u, picked in months.items():
        # 시동 시 종목별 월물 목록을 반드시 남긴다 — 차근 누락 원인(부분 응답·롤 직후) 확인용
        _blog.info("주식선물 월물 %s: %s", u.value,
                   ", ".join(f"{ym}={code}" for code, ym in picked))
        if picked:
            futures_symbols[u], futures_expiry[(u, Instrument.KR_STOCK_FUTURE)] = picked[0]
        if len(picked) > 1:
            next_futures_symbols[u] = picked[1][0]
            futures_expiry[(u, Instrument.KR_STOCK_FUTURE_NEXT)] = picked[1][1]
    if not futures_symbols:
        _blog.warning("주식선물 월물 0개 — 종목 로드 실패로 처리")
    # 원달러선물 근·차근 월물 (환율이론가=최근월물 + 헤지 월물선택용 §9.1) — 실패해도 시동 계속
    fx_futures = None
    fx_months: list[tuple[str, int]] = []
    try:
        from datetime import datetime

        fx_months = select_usd_futures_months(
            await gateway.fetch_commodity_master(), datetime.now(),
            calendar.close_time("fx_futures", _today), count=2)
        fx_futures = fx_months[0] if fx_months else None
    except Exception:  # noqa: BLE001 - 환율이론가 없이 계속(HL 괴리만 빈값)이되, 실패는 남긴다
        _blog.warning("원달러선물 월물(commodity) 조회 실패 — 환율이론가 빈값", exc_info=True)
    if fx_months:
        _blog.info("원달러선물 월물 로드: %s", [c for c, _ in fx_months])
    else:
        _blog.warning("원달러선물 월물 0개 — 환율이론가·FX 대응주문 대상 없음")
    from .gateways.xing import XingGateway as _XingGateway

    gateway = _XingGateway.from_session(
        xing_session, accounts, res_dir=Path(xing_creds.path) / "Res",
        futures_symbols=futures_symbols, etf_symbols=etf_symbols,
        next_futures_symbols=next_futures_symbols)

    # HL 슬롯 — 비밀(HL_AGENT_KEY/HL_ACCOUNT_ADDRESS) 없으면 LS-only.
    hl_gateway = None
    hl_ws = None
    hl_ws_post: HLWsPostClient | None = None
    try:
        hl_gateway = HLSdkGateway.from_secrets(symbols=config.hl_symbols())
        hl_ws = HLWebSocketClient(
            HLWebSocketConnector(), symbols=config.hl_symbols(),
            max_reconnects=1_000_000, reconnect_backoff_s=2.0,
        )
        if config.hl_ws_post:  # 주문 전송 WS(DESIGN-hl-ws-post) — 별도 연결, 미접속이면 HTTP
            from .gateways.hl_ws_post import HLWsPostConnector

            hl_ws_post = HLWsPostClient(HLWsPostConnector(), reconnect_backoff_s=2.0)
            if not hl_gateway.attach_ws_post(hl_ws_post):
                hl_ws_post = None
        else:
            _blog.info("HL 주문 전송: HTTP(config hl_ws_post=false)")
        _hl_addr = str(default_secrets().get("HL_ACCOUNT_ADDRESS"))
        hl_ws.subscribe_user_fills(_hl_addr)
        hl_ws.subscribe_order_updates(_hl_addr)  # 취소·자동취소 실시간 → OrderBook 정합
    except ConfigError:
        pass

    # xing 실시간 하나가 주식·선물 계좌 통보·시세를 다 받는다 — 두 자리에 같은 객체(§2.2)
    from .gateways.xing_ws import XingRealClient

    _xs, _xc = xing_session, xing_creds

    async def ensure_login() -> None:
        """끊기면 2초 간격으로 재로그인 — 자격은 메모리의 XingCredentials(로그에 안 남김)."""
        while not _xs.logged_in:
            try:
                await _xs.login(_xc.host, _xc.port, _xc.user_id, _xc.password,
                                _xc.cert_password, _xc.server_type)
            except Exception as exc:  # noqa: BLE001 - 재시도(서버 점검 등)
                _blog.warning("xing 재로그인 실패 — 2초 뒤 재시도: %s", exc)
                await asyncio.sleep(2.0)

    # 시세 원문 기록(임시 진단, DESIGN-ls-xing §8, 2026-10-02) — 공통설정 "시세 원문 기록"으로
    # 켜고 끈다(기본 끔, 코어가 시동·저장 때 set_quote_probe로 반영). 꺼진 채 만들어 둔다.
    # logs/probe/quote_trade_YYYYMMDD.jsonl(배포판은 exe 옆), 5일 지난 파일은 시동 때 삭제
    from .logs import base_dir
    from .quote_probe import QuoteProbe

    probe = QuoteProbe(base_dir() / "logs" / "probe")
    xing_real = XingRealClient(
        xing_session, ensure_login=ensure_login, etf_symbols=etf_symbols,
        status=WsStatus(venue="LS", name="LS xing", kind="시세/주문", expects_stream=True),
        reconnect_backoff_s=2.0, probe=probe, account_numbers=accounts.numbers())
    stock_ws: LSWebSocketClient = xing_real
    deriv_ws: LSWebSocketClient | None = xing_real
    system = LiveSystem(
        gateway=gateway,
        order_book=OrderBook(),
        session=SessionService(),
        stock_ws=stock_ws,
        deriv_ws=deriv_ws,
        hl_gateway=hl_gateway,
        hl_ws=hl_ws,
        hl_ws_post=hl_ws_post,
        futures_symbols=futures_symbols,
        etf_symbols=etf_symbols,
        futures_expiry=futures_expiry,
        next_futures_symbols=next_futures_symbols,
        fx_futures=fx_futures,
        fx_months=fx_months,
        carry_rates=config.carry_rates,
        fees=config.fees,
        fx_fut_window=(config.fx_fut_window.start, config.fx_fut_window.end),
        board_ref_qty=config.disparity.ref_qty,
        calendar=calendar,
    )
    system.closers.append(xing_real.stop)      # 실시간 루프 정지
    system.closers.append(xing_session.close)  # COM 스레드 종료
    # 종목 로드 판정 — 취급 종목(config.symbols)마다 주식선물 근·차근 월물 + 원달러선물 월물이
    # 있어야 한다. 하나라도 빠지면 "종목" 로드 실패 → 시동 초기화가 멈추고 메인창이 팝업
    # (하이닉스 근월물 누락·원달러 월물 0개가 여기 걸린다 — 2026-09-03 사용자 확정, 차근 포함).
    symbol_error = startup_symbol_error(config.symbols, futures_symbols, fx_months,
                                        next_futures_symbols)
    if symbol_error is not None:
        system.startup_load_error = symbol_error
        _blog.error("시동 로드 실패: %s", symbol_error)
    return system


def main() -> None:
    """모의 시동 스모크: 시동 → 스냅샷 출력 → N초 실시간 수신 → 종료."""
    import sys

    try:
        from dotenv import load_dotenv

        load_dotenv()
    except ImportError:
        pass
    seconds = float(sys.argv[1]) if len(sys.argv) > 1 else 20.0

    async def run() -> None:
        import aiohttp

        async with aiohttp.ClientSession() as http:
            from .strategy.noop import NoopStrategy

            system = await bootstrap_live(http)
            quotes = {"n": 0}
            marks: dict[str, float] = {}
            system.on_quote.append(lambda q: quotes.__setitem__("n", quotes["n"] + 1))
            system.on_mark.append(lambda m: marks.__setitem__(m.underlying.value, m.price))
            engine = system.attach_engine(NoopStrategy())
            await system.start()
            ob = system.order_book
            print(f"[snapshot] stock bal = {ob.balance(Account.KR_STOCK):,.0f}")
            print(f"[snapshot] deriv bal = {ob.balance(Account.KR_DERIV):,.0f}")
            print(f"[snapshot] positions = {ob.positions()}")
            print(f"[snapshot] open orders = {[o.order_id for o in ob.open_orders()]}")
            print(f"[live] {seconds:.0f}s 실시간 수신 + 전략 루프(Noop) ...")
            loop_task = asyncio.create_task(
                system.run_strategy_loop(engine, interval_s=1.0)
            )
            await asyncio.sleep(seconds)
            loop_task.cancel()
            state = engine.build_market_state(Underlying.SAMSUNG, ob.positions())
            print(f"[live] quotes received = {quotes['n']} / hl marks = {marks}")
            print(f"[live] MarketState(samsung): ref={state.reference_instrument} "
                  f"kr={state.reference_price_krw} hl={state.hl_mark_usd}")
            print(f"[live] session phase(samsung) = "
                  f"{system.session.phase_for(Underlying.SAMSUNG).value}")
            await system.stop()

    asyncio.run(run())


if __name__ == "__main__":
    main()
