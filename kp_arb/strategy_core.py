"""주문 화면(자동T/자동M) 코어 — 상태·검증·한도·주문 계획. 순수 로직, I/O 없음.

DESIGN §6.2 전면 개정 2026-07-22 (원본 주문화면0722.xlsx):
- 화면 2개: 자동T = HL-주식(동시 taker) / 자동M = HL-주식선물(LS maker→HL taker)
- 화면마다 entry 3세트 + exit 3세트, 1회주문수량은 화면당 1개(est-pr 공용)
- 수량 비율 고정: SF 1계약 = 주식 10주 = HL 10계약
화면은 명령 호출만("코어 하나 + 여러 화면" §12). LiveSystem 결합은 다음 단계.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import time as dtime
from enum import StrEnum

from .auction_order import AuctionScreen
from .auction_order import screen_from_dict as auction_from_dict
from .auto_m import AutoMScreen, autom_from_dict
from .domain.enums import Block, Instrument, Side, Underlying, Venue
from .nxt_open import NxtOpenScreen
from .nxt_open import screen_from_dict as nxt_open_from_dict
from .theory import in_time_window, parse_hhmm

FUTURES_SHARES_PER_CONTRACT = 10  # 주식선물 1계약 = 10주 = HL 10계약 (§6.2-3)
SET_COUNT = 3                     # entry/exit 각 세트 수


class ScreenKind(StrEnum):
    AUTO_T = "autoT"   # HL-주식 — 양쪽 동시 taker
    AUTO_M = "autoM"   # HL-주식선물 — LS 선주문(maker) → HL 후주문(taker)

    @property
    def counterpart(self) -> Instrument:
        return (Instrument.KR_STOCK if self is ScreenKind.AUTO_T
                else Instrument.KR_STOCK_FUTURE)


# Block(진입/청산)은 domain.enums로 옮김(auto_m와 공유) — 여기서 그대로 re-export.
__all__ = ["Block"]


# 운영시간 기본값 (§6.2-1, 문서 값). 세션 가드(JIF)와 별개의 화면 규칙.
OPERATING_WINDOWS: dict[ScreenKind, tuple[tuple[str, str], ...]] = {
    ScreenKind.AUTO_T: (("08:00", "08:50"), ("09:00", "15:30"), ("15:40", "20:00")),
    ScreenKind.AUTO_M: (("08:45", "15:35"),),
}


def in_operating_window(kind: ScreenKind, now: dtime) -> bool:
    """화면 운영시간(기본값) 안인가 — 밖이면 자동 주문 발생 금지 (§6.2-1)."""
    return any(
        in_time_window(now, parse_hhmm(start), parse_hhmm(end))
        for start, end in OPERATING_WINDOWS[kind]
    )


def parse_operating_hours(text: str) -> tuple[tuple[str, str], ...]:
    """설정창 운영시간 문자열 파싱 — "08:00-08:50,09:00-15:30" → 창 목록.

    형식이 틀리면 ValueError (설정 저장 시 거부). 빈 문자열은 빈 튜플(기본값 사용).
    """
    windows: list[tuple[str, str]] = []
    for part in text.split(","):
        chunk = part.strip()
        if not chunk:
            continue
        start, _, end = chunk.partition("-")
        parse_hhmm(start.strip())  # 형식 검증 (틀리면 ValueError)
        parse_hhmm(end.strip())
        windows.append((start.strip(), end.strip()))
    return tuple(windows)


def operating_windows_for(screen: ScreenState) -> tuple[tuple[str, str], ...]:
    """화면의 유효 운영시간 — 설정값(operating_hours) 우선, 없으면 기본값."""
    custom = screen.settings.operating_hours.strip()
    if custom:
        try:
            windows = parse_operating_hours(custom)
        except ValueError:
            windows = ()
        if windows:
            return windows
    return OPERATING_WINDOWS[screen.kind]


def in_screen_operating_window(screen: ScreenState, now: dtime) -> bool:
    """화면 설정 기준 운영시간 판정 — 판정 루프·주문 계획 공용."""
    return any(
        in_time_window(now, parse_hhmm(start), parse_hhmm(end))
        for start, end in operating_windows_for(screen)
    )


@dataclass
class SpreadSet:
    """세트 1개 (1st/2nd/3rd): 기준값·목표량·실행 상태·발주 누적 (§6.2-2)."""

    threshold: float | None = None  # 스프레드 기준값 (소수 — 0.006 = 0.6%)
    target_qty: int = 0             # 목표진입량 (국내 단위)
    running: bool = False           # 실행 버튼(토글) — 저장 시 복원 안 함
    fired_qty: int = 0              # 발주 주문수량 누적 (체결수량 아님 — §6.2-2)
    ls_order: bool = True           # LS주문 체크 — 해제 시 HL 주문만 (세트별)


@dataclass
class ScreenSettings:
    """설정창 값 (§6.2-4·6)."""

    kr_margin_ticks: int = 10        # taker 주문가 여유 — 국내 주문(틱)
    hl_margin_pct: float = 0.01      # taker 주문가 여유 — HL 주문(1% = 0.01)
    delay_ms: int = 500              # 자동M: 체결/거부/취소 후 재주문 딜레이
    pre_order_range_ticks: int = 0   # 자동M: 선주문진입범위(틱, 0=제한 없음)
    max_position: int = 0            # 종목보유최대수량 — 한 방향 최대(국내 단위)
    daily_limit_100m: float = 0.0    # 일거래한도(억) — 국내 매수+매도 대금. 0=미사용
    operating_hours: str = ""        # 운영시간 덮어쓰기 "08:00-08:50,..." (빈값=기본)


@dataclass
class ScreenState:
    """주문 화면 1개(자동T 또는 자동M)의 전체 상태."""

    kind: ScreenKind
    underlying: Underlying = Underlying.SK_HYNIX
    # 1회주문수량 — 진입/청산 별도(사용자 확정 2026-07-24). 적용 버튼으로 수시 변경.
    entry_per_qty: int = 0
    exit_per_qty: int = 0
    entry_sets: list[SpreadSet] = field(
        default_factory=lambda: [SpreadSet() for _ in range(SET_COUNT)])
    exit_sets: list[SpreadSet] = field(
        default_factory=lambda: [SpreadSet() for _ in range(SET_COUNT)])
    settings: ScreenSettings = field(default_factory=ScreenSettings)
    # 자동M 선물 월물 선택(§5.11, 사용자 확정 2026-09-03): "near"(근, 기본) | "next"(차근).
    # 자동T는 주식 상대라 무시된다.
    future_month: str = "near"

    @property
    def counterpart(self) -> Instrument:
        """이 화면의 국내 상대 상품 — 자동M은 월물 선택을 반영(근/차근), 자동T는 주식."""
        if self.kind is ScreenKind.AUTO_M and self.future_month == "next":
            return Instrument.KR_STOCK_FUTURE_NEXT
        return self.kind.counterpart

    def sets_of(self, block: Block) -> list[SpreadSet]:
        return self.entry_sets if block is Block.ENTRY else self.exit_sets

    def per_qty(self, block: Block) -> int:
        """블록별 1회주문수량 (est-pr·판정·주문 계획 공용)."""
        return self.entry_per_qty if block is Block.ENTRY else self.exit_per_qty


@dataclass
class DisconnectActions:
    """LS(xing) 접속 끊김 때 할 일 — 사용자가 고르는 세 가지(DESIGN-settings §2a, 2026-10-14)."""

    popup: bool = False     # 메인 창 팝업으로 알리고 재접속 안내
    telegram: bool = False  # 텔레그램 알림
    sound: bool = False     # 사운드 재생(알람 'WS 끊김' wav)


@dataclass
class AutoShutdown:
    """자동종료(DESIGN-settings §2b, 사용자 2026-11-10) — 설정 시각을 지나는 순간 메인이
    화면·코어까지 전부 종료. 판정·실행은 메인 창, 코어는 저장·노출만."""

    enabled: bool = False
    time: str = ""  # "HH:MM:SS"


DIVIDEND_MONTHS = ("near", "next")  # 주식선물 월물 키(최근·차근)


def default_dividend() -> dict[str, dict[str, float]]:
    """배당율 기본값 — 설정 종목 전부 최근·차근 0."""
    return {key: dict.fromkeys(DIVIDEND_MONTHS, 0.0) for key in QUOTE_SYMBOL_KEYS}


def apply_dividend(d: dict[str, dict[str, float]], raw: object) -> None:
    """`dividend` dict → 설정(DESIGN-settings §2, 2026-11-13). 없거나 dict가 아니면 그대로. 모르는
    종목·월물 키는 무시, 값은 0 이상의 수(소수; 1 이상이면 %를 그대로 보낸 것이라 거부)."""
    if not isinstance(raw, dict):
        return
    checked: list[tuple[str, str, float]] = []  # 전부 검사한 뒤 넣는다(반쯤 바뀐 채 거부 방지)
    for key in QUOTE_SYMBOL_KEYS:
        months = raw.get(key)
        if not isinstance(months, dict):
            continue
        for month in DIVIDEND_MONTHS:
            if month not in months:
                continue
            val = months[month]
            if isinstance(val, bool) or not isinstance(val, int | float):
                raise ValueError("배당율 값 오류")
            if val < 0 or val >= 1:
                raise ValueError("배당율은 0 이상 100% 미만")
            checked.append((key, month, float(val)))
    for key, month, q in checked:
        d.setdefault(key, dict.fromkeys(DIVIDEND_MONTHS, 0.0))[month] = q


def dividend_rate(d: dict[str, dict[str, float]], symbol_key: str, month: str) -> float:
    """종목키·월물("near"|"next")의 배당율(소수). 없으면 0."""
    try:
        return float(d.get(symbol_key, {}).get(month, 0.0) or 0.0)
    except (TypeError, ValueError):
        return 0.0


@dataclass
class BalanceWatch:
    """토탈잔고 감시(DESIGN-balance-watch.md, 사용자 2026-11-11) — 비교잔고배수 선을 넘으면
    텔레그램. 판정·전송은 코어(balance_watch_loop), 기준값은 저장 안 함(시동 값)."""

    enabled: bool = True  # 기본 켬(사용자 2026-11-11)
    step: int = 150       # 비교잔고배수(주 단위) — 켬이면 양의 정수. 기본 150(사용자 2026-11-11)


PRIORITY_WINDOWS = 4      # HL 우선수수료(IOC) 시간구간 수(DESIGN-hl-priority-fee §2)
_HMS_RE = re.compile(r"\d{2}:\d{2}:\d{2}")  # 구간 시각은 꼭 HH:MM:SS 두 자리씩(검토 11-17 L4)
P_PER_BP = 10_000         # 우선수수료 p = bp × 10,000(HL 문서: 수수료율 = p ÷ 100,000,000)
PRIORITY_BP_MAX = 10.0    # 수수료 입력 상한(bp) — 사용자 2026-11-18 "최대 10까지"(공식 상한 아님)
MANUAL_ORDER_SOURCE = "일반주문창"  # 우선수수료·IOC 제외 출처(사용자 2026-11-17)


@dataclass
class PriorityWindow:
    """HL 우선수수료(IOC) 시간구간 하나(DESIGN-hl-priority-fee §2) — 체크·시작·종료(HH:MM:SS)·
    수수료(bp)."""

    enabled: bool = False
    start: str = ""
    end: str = ""
    bp: float = 0.0


@dataclass
class HlPriorityFee:
    """시간구간 4개(공통, 종목 무관). 체크된 구간 안의 전략 HL 주문은 IOC + p(bp 0이면 IOC만)."""

    windows: list[PriorityWindow] = field(
        default_factory=lambda: [PriorityWindow() for _ in range(PRIORITY_WINDOWS)])


def apply_hl_priority_fee(h: HlPriorityFee, raw: object) -> None:
    """`hl_priority_fee` {windows: [{enabled, start, end, bp} × 4]} → 설정. 없거나 dict가 아니면
    그대로. 체크된 구간은 시각 둘 다 HH:MM:SS·start < end·bp ≥ 0이어야 하며 틀리면 ValueError
    (명령은 거부, 저장본 복원은 기본값). 구간 수가 4보다 적으면 나머지는 빈 구간."""
    if not isinstance(raw, dict):
        return
    rows = raw.get("windows")
    if not isinstance(rows, list) or len(rows) > PRIORITY_WINDOWS:
        raise ValueError("우선수수료 구간 값 오류")
    out: list[PriorityWindow] = []
    for i, r in enumerate(rows):
        if not isinstance(r, dict):
            raise ValueError(f"우선수수료 구간 {i + 1} 값 오류")
        enabled, start, end, bp = (r.get("enabled", False), r.get("start", ""), r.get("end", ""),
                                   r.get("bp", 0.0))
        if (not isinstance(enabled, bool) or not isinstance(start, str) or not isinstance(end, str)
                or isinstance(bp, bool) or not isinstance(bp, int | float)):
            raise ValueError(f"우선수수료 구간 {i + 1} 값 오류")
        start, end = start.strip(), end.strip()
        # NaN·inf는 다른 클라이언트 JSON으로 들어올 수 있다. 상한 10은 사용자 입력 한도(§2)
        if not math.isfinite(bp) or bp < 0 or bp > PRIORITY_BP_MAX:
            raise ValueError(f"구간 {i + 1} 수수료는 0~{PRIORITY_BP_MAX:g}(bp)")
        if enabled:
            if not (_HMS_RE.fullmatch(start) and _HMS_RE.fullmatch(end)):
                raise ValueError(f"구간 {i + 1} 시각은 HH:MM:SS 형식")
            if parse_hhmm(start) >= parse_hhmm(end):
                raise ValueError(f"구간 {i + 1}은 시작 < 종료(자정 넘김 없음)")
        out.append(PriorityWindow(enabled, start, end, float(bp)))
    while len(out) < PRIORITY_WINDOWS:
        out.append(PriorityWindow())
    h.windows = out


def priority_window_for(now: dtime, windows: list[PriorityWindow]) -> PriorityWindow | None:
    """지금 시각이 든 **첫** 체크 구간(start ≤ now < end), 없으면 None(= GTC). 순수."""
    for w in windows:
        if not w.enabled:
            continue
        try:
            if parse_hhmm(w.start) <= now < parse_hhmm(w.end):
                return w
        except ValueError:
            continue
    return None


def priority_p(bp: float) -> int | None:
    """bp → 우선수수료 p(정수). bp 0 이하면 None(IOC만, p 안 붙임 — 사용자 답 1)."""
    p = round(bp * P_PER_BP)
    return p if p > 0 else None


@dataclass
class SoundSetting:
    """알람 사운드 1종 — 재생 여부 + wav 파일 경로 (DESIGN-settings §2)."""

    enabled: bool = False
    path: str = ""


QUOTE_SYMBOL_KEYS: tuple[str, ...] = ("samsung", "sk_hynix", "hyundai")  # Underlying.value
DEFAULT_QUOTE_SYMBOLS: dict[str, bool] = {"samsung": True, "sk_hynix": True, "hyundai": False}


@dataclass
class GlobalSettings:
    """전체 공통설정 — 일일 한도 + 알람 (DESIGN-settings). core_state.json에 저장."""

    hl_daily_limit_usdc: float = 0.0  # HL 당일 체결액 한도(USDC). 0=무제한
    # 리스크 한도(DESIGN-settings §1a, 2026-10-21) — HL 주문 전용. 0 = 없음.
    hl_price_limit_pct: float = 0.0     # 주문가격한도 x(소수; 0.02 = 2%) — 오라클 대비
    hl_max_qty_per_order: float = 0.0   # 1회수량한도(HL 수량) — 이상이면 거부
    fx_carry_rate: float = 0.010      # 환율이론가 연이자율(기본 1.0%) — 원달러선물→현물 환산
    eq_carry_rate: float = 0.030      # 주식선물 이론가 연이자율(기본 3.0%)
    # 외환선물 우선시간 "HH:MM:SS"(exec 결정 47, 2026-09-28) — 이 안은 원달러선물 역산현물가만,
    # 밖은 LS 현물환 → 역산현물가. 옛 "현물환율 사용시간"(fx_spot_*, 뜻이 반대)은 키를 바꿔 버림.
    fx_fut_start: str = "08:45:00"
    fx_fut_end: str = "15:45:00"
    # 2구간 — 비우면 미사용. 두 구간 중 하나라도 안이면 "안".
    fx_fut_start2: str = ""
    fx_fut_end2: str = ""
    # 환율 역산현물가·환진입가·동시호가 대응주문에 쓸 원달러선물 월물 코드(DESIGN-settings §3,
    # 사용자 2026-09-28) — 빈 문자열 = 최근월물.
    fx_futures_code: str = ""
    # 시세 원문 기록(logs/probe, DESIGN-ls-xing §8 임시 진단) — 기본 끔(사용자 2026-10-02)
    quote_probe: bool = False
    # LS 실시간 구독 종목(DESIGN-ls-xing §9, 사용자 2026-10-23 안 A) — 체크된 종목만 등록, 끄면
    # 해제.
    # 자동M·NXT 개장 화면에서 종목을 다루면(적·설정·실행) 그 종목은 자동으로 켜진다. 기본 삼성·
    # 하이닉스 켬, 현대차 끔.
    quote_symbols: dict[str, bool] = field(default_factory=lambda: dict(DEFAULT_QUOTE_SYMBOLS))
    # LS 시세 지연 기준 N(초, DESIGN-quote-lag §4, 사용자 2026-12-02) — 현재 시세 지연(지연 − 최근
    # 30분 최소)이 이 값 이상이면 "지연 중". 0 = 판단 안 함. 0 또는 1초 이상만.
    quote_lag_limit_s: float = 1.5  # 기본 1.5초(사용자 2026-12-08, 전엔 2초)
    sound_fill: SoundSetting = field(default_factory=SoundSetting)   # 주문 체결 시
    sound_error: SoundSetting = field(default_factory=SoundSetting)  # 에러(발주 거부·실패)
    sound_ws: SoundSetting = field(default_factory=SoundSetting)     # WS 끊김
    # LS(xing) 접속 끊김 때 할 일(§2a) — 판정·행동은 메인 창, 코어는 저장·노출만
    ls_disconnect: DisconnectActions = field(default_factory=DisconnectActions)
    # 자동종료(§2b, 2026-11-10) — 판정·실행은 메인 창
    auto_shutdown: AutoShutdown = field(default_factory=AutoShutdown)
    # 토탈잔고 감시(DESIGN-balance-watch, 2026-11-11) — 판정·전송은 코어
    balance_watch: BalanceWatch = field(default_factory=BalanceWatch)
    # HL 우선수수료(IOC) 시간구간(DESIGN-hl-priority-fee, 사용자 2026-11-17) — 발주 길에서 코어가
    # 적용
    hl_priority_fee: HlPriorityFee = field(default_factory=HlPriorityFee)
    # 주식선물 배당율(DESIGN-settings §2, 사용자 2026-11-13) — {종목키: {near: q, next: q}}, 소수
    # (0.012 = 1.2%). 이론가에는 안 쓰고 체결쏴 주식선물 역산가·리스크방지, 동시호가 행 가격의
    # 기준값에 더한다. 월물 교체·배당락 뒤 값 변경은 사용자가 직접.
    dividend: dict[str, dict[str, float]] = field(default_factory=default_dividend)


@dataclass
class CoreState:
    """코어 전체 상태 — 화면 2개 + 공통 선택 + 공통설정."""

    screens: dict[ScreenKind, ScreenState] = field(default_factory=lambda: {
        ScreenKind.AUTO_T: ScreenState(kind=ScreenKind.AUTO_T),
        ScreenKind.AUTO_M: ScreenState(kind=ScreenKind.AUTO_M),
    })
    fx_month: str = "near"  # 환율 표시용 원달러선물 월물 선택: near/next (§6.2-7)
    settings: GlobalSettings = field(default_factory=GlobalSettings)  # 공통설정(한도·알람)
    # 자동M(정방향 3세트 + 체결쏴 공통설정) — DESIGN-auto-m(-exec). 실행 상태는 복원 안 함.
    autom: AutoMScreen = field(default_factory=AutoMScreen)
    # HL 호가단위 — 종목별 **고른 틱(USD 숫자)**. 단일 진실=코어, 재시동 때 다시 적용해 시세·
    # 일반주문·자동M 콤보가 마지막 선택을 유지한다(사용자 2026-09-07). 2026-10-27부터 틱으로 저장:
    # 전엔 [nSigFigs, mantissa]였는데 유효숫자 기준이라 가격이 자릿수를 넘으면(하이닉스 1,000달러)
    # 같은 값이 10배 틱이 됐다(사용자 "원래 가격대별로 호가단위가 있어야 함"). 가격대에 맞는
    # 인자는 코어 2초 루프(core_server.sync_hl_merge)가 고른다.
    hl_merge: dict[str, float] = field(default_factory=dict)
    # 옛 형식([nSigFigs, mantissa])으로 남아 있던 항목 — 첫 HL 가격이 오면 틱으로 바꿔 hl_merge로
    hl_merge_legacy: dict[str, list[int | None]] = field(default_factory=dict)
    # 오전 NXT 개장 매매(DESIGN-nxt-open.md) — 종목별 설정. 실행 상태는 복원 안 함.
    nxt_open: NxtOpenScreen = field(default_factory=NxtOpenScreen)
    # 동시호가 주문(DESIGN-auction-order.md §6) — 종목별 16행·월물·설정·HL 행↔주문번호. 예약실행은
    # 복원 안 함.
    auction: AuctionScreen = field(default_factory=AuctionScreen)


# --- 검증 ---
# 기준값 입력 가드(0 기준 경고·±1% 한계)는 제거 — 엑셀 수치는 예시였음 (사용자 확정 2026-07-24)

def validate_run(screen: ScreenState, block: Block, index: int) -> list[str]:
    """실행 버튼 켤 때 검증 — 위반 사유 목록(비면 통과)."""
    errors: list[str] = []
    if screen.per_qty(block) <= 0:
        errors.append("1회주문수량은 1 이상이어야 함")
    if screen.settings.max_position <= 0:
        errors.append("종목보유최대수량 설정 필요")
    target = screen.sets_of(block)[index]
    if target.target_qty <= 0:
        errors.append("목표진입량은 1 이상이어야 함")
    if target.threshold is None:
        errors.append("스프레드 기준값 필수")
    return errors


# --- 수량 (§6.2-3) ---

def hl_qty_for(counterpart: Instrument, kr_qty: int) -> int:
    """국내 수량 → HL 계약수: 주식 1주=1계약, 선물 1계약=10계약."""
    if counterpart.is_stock_future:  # 근·차근 공용
        return kr_qty * FUTURES_SHARES_PER_CONTRACT
    return kr_qty


def allowed_order_qty(
    block: Block,
    counterpart: Instrument,
    position_qty: int,
    per_order_qty: int,
    max_position: int,
) -> int:
    """이번 주문에 허용되는 국내 수량 — 보유최대수량 한도 (§6.2-3).

    - 주식: 0 ≤ 포지션 ≤ 최대 (공매도 금지 — exit은 보유분까지만)
    - 주식선물: |포지션| ≤ 최대 (잔고 없어도 ex부터 = 숏 스프레드 가능)
    """
    if block is Block.ENTRY:
        room = max_position - position_qty
    elif counterpart.is_stock_future:  # 근·차근 공용 — 빠지면 주식의 롱전용 규칙으로 잘못 흐름
        room = max_position + position_qty  # 매도: 포지션 - q ≥ -최대
    else:
        room = position_qty                 # 주식 매도는 보유분까지만
    return max(0, min(per_order_qty, room))


# --- 주문 계획 (§6.2-1·2) ---

@dataclass(frozen=True)
class Leg:
    """주문 계획 안의 거래소별 주문 하나(LS 또는 HL)."""

    venue: Venue
    side: Side
    qty: int  # 그 거래소 단위 수량 (LS=국내 단위, HL=계약)


@dataclass(frozen=True)
class OrderPlan:
    """검증 통과한 주문 계획 (LS 주문은 LS주문 체크 시에만)."""

    block: Block
    legs: tuple[Leg, ...]


def plan_order(
    screen: ScreenState,
    block: Block,
    index: int,
    position_qty: int,
    now: dtime,
) -> tuple[OrderPlan | None, list[str]]:
    """세트 1회 주문 계획 — 운영시간·한도·목표 잔여까지 검증 (§6.2).

    LS 주문은 블록의 LS주문 체크 시에만 포함(해제 = HL 주문만). HL 주문은 항상.
    """
    errors = validate_run(screen, block, index)
    if not in_screen_operating_window(screen, now):
        errors.append("운영시간 밖")
    target = screen.sets_of(block)[index]
    remaining = max(0, target.target_qty - target.fired_qty)
    counterpart = screen.counterpart
    ls_enabled = target.ls_order  # 세트별 LS주문 체크 (해제 = HL 주문만)
    qty = min(
        allowed_order_qty(block, counterpart, position_qty,
                          screen.per_qty(block), screen.settings.max_position),
        remaining,
    )
    if remaining <= 0:
        errors.append("목표진입량 완료")
    elif qty <= 0:
        errors.append("한도 내 주문 가능 수량 없음")
    if errors:
        return None, errors

    ls_side = Side.BUY if block is Block.ENTRY else Side.SELL
    hl_side = Side.SELL if block is Block.ENTRY else Side.BUY
    legs: list[Leg] = []
    if ls_enabled:
        legs.append(Leg(venue=Venue.LS, side=ls_side, qty=qty))
    legs.append(Leg(venue=Venue.HYPERLIQUID, side=hl_side,
                    qty=hl_qty_for(counterpart, qty)))
    return OrderPlan(block=block, legs=tuple(legs)), []


def taker_price(est_price: float, side: Side, margin: float) -> float:
    """taker 지정가 = est-pr에 여유를 더한 가격 (§6.2-4 — 즉시 체결 보장용).

    매수 = est-pr × (1+여유) (위로), 매도 = est-pr × (1−여유) (아래로).
    호가단위 내림/올림은 거래소 규칙이 필요해 실행층(게이트웨이)에서 한다.
    """
    factor = 1.0 + margin if side is Side.BUY else 1.0 - margin
    return est_price * factor


# --- 저장/복원 (§6.2-0 상태 저장) ---

def _set_from_dict(target: SpreadSet, raw: object) -> None:
    if not isinstance(raw, dict):
        return
    try:
        value = raw.get("threshold")
        target.threshold = None if value is None else float(value)
        target.target_qty = int(raw.get("target_qty", 0))
        target.fired_qty = int(raw.get("fired_qty", 0))
        target.ls_order = bool(raw.get("ls_order", True))
        # running은 복원하지 않음 — 재시동 후 자동은 항상 꺼짐 (안전)
    except (TypeError, ValueError):
        pass


def _global_settings_from_dict(s: GlobalSettings, raw: object) -> None:
    """공통설정(한도·알람) 복원 — 값 오류는 해당 필드만 기본값."""
    if not isinstance(raw, dict):
        return
    try:
        s.hl_daily_limit_usdc = float(raw.get("hl_daily_limit_usdc", s.hl_daily_limit_usdc))
        s.hl_price_limit_pct = max(0.0, float(raw.get("hl_price_limit_pct", s.hl_price_limit_pct)))
        s.hl_max_qty_per_order = max(0.0, float(raw.get("hl_max_qty_per_order",
                                                       s.hl_max_qty_per_order)))
        s.fx_carry_rate = float(raw.get("fx_carry_rate", s.fx_carry_rate))
        s.eq_carry_rate = float(raw.get("eq_carry_rate", s.eq_carry_rate))
    except (TypeError, ValueError):
        pass
    for name in ("fx_fut_start", "fx_fut_end", "fx_fut_start2", "fx_fut_end2"):
        val = raw.get(name)  # 형식 틀리면 그 필드만 기본값 유지. 2구간은 빈 문자열 = 미사용
        if isinstance(val, str):
            if val.strip() == "" and name.endswith("2"):
                setattr(s, name, "")
                continue
            try:
                parse_hhmm(val)
            except ValueError:
                continue
            setattr(s, name, val)
    code = raw.get("fx_futures_code")
    if isinstance(code, str):
        s.fx_futures_code = code.strip()
    if isinstance(raw.get("quote_probe"), bool):
        s.quote_probe = raw["quote_probe"]
    if "quote_lag_limit_s" in raw:
        from .quote_lag import check_limit

        try:
            s.quote_lag_limit_s = check_limit(raw["quote_lag_limit_s"])
        except ValueError:  # 저장본 값이 깨졌으면 판단 안 함(0)
            s.quote_lag_limit_s = 1.5
    qs = raw.get("quote_symbols")
    if isinstance(qs, dict):  # 모르는 키는 무시, 빠진 키는 기본값 유지
        for key in QUOTE_SYMBOL_KEYS:
            if isinstance(qs.get(key), bool):
                s.quote_symbols[key] = qs[key]
    for name, snd in (("sound_fill", s.sound_fill), ("sound_error", s.sound_error),
                      ("sound_ws", s.sound_ws)):
        rs = raw.get(name)
        if isinstance(rs, dict):
            snd.enabled = bool(rs.get("enabled", snd.enabled))
            snd.path = str(rs.get("path", snd.path))
    apply_disconnect_actions(s.ls_disconnect, raw.get("ls_disconnect"))
    try:
        apply_auto_shutdown(s.auto_shutdown, raw.get("auto_shutdown"))
    except ValueError:  # 저장본의 시각이 깨졌으면 그 항목만 기본값(끔)
        s.auto_shutdown = AutoShutdown()
    try:
        apply_balance_watch(s.balance_watch, raw.get("balance_watch"))
    except ValueError:  # 저장본의 배수가 깨졌으면 그 항목만 기본값(끔)
        s.balance_watch = BalanceWatch()
    try:
        apply_hl_priority_fee(s.hl_priority_fee, raw.get("hl_priority_fee"))
    except ValueError:  # 저장본의 구간이 깨졌으면 전부 빈 구간(= GTC)
        s.hl_priority_fee = HlPriorityFee()
    try:
        apply_dividend(s.dividend, raw.get("dividend"))
    except ValueError:  # 저장본의 배당율이 깨졌으면 전부 0
        s.dividend = default_dividend()


def apply_balance_watch(b: BalanceWatch, raw: object) -> None:
    """`balance_watch` dict → 설정(DESIGN-balance-watch §3). 없거나 dict가 아니면 그대로.
    켬인데 배수가 양의 정수가 아니면 ValueError(명령은 거부, 저장본 복원은 기본값)."""
    if not isinstance(raw, dict):
        return
    enabled = raw.get("enabled", b.enabled)
    step = raw.get("step", b.step)
    if not isinstance(enabled, bool) or isinstance(step, bool) or not isinstance(step, int | float):
        raise ValueError("잔고감시 값 오류")
    if step != int(step) or step < 0:
        raise ValueError("비교잔고배수는 0 이상의 정수")
    if enabled and step <= 0:
        raise ValueError("잔고감시를 켜려면 비교잔고배수를 1 이상으로")
    b.enabled, b.step = enabled, int(step)


def apply_auto_shutdown(a: AutoShutdown, raw: object) -> None:
    """`auto_shutdown` dict → 설정(§2b). 없거나 dict가 아니면 그대로. 켬인데 시각이 HH:MM:SS가
    아니면 ValueError(명령은 거부, 저장본 복원은 기본값)."""
    if not isinstance(raw, dict):
        return
    enabled = raw.get("enabled", a.enabled)
    text = raw.get("time", a.time)
    if not isinstance(enabled, bool) or not isinstance(text, str):
        raise ValueError("자동종료 값 오류")
    text = text.strip()
    if enabled:
        if len(text.split(":")) != 3:
            raise ValueError("자동종료 시각은 HH:MM:SS 형식")
        parse_hhmm(text)
    a.enabled, a.time = enabled, text


def apply_disconnect_actions(dc: DisconnectActions, raw: object) -> None:
    """`ls_disconnect` dict → 설정(없거나 dict가 아니면 그대로, 키마다 bool만 받음)."""
    if not isinstance(raw, dict):
        return
    for name in ("popup", "telegram", "sound"):
        v = raw.get(name)
        if isinstance(v, bool):
            setattr(dc, name, v)


def state_from_dict(data: dict[str, object]) -> CoreState:
    """저장 스냅샷(JSON dict) → CoreState 복원. 값 오류는 해당 필드만 기본값."""
    state = CoreState()
    fx = data.get("fx_month")
    if fx in ("near", "next"):
        state.fx_month = str(fx)
    _global_settings_from_dict(state.settings, data.get("settings"))
    # 옛 단일 자동M 형식(2026-09-08 이전)은 그때 자동M 화면이 가리키던 종목 책으로 이전
    legacy_u = "samsung"
    raw_screens = data.get("screens")
    if isinstance(raw_screens, dict) and isinstance(raw_screens.get("autoM"), dict):
        legacy_u = str(raw_screens["autoM"].get("underlying", legacy_u))
    autom_from_dict(state.autom, data.get("autom"), legacy_underlying=legacy_u)
    nxt_open_from_dict(state.nxt_open, data.get("nxt_open"))
    auction_from_dict(state.auction, data.get("auction"))
    valid = {u.value for u in Underlying}

    def _legacy_pair(val: object) -> list[int | None] | None:
        if (isinstance(val, list) and len(val) == 2 and isinstance(val[0], int)
                and not isinstance(val[0], bool)
                and (val[1] is None or (isinstance(val[1], int) and not isinstance(val[1], bool)))):
            return [val[0], val[1]]
        return None

    merges = data.get("hl_merge")
    if isinstance(merges, dict):  # 종목별 틱(숫자). 옛 형식 [nSigFigs, mantissa]는 legacy로
        for key, val in merges.items():
            if key not in valid:
                continue
            if isinstance(val, int | float) and not isinstance(val, bool) and val > 0:
                state.hl_merge[str(key)] = float(val)
            elif (pair := _legacy_pair(val)) is not None:
                state.hl_merge_legacy[str(key)] = pair
    legacy = data.get("hl_merge_legacy")
    if isinstance(legacy, dict):
        for key, val in legacy.items():
            if key in valid and (pair := _legacy_pair(val)) is not None:
                state.hl_merge_legacy[str(key)] = pair
    screens = data.get("screens")
    if not isinstance(screens, dict):
        return state
    for kind, screen in state.screens.items():
        raw = screens.get(kind.value)
        if not isinstance(raw, dict):
            continue
        try:
            screen.underlying = Underlying(str(raw.get("underlying", screen.underlying)))
            month = str(raw.get("future_month", screen.future_month))  # §5.11 근/차근
            screen.future_month = month if month in ("near", "next") else "near"
        except ValueError:
            pass
        # 1회주문수량: 신규(진입/청산 별도) 우선, 없으면 옛 per_order_qty를 양쪽에 이어받음
        legacy = raw.get("per_order_qty")
        try:
            entry_q = raw.get("entry_per_qty")
            exit_q = raw.get("exit_per_qty")
            screen.entry_per_qty = int(entry_q if entry_q is not None else legacy or 0)
            screen.exit_per_qty = int(exit_q if exit_q is not None else legacy or 0)
        except (TypeError, ValueError):
            pass
        for name, sets in (("entry_sets", screen.entry_sets),
                           ("exit_sets", screen.exit_sets)):
            raw_sets = raw.get(name)
            if isinstance(raw_sets, list):
                for target, raw_set in zip(sets, raw_sets, strict=False):
                    _set_from_dict(target, raw_set)
        raw_settings = raw.get("settings")
        if isinstance(raw_settings, dict):
            s = screen.settings
            try:
                s.kr_margin_ticks = int(raw_settings.get("kr_margin_ticks", s.kr_margin_ticks))
                s.hl_margin_pct = float(raw_settings.get("hl_margin_pct", s.hl_margin_pct))
                s.delay_ms = int(raw_settings.get("delay_ms", s.delay_ms))
                s.pre_order_range_ticks = int(
                    raw_settings.get("pre_order_range_ticks", s.pre_order_range_ticks))
                s.max_position = int(raw_settings.get("max_position", s.max_position))
                s.daily_limit_100m = float(
                    raw_settings.get("daily_limit_100m", s.daily_limit_100m))
                s.operating_hours = str(
                    raw_settings.get("operating_hours", s.operating_hours))
            except (TypeError, ValueError):
                pass
    return state
