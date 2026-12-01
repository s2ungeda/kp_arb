"""오전 NXT 개장 매매 실행 엔진 — DESIGN-nxt-open.md §3·§6.

CoreState.nxt_open(종목별 설정)과 LiveSystem을 묶는다. 이벤트 주도(별도 루프 없음):
- NXT 주식 호가(on_quote, market "nxt" — 통합호가 UH1의 NXT 쪽) → 그날 첫 호가면 T0(개장 시각 +
  유예 안일 때만) + S 갱신. S = 호가 필터(§1a, 2026-11-17: 5호가합·호가제외수량·최소호가스프레드)
  세 조건을 통과한 최우선 매도·매수호가의 중간값 — 미달이면 그 틱은 판정하지 않고(창 끝까지 계속)
  표시용 S는 직전값을 둔다. 주식 체결은 안 받는다(사용자 2026-10-28)
- HL 호가(on_quote, 선택한 호가단위 적용 1호가)·환율(on_fx) → 괴리 재계산
- 창 안(T0 + start ~ + end)이고 실행이 켜져 있으면 판정 → 맞는 단을 한꺼번에 HL 묶음 발주, 딱 한 번
발주 뒤 미체결·포지션은 건드리지 않는다(정리는 사용자). 날짜가 바뀌면 그날 상태를 비운다.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Protocol

from .disparity import est_price
from .domain.enums import Instrument, OrderType, Side, Underlying, Venue
from .domain.models import OrderIntent, Quote
from .hl_merge import merge_active_dict, merge_tick_options
from .nxt_open import (
    SOURCE,
    AutoExit,
    NxtOpenScreen,
    NxtOpenSettings,
    Plan,
    QuoteFilter,
    Tier,
    auto_exit_price,
    base_due,
    day_over,
    disparity,
    filter_quote,
    floor_qty,
    hl_current,
    judge,
    level_price,
    opposite,
    order_price,
    range_block,
    range_limits,
    remaining_tiers,
    stop_armed,
    stop_price,
    stop_triggered,
    t0_verdict,
    window_state,
)


class _System(Protocol):
    """엔진이 쓰는 LiveSystem 조각(테스트용 가짜도 같은 모양)."""

    quotes: dict[tuple[Underlying, Instrument, str], Quote]
    trades: dict[tuple[Underlying, Instrument, str], float]
    instruments: dict[tuple[Underlying, Instrument], Any]
    usdkrw_spot: float | None
    usdkrw_spot_src: str | None
    order_book: Any  # 개장매매 Off(§4d) 때 열려 있는 이 화면 주문을 찾는다 — open_orders()

    async def place_many(self, intents: Any, cloids: Any = None) -> Any: ...
    async def cancel(self, order_id: str, account: Any = None, venue: Any = None) -> None: ...
    def new_hl_cloid(self) -> str | None: ...


@dataclass
class TierResult:
    """낸 주문 한 건의 결과(화면 표시)."""

    block: str
    index: int
    side: str
    qty: float
    price: float
    order_id: str | None = None
    error: str | None = None
    auto: bool = False                # 자동청산 주문(§4a) — 상태줄 "진입1청산 …"
    auto_target: float | None = None  # 전략주문이면 그 단에 걸어 둔 목표수익률(없으면 None)
    stop: bool = False                # 손절 주문(§4c) — 상태줄 "진입1손절 …"
    stop_rate: float | None = None    # 전략주문이면 그 단의 손절률(없으면 None)
    stop_delay_s: float | None = None  # 전략주문이면 그 단의 손절 딜레이(§4d, 없으면 None)
    plain: bool = False               # 단 이름 없이 글 그대로 보일 알림 줄(개장매매 Off 등)
    # 주문이 아닌 알림 한 줄(손절을 못 낸 사유·취소 실패 등) — 발주 결과와 같은 길로 상태줄 이력에
    # 남긴다(발주한 날은 상태줄이 비고(note)를 안 보여 준다 — 검토 2026-11-25 지적 5)
    info: str | None = None


# 등록 전 체결 보관함 크기 — HL 테이커 즉시 체결은 통보가 발주 응답보다 먼저 올 수 있다(§4a-3)
EARLY_FILLS_KEEP = 200


@dataclass
class DayState:
    """종목 하나의 그날 상태 — 저장하지 않는다."""

    day: str = ""
    t0: float | None = None          # monotonic
    t0_wall: float | None = None     # epoch(표시용)
    t0_rejected: bool = False        # 첫 체결이 개장 시각 밖 → 오늘 창 없음
    fired: bool = False              # 오늘 한 단이라도 발주함(표시용)
    fired_wall: float | None = None  # 마지막 발주 시각
    fired_tiers: set[tuple[str, int]] = field(default_factory=set)  # 발주된 단 — 단마다 하루 한 번
    results: list[TierResult] = field(default_factory=list)
    s: float | None = None            # 표시용 S — 마지막으로 필터를 통과한 현재가(직전값 유지)
    s_now: float | None = None        # 지금 틱의 현재가 — 필터 미달이면 None(판정·역산가는 이것)
    nxt_quote: Quote | None = None    # 마지막 NXT 호가(훅으로 받은 것 — 필터 입력)
    # NXT 호가가 한쪽만 남으면 파서가 NXT Quote를 안 만들어(DESIGN-ls-xing §9) 마지막 양쪽 호가가
    # 남는다 → 같은 UH1 건의 통합(uni) 호가가 더 새로우면 낡은 것으로 표시(검토 2026-11-17 지적 2)
    nxt_stale: bool = False
    filter_why: str | None = None     # 지금 틱의 필터 미달 사유(통과면 None)
    filter_noted: str = ""            # 상태줄·로그에 남긴 마지막 미달 사유(같은 글은 한 번)
    hl_bid_n: float | None = None
    hl_ask_n: float | None = None
    entry_disp: float | None = None
    exit_disp: float | None = None
    note: str = ""                    # 마지막 판정 설명(미충족 사유 등)
    over_seen: bool = False           # 오늘 기회 끝남을 한 번 처리함(실행 자동 끔은 하루 한 번)
    # 전략주문 번호 → 그 단의 추적 기록(자동청산 §4a·손절 §4c). 익절 주문을 낸 뒤에도 남는다
    auto_exits: dict[str, AutoExit] = field(default_factory=dict)
    tp_orders: dict[str, str] = field(default_factory=dict)  # 익절 주문번호 → 전략주문 번호(B 집계)
    stop_noted: dict[str, str] = field(default_factory=dict)  # 손절을 못 낸 사유(같은 글은 한 번)
    hl_base: float | None = None      # §4b HL 기준가(HL기준시간의 HL 현재가) — 하루 한 번
    hl_base_wall: float | None = None
    # 금지 사유를 남긴 단 → 그 사유(같은 사유는 한 번, 사유가 바뀌면 다시 남긴다)
    blocked_noted: dict[tuple[str, int], str] = field(default_factory=dict)


class NxtOpenEngine:
    """오전 NXT 개장 매매 엔진 — 코어가 하나 만든다."""

    def __init__(self, screen: NxtOpenScreen, system: _System, *,
                 save: Any = None, clock: Any = None, wall: Any = None) -> None:
        self._screen = screen
        self._system = system
        self._save = save
        self._clock = clock or time.monotonic
        self._wall = wall or time.time
        self._log = logging.getLogger("kp_arb.nxt_open")
        self._days: dict[Underlying, DayState] = {u: DayState() for u in Underlying}
        self._tasks: set[asyncio.Task[None]] = set()
        # 등록 전 체결(§4a-3): 주문번호 → [(체결번호, 수량, 체결가)] — 발주 응답보다 먼저 온 통보
        self._early_fills: dict[str, list[tuple[str, float, float]]] = {}
        # 종목별 세대 번호(§4d) — 개장매매를 끌 때마다 1 늘린다. 발주가 오가는 사이 꺼졌으면 응답을
        # 받은 쪽이 번호가 달라진 것을 보고 그 주문을 바로 취소한다
        self._epoch: dict[Underlying, int] = {u: 0 for u in Underlying}
        for name, handler in (("on_quote", self._on_quote), ("on_fx", self._on_fx),
                              ("on_fill", self._on_fill), ("on_trade", self._on_trade)):
            hooks = getattr(system, name, None)
            if hooks is not None:
                hooks.append(handler)

    # --- 설정·명령 ---

    def settings(self, u: Underlying) -> NxtOpenSettings:
        return self._screen.of(u)

    def sz_decimals(self, u: Underlying) -> int | None:
        """그 종목 HL 수량 소수 자리(종목 메타) — 설정 저장 때 단 수량 검사용. 메타 없으면 None."""
        info = self._system.instruments.get((u, Instrument.HL_PERP))
        dec = getattr(info, "sz_decimals", None) if info is not None else None
        return int(dec) if isinstance(dec, int) else None

    def set_enabled(self, u: Underlying, block: str, value: bool) -> None:
        """실행 켜기/끄기 — block "entry"(HL매도) | "exit"(HL매수), 화면 표의 병합 버튼."""
        st = self.settings(u)
        if block == "entry":
            st.run_entry = value
        else:
            st.run_exit = value
        self._log.info("[NXT개장] %s %s 실행 %s", u.value, "진입" if block == "entry" else "청산",
                       "켬" if value else "끔")

    def set_process(self, u: Underlying, value: bool) -> None:
        """개장매매 On/Off(§4d, 사용자 2026-12-01) — 종목마다. On은 표시만 바꾼다(실행은 다시 눌러야
        켜진다). Off는 그 종목의 실행을 끄고, 익절 대기·손절 감시를 끝내고, 장부에 열려 있는 이
        화면 주문(전략주문 미체결·익절·손절)을 모두 취소한다. 그 순간 오가던 발주는 응답 쪽이
        세대 번호를 보고 취소한다(_cancel_if_off)."""
        st = self.settings(u)
        was = st.enabled
        st.enabled = value
        if value:
            if not was:
                self._log.info("[NXT개장] %s 개장매매 On(실행은 다시 켜야 함)", u.value)
            return
        st.run_entry = st.run_exit = False
        self._epoch[u] += 1
        d = self._day(u)
        # 이미 끝난 단(익절로 다 닫힘·손절 접수)은 세지 않는다 — 기록은 화면 표시용으로 남아 있다
        watched = sum(1 for ae in d.auto_exits.values() if ae.watching())
        # 엔진이 아는 주문번호(전략주문·익절·손절) — 장부에 출처 없이 들어온 주문도 잡게 같이 넘긴다
        # (검토 2026-12-01 지적 5)
        known: set[str] = set()
        for ae in d.auto_exits.values():
            known.update(x for x in (ae.order_id, ae.tp_order_id, ae.stop_order_id) if x)
        # 제자리에서 비운다 — reset_day가 같은 사전을 새 상태로 들고 가기 때문에 새로 만들면 안 된다
        d.auto_exits.clear()
        d.tp_orders.clear()
        d.stop_noted.clear()
        self._log.warning("[NXT개장] %s 개장매매 Off — 실행 끔, 익절·손절 감시 %d건 종료, "
                          "열린 주문 취소(남은 포지션은 직접 정리)", u.value, watched)
        self._spawn(self._cancel_all(u, d, watched, known))

    async def _cancel_all(self, u: Underlying, d: DayState, watched: int,
                          known: set[str] | None = None) -> None:
        """개장매매 Off — 장부에 열려 있는 그 종목의 NXT개장 출처 HL 주문을 모두 취소(+ 엔진이 아는
        번호 known 중 장부에 열려 있는 것 — 출처 표시가 없어도). 실패는 기록만(다시 보내지 않는다,
        L11). 코어를 다시 켜기 전에 나간 주문은 엔진도 모르고 장부에도 출처가 없어 못 잡는다
        (§4d-2)."""
        book = getattr(self._system, "order_book", None)
        if book is None:
            self._log.error("[NXT개장] %s Off — 장부가 없어 열린 주문을 찾지 못함(직접 확인 필요)",
                            u.value)
        opened = list(book.open_orders()) if book is not None else []
        known = known or set()
        mine = [o for o in opened
                if o.intent.venue is Venue.HYPERLIQUID and (
                    (getattr(o.intent, "source", None) == SOURCE and o.intent.underlying is u)
                    or str(o.order_id) in known)]
        failed: list[str] = []
        for o in mine:
            oid = str(o.order_id)
            try:
                await self._system.cancel(oid, None, Venue.HYPERLIQUID)
            except Exception as exc:  # noqa: BLE001 - 취소 실패·결과 모름은 기록만
                failed.append(oid)
                self._log.error("[NXT개장] %s Off 취소 실패 #%s(%s) — %s: %s(직접 확인 필요)",
                                u.value, oid, getattr(o.intent, "tag", ""),
                                type(exc).__name__, exc)
                continue
            self._log.info("[NXT개장] %s Off 취소 요청 #%s(%s)", u.value, oid,
                           getattr(o.intent, "tag", ""))
        text = f"개장매매 Off — 감시 {watched}건 종료, 주문 {len(mine)}건 취소 요청"
        if failed:
            text += f"(실패 {len(failed)}건: {', '.join('#' + f for f in failed)})"
        d.note = text
        if d.fired:  # 발주한 날은 상태줄이 비고를 안 보여 준다 — 결과 목록에 알림 줄로
            d.results.append(TierResult("entry", 0, "", 0.0, 0.0, info=text, plain=True))
            d.fired_wall = self._wall()

    async def _cancel_if_off(self, u: Underlying, epoch: int, oid: str, label: str) -> bool:
        """발주가 오가는 사이 개장매매가 꺼졌으면(세대 번호가 달라짐) 방금 받은 주문을 취소하고
        True — 부른 쪽은 그 주문에 익절·손절을 걸지 않는다. 취소 실패는 기록만(L11)."""
        if self._epoch[u] == epoch:
            return False
        d = self._day(u)

        def tell(text: str) -> None:  # 화면 상태줄 이력에도(검토 2026-12-01 지적 3)
            d.note = text
            d.results.append(TierResult("entry", 0, "", 0.0, 0.0, info=text, plain=True))
            d.fired, d.fired_wall = True, self._wall()

        try:
            await self._system.cancel(oid, None, Venue.HYPERLIQUID)
        except Exception as exc:  # noqa: BLE001 - 취소 실패·결과 모름은 기록만
            tell(f"개장매매 Off 뒤 접수된 {label} #{oid} 취소 실패 — 체결됐을 수 있음, 직접 확인")
            self._log.error("[NXT개장] %s Off 뒤 받은 %s #%s 취소 실패 — %s: %s(직접 확인 필요)",
                            u.value, label, oid, type(exc).__name__, exc)
            return True
        tell(f"개장매매 Off 뒤 접수된 {label} #{oid} 취소 요청 — 체결된 수량은 직접 정리")
        self._log.warning("[NXT개장] %s 개장매매 Off 뒤 받은 %s #%s 취소 요청", u.value, label, oid)
        return True

    def chance_over(self, u: Underlying) -> str | None:
        """오늘 기회가 끝났으면 그 사유(실행 켜기 거부 문구용), 아니면 None — 사용자 2026-10-21
        "시간이 지났는데 안 꺼짐": 지난 뒤에 켜는 것도 막아야 켜 둔 채 남지 않는다."""
        d, st = self._day(u), self.settings(u)
        if not self._is_over(d, st):
            return None
        if remaining_tiers(st, d.fired_tiers) == 0 and d.fired:
            return "오늘 발주 끝(전 단)"
        if d.t0_rejected:
            return "오늘 판정 없음(개장 밖)"
        if d.t0 is not None:
            return "오늘 창 끝"
        return f"개장 {st.open_hms} 지남"

    def reset_day(self, u: Underlying) -> None:
        """개장 시각이 바뀌면 그 종목의 오늘 상태(첫 체결·개장 밖 판정·발주 끝·자동 끔 처리)를 새로
        시작(사용자 2026-10-21 시험: 14:18 개장 밖 판정이 남아 14:45로 바꿔도 창이 안 열리고 자동
        끔도 안 걸림). 발주한 날도 되돌린다(사용자 2026-10-22 결정 1) — 개장 시각 변경은 사람이
        일부러 하는 일이고 켜기도 다시 눌러야 하므로 "하루 한 번"은 '한 개장 시각에 한 번'으로."""
        d = self._day(u)
        if d.fired:
            self._log.warning("[NXT개장] %s 개장 시각 변경 — 오늘 이미 발주(%s)했지만 상태를 "
                              "되돌려 다시 켤 수 있게 함", u.value, _hms(d.fired_wall))
        else:
            self._log.info("[NXT개장] %s 개장 시각 변경 → 오늘 상태 초기화", u.value)
        # 이미 나간 주문의 추적 기록(익절 대기·손절 감시 §4c-7 "그날 동안")은 들고 간다 — 지우면
        # 살아 있는 포지션의 손절이 조용히 끝난다(검토 2026-11-25 지적 6)
        new = DayState(day=d.day)
        new.auto_exits, new.tp_orders, new.stop_noted = d.auto_exits, d.tp_orders, d.stop_noted
        if new.auto_exits:
            self._log.info("[NXT개장] %s 나간 주문 %d건의 익절·손절 감시는 이어 간다", u.value,
                           len(new.auto_exits))
        self._days[u] = new

    def _is_over(self, d: DayState, st: NxtOpenSettings) -> bool:
        window = window_state(self._clock(), d.t0, st.start_s, st.end_s)
        all_fired = d.fired and remaining_tiers(st, d.fired_tiers) == 0
        return day_over(self._wall(), st.open_hms, window, d.t0_rejected, all_fired, st.end_s)

    def _auto_off(self, u: Underlying, d: DayState, st: NxtOpenSettings) -> None:
        """오늘 기회가 끝나면 진입·청산 실행을 자동으로 끈다(사용자 2026-10-21) — 발주 뒤·창 끝
        미충족·개장 밖·첫 체결 없이 시각 지남. 하루 한 번(over_seen). 기회가 끝난 뒤에 켜는 것은
        코어가 chance_over로 거부하고, 개장 시각을 바꾸면 reset_day로 다시 시작한다."""
        if d.over_seen or not self._is_over(d, st):
            return
        d.over_seen = True
        if not (st.run_entry or st.run_exit):
            return
        st.run_entry = st.run_exit = False
        if d.fired and remaining_tiers(st, d.fired_tiers) == 0:
            why = "전 단 발주 끝"
        elif d.t0_rejected:
            why = "오늘 판정 없음(개장 밖)"
        elif d.t0 is not None:
            why = "창 끝" if d.fired else "창 끝 미충족"
        else:
            why = "첫 체결 없음"
        if not d.fired:  # 발주한 날은 상태줄이 발주 결과를 보여 주므로 비고를 안 바꾼다
            d.note = f"{why} · 자동 끔"
        self._log.info("[NXT개장] %s 오늘 기회 끝(%s) — 진입·청산 실행 자동 끔", u.value, why)

    # --- 이벤트 ---

    def _day(self, u: Underlying) -> DayState:
        today = time.strftime("%Y-%m-%d", time.localtime(self._wall()))
        d = self._days[u]
        if d.day != today:
            d = self._days[u] = DayState(day=today)
        return d

    def _on_nxt_quote(self, quote: Quote) -> None:
        """NXT 주식 호가(UH1의 NXT 쪽, 매도·매수 양쪽 다 있을 때만 온다) — 그날 첫 호가가 T0(사용자
        2026-10-28 답 1: 개장 시각 뒤 첫 NXT 호가 — 운영 실측 개장 전 NXT 호가 0건, 08:00 첫 분에
        체결과 같이 옴; 2026-11-17 답 4 "T0는 그대로" — 필터 통과와 무관). S는 _compute의 호가
        필터가 정한다. 양쪽 가격이 없는 호가는 T0 후보로 안 본다."""
        u = quote.underlying
        d = self._day(u)
        if not (quote.bid > 0 and quote.ask > 0):
            self._evaluate(u)
            return
        d.nxt_quote, d.nxt_stale = quote, False
        if d.t0 is None and not d.t0_rejected:
            now_wall = self._wall()
            st = self.settings(u)
            verdict = t0_verdict(now_wall, st.open_hms)
            if verdict == "early":
                pass  # 개장 전 호가 — T0 후보 아님(무시), 개장 뒤 첫 호가를 기다린다
            elif verdict == "ok":
                d.t0, d.t0_wall = self._clock(), now_wall
                self._compute(u, d)  # 첫 호가의 현재가(또는 미달 사유)를 로그에
                self._log.info("[NXT개장] %s 첫 NXT 호가 %s 현재가 %s — 창 +%.1f~+%.1f초", u.value,
                               _hms(now_wall), f"{d.s_now:,.0f}" if d.s_now else
                               f"없음({d.filter_why})", st.start_s, st.end_s)
            else:
                d.t0_rejected = True
                d.note = "오늘 판정 없음(개장 밖)"
                self._log.warning("[NXT개장] %s 첫 NXT 호가가 %s(개장 %s 기준 유예 밖) — 오늘 창 "
                                  "없음", u.value, _hms(now_wall), st.open_hms)
        self._evaluate(u)

    def _on_quote(self, quote: Quote) -> None:
        if quote.instrument is Instrument.HL_PERP:
            self._evaluate(quote.underlying)
        elif quote.instrument is Instrument.KR_STOCK and quote.market == "nxt":
            self._on_nxt_quote(quote)
        elif quote.instrument is Instrument.KR_STOCK and quote.market == "uni":
            # UH1 한 건은 uni → krx → nxt 순으로 갈라져 온다(hotime 같음). uni가 마지막 NXT 호가보다
            # 새롭거나 같은데 뒤따르는 NXT 호가가 없으면(NXT 한쪽 호가) 마지막 NXT 호가는 낡은 것 —
            # 같은 건의 NXT 호가가 바로 뒤에 오면 그때 다시 산다. 여기선 판정하지 않는다(같은 건
            # 사이에서 "호가 없음"을 남기지 않게)
            d = self._day(quote.underlying)
            if d.nxt_quote is not None and quote.ts >= d.nxt_quote.ts:
                d.nxt_stale = True

    def _on_fx(self) -> None:
        for u in Underlying:
            self._evaluate(u)

    def _on_trade(self, tick: Any) -> None:
        """HL 체결(현재가)이 바뀔 때도 손절 조건(§4c)을 본다 — HL 현재가 = 마지막 체결가."""
        if getattr(tick, "instrument", None) is Instrument.HL_PERP:
            u = tick.underlying
            self._check_stops(u, self._day(u))

    # --- 계산·판정 ---

    def _compute(self, u: Underlying, d: DayState) -> None:
        st = self.settings(u)
        hl = self._system.quotes.get((u, Instrument.HL_PERP, "hl"))
        bids = (hl.bids if hl.bids else [(hl.bid, hl.bid_qty or 1.0)]) if hl else None
        asks = (hl.asks if hl.asks else [(hl.ask, hl.ask_qty or 1.0)]) if hl else None
        # 선택한 호가단위(틱 머지, 코어 공용 hl_merge)를 적용한 호가창을 기준수량만큼 쓸어담은
        # est 가격(체결쏴 모니터와 같음) — 진입은 매수호가창, 청산은 매도호가창.
        # 기준수량 0이면 1호가
        if st.ref_qty > 0:
            d.hl_bid_n = est_price(bids or [], st.ref_qty) if bids else None
            d.hl_ask_n = est_price(asks or [], st.ref_qty) if asks else None
        else:
            d.hl_bid_n = level_price(bids, 1)
            d.hl_ask_n = level_price(asks, 1)
        # 현재가 = 호가 필터(§1a) 통과한 NXT 최우선 매도·매수호가의 중간값. 미달이면 지금 틱의
        # 현재가(s_now)는 없음 — 판정·역산가는 비고, 표시용 S·괴리는 직전값 유지(사용자 2026-11-17
        # "처음부터 못 구했다면 '-', 중간에 못 구하면 직전값")
        nq = d.nxt_quote or self._system.quotes.get((u, Instrument.KR_STOCK, "nxt"))
        if d.nxt_stale:  # NXT가 한쪽 호가뿐 — 마지막 양쪽 호가로 판정하면 안 된다
            fq = QuoteFilter(why="NXT 호가 없음(한쪽 호가)")
        else:
            fq = filter_quote(nq.bids if nq else None, nq.asks if nq else None,
                              st.sum5_qty, st.exclude_qty, st.min_spread)
        d.s_now, d.filter_why = fq.price, fq.why
        if fq.price is not None:
            d.s = fq.price
        fx = self._system.usdkrw_spot
        d.entry_disp = disparity(fx, d.hl_bid_n, d.s)
        d.exit_disp = disparity(fx, d.hl_ask_n, d.s)
        self._capture_base(u, d)

    # --- 리스크 방지(§4b, 사용자 2026-10-29) ---

    def _hl_now(self, u: Underlying) -> float | None:
        """HL 현재가 = 마지막 체결가, 없으면 호가 중간값(§4b, 확인 5)."""
        hq = self._system.quotes.get((u, Instrument.HL_PERP, "hl"))
        return hl_current(self._system.trades.get((u, Instrument.HL_PERP, "hl")),
                          hq.bid if hq else None, hq.ask if hq else None)

    def _capture_base(self, u: Underlying, d: DayState) -> None:
        """HL기준시간을 지난 첫 시세(10초 안)에서 HL 현재가를 기준가로 — 하루 한 번."""
        if d.hl_base is not None:
            return
        st = self.settings(u)
        if not base_due(self._wall(), st.hl_base_hms):
            return
        now = self._hl_now(u)
        if now is None:
            return
        d.hl_base, d.hl_base_wall = now, self._wall()
        sell_lim, buy_lim = range_limits(now, st.range_limit)
        self._log.info("[NXT개장] %s HL 기준가 %.1f(%s, 기준시간 %s) — 매도 한도 %.1f 매수 한도 "
                       "%.1f(범위 %g%%)", u.value, now, _hms(d.hl_base_wall), st.hl_base_hms,
                       sell_lim, buy_lim, st.range_limit * 100)

    def _blocked(self, u: Underlying, d: DayState, side: Side) -> str | None:
        """§4b-3: 지금 HL 현재가가 범위 밖이면 사유(금지), 아니면 None."""
        return range_block(side, self._hl_now(u), d.hl_base, self.settings(u).range_limit)

    def _evaluate(self, u: Underlying) -> None:
        """시세 하나가 올 때마다 — src는 깨운 시세("NXT"/"HL"/"환율", 임시 진단 로그용)."""
        d = self._day(u)
        self._compute(u, d)
        self._check_stops(u, d)  # 손절(§4c)은 창·실행과 무관하게 그 단이 끝날 때까지 본다
        st = self.settings(u)
        self._auto_off(u, d, st)
        if not (st.run_entry or st.run_exit):
            return
        if window_state(self._clock(), d.t0, st.start_s, st.end_s) != "open":
            return
        # 호가 필터(§1a) 미달이면 이 틱은 판정 없음 — 창 끝까지 계속 보고, 사유는 바뀔 때만 상태줄·
        # 로그(답 5·6). 통과한 틱에만 그 현재가로 판정한다
        if d.s_now is None:
            miss = d.filter_why or "현재가 없음"
            if d.filter_noted != miss:
                d.filter_noted = miss
                d.note = miss
                self._log.info("[NXT개장] %s %s — 판정 안 함", u.value, miss)
            return
        if d.filter_noted:  # 통과도 상태 변화 — 옛 미달 사유를 지우고, 다시 막히면 다시 남긴다
            d.filter_noted = ""
            d.note = "호가 필터 통과 — 판정 중"
            self._log.info("[NXT개장] %s 호가 필터 통과(현재가 %s) — 판정 재개", u.value,
                           f"{d.s_now:,.0f}")
        # 발주된 단은 빼고 판정 — 나머지 단은 창이 끝날 때까지 계속(사용자 2026-10-23)
        plans = judge(d.entry_disp, d.exit_disp, st, d.fired_tiers)
        # §4b 금지: 범위 밖이면 그 단은 이번에 안 내고 발주된 단으로 치지 않는다(창 끝까지 계속
        # 시도 — 확인 8). 사유는 단마다 같은 글이면 한 번만(바뀌면 다시) 남긴다.
        allowed: list[Plan] = []
        blocked: list[str] = []
        for p in plans:
            why = self._blocked(u, d, p.side)
            if why is None:
                allowed.append(p)
                continue
            blocked.append(f"{_tier_name(p.block, p.index)} {why}")
            if d.blocked_noted.get((p.block, p.index)) != why:
                d.blocked_noted[(p.block, p.index)] = why
                d.note = f"{_tier_name(p.block, p.index)} {why}"
                self._log.warning("[NXT개장] %s %s", u.value, d.note)
        plans = allowed
        if not plans:
            return
        d.fired_tiers.update((p.block, p.index) for p in plans)  # 단마다 한 번 — 발주 전에 잠근다
        d.fired, d.fired_wall = True, self._wall()
        # 판정한 그 틱의 현재가를 넘긴다 — 태스크가 돌기 전에 다른 시세 이벤트가 s_now를 바꿀 수
        # 있다
        # 세대 번호는 **띄우는 지금** 잡는다 — 태스크가 돌기 전에 개장매매 Off가 끼어들면 태스크가
        # 새 번호를 기준으로 잡아 Off 뒤에 주문을 내게 된다(검토 2026-12-01 지적 1)
        task = asyncio.create_task(
            self._fire(u, d, plans, d.fired_wall, d.s_now, self._epoch[u]))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _fire(self, u: Underlying, d: DayState, plans: list[Plan],
                    decided_wall: float | None = None, s: float | None = None,
                    epoch: int | None = None) -> None:
        """s = 판정한 그 틱의 현재가(§1a 필터 통과값) — 발주 가격은 이것으로 푼다. epoch = 판정한
        때의 세대 번호(§4d) — 그 사이 개장매매가 꺼졌으면 내지 않는다."""
        if epoch is None:
            epoch = self._epoch[u]
        if self._epoch[u] != epoch:
            self._log.warning("[NXT개장] %s 판정 뒤 개장매매 Off — 발주 안 함: %s", u.value,
                              [_tier_name(p.block, p.index) for p in plans])
            return
        fx = self._system.usdkrw_spot
        info = self._system.instruments.get((u, Instrument.HL_PERP))
        sz_dec = getattr(info, "sz_decimals", None) if info is not None else None
        intents: list[OrderIntent] = []
        results: list[TierResult] = []
        for p in plans:
            px = (order_price(s, p.price_spread, fx, p.side, sz_dec)
                  if s is not None and fx is not None else None)
            res = TierResult(p.block, p.index, p.side.value, p.qty, px or 0.0)
            results.append(res)
            if px is None:
                res.error = "주문가 계산 불가(S·환율 없음)"
                continue
            # 자동청산(§4a-2, 2026-11-17): 가격은 전량 체결 뒤 체결평균가로 — 여기선 목표수익률만.
            # 손절률(§4c)도 같이 걸어 둔다
            res.auto_target, res.stop_rate = p.target_profit, p.stop_rate
            res.stop_delay_s = p.stop_delay_s
            tag = f"{'진입' if p.block == 'entry' else '청산'}{p.index + 1}"
            intents.append(OrderIntent(
                venue=Venue.HYPERLIQUID, underlying=u, instrument=Instrument.HL_PERP,
                side=p.side, qty=p.qty, order_type=OrderType.LIMIT, price=px,
                source=SOURCE, tag=tag))
        d.results.extend(results)  # 같은 창에서 여러 번 발주될 수 있어 누적
        self._log.info("[NXT개장] %s 판정 %s 발주 %s — 진입괴리 %s 청산괴리 %s S %s 환 %s: %s",
                       u.value, _hms(decided_wall), _hms(self._wall()), _pct(d.entry_disp),
                       _pct(d.exit_disp),
                       f"{s:,.0f}" if s else "-", f"{fx:.2f}" if fx else "-",
                       [(r.block, r.index + 1, r.side, r.qty, r.price) for r in results])
        if not intents:
            return
        # 결정 94(exec, 사용자 2026-11-19): 보내기 직전 HL 호가 5단(양쪽)과 단별 est(그 방향 호가를
        # 수량만큼 쓸어담은 평균 예상가) — 체결가와의 갭을 "발주→체결"로 가르고 잔량 부족/가격
        # 이동을 구분
        hq = self._system.quotes.get((u, Instrument.HL_PERP, "hl"))
        if hq is not None and hq.bid and hq.ask:
            bids = hq.bids or [(hq.bid, hq.bid_qty or 1.0)]
            asks = hq.asks or [(hq.ask, hq.ask_qty or 1.0)]
            ests = [(it.tag,
                     f"{est_price(bids if it.side is Side.SELL else asks, float(it.qty)):g}")
                    for it in intents]
            self._log.info("[NXT개장] %s 발주 직전 HL 호가 — 매수측 %s / 매도측 %s / 단별 est %s",
                           u.value, " ".join(f"{p:g}×{q:g}" for p, q in bids[:5]),
                           " ".join(f"{p:g}×{q:g}" for p, q in asks[:5]), ests)
        else:
            self._log.info("[NXT개장] %s 발주 직전 HL 호가 없음", u.value)
        cloids = [self._system.new_hl_cloid() for _ in intents]
        try:
            outs = await self._system.place_many(intents, cloids)
        except Exception as exc:  # noqa: BLE001 - 예외는 전부 실패로 기록(재전송 없음)
            for r in results:
                if r.error is None:
                    r.error = f"{type(exc).__name__}: {exc}"
            self._log.error("[NXT개장] %s 묶음 발주 실패: %s", u.value, exc)
            return
        live = [r for r in results if r.error is None]
        for r, out in zip(live, outs, strict=False):
            r.order_id = getattr(out, "order_id", None)
            r.error = getattr(out, "error", None)
            self._log.info("[NXT개장] %s %s%d %s %s @ %s → %s", u.value,
                           "진입" if r.block == "entry" else "청산", r.index + 1, r.side,
                           r.qty, r.price, r.order_id or f"실패 {r.error}")
            if r.order_id and await self._cancel_if_off(
                    u, epoch, str(r.order_id), _tier_name(r.block, r.index)):
                continue
            if r.order_id and (r.auto_target is not None or r.stop_rate is not None):
                self._arm_auto_exit(u, d, r)
        self._auto_off(u, d, self.settings(u))  # 발주했으니 오늘은 끝 — 실행 끔

    # --- 자동청산(§4a, 사용자 2026-10-29)·손절(§4c, 사용자 2026-11-25) ---

    def _arm_auto_exit(self, u: Underlying, d: DayState, r: TierResult) -> None:
        """전략주문 주문번호에 추적 기록(자동청산 대기·손절 감시)을 걸고, 등록 전에 온 체결이
        있으면 합친다."""
        oid = str(r.order_id)
        ae = AutoExit(order_id=oid, block=r.block, index=r.index, side=opposite(Side(r.side)),
                      qty=float(r.qty), target_profit=float(r.auto_target or 0.0),
                      stop_rate=r.stop_rate, stop_price_rate=self.settings(u).stop_price_rate,
                      stop_delay_s=r.stop_delay_s)
        d.auto_exits[oid] = ae
        self._log.info("[NXT개장] %s %s 자동청산 대기 #%s — 전량 체결되면 %s %s @ 평균가 %s%g%%"
                       " / 손절률 %s Dly %s",
                       u.value, _tier_name(r.block, r.index), oid, ae.side.value, ae.qty,
                       "-" if ae.side is Side.BUY else "+", ae.target_profit * 100,
                       f"{ae.stop_rate * 100:g}%" if ae.stop_rate is not None else "없음",
                       f"{ae.stop_delay_s:g}초" if ae.stop_delay_s else "없음")
        done = False
        for fid, qty, price in self._early_fills.pop(oid, []):
            done = ae.add_fill(fid, qty, price) or done
        if done:
            self._fire_auto_exit(u, d, oid)
        self._check_stops(u, d)

    def _on_fill(self, fill: Any) -> None:
        """체결 통보 — 추적 중인 전략주문이면 누적(A), 전량이면 자동청산 발주. 익절 주문의 체결이면
        B에 누적(§4c). 아직 등록 안 된 주문번호면 잠시 보관(HL 즉시 체결은 통보가 발주 응답보다
        먼저 온다).
        같은 훅으로 LS 주식·선물 체결도 오고 LS 주문번호는 HL oid와 겹칠 수 있다(L12) — 주문 키는
        (거래소, 계좌, 번호)(결정 92)이고 이 엔진 주문은 전부 (HL, None, oid)라 HL 통보만 본다."""
        if getattr(fill, "venue", None) is not Venue.HYPERLIQUID:
            return
        oid = str(getattr(fill, "order_id", "") or "")
        if not oid:
            return
        fid = str(getattr(fill, "fill_id", "") or "")
        qty = float(getattr(fill, "qty", 0.0) or 0.0)
        price = float(getattr(fill, "price", 0.0) or 0.0)
        for u, d in self._days.items():
            ae = d.auto_exits.get(oid)
            if ae is not None:
                if ae.add_fill(fid, qty, price):
                    self._fire_auto_exit(u, d, oid)
                self._check_stops(u, d)
                # 손절이 나간 뒤 전략주문이 더 체결됐다(취소보다 체결이 빨랐거나 취소 실패) — 그
                # 수량은 익절도 손절도 없다. 주문은 더 내지 않고 알리기만 한다(§4c-6 [OPEN])
                left = ae.open_qty() - ae.stop_qty
                if ae.stopped and ae.stop_qty > 0 and left > 1e-9:
                    self._stop_info(u, d, ae, f"뒤 추가 체결 — 주문 없는 수량 {left:g}(직접 정리)")
                return
            owner = d.auto_exits.get(d.tp_orders.get(oid, ""))
            if owner is not None:  # 익절 주문의 체결 — B
                owner.add_tp_fill(fid, qty)
                return
        kept = self._early_fills.setdefault(oid, [])
        kept.append((fid, qty, price))
        while len(self._early_fills) > EARLY_FILLS_KEEP:  # 오래된 주문번호부터 버림
            self._early_fills.pop(next(iter(self._early_fills)))

    def _fire_auto_exit(self, u: Underlying, d: DayState, oid: str) -> None:
        """전량 체결 → 익절 주문 한 번. 손절이 이미 나간 단은 내지 않는다(§4c-6). 기록은 손절
        감시를 위해 남긴다."""
        ae = d.auto_exits.get(oid)
        if ae is None or ae.tp_sent or ae.stopped:
            return
        ae.tp_sent = True
        if ae.target_profit <= 0:  # 목수률 없는 단(실행 가드가 막지만 방어) — 익절 없이 손절만 본다
            ae.stop_from = self._clock()  # 낼 익절이 없다 — 지금부터 손절 감시(§4d-5)
            return
        self._spawn(self._place_auto_exit(u, d, ae, self._epoch[u]))

    def _check_stops(self, u: Underlying, d: DayState) -> None:
        """손절 조건(§4c-4)을 단마다 — C = A − B > 0 이고 HL 현재가가 체결평균가에서 손절률만큼
        불리하면 손절 주문을 한 번 낸다. 손절가율이 없거나 범위제한(§4b)에 걸리면 이번엔 안 내고
        (한 번으로 치지 않음) 사유를 한 번만 남긴다."""
        if not d.auto_exits:
            return
        hl_now = self._hl_now(u)
        info = self._system.instruments.get((u, Instrument.HL_PERP))
        sz_dec = getattr(info, "sz_decimals", None) if info is not None else None
        for ae in d.auto_exits.values():
            if ae.stop_rate is None or ae.stopped:
                continue
            # 익절 주문을 낸 뒤, 그 시각부터 Dly초가 지난 뒤에만 본다(§4d-4·5, 사용자 2026-12-01).
            # 일부만 체결돼 익절을 아직 안 낸 단은 손절하지 않는다
            if not stop_armed(ae.stop_from, ae.stop_delay_s, self._clock()):
                continue
            qty = floor_qty(ae.open_qty(), sz_dec)
            avg = ae.avg_price()
            if qty <= 0 or avg is None or not stop_triggered(ae.side, avg, ae.stop_rate, hl_now):
                continue
            # 손절가율은 발주 때 잡아 둔 값(손절률과 같은 시점) — 그때 없었으면 지금 설정값
            rate = (ae.stop_price_rate if ae.stop_price_rate is not None
                    else self.settings(u).stop_price_rate)
            why = "손절가율 없음" if rate is None else self._blocked(u, d, ae.side)
            if why is not None:
                if d.stop_noted.get(ae.order_id) != why:
                    d.stop_noted[ae.order_id] = why
                    self._stop_info(u, d, ae, f"안 냄 — {why}")
                continue
            assert rate is not None
            ae.stopped, ae.stop_qty = True, qty  # 단마다 한 번 — 보내기 전에 잠근다(L11)
            self._spawn(self._place_stop(u, d, ae, qty, avg, rate, hl_now, self._epoch[u]))

    def _stop_info(self, u: Underlying, d: DayState, ae: AutoExit, text: str) -> None:
        """손절 알림 한 줄(못 낸 사유·취소 실패·손절 뒤 추가 체결) — 로그와 상태줄 이력에. 발주한
        날은 상태줄이 비고를 안 보여 주므로 발주 결과 목록에 알림 줄로 넣는다."""
        d.note = f"{_tier_name(ae.block, ae.index)}손절 {text}"
        d.results.append(TierResult(ae.block, ae.index, ae.side.value, 0.0, 0.0, stop=True,
                                    info=text))
        d.fired, d.fired_wall = True, self._wall()
        self._log.warning("[NXT개장] %s %s(#%s 체결 %g 평균 %s 익절 체결 %g)", u.value, d.note,
                          ae.order_id, ae.filled, ae.avg_price(), ae.tp_filled)

    async def _place_stop(self, u: Underlying, d: DayState, ae: AutoExit, qty: float,
                          avg: float, rate: float, hl_now: float | None,
                          epoch: int | None = None) -> None:
        """손절 주문(§4c-5·6·13): 수량 C를 체결평균가 × (1 ± (손절률 + 손절가율))에 GTC 지정가(IOC
        제외). 발주가
        성공하면 곧바로 익절 주문과 전략주문의 남은 미체결을 취소한다(사용자 2026-11-25 답 3·4)."""
        name = _tier_name(ae.block, ae.index)
        info = self._system.instruments.get((u, Instrument.HL_PERP))
        sz_dec = getattr(info, "sz_decimals", None) if info is not None else None
        price = stop_price(avg, ae.stop_rate or 0.0, rate, ae.side, sz_dec)
        res = TierResult(ae.block, ae.index, ae.side.value, qty, price or 0.0, stop=True)
        if epoch is None:
            epoch = self._epoch[u]
        if self._epoch[u] != epoch:  # 띄운 뒤 개장매매가 꺼짐 — 손절도 내지 않는다(§4d)
            return

        def record() -> None:  # 결과는 응답(또는 실패)이 정해진 뒤에 — 화면이 빈 결과를 안 본다
            d.results.append(res)
            d.fired, d.fired_wall = True, self._wall()

        if price is None:
            res.error = f"손절가 계산 불가(평균 {avg:.4f} 손절가율 {rate:g})"
            record()
            self._log.error("[NXT개장] %s %s손절 안 냄 — %s", u.value, name, res.error)
            return
        intent = OrderIntent(venue=Venue.HYPERLIQUID, underlying=u, instrument=Instrument.HL_PERP,
                             side=ae.side, qty=qty, order_type=OrderType.LIMIT, price=price,
                             source=SOURCE, tag=f"{name}손절", priority_exempt=True)
        self._log.warning("[NXT개장] %s %s손절 발주 — #%s 체결 %g(평균 %.4f) 익절 체결 %g → %s %g"
                          " @ %s(HL 현재가 %s, 손절률 %g%% 손절가율 %g%%)", u.value, name,
                          ae.order_id, ae.filled, avg, ae.tp_filled, ae.side.value, qty, price,
                          hl_now, (ae.stop_rate or 0.0) * 100, rate * 100)
        try:
            outs = await self._system.place_many([intent], [self._system.new_hl_cloid()])
        except Exception as exc:  # noqa: BLE001 - 실패는 기록만(재전송 없음, CLAUDE.md §7 L11)
            res.error = f"{type(exc).__name__}: {exc}"
            record()
            self._log.error("[NXT개장] %s %s손절 발주 실패(결과 모름일 수 있음 — 다시 안 보냄): %s",
                            u.value, name, exc)
            return
        out = outs[0] if outs else None
        res.order_id = getattr(out, "order_id", None)
        res.error = getattr(out, "error", None)
        record()
        self._log.warning("[NXT개장] %s %s손절 %s %g @ %s → %s", u.value, name, ae.side.value,
                          qty, price, res.order_id or f"실패 {res.error}")
        if not res.order_id:
            return  # 손절이 안 나갔으면 익절 주문은 그대로 둔다(§4c-6)
        if await self._cancel_if_off(u, epoch, str(res.order_id), f"{name}손절"):
            return  # 응답 전 개장매매가 꺼짐 — 손절 주문도 취소하고 끝(익절은 Off가 취소했다)
        ae.stop_order_id = str(res.order_id)  # 접수됨 — 이제부터 익절 주문을 취소해도 된다
        await self._cancel_tp(u, d, ae)
        if ae.filled < ae.qty - 1e-9:
            await self._cancel_after_stop(u, d, ae, "전략주문 미체결", ae.order_id)

    async def _cancel_tp(self, u: Underlying, d: DayState, ae: AutoExit) -> None:
        """손절이 접수된 단의 익절 주문 취소 — 한 번만(손절 응답과 익절 응답 어느 쪽이 늦게 오든
        늦은 쪽이 부른다). 익절 주문번호를 아직 모르면 아무것도 안 한다."""
        if not ae.stop_order_id or not ae.tp_order_id or ae.tp_cancel_sent:
            return
        ae.tp_cancel_sent = True
        await self._cancel_after_stop(u, d, ae, "익절 주문", ae.tp_order_id)

    async def _cancel_after_stop(self, u: Underlying, d: DayState, ae: AutoExit, label: str,
                                 oid: str) -> None:
        """손절 뒤 취소 한 건 — 실패는 로그·상태줄에만(다시 보내지 않는다, L11)."""
        try:
            await self._system.cancel(oid, None, Venue.HYPERLIQUID)
        except Exception as exc:  # noqa: BLE001 - 취소 실패·결과 모름은 기록만
            self._stop_info(u, d, ae, f"뒤 {label} #{oid} 취소 실패")
            self._log.error("[NXT개장] %s %s #%s 취소 실패 — %s: %s(직접 확인 필요)", u.value,
                            label, oid, type(exc).__name__, exc)
            return
        self._log.info("[NXT개장] %s %s손절 뒤 %s #%s 취소 요청", u.value,
                       _tier_name(ae.block, ae.index), label, oid)

    def _spawn(self, coro: Any) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _place_auto_exit(self, u: Underlying, d: DayState, ae: AutoExit,
                               epoch: int | None = None) -> None:
        """익절 주문을 내고, 끝나면(접수·거부·못 냄 어느 쪽이든) 그 시각을 손절 감시의 기준으로
        잡는다(§4d-4·5 — Dly는 여기서부터 센다). 그 뒤 손절 조건을 한 번 본다. epoch = 띄운 때의
        세대 번호 — 그 사이 개장매매가 꺼졌으면 내지 않는다."""
        if epoch is None:
            epoch = self._epoch[u]
        if self._epoch[u] != epoch:
            return
        try:
            await self._send_auto_exit(u, d, ae, epoch)
        finally:
            if self._epoch[u] == epoch:  # 그 사이 개장매매가 꺼졌으면 감시는 이미 끝났다
                ae.stop_from = self._clock()
        if self._epoch[u] == epoch:
            self._check_stops(u, d)

    async def _send_auto_exit(self, u: Underlying, d: DayState, ae: AutoExit,
                              epoch: int) -> None:
        """자동청산 주문(§4a-3): 전략주문 수량 전부를 **체결평균가 × (1 ∓ 목표수익률)**(사용자
        2026-11-17 — 매수 내림·매도 올림)에, 반대 방향 GTC 지정가. 자동청산 주문에는 다시 자동청산을
        걸지 않는다."""
        name = _tier_name(ae.block, ae.index)
        info = self._system.instruments.get((u, Instrument.HL_PERP))
        sz_dec = getattr(info, "sz_decimals", None) if info is not None else None
        avg = ae.avg_price()
        price = (auto_exit_price(avg, ae.target_profit, ae.side, sz_dec)
                 if avg is not None else None)
        res = TierResult(ae.block, ae.index, ae.side.value, ae.qty, price or 0.0, auto=True)
        d.results.append(res)
        if price is None:
            res.error = ("체결평균가 없음" if avg is None
                         else f"자동청산가 계산 불가(평균 {avg:.4f} 목표 {ae.target_profit:g})")
            d.fired, d.fired_wall = True, self._wall()
            self._log.warning("[NXT개장] %s %s청산 안 냄 — %s(#%s 체결 %g)", u.value, name,
                              res.error, ae.order_id, ae.filled)
            return
        why = self._blocked(u, d, ae.side)  # §4b — 자동청산도 금지 검사, 걸리면 내지 않고 끝
        if why is not None:
            res.error = why
            d.fired, d.fired_wall = True, self._wall()
            self._log.warning("[NXT개장] %s %s청산 안 냄 — %s", u.value, name, why)
            return
        # 익절 주문은 호가창에 걸어 두는 것 — 우선수수료 구간이어도 IOC로 내지 않는다
        # (priority_exempt, DESIGN-hl-priority-fee §1 — 검토 2026-11-17 H3)
        intent = OrderIntent(venue=Venue.HYPERLIQUID, underlying=u, instrument=Instrument.HL_PERP,
                             side=ae.side, qty=ae.qty, order_type=OrderType.LIMIT, price=price,
                             source=SOURCE, tag=f"{name}청산", priority_exempt=True)
        self._log.info("[NXT개장] %s %s청산 발주 — #%s 전량 체결 평균 %.4f → %s %s @ %s(목표 %g%%)",
                       u.value, name, ae.order_id, avg, ae.side.value, ae.qty, price,
                       ae.target_profit * 100)
        try:
            outs = await self._system.place_many([intent], [self._system.new_hl_cloid()])
        except Exception as exc:  # noqa: BLE001 - 실패는 기록만(재전송 없음, CLAUDE.md §7)
            res.error = f"{type(exc).__name__}: {exc}"
            self._log.error("[NXT개장] %s %s청산 발주 실패: %s", u.value, name, exc)
            return
        out = outs[0] if outs else None
        res.order_id = getattr(out, "order_id", None)
        res.error = getattr(out, "error", None)
        d.fired, d.fired_wall = True, self._wall()
        self._log.info("[NXT개장] %s %s청산 %s %s @ %s → %s", u.value, name, ae.side.value, ae.qty,
                       price, res.order_id or f"실패 {res.error}")
        if not res.order_id:
            return
        # 익절 주문번호를 걸어 둔다 — 그 체결이 B(§4c-3). 응답보다 먼저 온 체결이 있으면 합친다
        tp_oid = str(res.order_id)
        if await self._cancel_if_off(u, epoch, tp_oid, f"{name}청산"):
            return  # 응답 전 개장매매가 꺼짐 — 방금 걸린 익절 주문을 취소하고 끝
        ae.tp_order_id = tp_oid
        d.tp_orders[tp_oid] = ae.order_id
        for fid, qty, _px in self._early_fills.pop(tp_oid, []):
            ae.add_tp_fill(fid, qty)
        # 익절 발주가 오가는 사이 손절이 **접수됐으면** 방금 걸린 익절 주문을 취소한다. 손절이 아직
        # 오가는 중이면 손절 응답 쪽이 취소하고, 손절이 거부됐으면 익절 주문은 남긴다(§4c-6)
        await self._cancel_tp(u, d, ae)

    # --- 화면 ---

    def live_snapshot(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for u in Underlying:
            d = self._day(u)
            self._compute(u, d)
            st = self.settings(u)
            self._auto_off(u, d, st)  # 시세 이벤트가 없어도 화면 갱신 때 시각이 지났으면 끈다
            out[u.value] = {
                "run_entry": st.run_entry, "run_exit": st.run_exit, "ref_qty": st.ref_qty,
                "enabled": st.enabled,  # 개장매매 On/Off(§4d)
                "window": window_state(self._clock(), d.t0, st.start_s, st.end_s),
                "t0": _hms(d.t0_wall) if d.t0_wall else None,
                "t0_rejected": d.t0_rejected,
                "fired": d.fired,
                "fired_tiers": [list(k) for k in sorted(d.fired_tiers)],  # JSON 모양(리스트)
                "fired_at": _hms(d.fired_wall) if d.fired_wall else None,
                "s": d.s, "hl_bid": d.hl_bid_n, "hl_ask": d.hl_ask_n,
                # 호가 필터(§1a) — 지금 틱의 현재가(미달이면 None)와 미달 사유
                "s_now": d.s_now, "filter_why": d.filter_why,
                # HL 호가단위 콤보용(체결쏴와 같은 모양) — 지금 가격대의 틱 목록·적용 중인 머지
                "hl_merge_ticks": self._merge_ticks(u),
                "hl_merge_active": self._merge_active(u),
                "fx": self._system.usdkrw_spot, "fx_src": self._system.usdkrw_spot_src,
                "entry_disp": d.entry_disp, "exit_disp": d.exit_disp,
                "note": d.note,
                "results": [vars(r) for r in d.results],
                # 자동청산 대기(§4a) — 전량 체결을 기다리는 전략주문
                "auto_pending": [{"order_id": a.order_id, "tag": _tier_name(a.block, a.index),
                                  "side": a.side.value, "qty": a.qty, "filled": a.filled,
                                  "avg": a.avg_price(), "target_profit": a.target_profit}
                                 for a in d.auto_exits.values()
                                 if not a.tp_sent and not a.stopped],
                # 단별 추적(§4c) — A(전략주문 체결)·B(익절 체결)·C(= A − B)·평균가·손절 여부
                "positions": [{"order_id": a.order_id, "tag": _tier_name(a.block, a.index),
                               "side": a.side.value, "qty": a.qty, "filled": a.filled,
                               "tp_order_id": a.tp_order_id, "tp_filled": a.tp_filled,
                               "open": a.open_qty(), "avg": a.avg_price(),
                               "stop_rate": a.stop_rate, "stopped": a.stopped,
                               "stop_delay_s": a.stop_delay_s,
                               # 손절 감시 중인가(익절 발주 뒤 Dly 경과, §4d)
                               "stop_armed": stop_armed(a.stop_from, a.stop_delay_s,
                                                        self._clock())}
                              for a in d.auto_exits.values()],
                # 리스크 방지(§4b) — 기준가·한도·지금 HL 현재가
                "hl_base": d.hl_base,
                "hl_base_at": _hms(d.hl_base_wall) if d.hl_base_wall else None,
                "sell_limit": (range_limits(d.hl_base, st.range_limit)[0]
                               if d.hl_base is not None else None),
                "buy_limit": (range_limits(d.hl_base, st.range_limit)[1]
                              if d.hl_base is not None else None),
                "hl_last": self._hl_now(u),
                # 단별 역산 주문가(표시용) — 지금 S·환율로 풀어 격자에 맞춘 값
                "entry_prices": self._tier_prices(u, d, st.entries, Side.SELL),
                "exit_prices": self._tier_prices(u, d, st.exits, Side.BUY),
            }
        return out

    def _merge_ticks(self, u: Underlying) -> list[dict[str, Any]]:
        hq = self._system.quotes.get((u, Instrument.HL_PERP, "hl"))
        ref = (hq.ask or hq.bid) if hq is not None else None
        if not ref:
            return []
        return [{"tick": s, "n_sig_figs": nsf, "mantissa": mant}
                for s, nsf, mant in merge_tick_options(float(ref))]

    def _merge_active(self, u: Underlying) -> dict[str, Any] | None:
        fn = getattr(self._system, "hl_merge_active", None)
        active = fn(u) if callable(fn) else None
        hq = self._system.quotes.get((u, Instrument.HL_PERP, "hl"))
        ref = (hq.ask or hq.bid) if hq is not None else None
        return merge_active_dict(active, ref)  # 틱 글 포함(화면 글자, 2026-10-30)

    def _tier_prices(self, u: Underlying, d: DayState, tiers: list[Tier],
                     side: Side) -> list[float | None]:
        # 역산가는 실제 주문가 자리 — 지금 틱의 현재가가 없으면(필터 미달) 바로 "-"(None)(사용자
        # 2026-11-17 "역산가는 좀 다르지, 실제로 주문 내는 곳이니 현재가 없으면 바로 '-'")
        fx, s = self._system.usdkrw_spot, d.s_now
        info = self._system.instruments.get((u, Instrument.HL_PERP))
        sz_dec = getattr(info, "sz_decimals", None) if info is not None else None
        out: list[float | None] = []
        for t in tiers:
            if t.price_spread is None or s is None or fx is None:
                out.append(None)
            else:
                out.append(order_price(s, t.price_spread, fx, side, sz_dec))
        return out


def _tier_name(block: str, index: int) -> str:
    return f"{'진입' if block == 'entry' else '청산'}{index + 1}"


def _hms(wall: float | None) -> str:
    if wall is None:
        return "-"
    return time.strftime("%H:%M:%S", time.localtime(wall)) + f".{int(wall * 1000) % 1000:03d}"


def _pct(v: float | None) -> str:
    return "-" if v is None else f"{v * 100:+.3f}%"
