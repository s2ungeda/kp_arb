"""오전 NXT 개장 매매 — 순수 로직(I/O 없음). 계약: DESIGN-nxt-open.md.

08:00 NXT 첫 호가 뒤 0.5~5초 창 안에서 `(환 × HL − S) / S` 괴리로 진입(HL 매도)·청산(HL 매수) 단을
판정하고, 조건이 맞는 단을 한꺼번에 **딱 한 번** 낸다. 수량 단위는 HL 1:1(주식 1주 = HL 1).
S = 호가 필터(§1a, filter_quote) 세 조건을 통과한 NXT 최우선 매도·매수호가의 중간값(2026-11-17).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .domain.enums import Side, Underlying
from .hl_price import hl_round_price

TIERS = 3                      # 진입·청산 각 3단(엑셀 A90~A96)
DEFAULT_START_S = 0.5          # 창 시작 = 첫 체결 + 0.5초(엑셀 C87)
DEFAULT_END_S = 5.0            # 창 끝 = 첫 체결 + 5초(엑셀 F87)
DEFAULT_OPEN_HMS = "08:00:00"  # NXT 프리마켓 개장(첫 체결을 받아들이는 기준 시각, 화면 입력)
DEFAULT_HL_BASE_HMS = "07:59:55"  # HL기준시간 기본값(사용자 2026-10-29, §4b)
DEFAULT_RANGE_LIMIT = 0.03        # 범위제한 기본값 3%(사용자 2026-10-29, §4b)
HL_BASE_GRACE_S = 10.0            # HL기준시간 뒤 이 안의 첫 시세만 기준가로(§4b-1, 늦은 시동 없음)
OPEN_GRACE_S = 10.0            # 개장 시각 뒤 이 안에 온 첫 체결만 T0로 — 코어를 늦게 켠 날의
                               # 첫 수신(예 08:41)을 개장으로 오인해 창을 여는 일을 막는다
SOURCE = "NXT개장"             # OrderIntent.source(주문 리스트 출처·쌍 대조 로그 구분)


@dataclass
class Tier:
    """한 단 — 조건 스프레드(진입: 이상, 청산: 이하)·주문 수량·주문가 역산용 스프레드(소수).
    수량은 HL 주문이라 소수 가능 — 그 종목의 수량 소수 자리(sz_decimals)까지(사용자 2026-10-21)."""

    spread: float | None = None
    qty: float = 0.0
    price_spread: float | None = None
    # 자동청산(§4a): 전략주문이 전량 체결되면 반대 방향 주문. 2026-11-17부터 가격은
    # 체결평균가 × (1 ∓ 목표수익률) — ~~청산가 스프레드(exit_price_spread, 10-29)~~는 뜻이 달라
    # 복원하지 않는다(옛 저장값 버림). 2026-11-25 체크(auto_exit) 폐지 — 항상 자동청산(§4c-1).
    target_profit: float | None = None  # 목표수익률(주문가 옆 입력, 양수 % → 소수)
    # 손절률(§4c, 사용자 2026-11-25): HL 현재가가 체결평균가에서 이만큼 불리하게 가면 손절.
    # 양수 % → 소수, 비면 그 단은 손절 없음
    stop_rate: float | None = None
    # 손절 딜레이(§4d, 사용자 2026-12-01 "Dly(초)"): 익절 주문 접수 뒤 이 초가 지나야 손절 조건을
    # 본다. 0보다 클 때만 값(0.1 = 100ms), 없으면 딜레이 없음
    stop_delay_s: float | None = None
    # '손절' 사용 체크(§4d) — 끄면 이 단은 손절 주문을 내지 않는다. 옛 저장값(키 없음)은 켬
    stop_on: bool = True

    def valid(self) -> bool:
        return self.spread is not None and self.qty > 0 and self.price_spread is not None

    def missing(self) -> list[str]:
        """비어 있는 칸 이름(화면 헤더 글) — 셋 다 비면 "안 쓰는 단", 일부만 비면 "입력 미완"."""
        out: list[str] = []
        if self.spread is None:
            out.append("Sprd")
        if self.qty <= 0:
            out.append("수량")
        if self.price_spread is None:
            out.append("주문가")
        return out


def run_block_error(tiers: list[Tier], label: str) -> str | None:
    """실행 켜기 가드(코어 nxt_open_run) — 거부 사유 또는 None. 유효한 단이 하나도 없으면 "단 없음".
    반만 채운 단(예: 수량이 빈 단)은 거부 사유가 아니라 **판정에서 빠지는 단**(사용자 2026-10-21
    "제대로 된 입력이 2세트뿐이면 2세트만 잠그자") — 화면은 그 단을 열어 두고, 실행 중 채워 저장하면
    그때부터 판정에 들어간다(judge가 valid()만 본다)."""
    if not any(t.valid() for t in tiers):
        return f"{label} 단 없음"
    # 항상 자동청산(§4c-1, 사용자 2026-11-25 답 7 "가") — 완전한 단은 목수률(목표수익률)도 있어야
    # 켠다. ~~자동청산을 체크한 단만(10-29 확인 4)~~. 손절률도 필수(§4c-13, 사용자 같은 날 "목수율,
    # 손절율 빈칸이면 사용자 알림 주고 실행 X")
    for i, t in enumerate(tiers):
        if not t.valid():
            continue
        if t.target_profit is None:
            return f"{label}{i + 1} 목수률 없음"
        if t.stop_on and t.stop_rate is None:  # 손절을 켠 단만(§4d-6, 2026-12-01)
            return f"{label}{i + 1} 손절률 없음"
    return None


def stop_settings_error(st: NxtOpenSettings) -> str | None:
    """실행 켜기 가드(§4c-2) — 손절률을 적은 완전한 단이 있는데 손절가율(종목 하나)이 비면 거부.
    없으면 None. '손절' 체크를 끈 단은 세지 않는다(§4d-6)."""
    if st.stop_price_rate is not None:
        return None
    if any(t.valid() and t.stop_on and t.stop_rate is not None for t in st.entries + st.exits):
        return "손절가율 없음"
    return None


def opposite(side: Side) -> Side:
    """자동청산 방향 = 전략주문의 반대(§4a-1: 진입이 매도면 매수, 매수면 매도)."""
    return Side.BUY if side is Side.SELL else Side.SELL


@dataclass
class AutoExit:
    """전략주문 한 건의 추적 기록 — 자동청산(§4a)과 손절(§4c). 전략주문 주문번호에 걸어 두고
    전량 체결되면 익절 주문을 낸다(가격은 체결평균가 × (1 ∓ 목표수익률), 사용자 2026-11-17 —
    발주 때는 모른다). 손절률이 있으면 익절이나 손절로 끝날 때까지 남아 A(전략주문 체결량)·
    B(익절 주문 체결량)를 센다 — 손절 수량 C = A − B(사용자 2026-11-25)."""

    order_id: str
    block: str
    index: int
    side: Side            # 자동청산·손절 주문 방향(전략주문의 반대)
    qty: float            # 전략주문 수량 = 자동청산 수량
    target_profit: float  # 목표수익률(소수)
    filled: float = 0.0    # A — 전략주문 체결량
    priced: float = 0.0    # 가격이 실린 체결 수량(평균가 분모)
    notional: float = 0.0  # Σ 체결수량 × 체결가 — 평균가용
    fill_ids: set[str] = field(default_factory=set)
    stop_rate: float | None = None   # 손절률(소수) — None이면 이 단은 손절 없음
    tp_sent: bool = False            # 익절 주문을 내려고 했다(전량 체결 뒤 한 번 — 결과와 무관)
    tp_order_id: str | None = None   # 익절 주문번호(발주 성공 뒤)
    tp_filled: float = 0.0           # B — 익절 주문 체결량
    tp_fill_ids: set[str] = field(default_factory=set)
    stopped: bool = False            # 손절 주문을 내려고 했다(단마다 한 번 — 재전송 없음, L11)
    # 손절 주문번호 — **접수된 뒤에만** 있다. 익절 주문 취소는 이 값으로 판단한다(stopped만 보고
    # 취소하면 손절이 거부됐을 때 익절도 손절도 없는 포지션이 남는다 — 검토 2026-11-25 지적 1)
    stop_order_id: str | None = None
    tp_cancel_sent: bool = False     # 익절 주문 취소를 보냈다(한 번만 — 검토 지적 2)
    stop_qty: float = 0.0            # 손절 주문 수량(그 뒤 늘어난 체결을 알리는 기준)
    # 발주 때의 손절가율(종목 설정값을 그때 잡아 둔다 — 손절률과 같은 시점, 검토 지적 8). 그때
    # 없었으면 None이고 손절 순간의 설정값을 본다
    stop_price_rate: float | None = None
    stop_delay_s: float | None = None  # 손절 딜레이(§4d) — 없으면 딜레이 없음
    # 손절 감시가 시작되는 기준 시각(monotonic, §4d-4·5) — 익절 주문이 접수된(또는 내려다 못 낸)
    # 때. None이면 아직 익절을 내지 않은 단 = 손절 안 함
    stop_from: float | None = None

    def add_tp_fill(self, fill_id: str, qty: float) -> None:
        """익절 주문의 체결 누적(같은 체결번호는 한 번) — B."""
        if fill_id in self.tp_fill_ids:
            return
        self.tp_fill_ids.add(fill_id)
        self.tp_filled += max(0.0, qty)

    def watching(self) -> bool:
        """아직 감시 중인 단인가 — 손절 주문이 접수됐거나, 전량 체결된 뒤 익절로 다 닫혔으면 끝난
        단이다. 개장매매 Off 알림의 "감시 N건"은 이것만 센다(실측 2026-12-01: 익절이 다 체결된
        단까지 세어 "감시 1건 종료"로 나왔다)."""
        if self.stop_order_id:
            return False
        return not (self.filled >= self.qty - 1e-9 and self.open_qty() == 0.0)

    def open_qty(self) -> float:
        """C = A − B — 아직 익절되지 않은 체결 수량(0 미만은 0). 부분 체결을 더한 값은 부동소수
        찌꺼기가 남는다(실측 2026-11-25: 0.086 + 0.714 = 0.7999999999999999 → C = 1.1e-16) —
        그런 값은 0으로 본다(먼지 수량으로 손절이 나가면 안 된다)."""
        left = self.filled - self.tp_filled
        return left if left > 1e-9 else 0.0

    def add_fill(self, fill_id: str, qty: float, price: float = 0.0) -> bool:
        """체결 누적(같은 체결번호는 한 번). 전량(수량 − 1e-9 이상)이 되면 True. 가격이 안 실린
        체결(0)은 전량 판정엔 넣고 평균가엔 안 넣는다."""
        if fill_id in self.fill_ids:
            return False
        self.fill_ids.add(fill_id)
        q = max(0.0, qty)
        self.filled += q
        if price > 0:
            self.priced += q
            self.notional += q * price
        return self.filled >= self.qty - 1e-9

    def avg_price(self) -> float | None:
        """체결평균가(수량가중, 가격이 실린 체결만). 하나도 없으면 None."""
        if self.priced <= 0:
            return None
        return self.notional / self.priced


def auto_exit_price(avg: float, target_profit: float, side: Side,
                    sz_decimals: int | None) -> float | None:
    """자동청산 주문가(§4a-2, 사용자 2026-11-17): 진입(HL매도) 단의 청산은 **매수** —
    `체결평균가 × (1 − 목표수익률)`을 아래 호가로 내림, 청산(HL매수) 단의 청산은 **매도** —
    `체결평균가 × (1 + 목표수익률)`을 위 호가로 올림. side = 자동청산 주문 방향. 평균가·수익률이
    0 이하면 None."""
    if avg <= 0 or target_profit <= 0:
        return None
    raw = avg * (1.0 - target_profit) if side is Side.BUY else avg * (1.0 + target_profit)
    if raw <= 0:
        return None
    return hl_round_price(raw, side, sz_decimals, maker=True)


def stop_triggered(side: Side, avg: float | None, stop_rate: float | None,
                   hl_now: float | None) -> bool:
    """손절 조건(§4c-4, 사용자 2026-11-25) — side = **손절 주문 방향**(전략주문의 반대).
    매수 손절(진입 = HL매도 단): HL 현재가 ≥ 체결평균가 × (1 + 손절률).
    매도 손절(청산 = HL매수 단): HL 현재가 ≤ 체결평균가 × (1 − 손절률).
    평균가·손절률·현재가 중 하나라도 없거나 0 이하면 False(수량 C > 0은 부르는 쪽이 본다)."""
    if avg is None or stop_rate is None or hl_now is None:
        return False
    if avg <= 0 or stop_rate <= 0 or hl_now <= 0:
        return False
    if side is Side.BUY:
        return hl_now >= avg * (1.0 + stop_rate)
    return hl_now <= avg * (1.0 - stop_rate)


def stop_armed(stop_from: float | None, delay_s: float | None, now: float) -> bool:
    """손절 감시를 시작했나(§4d-4·5, 사용자 2026-12-01): 익절 주문을 낸 뒤(stop_from 있음)이고 그
    시각부터 Dly초가 지났을 때만. Dly가 없거나 0 이하면 딜레이 없음. 순수."""
    if stop_from is None:
        return False
    delay = delay_s if delay_s is not None and delay_s > 0 else 0.0
    return now - stop_from >= delay - 1e-9  # 100.1 − 100.0 = 0.0999…(부동소수) 같은 경계 보정


def stop_price(avg: float, stop_rate: float, stop_price_rate: float, side: Side,
               sz_decimals: int | None) -> float | None:
    """손절 주문가(§4c-13, 사용자 2026-11-25 "주문가격 = 체결평균가 × (1 + 손절률 + 손절가율)"):
    매수 손절 = 체결평균가 × (1 + 손절률 + 손절가율)을 **올림**, 매도 손절 = 체결평균가 ×
    (1 − 손절률 − 손절가율)을 **내림** — 손절가율은 손절 조건값에서 더 얹는 폭이고, 체결되는 쪽으로
    맞춘다(익절과 반대). 평균가·손절률·손절가율이 0 이하면 None."""
    if avg <= 0 or stop_rate <= 0 or stop_price_rate <= 0:
        return None
    gap = stop_rate + stop_price_rate
    raw = avg * (1.0 + gap) if side is Side.BUY else avg * (1.0 - gap)
    if raw <= 0:
        return None
    return hl_round_price(raw, side, sz_decimals)


def floor_qty(qty: float, sz_decimals: int | None) -> float:
    """수량을 HL 수량 소수 자리로 내림(손절 수량 C — 올리면 가진 것보다 많이 닫는다). 자리수를
    모르면 그대로. 부동소수 오차(0.30000000000000004)는 먼저 걷어 낸다."""
    if sz_decimals is None:
        return qty
    scale = float(10 ** sz_decimals)
    return float(int(round(qty * scale, 6))) / scale


def _tiers() -> list[Tier]:
    return [Tier() for _ in range(TIERS)]


@dataclass
class NxtOpenSettings:
    """종목 하나의 설정(core_state.json 저장). 실행(run_entry·run_exit)은 복원하지 않는다
    (자동M과 같은 원칙). HL 호가단위(틱 머지)는 여기 없다 — 일반주문창·체결쏴와 같은 코어 공용
    상태(hl_merge)."""

    start_s: float = DEFAULT_START_S
    end_s: float = DEFAULT_END_S
    open_hms: str = DEFAULT_OPEN_HMS
    # 모니터 수치용 기준수량 — 이 수량만큼 HL 호가창을 쓸어담은 est 가격(체결쏴 모니터와 같음)
    ref_qty: int = 1
    # 리스크 방지(§4b, 2026-10-29). 비우면 기본값(개장 시각과 같은 규칙).
    hl_base_hms: str = DEFAULT_HL_BASE_HMS   # HL기준시간(HH:MM:SS) — 그 시각의 HL 현재가를 기준가로
    range_limit: float = DEFAULT_RANGE_LIMIT  # 주문범위제한(% → 소수)
    # 호가 필터(§1a, 사용자 2026-11-17 문답 확정): 5호가합(매도·매수 각 5단계 잔량 합 하한) ·
    # 호가제외수량(이 이하 잔량의 호가는 최우선호가에서 제외) · 최소호가스프레드(% → 소수).
    # 셋 다 필수 — 빈칸(None)이면 실행 켤 때 거부(답 6 "가"), filter_settings_error
    sum5_qty: float | None = None
    exclude_qty: float | None = None
    min_spread: float | None = None
    # 손절가율(§4c, 사용자 2026-11-25): 손절 주문가 = 체결평균가 × (1 ± 손절가율) — 종목 하나,
    # 모든 단이 같이 쓴다. 양수 % → 소수, 비면 None(손절률을 적은 단이 있으면 실행 켤 때 거부)
    stop_price_rate: float | None = None
    # 개장매매 On/Off(§4d, 사용자 2026-12-01) — 종목마다. 끄면 실행을 못 켜고, 켜져 있다 끄면 엔진이
    # 그 종목의 주문을 다 취소하고 감시를 끝낸다. **코어를 켜면 항상 Off로 시작**(사용자 2026-12-01
    # "접속 후 상태는 기본으로 Off") — 실행(run_*)처럼 복원하지 않는다
    enabled: bool = False
    entries: list[Tier] = field(default_factory=_tiers)
    exits: list[Tier] = field(default_factory=_tiers)
    run_entry: bool = False   # 진입(HL매도) 실행 — 화면 표의 병합 버튼(사용자 2026-10-20 목업)
    run_exit: bool = False    # 청산(HL매수) 실행


@dataclass
class NxtOpenScreen:
    """전 종목 설정 — CoreState.nxt_open."""

    books: dict[str, NxtOpenSettings] = field(
        default_factory=lambda: {u.value: NxtOpenSettings() for u in Underlying})

    def of(self, u: Underlying) -> NxtOpenSettings:
        return self.books.setdefault(u.value, NxtOpenSettings())


@dataclass(frozen=True)
class Plan:
    """판정 결과 한 건 — 어느 단을 어느 방향으로 몇 개, 역산용 스프레드."""

    block: str        # "entry" | "exit"
    index: int        # 단 번호(0~2)
    side: Side        # entry → SELL, exit → BUY
    qty: float
    price_spread: float
    target_profit: float | None = None  # 자동청산(§4a) 목표수익률 — 없는 단은 None
    stop_rate: float | None = None      # 손절률(§4c) — 없는 단·'손절' 체크를 끈 단은 None
    stop_delay_s: float | None = None   # 손절 딜레이(§4d) — 없으면 None


# --- 계산 ---

def disparity(fx: float | None, hl_px: float | None, s: float | None) -> float | None:
    """괴리 = (환 × HL − S) / S. 하나라도 없거나 S가 0 이하면 None."""
    if fx is None or hl_px is None or s is None or s <= 0:
        return None
    return (fx * hl_px - s) / s


def level_price(levels: list[tuple[float, float]] | None, n: int = 1) -> float | None:
    """호가창(최우선부터)에서 n호가(기본 1 = 선택한 호가단위를 적용한 1호가) 가격. 없으면 None."""
    if not levels or n < 1 or n > len(levels):
        return None
    return float(levels[n - 1][0])


# --- 호가 필터·현재가(§1a, 사용자 2026-11-17 문답 확정) ---

FILTER_LEVELS = 5  # 조건 1 합산·조건 2 탐색 범위 = NXT 호가 상위 5단계(답 2)


@dataclass(frozen=True)
class QuoteFilter:
    """호가 필터 결과 — 세 조건을 다 통과하면 현재가(price)와 최우선 매도·매수호가, 아니면
    사유(why). 조건은 1 → 2 → 3 순서로 보고 처음 막힌 조건의 사유만 남긴다(답 6)."""

    price: float | None = None
    why: str | None = None
    ask: float | None = None
    bid: float | None = None


def _levels_sum(levels: list[tuple[float, float]] | None, n: int) -> float:
    return float(sum(q for _, q in (levels or [])[:n]))


def _best_over(levels: list[tuple[float, float]] | None, exclude_qty: float,
               n: int) -> float | None:
    """상위 n단계 안에서 잔량이 exclude_qty**보다 큰** 첫(가장 좋은) 호가 가격 — 작거나 같으면
    건너뜀."""
    for px, qty in (levels or [])[:n]:
        if qty > exclude_qty and px > 0:
            return float(px)
    return None


def filter_quote(bids: list[tuple[float, float]] | None, asks: list[tuple[float, float]] | None,
                 sum5_qty: float | None, exclude_qty: float | None, min_spread: float | None,
                 levels: int = FILTER_LEVELS) -> QuoteFilter:
    """NXT 주식 호가창(최우선부터, NXT 잔량 있는 단계만 — UH1의 NXT 쪽)에 §1a 세 조건을 순서대로.
    - 조건 1: 매도·매수 각각 상위 5단계 잔량 합 ≥ 5호가합(제외수량과 무관하게 그대로 더함, 답 2)
    - 조건 2: 5단계 안에서 잔량 > 호가제외수량인 가장 좋은 호가 — 매도·매수 둘 다 있어야
    - 조건 3: (매도 − 매수) / 매도 < 최소호가스프레드(분모 = 매도호가, 답 3)
    통과하면 현재가 = (매도 + 매수) × 0.5(답 4 — 이 화면의 S). 필터 값이 비면 판정 불가."""
    if sum5_qty is None or exclude_qty is None or min_spread is None:
        return QuoteFilter(why="호가 필터 값 없음")
    if not bids or not asks:
        return QuoteFilter(why="NXT 호가 없음")
    ask_sum, bid_sum = _levels_sum(asks, levels), _levels_sum(bids, levels)
    if ask_sum < sum5_qty or bid_sum < sum5_qty:
        short, val = ("매도", ask_sum) if ask_sum < sum5_qty else ("매수", bid_sum)
        return QuoteFilter(why=f"조건1 미달 — {short}5호가합 {val:,.0f} < {sum5_qty:,.0f}")
    ask, bid = _best_over(asks, exclude_qty, levels), _best_over(bids, exclude_qty, levels)
    if ask is None or bid is None:
        lack = "매도·매수" if ask is None and bid is None else ("매도" if ask is None else "매수")
        return QuoteFilter(why=f"조건2 미달 — 제외수량 {exclude_qty:,.0f} 넘는 {lack}호가 없음")
    spread = (ask - bid) / ask
    if not spread < min_spread:
        return QuoteFilter(why=f"조건3 미달 — 호가스프레드 {spread * 100:.3f}% ≥ "
                               f"{min_spread * 100:g}%", ask=ask, bid=bid)
    return QuoteFilter(price=(ask + bid) * 0.5, ask=ask, bid=bid)


def filter_settings_error(st: NxtOpenSettings) -> str | None:
    """실행 켜기 가드 — 호가 필터 3칸은 셋 다 필수(답 6 "가"). 빈 칸 이름을 든 사유, 다 있으면
    None."""
    missing = [name for name, v in (("5호가합", st.sum5_qty), ("호가제외수량", st.exclude_qty),
                                    ("최소호가스프레드", st.min_spread)) if v is None]
    if missing:
        return "호가 필터 값 없음: " + "·".join(missing)
    return None


def order_price(s: float, price_spread: float, fx: float, side: Side,
                sz_decimals: int | None) -> float | None:
    """주문가 = 스프레드 t를 식에 넣어 푼 HL 가격 `S × (1 + t) / 환`을 HL 격자에 맞춘 값.
    매도(진입)는 바로 **위** 호가(올림), 매수(청산)는 바로 **아래** 호가(내림) — 엑셀 K94·K95.
    (hl_round_price의 maker=True가 정확히 그 방향: 매도 올림 / 매수 내림.)"""
    if s <= 0 or fx <= 0:
        return None
    raw = s * (1.0 + price_spread) / fx
    if raw <= 0:
        return None
    return hl_round_price(raw, side, sz_decimals, maker=True)


# --- 창 ---

def window_state(now: float, t0: float | None, start_s: float, end_s: float) -> str:
    """'none'(첫 체결 전) / 'before'(T0 뒤 start 전) / 'open' / 'closed'."""
    if t0 is None:
        return "none"
    dt = now - t0
    if dt < start_s:
        return "before"
    if dt <= end_s:
        return "open"
    return "closed"


def _sec_of_day(wall: float) -> float:
    """PC 시각(epoch) → 그날 0시부터의 초(소수 포함)."""
    import time as _t

    lt = _t.localtime(wall)
    return lt.tm_hour * 3600 + lt.tm_min * 60 + lt.tm_sec + (wall % 1.0)


def _hms_sec(hms: str) -> int:
    h, m, s = (int(x) for x in hms.split(":"))
    return h * 3600 + m * 60 + s


def t0_verdict(first_wall: float, open_hms: str, grace_s: float = OPEN_GRACE_S) -> str:
    """NXT 체결의 PC 시각을 개장 시각과 견준 판정 — "early"(개장 전: 무시, T0 후보 아님) /
    "ok"(개장 ~ +grace: T0) / "late"(그 뒤: 오늘 창 없음 — 코어를 늦게 켠 날 등).
    개장 전 체결을 거부가 아니라 무시로 두는 건 개장 시각을 앞으로 당겨 놓고 시험할 때(사용자
    2026-10-21) 개장 전 체결이 그날을 죽이지 않게 — 실운영 08:00 전엔 NXT 체결이 없어 영향 없음."""
    open_sec = _hms_sec(open_hms)
    now_sec = _sec_of_day(first_wall)
    if now_sec < open_sec:
        return "early"
    return "ok" if now_sec <= open_sec + grace_s else "late"


def hotime_text(ts: float | None) -> str:
    """LS 호가의 거래소 시각(hotime HHMMSS, Quote.ts)을 "HH:MM:SS"로. 없거나(0) 범위 밖이면 "-".
    순수. §6 임시 진단 로그용(2026-10-30)."""
    if ts is None or ts <= 0 or ts >= 240000:
        return "-"
    h = int(ts)
    return f"{h // 10000:02d}:{h // 100 % 100:02d}:{h % 100:02d}"


def hl_current(last: float | None, bid: float | None, ask: float | None) -> float | None:
    """§4b "HL 현재가" = 마지막 체결가, 없으면 호가 중간값(사용자 2026-10-29 확인 5). 둘 다 없으면
    None."""
    if last is not None and last > 0:
        return float(last)
    if bid and ask and bid > 0 and ask > 0:
        return (float(bid) + float(ask)) / 2.0
    return None


def base_due(now_wall: float, base_hms: str, grace_s: float = HL_BASE_GRACE_S) -> bool:
    """HL기준시간을 지났고 아직 유예(10초) 안인가 — 그 첫 시세가 기준가(§4b-1). 유예를 넘기면
    그날은 기준가 없음(코어를 늦게 켠 날)."""
    sec = _sec_of_day(now_wall)
    base = _hms_sec(base_hms)
    return base <= sec <= base + grace_s


def range_limits(base: float, limit: float) -> tuple[float, float]:
    """(매도 한도, 매수 한도) = 기준가 × (1 − 범위), 기준가 × (1 + 범위)(§4b-2)."""
    return base * (1.0 - limit), base * (1.0 + limit)


def range_block(side: Side, hl_now: float | None, base: float | None, limit: float,
                ) -> str | None:
    """§4b-3 금지 판정 — 막히면 사유, 아니면 None. 그 순간의 HL 현재가 기준(주문가 아님, 확인 7):
    매도는 HL ≤ 매도 한도, 매수는 HL ≥ 매수 한도(등호 포함). 기준가·HL 현재가가 없으면 금지
    (확인 6)."""
    if base is None:
        return "HL 기준가 없음"
    if hl_now is None:
        return "HL 현재가 없음"
    sell_lim, buy_lim = range_limits(base, limit)
    pct = f"{limit * 100:g}%"
    if side is Side.SELL and hl_now <= sell_lim:
        return f"매도 금지 — HL {hl_now:,.1f} ≤ 한도 {sell_lim:,.1f}(기준 {base:,.1f} −{pct})"
    if side is Side.BUY and hl_now >= buy_lim:
        return f"매수 금지 — HL {hl_now:,.1f} ≥ 한도 {buy_lim:,.1f}(기준 {base:,.1f} +{pct})"
    return None


def accept_t0(first_wall: float, open_hms: str, grace_s: float = OPEN_GRACE_S) -> bool:
    """그날 첫 NXT 체결의 PC 시각이 개장 시각 ~ +grace 안이면 T0로 받아들인다(t0_verdict "ok")."""
    return t0_verdict(first_wall, open_hms, grace_s) == "ok"


def day_over(now_wall: float, open_hms: str, window: str, t0_rejected: bool, all_fired: bool,
             end_s: float, grace_s: float = OPEN_GRACE_S) -> bool:
    """오늘 발주 기회가 끝났는가(사용자 2026-10-21 "시간이 지나면 자동으로 꺼졌으면") — 유효한 단이
    전부 발주됐거나(all_fired — 한 단이 나간 것만으로는 안 끝남, 사용자 2026-10-23), 창이 닫혔거나,
    첫 체결이 개장 밖이었거나, 첫 체결 없이 개장+유효+창 끝 시각을 넘겼으면 True. 엔진은 이때
    진입·청산 실행을 끈다. 순수."""
    if all_fired or t0_rejected or window == "closed":
        return True
    if window == "none":
        return _sec_of_day(now_wall) > _hms_sec(open_hms) + grace_s + end_s
    return False


# --- 판정 ---

TierKey = tuple[str, int]  # ("entry"|"exit", 단 번호 0~2)


def remaining_tiers(settings: NxtOpenSettings, fired: frozenset[TierKey] | set[TierKey]) -> int:
    """아직 발주되지 않은 유효한 단 수(실행 켜짐과 무관 — 켜기 전 판정에도 씀). 0이면 오늘 발주 끝.
    순수."""
    n = 0
    for block, tiers in (("entry", settings.entries), ("exit", settings.exits)):
        n += sum(1 for i, t in enumerate(tiers) if t.valid() and (block, i) not in fired)
    return n


def judge(entry_disp: float | None, exit_disp: float | None, settings: NxtOpenSettings,
          fired: frozenset[TierKey] | set[TierKey] = frozenset()) -> list[Plan]:
    """조건이 맞는 단을 전부(동시주문). 진입이 하나라도 맞으면 진입만, 아니면 청산.
    (둘 다 맞는 일은 식 구조상 없지만, 있어도 한 방향만 낸다.) 실행이 꺼진 쪽은 보지 않는다.
    **이미 발주된 단(fired)은 다시 보지 않는다** — 단마다 그날 한 번(사용자 2026-10-23 "주문 나간
    세트만 멈추고 설정한 시간까지는 계속 실행 — 최대한 주문이 많이 나가게")."""
    plans: list[Plan] = []
    if not settings.enabled:  # 개장매매 Off(§4d) — 실행 표시가 남아 있어도 판정하지 않는다
        return plans
    if entry_disp is not None and settings.run_entry:
        for i, t in enumerate(settings.entries):
            if ("entry", i) in fired:
                continue
            if t.valid() and t.spread is not None and entry_disp >= t.spread:
                plans.append(Plan("entry", i, Side.SELL, t.qty, float(t.price_spread or 0.0),
                                  t.target_profit, t.stop_rate if t.stop_on else None,
                                  t.stop_delay_s))
    if plans:
        return plans
    if exit_disp is not None and settings.run_exit:
        for i, t in enumerate(settings.exits):
            if ("exit", i) in fired:
                continue
            if t.valid() and t.spread is not None and exit_disp <= t.spread:
                plans.append(Plan("exit", i, Side.BUY, t.qty, float(t.price_spread or 0.0),
                                  t.target_profit, t.stop_rate if t.stop_on else None,
                                  t.stop_delay_s))
    return plans


# --- 저장·복원(core_state.json) ---

def _tier_from(raw: object) -> Tier:
    if not isinstance(raw, dict):
        return Tier()
    out = Tier()
    for key in ("spread", "price_spread"):
        v = raw.get(key)
        if isinstance(v, int | float) and not isinstance(v, bool):
            setattr(out, key, float(v))
    # 목표수익률·손절률은 양수만(0·음수·옛 청산가 키는 없음으로). 옛 auto_exit 키는 읽지 않는다
    # (2026-11-25 항상 자동청산)
    # 손절 딜레이(§4d)도 0보다 클 때만 값
    for key in ("target_profit", "stop_rate", "stop_delay_s"):
        v = raw.get(key)
        if isinstance(v, int | float) and not isinstance(v, bool) and v > 0:
            setattr(out, key, float(v))
    if isinstance(raw.get("stop_on"), bool):  # '손절' 체크 — 키가 없으면 켬(옛 저장값)
        out.stop_on = bool(raw["stop_on"])
    q = raw.get("qty")
    if isinstance(q, int | float) and not isinstance(q, bool) and q >= 0:
        out.qty = float(q)
    return out


def _is_hms(text: object) -> bool:
    return isinstance(text, str) and len(text) == 8 and text[2] == ":" and text[5] == ":"


def qty_decimals_ok(qty: float, sz_decimals: int | None) -> bool:
    """수량이 HL 종목의 수량 소수 자리(sz_decimals) 안인가. 자리수를 모르면(None) 통과."""
    if sz_decimals is None:
        return True
    return abs(round(qty, sz_decimals) - qty) < 1e-9


def settings_from_dict(raw: object) -> NxtOpenSettings:
    """dict → 설정. 값 오류는 그 항목만 기본값. 실행(run_entry·run_exit)은 복원하지 않는다."""
    st = NxtOpenSettings()
    if not isinstance(raw, dict):
        return st
    for key in ("start_s", "end_s"):
        v = raw.get(key)
        if isinstance(v, int | float) and not isinstance(v, bool) and v >= 0:
            setattr(st, key, float(v))
    if st.end_s < st.start_s:
        st.start_s, st.end_s = DEFAULT_START_S, DEFAULT_END_S
    rq = raw.get("ref_qty")
    if isinstance(rq, int) and not isinstance(rq, bool) and rq >= 0:
        st.ref_qty = rq
    hms = raw.get("open_hms")
    if _is_hms(hms):
        st.open_hms = str(hms)
    base = raw.get("hl_base_hms")
    if _is_hms(base):
        st.hl_base_hms = str(base)
    lim = raw.get("range_limit")
    if isinstance(lim, int | float) and not isinstance(lim, bool) and lim >= 0:
        st.range_limit = float(lim)
    # 호가 필터(§1a) — 비거나 틀리면 없음(None). 5호가합은 양수만(0은 하한이 아니라 빈칸과 같음 —
    # 11-17 앞 판이 빈칸을 0으로 저장했던 값도 이렇게 빈칸으로 돌아온다), 호가제외수량은 0 이상
    v = raw.get("sum5_qty")
    if isinstance(v, int | float) and not isinstance(v, bool) and v > 0:
        st.sum5_qty = float(v)
    v = raw.get("exclude_qty")
    if isinstance(v, int | float) and not isinstance(v, bool) and v >= 0:
        st.exclude_qty = float(v)
    ms = raw.get("min_spread")
    if isinstance(ms, int | float) and not isinstance(ms, bool) and ms > 0:
        st.min_spread = float(ms)
    sp = raw.get("stop_price_rate")  # 손절가율(§4c) — 양수만, 아니면 없음
    if isinstance(sp, int | float) and not isinstance(sp, bool) and sp > 0:
        st.stop_price_rate = float(sp)
    # 개장매매 On/Off(§4d)는 복원하지 않는다 — 코어를 켜면 항상 Off(사용자 2026-12-01)
    for key in ("entries", "exits"):
        rows = raw.get(key)
        if isinstance(rows, list):
            tiers = [_tier_from(r) for r in rows[:TIERS]]
            while len(tiers) < TIERS:
                tiers.append(Tier())
            setattr(st, key, tiers)
    return st


def screen_from_dict(screen: NxtOpenScreen, raw: object) -> None:
    if not isinstance(raw, dict):
        return
    books = raw.get("books")
    if not isinstance(books, dict):
        return
    valid = {u.value for u in Underlying}
    for key, val in books.items():
        if key in valid:
            screen.books[str(key)] = settings_from_dict(val)


def apply_settings(st: NxtOpenSettings, body: dict[str, Any],
                   sz_decimals: int | None = None) -> list[str]:
    """화면 명령(nxt_open_settings) → 설정 반영. 틀린 값은 사유 목록으로 거부(아무 것도 안 바꿈).
    sz_decimals = 그 종목 HL 수량 소수 자리 — 단 수량이 이보다 잘게 적혔으면 거부(사용자
    2026-10-21)."""
    errors: list[str] = []
    new = settings_from_dict({**_as_dict(st), **body})
    if any(not qty_decimals_ok(t.qty, sz_decimals) for t in new.entries + new.exits):
        errors.append(f"수량은 소수 {sz_decimals}자리까지(HL)")
    if "start_s" in body or "end_s" in body:
        start, end = body.get("start_s", st.start_s), body.get("end_s", st.end_s)
        if not (isinstance(start, int | float) and isinstance(end, int | float)
                and 0 <= start <= end):
            errors.append("매매시간은 0 ≤ 시작 ≤ 끝")
    if "open_hms" in body and new.open_hms != body["open_hms"]:
        errors.append("개장 시각은 HH:MM:SS")
    if "hl_base_hms" in body and new.hl_base_hms != body["hl_base_hms"]:
        errors.append("HL기준시간은 HH:MM:SS")
    # 목표수익률·손절률은 양수만(사용자 2026-11-17·11-25) — 음수는 거부(0·빈칸은 없음)
    for field_key, name in (("target_profit", "목표수익률"), ("stop_rate", "손절률"),
                            ("stop_delay_s", "Dly")):
        for key in ("entries", "exits"):
            rows = body.get(key)
            if isinstance(rows, list) and any(
                    isinstance(r, dict) and isinstance(r.get(field_key), int | float)
                    and not isinstance(r.get(field_key), bool) and r[field_key] < 0
                    for r in rows):
                errors.append(f"{name}은 양수만" if name != "Dly" else "Dly는 0 이상")
                break
    sp = body.get("stop_price_rate")
    if isinstance(sp, int | float) and not isinstance(sp, bool) and sp < 0:
        errors.append("손절가율은 양수만")
    # 호가 필터(§1a): 5호가합·최소호가스프레드에 0 이하를 적으면 거부(빈칸은 "없음"으로 저장되고
    # 실행 켤 때 거부) — 0을 넣었는데 "값 없음"이 나오는 혼동을 막는다(검토 2026-11-17)
    for key, name in (("sum5_qty", "5호가합은"), ("min_spread", "최소호가스프레드는")):
        v = body.get(key)
        if isinstance(v, int | float) and not isinstance(v, bool) and v <= 0:
            errors.append(f"{name} 양수만")
    if errors:
        return errors
    st.start_s, st.end_s = new.start_s, new.end_s
    st.open_hms, st.entries, st.exits = new.open_hms, new.entries, new.exits
    st.ref_qty = new.ref_qty
    st.hl_base_hms, st.range_limit = new.hl_base_hms, new.range_limit  # 10-29 추가 칸
    st.sum5_qty, st.exclude_qty, st.min_spread = (  # 11-17 호가 필터 칸(§1a)
        new.sum5_qty, new.exclude_qty, new.min_spread)
    st.stop_price_rate = new.stop_price_rate  # 11-25 손절가율(§4c)
    return []  # enabled(On/Off)는 여기서 안 바꾼다 — nxt_open_enable 명령만


def _as_dict(st: NxtOpenSettings) -> dict[str, Any]:
    from dataclasses import asdict

    return asdict(st)
