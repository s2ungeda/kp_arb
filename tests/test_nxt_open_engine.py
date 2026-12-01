"""오전 NXT 개장 매매 엔진(DESIGN-nxt-open.md §3) — 첫 체결 T0·창·한 번 발주·늦은 시동 안전장치."""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import Any

from kp_arb.core_server import _nxt_open_command
from kp_arb.domain.enums import Account, Instrument, Side, Underlying, Venue
from kp_arb.domain.models import InstrumentInfo, OrderIntent, Quote
from kp_arb.gateways.base import PlaceResult
from kp_arb.gateways.ls_ws import Fill, TradeTick
from kp_arb.nxt_open import NxtOpenScreen, Tier
from kp_arb.nxt_open_engine import NxtOpenEngine
from kp_arb.nxt_open_screen import results_summary
from kp_arb.strategy_core import CoreState

U = Underlying.SK_HYNIX


class FakeBook:
    """장부 흉내 — 접수된 주문을 열린 것으로 들고, 취소되면 뺀다(개장매매 Off §4d가 읽는다)."""

    def __init__(self) -> None:
        self.live: dict[str, OrderIntent] = {}

    def open_orders(self) -> list[Any]:
        return [SimpleNamespace(order_id=oid, intent=it) for oid, it in self.live.items()]


class FakeSystem:
    def __init__(self) -> None:
        self.order_book = FakeBook()
        self.on_trade: list[Any] = []
        self.on_quote: list[Any] = []
        self.on_fx: list[Any] = []
        self.on_fill: list[Any] = []
        # 꼬리표 → 발주 응답 전에 이만큼 체결 통보(HL 즉시 체결 흉내)
        self.fill_on_place: dict[str, float] = {}
        self.quotes: dict[tuple[Underlying, Instrument, str], Quote] = {
            (U, Instrument.HL_PERP, "hl"): Quote(
                underlying=U, instrument=Instrument.HL_PERP, bid=1310.0, ask=1310.5, ts=0,
                market="hl", bids=[(1310.0, 50.0), (1309.9, 80.0)],
                asks=[(1310.5, 40.0), (1310.6, 90.0)])}
        self.trades: dict[tuple[Underlying, Instrument, str], float] = {}
        self.instruments = {(U, Instrument.HL_PERP): InstrumentInfo(
            underlying=U, instrument=Instrument.HL_PERP, code="xyz:SKHX", sz_decimals=1)}
        self.usdkrw_spot: float | None = 1338.4
        self.usdkrw_spot_src: str | None = "하나고시"
        self.placed: list[list[OrderIntent]] = []
        self.canceled: list[tuple[str, Any, Any]] = []   # 취소 요청(주문번호, 계좌, 거래소)
        self.cancel_fail: set[str] = set()               # 이 주문번호의 취소는 실패(예외)
        self.place_fail: set[str] = set()                # 이 꼬리표의 발주는 거부(주문번호 없음)
        self.hold: dict[str, asyncio.Event] = {}         # 이 꼬리표의 발주 응답은 신호 뒤에
        self.place_raise: set[str] = set()               # 이 꼬리표의 발주는 예외(결과 모름)
        self._n = 0

    def new_hl_cloid(self) -> str | None:
        self._n += 1
        return f"c{self._n}"

    async def place_many(self, intents: Any, cloids: Any = None) -> list[PlaceResult]:
        self.placed.append(list(intents))
        base = sum(len(batch) for batch in self.placed[:-1])
        outs = [PlaceResult(None, error="거부") if it.tag in self.place_fail
                else PlaceResult(f"O{base + i + 1}") for i, it in enumerate(intents)]
        for it in intents:
            gate = self.hold.get(str(it.tag))
            if gate is not None:
                await gate.wait()
            if it.tag in self.place_raise:
                raise TimeoutError("응답 없음")
        for it, out in zip(intents, outs, strict=True):  # HL 즉시 체결 — 통보가 응답보다 먼저
            q = self.fill_on_place.get(it.tag)
            if q and out.order_id:
                for h in self.on_fill:
                    h(Fill(fill_id=f"early-{out.order_id}", order_id=str(out.order_id), qty=q,
                           price=float(it.price or 0.0), ts=0, venue=Venue.HYPERLIQUID))
        for it, out in zip(intents, outs, strict=True):
            if out.order_id:
                self.order_book.live[str(out.order_id)] = it
        return outs

    async def cancel(self, order_id: str, account: Any = None, venue: Any = None) -> None:
        self.canceled.append((order_id, account, venue))
        if order_id in self.cancel_fail:
            raise RuntimeError("취소 응답 없음")
        self.order_book.live.pop(order_id, None)


def _wall(h: int, m: int, s: float) -> float:
    lt = time.localtime()
    base = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
    return base + h * 3600 + m * 60 + s


class Clock:
    def __init__(self, wall: float) -> None:
        self.mono = 1000.0
        self.wall = wall

    def advance(self, s: float) -> None:
        self.mono += s
        self.wall += s


def _engine(wall: float) -> tuple[NxtOpenEngine, FakeSystem, Clock, NxtOpenScreen]:
    clk = Clock(wall)
    sys_ = FakeSystem()
    screen = NxtOpenScreen()
    st = screen.of(U)
    # NXT 1,729,000 vs HL 매수1 1310 × 1338.4 = 1,753,304 → 진입괴리 +1.406% → 1.2·1.0·0.8 세 단 다
    st.entries = [Tier(0.012, 100, 0.009), Tier(0.010, 100, 0.007), Tier(0.008, 100, 0.005)]
    st.exits = [Tier(-0.004, 100, -0.002), Tier(-0.008, 100, -0.006), Tier(-0.010, 100, -0.008)]
    # 호가 필터(§1a, 2026-11-17)는 셋 다 필수 — _nxt()의 호가창(잔량 100, 매도 = 매수)이 통과하는
    # 느슨한 값. 현재가 = (매도 + 매수) × 0.5 = price
    st.sum5_qty, st.exclude_qty, st.min_spread = 1.0, 0.0, 0.01
    st.run_entry = st.run_exit = True
    st.enabled = True  # 개장매매 On(§4d) — 기본은 Off라 시나리오마다 켜 둔다
    eng = NxtOpenEngine(screen, sys_, clock=lambda: clk.mono, wall=lambda: clk.wall)
    # §4b 기준가(2026-10-29): 없으면 전부 금지라 기존 시나리오엔 호가 중간값 1310.25를 잡아 둔다
    d = eng._day(U)
    d.hl_base, d.hl_base_wall = 1310.25, clk.wall
    return eng, sys_, clk, screen


def _nxt(price: float, bids: list[tuple[float, float]] | None = None,
         asks: list[tuple[float, float]] | None = None) -> Quote:
    """NXT 호가(UH1의 NXT 쪽) — 기본은 매수1 = 매도1 = price, 잔량 100 → 호가 필터(§1a) 통과,
    현재가 = price. 호가창을 주면 그대로(필터 시험용)."""
    bids = bids if bids is not None else [(price, 100.0)]
    asks = asks if asks is not None else [(price, 100.0)]
    return Quote(underlying=U, instrument=Instrument.KR_STOCK, bid=bids[0][0], ask=asks[0][0],
                 ts=0.0, bid_qty=bids[0][1], ask_qty=asks[0][1], market="nxt", bids=bids,
                 asks=asks)


async def _settle() -> None:
    for _ in range(3):
        await asyncio.sleep(0)


async def test_first_trade_opens_window_and_fires_once(caplog: Any) -> None:
    eng, sys_, clk, _ = _engine(_wall(8, 0, 1.2))
    import logging

    caplog.set_level(logging.INFO, logger="kp_arb.nxt_open")
    eng._on_quote(_nxt(1_729_000.0))                 # 첫 체결 → T0
    await _settle()
    snap = eng.live_snapshot()[U.value]
    assert snap["t0"] is not None and snap["window"] == "before" and not sys_.placed
    assert abs(snap["entry_disp"] - 0.014056) < 1e-5 and snap["hl_bid"] == 1310.0
    assert snap["hl_merge_ticks"] and snap["hl_merge_ticks"][0]["tick"]  # 호가단위 콤보 재료
    # 기준수량 100이면 매수호가창 1310×50 + 1309.9×50 → est 1309.95(체결쏴 모니터와 같은 계산)
    eng.settings(U).ref_qty = 100
    assert abs(eng.live_snapshot()[U.value]["hl_bid"] - 1309.95) < 1e-9
    eng.settings(U).ref_qty = 1
    clk.advance(0.3)                                 # +0.3초 — 아직 창 전
    eng._on_quote(sys_.quotes[(U, Instrument.HL_PERP, "hl")])
    await _settle()
    assert not sys_.placed
    clk.advance(0.7)                                 # +1.0초 — 창 안 → 세 단 한꺼번에 HL 매도
    eng._on_quote(_nxt(1_729_000.0))
    await _settle()
    assert len(sys_.placed) == 1 and len(sys_.placed[0]) == 3
    o = sys_.placed[0][0]
    assert (o.venue, o.instrument, o.side, o.qty, o.source, o.tag) == (
        Venue.HYPERLIQUID, Instrument.HL_PERP, Side.SELL, 100, "NXT개장", "진입1")
    # 주문가 = 1,729,000 × 1.009 / 1338.4 = 1303.47 → 매도는 바로 위 격자 1303.5
    assert o.price == 1303.5 and sys_.placed[0][2].price == 1298.4   # 0.5%: 1298.32 → 1298.4
    snap = eng.live_snapshot()[U.value]
    assert snap["fired"] and [r["order_id"] for r in snap["results"]] == ["O1", "O2", "O3"]
    # exec 결정 94(사용자 2026-11-19): 보내기 직전 HL 호가 5단(양쪽)과 단별 est — 매도 단 100은
    # 매수측 1310×50 + 1309.9×50 → 1309.95
    pre = [r.getMessage() for r in caplog.records
           if "발주 직전 HL 호가" in r.getMessage()]
    assert len(pre) == 1 and pre[0].startswith(
        "[NXT개장] sk_hynix 발주 직전 HL 호가 — 매수측 1310×50 1309.9×80"
        " / 매도측 1310.5×40 1310.6×90 / 단별 est [('진입1', '1309.95'), ")
    # 나간 단(진입 1~3)은 다시 안 낸다 — 창 안에서 더 와도, 창이 닫혀도. 청산 단은 남아 있어 실행은
    # 아직 켜져 있다(사용자 2026-10-23 "주문 나간 세트만 멈추고 설정한 시간까지는 계속")
    clk.advance(1.0)
    eng._on_quote(_nxt(1_700_000.0))
    await _settle()
    assert len(sys_.placed) == 1 and eng.settings(U).run_entry and eng.settings(U).run_exit
    assert eng.live_snapshot()[U.value]["fired_tiers"] == [["entry", 0], ["entry", 1],
                                                            ["entry", 2]]
    clk.advance(10.0)
    eng._on_fx()
    await _settle()
    assert len(sys_.placed) == 1 and eng.live_snapshot()[U.value]["window"] == "closed"
    assert not eng.settings(U).run_entry  # 창이 끝나야 끈다


async def test_no_orders_when_disabled_or_outside_window() -> None:
    eng, sys_, clk, screen = _engine(_wall(8, 0, 0.5))
    screen.of(U).run_entry = screen.of(U).run_exit = False
    eng._on_quote(_nxt(1_729_000.0))
    clk.advance(1.0)
    eng._on_quote(_nxt(1_729_000.0))
    await _settle()
    assert not sys_.placed and not eng.live_snapshot()[U.value]["fired"]
    # 켜도 창이 끝났으면 안 낸다
    clk.advance(5.0)
    eng.set_enabled(U, "entry", True)
    eng._on_quote(_nxt(1_729_000.0))
    await _settle()
    assert not sys_.placed and eng.live_snapshot()[U.value]["window"] == "closed"


async def test_late_core_start_does_not_treat_first_tick_as_open() -> None:
    # 코어를 08:41에 켠 날 — 첫 NXT 수신을 개장으로 오인해 창을 열면 안 된다
    eng, sys_, clk, _ = _engine(_wall(8, 41, 0.0))
    eng._on_quote(_nxt(1_729_000.0))
    clk.advance(1.0)
    eng._on_quote(_nxt(1_729_000.0))
    await _settle()
    snap = eng.live_snapshot()[U.value]
    assert snap["t0"] is None and snap["t0_rejected"] and snap["window"] == "none"
    assert not sys_.placed
    # 미리 켜 둔 실행은 오늘 기회가 없으니 자동으로 꺼진다(사용자 2026-10-21)
    assert snap["note"] == "오늘 판정 없음(개장 밖) · 자동 끔"
    assert not snap["run_entry"] and not snap["run_exit"]


async def test_run_turns_off_by_itself_when_today_is_over() -> None:
    # 사용자 2026-10-21 "시간이 지나면 자동으로 자동주문 꺼졌으면" — 창이 끝났는데 조건이
    # 안 맞았으면 끔
    eng, sys_, clk, screen = _engine(_wall(8, 0, 0.5))
    st = screen.of(U)
    st.entries = [Tier(0.05, 100, 0.009)]  # 괴리 1.4%로는 안 맞는 단
    st.exits = []
    eng._on_quote(_nxt(1_729_000.0))  # T0
    clk.advance(3.0)
    eng._on_quote(_nxt(1_729_000.0))
    assert st.run_entry  # 창 안 — 아직 켜져 있음
    clk.advance(3.0)  # 창 끝(+6초)
    snap = eng.live_snapshot()[U.value]
    assert snap["window"] == "closed" and not sys_.placed
    assert not st.run_entry and not st.run_exit and snap["note"] == "창 끝 미충족 · 자동 끔"
    # 기회가 지난 뒤엔 켜기 거부 사유가 나온다(코어가 이걸로 거부) — 켜 둔 채 남지 않게
    assert eng.chance_over(U) == "오늘 창 끝"
    # 개장 시각을 바꾸면 오늘 상태를 새로 시작 — 다시 켤 수 있고 개장 전 체결은 무시, 개장 뒤 첫
    # 체결이 T0(사용자 2026-10-21 시험: 14:18 개장 밖 판정이 남아 14:45로 바꿔도 안 열리던 것)
    st.open_hms = "08:01:00"
    eng.reset_day(U)
    assert eng.chance_over(U) is None and eng.live_snapshot()[U.value]["window"] == "none"
    st.run_entry = True
    eng._on_quote(_nxt(1_729_000.0))  # 08:00:06.5 — 개장 전, 무시
    assert eng.live_snapshot()[U.value]["t0"] is None and not eng._day(U).t0_rejected
    clk.advance(54.0)  # 08:01:00.5
    eng._on_quote(_nxt(1_729_000.0))
    assert eng.live_snapshot()[U.value]["t0"] == "08:01:00.500"

    # 첫 체결이 아예 없는 날 — 개장 + 유예 10초 + 창 끝 5초가 지나면 끔
    eng2, _, clk2, screen2 = _engine(_wall(7, 59, 0.0))
    clk2.advance(60.0 + 15.0)
    assert screen2.of(U).run_entry and eng2.live_snapshot()[U.value]["window"] == "none"
    clk2.advance(0.2)
    snap2 = eng2.live_snapshot()[U.value]
    assert not screen2.of(U).run_entry and snap2["note"] == "첫 체결 없음 · 자동 끔"

    # 발주한 날은 발주 뒤 끔(상태줄 비고는 발주 결과가 보이므로 그대로)
    eng3, sys3, clk3, screen3 = _engine(_wall(8, 0, 0.5))
    eng3._on_quote(_nxt(1_729_000.0))  # T0
    clk3.advance(1.0)
    eng3._on_quote(_nxt(1_729_000.0))  # 창 안 — 진입 세 단 다 맞아 발주
    await _settle()
    assert sys3.placed and eng3.live_snapshot()[U.value]["fired"]
    # 진입 세 단이 나갔어도 청산 단이 남아 있으면 창이 끝날 때까지 켜져 있다(2026-10-23)
    assert screen3.of(U).run_entry and screen3.of(U).run_exit and eng3.chance_over(U) is None
    clk3.advance(10.0)
    eng3.live_snapshot()
    assert not screen3.of(U).run_entry and not screen3.of(U).run_exit
    assert eng3.chance_over(U) == "오늘 창 끝"
    # 발주한 뒤라도 개장 시각을 바꾸면 되돌린다(사용자 2026-10-22 결정 1) — 다시 켤 수 있음
    screen3.of(U).open_hms = "08:30:00"
    eng3.reset_day(U)
    assert eng3.chance_over(U) is None and not eng3.live_snapshot()[U.value]["fired"]


async def test_exit_tiers_buy_when_disparity_low() -> None:
    eng, sys_, clk, _ = _engine(_wall(8, 0, 2.0))
    # HL 매도1 1310.5 × 1338.4 = 1,753,973 vs NXT 1,770,000 → 청산괴리 −0.906% → −0.4·−0.8 두 단
    eng._on_quote(_nxt(1_770_000.0))
    clk.advance(1.0)
    eng._on_quote(sys_.quotes[(U, Instrument.HL_PERP, "hl")])
    await _settle()
    assert len(sys_.placed) == 1
    sides = [(o.side, o.tag) for o in sys_.placed[0]]
    assert sides == [(Side.BUY, "청산1"), (Side.BUY, "청산2")]


def test_core_command_saves_settings_and_guards_run() -> None:
    state = CoreState()
    for u in (U, Underlying.SAMSUNG):  # 개장매매 On(§4d) — 기본은 Off라 실행 가드 시험 전에 켠다
        state.nxt_open.of(u).enabled = True
    body = {"cmd": "nxt_open_settings", "underlying": "sk_hynix",
            "start_s": 0.5, "end_s": 5.0,
            "entries": [{"spread": 0.012, "qty": 100, "price_spread": 0.009,
                         "target_profit": 0.002, "stop_rate": 0.01}],
            "sum5_qty": 1000, "exclude_qty": 30, "min_spread": 0.003}  # 11-17 칸도 명령으로
    assert _nxt_open_command(None, state, body)["ok"]
    st = state.nxt_open.of(U)
    assert st.entries[0] == Tier(0.012, 100, 0.009, 0.002, 0.01)
    assert (st.sum5_qty, st.exclude_qty, st.min_spread) == (1000.0, 30.0, 0.003)
    assert not _nxt_open_command(None, state, {**body, "start_s": 9.0, "end_s": 1.0})["ok"]
    # 실행: 엔진 없으면 거부, 단이 비어 있으면 거부
    run = {"cmd": "nxt_open_run", "underlying": "samsung", "block": "entry", "value": True}
    assert "미접속" in _nxt_open_command(None, state, run)["errors"][0]
    clk = Clock(_wall(7, 50, 0.0))  # 개장(08:00) 전 — 기회가 남아 있음
    eng = NxtOpenEngine(state.nxt_open, FakeSystem(), clock=lambda: clk.mono,
                        wall=lambda: clk.wall)
    assert _nxt_open_command(eng, state, run)["errors"] == ["진입 단 없음"]
    assert "block은" in _nxt_open_command(eng, state, {**run, "block": "x"})["errors"][0]
    # 손절률을 적은 단이 있는데 손절가율이 비면 거부(§4c-2) → 손절가율을 저장하면 켜진다
    hyn = {**run, "underlying": "sk_hynix"}
    assert _nxt_open_command(eng, state, hyn)["errors"] == ["손절가율 없음"]
    assert _nxt_open_command(eng, state, {**body, "stop_price_rate": 0.015})["ok"]
    assert st.stop_price_rate == 0.015
    assert _nxt_open_command(eng, state, hyn)["ok"]
    assert st.run_entry is True and st.run_exit is False
    # 반만 채운 1단 + 완전한 2단 → 켜진다(사용자 2026-10-21: 반만 채운 단은 판정에서 빠질 뿐)
    st.entries[0], st.entries[1] = Tier(0.002, 0, -0.005), Tier(0.001, 1, -0.004, 0.001, 0.01)
    assert _nxt_open_command(eng, state, {**run, "underlying": "sk_hynix"})["ok"]
    assert _nxt_open_command(eng, state, {**run, "underlying": "sk_hynix", "value": False})["ok"]
    assert st.run_entry is False
    # 항상 자동청산(§4c-1, 사용자 2026-11-25 답 7 "가") — 완전한 단에 목수률이 비면 거부
    st.entries[1] = Tier(0.001, 1, -0.004)
    assert _nxt_open_command(eng, state, hyn)["errors"] == ["진입2 목수률 없음"]
    st.entries[1] = Tier()
    # 기회가 지난 뒤(개장+10초+창 끝 지남) 켜면 거부 — 사용자 2026-10-21 "시간이 지났는데 안 꺼짐"
    st.entries[0] = Tier(0.002, 1, -0.005, 0.001, 0.01)
    clk.advance(10 * 60 + 20.0)  # 08:00:20
    assert _nxt_open_command(eng, state, {**run, "underlying": "sk_hynix"})["errors"] == [
        "개장 08:00:00 지남 — 개장 시각을 고치거나 내일 켜세요"]
    # 개장 시각을 앞으로 옮겨 저장하면 오늘 상태를 새로 시작 → 다시 켤 수 있다
    assert _nxt_open_command(eng, state, {**body, "open_hms": "08:05:00"})["ok"]
    assert _nxt_open_command(eng, state, {**run, "underlying": "sk_hynix"})["ok"]
    assert st.run_entry is True
    assert _nxt_open_command(None, state, {"cmd": "nxt_open_x"})["errors"] == ["underlying 필요"]


async def test_each_tier_fires_once_and_rest_keep_running_until_window_end() -> None:
    # 사용자 2026-10-23: 나간 단만 멈추고 나머지는 창 끝까지 — 10-23 08:00 청산1만 나가고 둘 다
    # 꺼진 것 교정. NXT 1,729,000 / HL 매도1 1310.5: 청산괴리 +1.4% → 청산 단은 안 맞음.
    # S를 올려 청산괴리를 −0.5%, −0.9%로 만든다(환 1338.4 × 1310.5 = 1,753,173).
    eng, sys_, clk, screen = _engine(_wall(8, 0, 0.5))
    st = screen.of(U)
    st.entries = [Tier(0.05, 1, 0.009)]  # 안 맞는 진입 단 하나
    st.exits = [Tier(-0.004, 1, -0.002), Tier(-0.008, 1, -0.006), Tier(-0.010, 1, -0.008)]
    eng._on_quote(_nxt(1_762_000.0))  # T0 (청산괴리 −0.50%)
    clk.advance(1.0)
    eng._on_quote(_nxt(1_762_000.0))  # 창 안 — 청산1(−0.4%)만 충족
    await _settle()
    assert len(sys_.placed) == 1 and [o.tag for o in sys_.placed[0]] == ["청산1"]
    assert st.run_entry and st.run_exit  # 나머지 단이 남아 계속 실행
    clk.advance(1.0)
    eng._on_quote(_nxt(1_769_000.0))  # 청산괴리 −0.90% → 청산2 추가, 청산1은 다시 안 냄
    await _settle()
    assert len(sys_.placed) == 2 and [o.tag for o in sys_.placed[1]] == ["청산2"]
    snap = eng.live_snapshot()[U.value]
    assert [r["order_id"] for r in snap["results"]] == ["O1", "O2"] and snap["fired"]
    assert snap["fired_tiers"] == [["exit", 0], ["exit", 1]]
    clk.advance(0.5)
    eng._on_quote(_nxt(1_769_000.0))  # 같은 괴리 — 이미 나간 단은 다시 안 냄
    await _settle()
    assert len(sys_.placed) == 2 and st.run_exit
    clk.advance(5.0)                   # 창 끝 → 남은 단(진입1·청산3)이 있어도 끔
    eng.live_snapshot()
    assert not st.run_entry and not st.run_exit and eng.chance_over(U) == "오늘 창 끝"



async def test_auto_exit_places_opposite_order_when_strategy_order_fully_filled() -> None:
    # §4a(사용자 2026-10-29 확인 1~3, 2026-11-17 개정): 체크한 단은 전략주문이 전량 체결되면 곧바로
    # **체결평균가 × (1 − 목표수익률)**(진입 단의 청산 = 매수, 아래 호가로 내림)에 반대 방향 GTC
    # 지정가. 부분 체결엔 안 냄, 같은 체결번호는 한 번.
    eng, sys_, clk, screen = _engine(_wall(8, 0, 1.2))
    st = screen.of(U)
    st.entries[0] = Tier(0.012, 100, 0.009, 0.002)   # 진입1 자동청산(목표수익률 0.2%)
    st.entries[1] = Tier(0.010, 100, 0.007)          # 목수률 없는 단(실행 가드 밖 — 자동청산 없음)
    eng._on_quote(_nxt(1_729_000.0))
    clk.advance(1.0)
    eng._on_quote(_nxt(1_729_000.0))
    await _settle()
    assert len(sys_.placed) == 1 and [o.tag for o in sys_.placed[0]] == ["진입1", "진입2", "진입3"]
    snap = eng.live_snapshot()[U.value]
    assert snap["results"][0]["auto_target"] == 0.002
    assert snap["results"][1]["auto_target"] is None
    assert [p["order_id"] for p in snap["auto_pending"]] == ["O1"]
    sys_.on_fill[0](Fill(fill_id="f1", order_id="O1", qty=40.0, price=1303.5, ts=0,
                         venue=Venue.HYPERLIQUID))
    sys_.on_fill[0](Fill(fill_id="f1", order_id="O1", qty=40.0, price=1303.5, ts=0,
                         venue=Venue.HYPERLIQUID))  # 중복 통보
    sys_.on_fill[0](Fill(fill_id="f2", order_id="O2", qty=100.0, price=1301.5, ts=0,
                         venue=Venue.HYPERLIQUID))  # 목수률 없는 단
    await _settle()
    assert len(sys_.placed) == 1
    pend = eng.live_snapshot()[U.value]["auto_pending"][0]
    assert (pend["filled"], pend["avg"], pend["target_profit"]) == (40.0, 1303.5, 0.002)
    sys_.on_fill[0](Fill(fill_id="f3", order_id="O1", qty=60.0, price=1305.0, ts=0,
                         venue=Venue.HYPERLIQUID))
    await _settle()
    assert len(sys_.placed) == 2
    o = sys_.placed[1][0]
    # 평균 (40×1303.5 + 60×1305)/100 = 1304.4 → × 0.998 = 1301.7912 → 매수 내림 1301.7
    assert (o.side, o.qty, o.price, o.tag, o.source) == (
        Side.BUY, 100, 1301.7, "진입1청산", "NXT개장")
    snap = eng.live_snapshot()[U.value]
    assert snap["auto_pending"] == []
    last = snap["results"][-1]
    assert last["auto"] and last["order_id"] == "O4" and last["side"] == "buy"
    # 늦은 중복 통보는 아무 일도 안 한다
    sys_.on_fill[0](Fill(fill_id="f4", order_id="O1", qty=1.0, price=1303.5, ts=0,
                         venue=Venue.HYPERLIQUID))
    await _settle()
    assert len(sys_.placed) == 2


async def test_auto_exit_handles_fill_notified_before_place_response() -> None:
    # §4a-3 구현: HL 테이커 즉시 체결은 통보가 발주 응답보다 먼저 — 등록 전 체결을 보관했다 합친다
    eng, sys_, clk, screen = _engine(_wall(8, 0, 1.2))
    st = screen.of(U)
    st.entries = [Tier(0.012, 100, 0.009, 0.002)]
    sys_.fill_on_place["진입1"] = 100.0
    eng._on_quote(_nxt(1_729_000.0))
    clk.advance(1.0)
    eng._on_quote(_nxt(1_729_000.0))
    await _settle()
    assert [[o.tag for o in b] for b in sys_.placed] == [["진입1"], ["진입1청산"]]
    assert eng.live_snapshot()[U.value]["auto_pending"] == []
    # 보관했던 체결의 가격(= 주문가 1303.5)으로 평균가 → × 0.998 = 1300.893 → 매수 내림 1300.8
    assert (sys_.placed[1][0].side, sys_.placed[1][0].price) == (Side.BUY, 1300.8)
    # 자동청산은 GTC 그대로 — 우선수수료(IOC) 구간 제외 표시(사용자 2026-11-18 "청산주문은 GTC")
    assert sys_.placed[1][0].priority_exempt and not sys_.placed[0][0].priority_exempt


async def test_auto_exit_of_exit_tier_sells_above_avg_and_ignores_ls_fills() -> None:
    # §4a-2(사용자 2026-11-17): 청산 단(HL매수)의 자동청산 = 매도 `평균가 × (1 + 목표)` 위 호가로
    # 올림. 같은 on_fill 훅으로 오는 LS 체결(계좌 있음)은 주문번호가 겹쳐도 안 본다(L12, 검토 11-17)
    eng, sys_, clk, screen = _engine(_wall(8, 0, 1.2))
    st = screen.of(U)
    st.run_entry = False
    st.exits = [Tier(-0.004, 10, -0.002, 0.001)]  # 청산1, 목표수익률 0.1%
    sys_.trades[(U, Instrument.HL_PERP, "hl")] = 1310.0  # HL 현재가 — 기준 1310.25 범위 안(§4b)
    eng._on_quote(_nxt(1_770_000.0))
    clk.advance(1.0)
    eng._on_quote(_nxt(1_770_000.0))   # 청산괴리 ≤ −0.4% → 청산1 HL 매수
    await _settle()
    assert [o.tag for o in sys_.placed[-1]] == ["청산1"]
    oid = eng.live_snapshot()[U.value]["auto_pending"][0]["order_id"]
    # LS 주식 체결(계좌 있음)이 같은 번호로 와도 무시 — 원화 가격이 평균가에 섞이면 안 된다
    sys_.on_fill[0](Fill(fill_id="ls1", order_id=oid, qty=10.0, price=1_770_000.0, ts=0,
                         account=Account.KR_STOCK, venue=Venue.LS))
    await _settle()
    assert eng.live_snapshot()[U.value]["auto_pending"][0]["filled"] == 0.0
    sys_.on_fill[0](Fill(fill_id="h1", order_id=oid, qty=4.0, price=1300.0, ts=0,
                         venue=Venue.HYPERLIQUID))
    sys_.on_fill[0](Fill(fill_id="h2", order_id=oid, qty=6.0, price=1301.0, ts=0,
                         venue=Venue.HYPERLIQUID))
    await _settle()
    o = sys_.placed[-1][0]
    # 평균 (4×1300 + 6×1301)/10 = 1300.6 → × 1.001 = 1301.9006 → 매도 올림 1302.0
    assert (o.side, o.qty, o.price, o.tag) == (Side.SELL, 10, 1302.0, "청산1청산")


async def test_range_block_skips_tier_but_keeps_trying_until_window_end() -> None:
    # §4b(사용자 2026-10-29 확인 6~8): 기준가 없으면 금지, HL 현재가(마지막 체결가) ≤ 매도 한도면
    # 매도 금지 — 그 단은 발주된 단으로 치지 않고 창 끝까지 계속 시도, 사유는 단마다 한 번
    eng, sys_, clk, screen = _engine(_wall(8, 0, 1.2))
    d = eng._day(U)
    d.hl_base = None
    screen.of(U).hl_base_hms = "07:30:00"  # 기준시간 + 10초가 지나 이 날은 기준가를 못 잡는다
    screen.of(U).entries = [Tier(0.012, 100, 0.009)]  # 진입 한 단만(상태줄 사유는 마지막 단 것)
    eng._on_quote(_nxt(1_729_000.0))
    clk.advance(1.0)
    eng._on_quote(_nxt(1_729_000.0))
    await _settle()
    snap = eng.live_snapshot()[U.value]
    assert not sys_.placed and snap["fired_tiers"] == [] and snap["note"] == "진입1 HL 기준가 없음"
    assert snap["hl_base"] is None and snap["sell_limit"] is None
    # 기준가 1,360 → 매도 한도 1,319.2; HL 마지막 체결가 1,310 ≤ 한도 → 매도 금지
    d.hl_base, d.hl_base_wall = 1360.0, clk.wall
    sys_.trades[(U, Instrument.HL_PERP, "hl")] = 1310.0
    clk.advance(0.5)
    eng._on_quote(_nxt(1_729_000.0))
    await _settle()
    snap = eng.live_snapshot()[U.value]
    assert not sys_.placed and snap["fired_tiers"] == []
    assert snap["note"] == "진입1 매도 금지 — HL 1,310.0 ≤ 한도 1,319.2(기준 1,360.0 −3%)"
    assert (snap["sell_limit"], snap["buy_limit"], snap["hl_last"]) == (1319.2, 1400.8, 1310.0)
    # HL이 범위 안으로 돌아오면(1,320 > 1,319.2) 그제야 낸다 — 창 안이면 계속 시도
    sys_.trades[(U, Instrument.HL_PERP, "hl")] = 1320.0
    clk.advance(0.5)
    eng._on_quote(_nxt(1_729_000.0))
    await _settle()
    assert len(sys_.placed) == 1 and [o.tag for o in sys_.placed[0]] == ["진입1"]
    # 자동청산도 금지 검사(§4a-4): 청산1(HL 매수)의 자동청산은 매도 — HL 1,300 ≤ 매도 한도 1,319.2면
    # 안 내고 실패 사유만
    st = screen.of(U)
    st.exits = [Tier(-0.004, 10, -0.002, 0.001)]  # 목표수익률 0.1%(양수, 11-17)
    d.fired_tiers.clear()
    sys_.trades[(U, Instrument.HL_PERP, "hl")] = 1320.0
    eng._on_quote(_nxt(1_770_000.0))   # 청산괴리 −0.9% → 청산1(HL 매수) 발주
    await _settle()
    assert [o.tag for o in sys_.placed[-1]] == ["청산1"]
    oid = eng.live_snapshot()[U.value]["auto_pending"][0]["order_id"]
    sys_.trades[(U, Instrument.HL_PERP, "hl")] = 1300.0
    sys_.on_fill[0](Fill(fill_id="x", order_id=oid, qty=10.0, price=1300.0, ts=0,
                         venue=Venue.HYPERLIQUID))
    await _settle()
    last = eng.live_snapshot()[U.value]["results"][-1]
    assert last["auto"] and last["order_id"] is None and last["side"] == "sell"
    assert last["error"] == "매도 금지 — HL 1,300.0 ≤ 한도 1,319.2(기준 1,360.0 −3%)"
    assert [o.tag for o in sys_.placed[-1]] == ["청산1"]  # 자동청산 주문은 안 나감


async def test_hl_base_captured_at_base_time_only_within_grace() -> None:
    # §4b-1: HL기준시간(07:59:55)을 지난 첫 시세의 HL 현재가(마지막 체결가, 없으면 중간값)를
    # 기준가로, 10초 안에만. 늦게 켠 코어는 기준가 없음.
    eng, sys_, clk, _ = _engine(_wall(7, 59, 54.0))
    d = eng._day(U)
    d.hl_base = None
    eng._on_quote(sys_.quotes[(U, Instrument.HL_PERP, "hl")])
    assert eng.live_snapshot()[U.value]["hl_base"] is None     # 아직 기준시간 전
    clk.advance(2.0)                                            # 07:59:56
    eng._on_quote(sys_.quotes[(U, Instrument.HL_PERP, "hl")])
    snap = eng.live_snapshot()[U.value]
    assert snap["hl_base"] == 1310.25 and snap["hl_base_at"] == "07:59:56.000"  # 체결 없음 → 중간값
    assert (snap["sell_limit"], snap["buy_limit"]) == (1310.25 * 0.97, 1310.25 * 1.03)
    sys_.trades[(U, Instrument.HL_PERP, "hl")] = 1300.0
    clk.advance(1.0)
    eng._on_quote(sys_.quotes[(U, Instrument.HL_PERP, "hl")])
    assert eng.live_snapshot()[U.value]["hl_base"] == 1310.25  # 하루 한 번 — 안 바뀜
    eng2, sys2, _clk2, _ = _engine(_wall(8, 0, 6.0))             # 기준시간 + 11초에 켬
    eng2._day(U).hl_base = None
    sys2.trades[(U, Instrument.HL_PERP, "hl")] = 1300.0
    eng2._on_quote(sys2.quotes[(U, Instrument.HL_PERP, "hl")])
    assert eng2.live_snapshot()[U.value]["hl_base"] is None


async def test_quote_filter_gates_judgment_and_display() -> None:
    # §1a(사용자 2026-11-17 문답): 필터 미달 틱은 판정 없음(창 끝까지 계속), 사유는 바뀔 때만
    # 상태줄·로그. 표시: 현재가를 한 번도 못 구했으면 괴리 "-", 중간에 못 구하면 직전값 유지,
    # 역산가는 지금 틱 현재가가 없으면 바로 "-"(None)
    eng, sys_, clk, screen = _engine(_wall(8, 0, 1.2))
    st = screen.of(U)
    st.sum5_qty, st.exclude_qty, st.min_spread = 300.0, 50.0, 0.005
    thin = [(1_729_000.0, 100.0), (1_730_000.0, 100.0)]  # 5합 200 < 300 → 조건1 미달
    eng._on_quote(_nxt(1_729_000.0, bids=thin, asks=thin))  # 첫 호가 — T0는 그대로 잡힌다(답 4)
    await _settle()
    snap = eng.live_snapshot()[U.value]
    assert snap["t0"] is not None and snap["window"] == "before"
    assert snap["s"] is None and snap["s_now"] is None and snap["entry_disp"] is None  # "-"
    assert snap["filter_why"] == "조건1 미달 — 매도5호가합 200 < 300"
    assert snap["entry_prices"] == [None, None, None]
    clk.advance(1.0)  # 창 안 — 여전히 미달 → 판정 없음, 사유는 상태줄에 한 번
    eng._on_quote(_nxt(1_729_000.0, bids=thin, asks=thin))
    await _settle()
    assert not sys_.placed and eng.live_snapshot()[U.value]["note"] == snap["filter_why"]
    # 조건 2: 제외수량(50) 이하 잔량의 1호가는 건너뛰고, 조건 3: 스프레드 ≥ 0.5%면 미달
    asks = [(1_729_000.0, 50.0), (1_740_000.0, 100.0), (1_741_000.0, 100.0), (1_742_000.0, 100.0)]
    bids = [(1_728_000.0, 50.0), (1_720_000.0, 100.0), (1_719_000.0, 100.0), (1_718_000.0, 100.0)]
    eng._on_quote(_nxt(1_729_000.0, bids=bids, asks=asks))  # 1,740,000 vs 1,720,000 → 1.149%
    await _settle()
    assert not sys_.placed
    assert eng.live_snapshot()[U.value]["note"] == "조건3 미달 — 호가스프레드 1.149% ≥ 0.5%"
    # 통과: 최우선 매도 1,730,000·매수 1,728,000(1호가 50은 제외) → 현재가 1,729,000 → 진입 세 단
    asks = [(1_729_500.0, 50.0), (1_730_000.0, 200.0), (1_731_000.0, 100.0)]
    bids = [(1_729_000.0, 50.0), (1_728_000.0, 200.0), (1_727_000.0, 100.0)]
    eng._on_quote(_nxt(1_729_000.0, bids=bids, asks=asks))
    await _settle()
    snap = eng.live_snapshot()[U.value]
    assert snap["s"] == 1_729_000.0 and snap["s_now"] == 1_729_000.0 and snap["filter_why"] is None
    assert len(sys_.placed) == 1 and sys_.placed[0][0].price == 1303.5  # 1,729,000 기준 주문가
    assert abs(snap["entry_disp"] - 0.014056) < 1e-5
    # 다시 미달 — 괴리 수치는 직전값 유지, 역산가(청산 단은 아직 안 나감)는 바로 "-"
    eng._on_quote(_nxt(1_729_000.0, bids=thin, asks=thin))
    await _settle()
    snap = eng.live_snapshot()[U.value]
    assert snap["s"] == 1_729_000.0 and snap["s_now"] is None
    assert abs(snap["entry_disp"] - 0.014056) < 1e-5 and snap["exit_prices"] == [None] * 3
    assert snap["note"] == "조건1 미달 — 매도5호가합 200 < 300" and len(sys_.placed) == 1


async def test_one_sided_nxt_quote_marks_last_quote_stale_and_pass_clears_note() -> None:
    # 검토 2026-11-17 지적 2: NXT가 한쪽 호가만 남으면 파서가 NXT Quote를 안 만들어 마지막 양쪽
    # 호가가 남는다 — 같은 UH1 건의 통합(uni) 호가가 더 새로우면 낡은 것으로 보고, HL·환율 이벤트로
    # 판정이 돌아도 그 호가로 발주하지 않는다. 지적 5: 통과하면 옛 미달 사유를 지운다
    eng, sys_, clk, screen = _engine(_wall(8, 0, 1.2))
    st = screen.of(U)
    st.run_entry = False                          # 청산 쪽만 — 진입 세 단이 바로 나가지 않게
    st.sum5_qty, st.exclude_qty, st.min_spread = 100.0, 0.0, 0.005
    sys_.trades[(U, Instrument.HL_PERP, "hl")] = 1310.0
    thin = [(1_770_000.0, 10.0)]                  # 5합 10 < 100 → 조건1 미달
    q = _nxt(1_770_000.0, bids=thin, asks=thin)
    q = q.model_copy(update={"ts": 80000.0})
    eng._on_quote(q)
    clk.advance(1.0)
    eng._on_quote(q)                              # 창 안 — 미달 사유 상태줄
    await _settle()
    assert eng.live_snapshot()[U.value]["note"] == "조건1 미달 — 매도5호가합 10 < 100"
    good = _nxt(1_770_000.0).model_copy(update={"ts": 80001.0})  # 통과(현재가 1,770,000)
    st.exits = [Tier(-0.5, 10, -0.002)]           # 괴리 −2.4% > −50% → 아직 안 맞음(발주 없음)
    eng._on_quote(good)
    await _settle()
    assert not sys_.placed
    assert eng.live_snapshot()[U.value]["note"] == "호가 필터 통과 — 판정 중"
    # 같은 건의 uni(같은 ts)가 먼저 오고 NXT가 뒤따르면 낡지 않는다
    uni = Quote(underlying=U, instrument=Instrument.KR_STOCK, bid=1_770_000.0, ask=1_770_000.0,
                ts=80001.0, market="uni")
    eng._on_quote(uni)
    eng._on_quote(good)
    assert eng.live_snapshot()[U.value]["s_now"] == 1_770_000.0
    # 다음 건은 uni만(NXT 한쪽 호가) → 마지막 NXT 호가는 낡음 → HL 이벤트로 판정이 돌아도 발주 없음
    st.exits = [Tier(-0.004, 10, -0.002)]         # 괴리 −2.4% ≤ −0.4% → 호가가 살아 있으면 발주
    eng._on_quote(uni.model_copy(update={"ts": 80002.0}))
    eng._on_quote(sys_.quotes[(U, Instrument.HL_PERP, "hl")])
    await _settle()
    snap = eng.live_snapshot()[U.value]
    assert not sys_.placed and snap["s_now"] is None
    assert snap["note"] == "NXT 호가 없음(한쪽 호가)" and snap["s"] == 1_770_000.0  # 표시 직전값
    # 양쪽 호가가 다시 오면 그 틱에 발주
    eng._on_quote(good.model_copy(update={"ts": 80003.0}))
    await _settle()
    assert [o.tag for o in sys_.placed[-1]] == ["청산1"]


def test_core_settings_log_tolerates_blank_filters(caplog: Any) -> None:
    # 검토 2026-11-17 지적 3: 필터 칸이 비면(None) 설정 저장 로그 줄이 %g 때문에 깨지면 안 된다
    import logging

    state = CoreState()
    body = {"cmd": "nxt_open_settings", "underlying": "sk_hynix",
            "sum5_qty": None, "exclude_qty": 0, "min_spread": None}
    with caplog.at_level(logging.INFO, logger="kp_arb.nxt_open"):
        assert _nxt_open_command(None, state, body)["ok"]
    line = [r.getMessage() for r in caplog.records if "설정 저장" in r.getMessage()][-1]
    assert "5호가합 - 호가제외수량 0 최소호가스프레드 -" in line
    st = state.nxt_open.of(U)
    assert (st.sum5_qty, st.exclude_qty, st.min_spread) == (None, 0.0, None)
    assert _nxt_open_command(None, state, {**body, "sum5_qty": 0})["errors"] == ["5호가합은 양수만"]


def test_core_run_refuses_when_quote_filter_blank() -> None:
    # 답 6 "가": 호가 필터 3칸은 셋 다 필수 — 비면 실행 켜기 거부(단 검사 다음)
    state = CoreState()
    st = state.nxt_open.of(U)
    st.enabled = True
    st.entries = [Tier(0.012, 100, 0.009, 0.002, 0.01)]
    st.stop_price_rate = 0.012
    clk = Clock(_wall(7, 50, 0.0))
    eng = NxtOpenEngine(state.nxt_open, FakeSystem(), clock=lambda: clk.mono,
                        wall=lambda: clk.wall)
    run = {"cmd": "nxt_open_run", "underlying": "sk_hynix", "block": "entry", "value": True}
    assert _nxt_open_command(eng, state, run)["errors"] == [
        "호가 필터 값 없음: 5호가합·호가제외수량·최소호가스프레드"]
    st.sum5_qty, st.exclude_qty = 1000.0, 0.0
    assert _nxt_open_command(eng, state, run)["errors"] == ["호가 필터 값 없음: 최소호가스프레드"]
    st.min_spread = 0.003
    assert _nxt_open_command(eng, state, run)["ok"] and st.run_entry
    assert _nxt_open_command(eng, state, {**run, "value": False})["ok"]  # 끄기는 검사 없음


# --- 손절(§4c, 사용자 2026-11-25) ---

def _hl_trade(sys_: FakeSystem, price: float) -> None:
    """HL 체결(현재가) 한 건 — 저장소 값을 바꾸고 엔진의 on_trade 훅을 부른다."""
    sys_.trades[(U, Instrument.HL_PERP, "hl")] = price
    tick = TradeTick(underlying=U, instrument=Instrument.HL_PERP, price=price, market="hl")
    for h in sys_.on_trade:
        h(tick)


def _hl_fill(sys_: FakeSystem, fid: str, oid: str, qty: float, price: float) -> None:
    sys_.on_fill[0](Fill(fill_id=fid, order_id=oid, qty=qty, price=price, ts=0,
                         venue=Venue.HYPERLIQUID))


async def _entry_with_stop(stop_price_rate: float | None = 0.012,
                           ) -> tuple[NxtOpenEngine, FakeSystem, NxtOpenScreen]:
    """진입1(HL 매도 100, 목수률 0.2%·손절률 1%)이 나간 상태 — 주문번호 O1."""
    eng, sys_, clk, screen = _engine(_wall(8, 0, 1.2))
    st = screen.of(U)
    st.entries = [Tier(0.012, 100, 0.009, 0.002, 0.01)]
    st.stop_price_rate = stop_price_rate
    eng._on_quote(_nxt(1_729_000.0))
    clk.advance(1.0)
    eng._on_quote(_nxt(1_729_000.0))
    await _settle()
    assert [[o.tag for o in b] for b in sys_.placed] == [["진입1"]]
    return eng, sys_, screen


async def test_stop_buys_back_open_qty_then_cancels_take_profit() -> None:
    # 진입(HL매도) 단: C = A − B > 0 이고 HL 현재가 ≥ 평균가 × (1 + 손절률)이면 매수 손절 —
    # 주문가 = 평균가 × (1 + 손절가율) 올림, GTC(IOC 제외). 발주가 성공하면 곧바로 익절 주문 취소
    eng, sys_, _ = await _entry_with_stop()
    _hl_fill(sys_, "f1", "O1", 100.0, 1304.4)        # 전량 체결 → 익절 O2(매수 100 @ 1301.7)
    await _settle()
    assert [o.tag for o in sys_.placed[1]] == ["진입1청산"]
    _hl_fill(sys_, "t1", "O2", 40.0, 1301.7)         # 익절 40 체결 → B = 40, C = 60
    pos = eng.live_snapshot()[U.value]["positions"][0]
    assert (pos["filled"], pos["tp_order_id"], pos["tp_filled"], pos["open"]) == (
        100.0, "O2", 40.0, 60.0)
    _hl_trade(sys_, 1317.4)                          # 1304.4 × 1.01 = 1317.444 미만 → 아직
    await _settle()
    assert len(sys_.placed) == 2 and not sys_.canceled
    _hl_trade(sys_, 1317.5)                          # 손절 조건
    await _settle()
    assert len(sys_.placed) == 3
    o = sys_.placed[2][0]
    # 1304.4 × (1 + 1% + 1.2%) = 1333.0968 → 매수 올림 1333.1
    assert (o.side, o.qty, o.price, o.tag, o.source) == (
        Side.BUY, 60.0, 1333.1, "진입1손절", "NXT개장")
    assert o.priority_exempt and o.order_type.value == "limit"
    assert sys_.canceled == [("O2", None, Venue.HYPERLIQUID)]   # 익절만(전략주문은 전량 체결)
    snap = eng.live_snapshot()[U.value]
    last = snap["results"][-1]
    assert last["stop"] and last["order_id"] == "O3"
    assert (last["side"], last["qty"]) == ("buy", 60.0)
    assert snap["positions"][0]["stopped"]
    _hl_trade(sys_, 1330.0)                          # 단마다 한 번 — 다시 내지 않는다
    eng._on_quote(sys_.quotes[(U, Instrument.HL_PERP, "hl")])
    await _settle()
    assert len(sys_.placed) == 3 and len(sys_.canceled) == 1


async def test_no_stop_before_take_profit_is_placed() -> None:
    # 2026-12-01(§4d-5, 사용자 "익절 발주 뒤에만 손절"): 전략주문이 일부만 체결돼 익절을 아직 안 낸
    # 단은 손절 조건이 맞아도 손절하지 않는다(11-25의 "일부 체결도 손절"을 대체). 전량 체결돼 익절이
    # 나간 뒤에는 손절한다
    eng, sys_, _ = await _entry_with_stop()
    _hl_fill(sys_, "f1", "O1", 30.0, 1304.0)
    _hl_trade(sys_, 1320.0)                          # ≥ 1304 × 1.01 = 1317.04 — 그래도 안 낸다
    await _settle()
    assert [[o.tag for o in b] for b in sys_.placed] == [["진입1"]]
    assert sys_.canceled == []
    pos = eng.live_snapshot()[U.value]["positions"][0]
    assert not pos["stopped"] and not pos["stop_armed"]
    _hl_fill(sys_, "f2", "O1", 70.0, 1304.0)         # 전량 → 익절 발주 → 접수되자 손절 감시 시작
    await _settle()
    await _settle()
    tags = [o.tag for b in sys_.placed for o in b]
    assert tags == ["진입1", "진입1청산", "진입1손절"]   # HL 현재가 1320이 이미 손절선 위
    assert sys_.placed[2][0].qty == 100.0
    assert sys_.canceled == [("O2", None, Venue.HYPERLIQUID)]


async def test_stop_of_exit_tier_sells_below_avg() -> None:
    # 청산(HL매수) 단은 대칭: HL 현재가 ≤ 평균가 × (1 − 손절률)이면 매도, 주문가 = 평균가 ×
    # (1 − 손절가율) 내림(사용자 2026-11-25 답 8)
    eng, sys_, clk, screen = _engine(_wall(8, 0, 1.2))
    st = screen.of(U)
    st.run_entry = False
    st.exits = [Tier(-0.004, 10, -0.002, 0.001, 0.01)]
    st.stop_price_rate = 0.012
    sys_.trades[(U, Instrument.HL_PERP, "hl")] = 1310.0
    eng._on_quote(_nxt(1_770_000.0))
    clk.advance(1.0)
    eng._on_quote(_nxt(1_770_000.0))
    await _settle()
    assert [o.tag for o in sys_.placed[-1]] == ["청산1"]
    _hl_fill(sys_, "h1", "O1", 10.0, 1301.0)
    await _settle()
    assert [o.tag for o in sys_.placed[-1]] == ["청산1청산"]
    _hl_trade(sys_, 1288.0)                          # 1301 × 0.99 = 1287.99 초과 → 아직
    await _settle()
    assert len(sys_.placed) == 2
    _hl_trade(sys_, 1287.9)
    await _settle()
    o = sys_.placed[-1][0]
    # 1301 × (1 − 1% − 1.2%) = 1272.378 → 매도 내림 1272.3
    assert (o.side, o.qty, o.price, o.tag) == (Side.SELL, 10.0, 1272.3, "청산1손절")
    assert sys_.canceled == [("O2", None, Venue.HYPERLIQUID)]


async def test_stop_waits_while_blocked_and_never_resends_after_failure() -> None:
    # 손절가율이 없거나 범위제한(§4b)에 걸린 틱엔 내지 않고 한 번으로 치지 않는다(사유는 한 번).
    # 발주가 거부되면 익절 주문은 그대로 두고 다시 보내지 않는다(L11)
    eng, sys_, screen = await _entry_with_stop(stop_price_rate=None)
    st, d = screen.of(U), eng._day(U)
    _hl_fill(sys_, "f1", "O1", 100.0, 1304.4)
    await _settle()
    assert len(sys_.placed) == 2                     # 익절 O2
    _hl_trade(sys_, 1320.0)
    await _settle()
    assert len(sys_.placed) == 2 and d.note == "진입1손절 안 냄 — 손절가율 없음"
    st.stop_price_rate = 0.012
    d.hl_base = 1270.0                               # 매수 한도 1,308.1 — HL 1,320은 매수 금지
    _hl_trade(sys_, 1320.0)
    await _settle()
    assert len(sys_.placed) == 2
    assert d.note == "진입1손절 안 냄 — 매수 금지 — HL 1,320.0 ≥ 한도 1,308.1(기준 1,270.0 +3%)"
    assert not eng.live_snapshot()[U.value]["positions"][0]["stopped"]
    d.hl_base = 1310.25                              # 범위 안으로 돌아오면 낸다
    sys_.place_fail = {"진입1손절"}                   # 그런데 발주가 거부된다
    _hl_trade(sys_, 1320.0)
    await _settle()
    assert len(sys_.placed) == 3
    last = eng.live_snapshot()[U.value]["results"][-1]
    assert last["stop"] and last["order_id"] is None and last["error"] == "거부"
    assert sys_.canceled == []                       # 손절이 안 나갔으니 익절 주문은 그대로
    sys_.place_fail = set()
    _hl_trade(sys_, 1325.0)
    await _settle()
    assert len(sys_.placed) == 3                     # 다시 보내지 않는다


async def test_stop_notes_cancel_failure_without_retry() -> None:
    eng, sys_, _ = await _entry_with_stop()
    _hl_fill(sys_, "f1", "O1", 100.0, 1304.4)
    await _settle()
    sys_.cancel_fail = {"O2"}
    _hl_trade(sys_, 1320.0)
    await _settle()
    assert [o.tag for o in sys_.placed[-1]] == ["진입1손절"]
    assert sys_.canceled == [("O2", None, Venue.HYPERLIQUID)]
    assert eng._day(U).note == "진입1손절 뒤 익절 주문 #O2 취소 실패"
    _hl_trade(sys_, 1321.0)
    await _settle()
    assert len(sys_.canceled) == 1                   # 취소도 다시 보내지 않는다(L11)


async def test_stop_waits_for_take_profit_response() -> None:
    # 익절 발주가 오가는 동안은 손절하지 않는다 — 손절 감시는 익절 주문이 접수된 때부터(§4d-4·5).
    # 응답이 오면 그때 조건을 보고 손절하고, 방금 걸린 익절 주문을 취소한다
    eng, sys_, _ = await _entry_with_stop()
    gate = asyncio.Event()
    sys_.hold["진입1청산"] = gate
    _hl_fill(sys_, "f1", "O1", 100.0, 1304.4)        # 전량 → 익절 발주 시작(응답 대기)
    await _settle()
    assert [[o.tag for o in b] for b in sys_.placed] == [["진입1"], ["진입1청산"]]
    _hl_trade(sys_, 1320.0)                          # 손절선 위 — 아직 익절 응답 전
    await _settle()
    assert len(sys_.placed) == 2 and sys_.canceled == []
    gate.set()
    await _settle()
    await _settle()
    assert [o.tag for o in sys_.placed[-1]] == ["진입1손절"]
    assert sys_.canceled == [("O2", None, Venue.HYPERLIQUID)]


async def test_take_profit_kept_when_stop_in_flight_is_rejected() -> None:
    # 손절이 **접수되기 전에는** 익절을 취소하지 않는다 — 손절이 거부되면 익절 주문은 남아야
    # 한다(검토 2026-11-25 지적 1: 둘 다 없는 포지션 방지). 2026-12-01(§4d)부터 손절은 익절 응답
    # 뒤에야 나가므로 순서는 "익절 응답 → 손절 발주 → 손절 응답(거부)"다
    eng, sys_, _ = await _entry_with_stop()
    tp_gate, stop_gate = asyncio.Event(), asyncio.Event()
    sys_.hold["진입1청산"], sys_.hold["진입1손절"] = tp_gate, stop_gate
    sys_.place_fail = {"진입1손절"}
    _hl_fill(sys_, "f1", "O1", 100.0, 1304.4)        # 익절 발주 시작(응답 대기)
    await _settle()
    _hl_trade(sys_, 1320.0)                          # 손절 발주 시작(응답 대기)
    await _settle()
    tp_gate.set()                                    # 익절 응답이 먼저
    await _settle()
    assert sys_.canceled == []                       # 손절 결과를 모르는 동안은 취소 안 함
    stop_gate.set()                                  # 손절은 거부
    await _settle()
    assert sys_.canceled == []                       # 익절 주문은 그대로
    pos = eng.live_snapshot()[U.value]["positions"][0]
    assert pos["tp_order_id"] == "O2" and pos["stopped"]


async def test_take_profit_canceled_once_when_both_responses_overlap() -> None:
    # 익절 응답 → (그때 손절 발주) → 손절 응답(접수) 순서에서 익절 취소는 한 번(검토 2026-11-25
    # 지적 2; 2026-12-01부터 손절은 익절 응답 뒤에야 나간다)
    eng, sys_, _ = await _entry_with_stop()
    tp_gate, stop_gate = asyncio.Event(), asyncio.Event()
    sys_.hold["진입1청산"], sys_.hold["진입1손절"] = tp_gate, stop_gate
    _hl_fill(sys_, "f1", "O1", 100.0, 1304.4)
    await _settle()
    _hl_trade(sys_, 1320.0)
    await _settle()
    tp_gate.set()
    await _settle()
    assert sys_.canceled == []
    stop_gate.set()
    await _settle()
    assert sys_.canceled == [("O2", None, Venue.HYPERLIQUID)]
    _hl_trade(sys_, 1321.0)
    await _settle()
    assert len(sys_.canceled) == 1


async def test_stop_send_exception_is_recorded_and_not_retried() -> None:
    # 손절 발주가 예외(전송 실패·시간 초과 = 결과 모름)로 끝나면 기록만 하고 다시 보내지 않으며,
    # 익절 주문도 건드리지 않는다(L11)
    eng, sys_, _ = await _entry_with_stop()
    _hl_fill(sys_, "f1", "O1", 100.0, 1304.4)
    await _settle()
    sys_.place_raise = {"진입1손절"}
    _hl_trade(sys_, 1320.0)
    await _settle()
    last = eng.live_snapshot()[U.value]["results"][-1]
    assert last["stop"] and last["order_id"] is None and "TimeoutError" in last["error"]
    assert sys_.canceled == []
    sys_.place_raise = set()
    _hl_trade(sys_, 1321.0)
    await _settle()
    assert [o.tag for b in sys_.placed for o in b].count("진입1손절") == 1


async def test_stop_watch_survives_open_time_change_and_uses_rate_at_order_time() -> None:
    # 개장 시각을 바꿔 오늘 상태를 새로 시작해도 이미 나간 주문의 손절 감시는 이어진다(§4c-7,
    # 검토 지적 6). 손절가율은 발주 때 값을 쓴다 — 그 뒤 설정을 바꿔도 나간 단엔 영향 없음(지적 8)
    eng, sys_, screen = await _entry_with_stop()
    _hl_fill(sys_, "f1", "O1", 100.0, 1304.4)
    await _settle()
    screen.of(U).stop_price_rate = 0.05              # 발주 뒤 바꾼 값 — 쓰이지 않는다
    eng.reset_day(U)
    assert eng.live_snapshot()[U.value]["positions"][0]["order_id"] == "O1"
    eng._day(U).hl_base = 1310.25                    # 새 상태엔 기준가가 없어 다시 잡아 준다
    _hl_trade(sys_, 1320.0)
    await _settle()
    o = sys_.placed[-1][0]
    assert (o.tag, o.price) == ("진입1손절", 1333.1)  # 1304.4 × 1.022(발주 때 1.2%) 올림
    assert sys_.canceled == [("O2", None, Venue.HYPERLIQUID)]


def test_settings_save_rechecks_run_guards_while_running() -> None:
    # 실행 중 채운 단이 목수률 없이(또는 손절가율 없이 손절률만) 판정에 들어가지 않게, 실행 중인
    # 세트는 저장 때도 켜기 가드를 본다(§4c-1·2, 검토 2026-11-25 지적 10)
    state = CoreState()
    st = state.nxt_open.of(U)
    st.entries[0] = Tier(0.012, 100, 0.009, 0.002, 0.01)
    st.run_entry = True
    body = {"cmd": "nxt_open_settings", "underlying": "sk_hynix"}
    ok_tier = {"spread": 0.012, "qty": 100, "price_spread": 0.009, "target_profit": 0.002,
               "stop_rate": 0.01}
    bad = {"spread": 0.010, "qty": 50, "price_spread": 0.007}
    out = _nxt_open_command(None, state, {**body, "entries": [ok_tier, bad]})
    assert out["errors"] == ["진입2 목수률 없음 — 실행 중엔 저장 안 함"]
    assert st.entries[1] == Tier()                   # 거부면 그대로
    no_stop = {**bad, "target_profit": 0.001}        # 손절률도 필수(§4c-13)
    out = _nxt_open_command(None, state, {**body, "entries": [ok_tier, no_stop]})
    assert out["errors"] == ["진입2 손절률 없음 — 실행 중엔 저장 안 함"]
    out = _nxt_open_command(None, state, {**body, "entries": [ok_tier]})
    assert out["errors"] == ["손절가율 없음 — 실행 중엔 저장 안 함"]
    assert _nxt_open_command(None, state, {**body, "entries": [ok_tier],
                                           "stop_price_rate": 0.012})["ok"]
    # 꺼진 세트(청산)는 저장 때 안 본다 — 반만 고치는 중일 수 있다
    assert _nxt_open_command(None, state, {**body, "exits": [
        {"spread": -0.004, "qty": 10, "price_spread": -0.002}]})["ok"]


# --- 2026-12-01(§4d): 손절 딜레이(Dly)·'손절' 체크·개장매매 On/Off ---

async def _entry_filled(tier: Tier) -> tuple[NxtOpenEngine, FakeSystem, Clock, NxtOpenScreen]:
    """진입1 하나가 나가 전량 체결되고 익절 O2가 걸린 상태."""
    eng, sys_, clk, screen = _engine(_wall(8, 0, 1.2))
    st = screen.of(U)
    st.entries = [tier]
    st.stop_price_rate = 0.012
    eng._on_quote(_nxt(1_729_000.0))
    clk.advance(1.0)
    eng._on_quote(_nxt(1_729_000.0))
    await _settle()
    _hl_fill(sys_, "f1", "O1", 100.0, 1304.4)
    await _settle()
    assert [[o.tag for o in b] for b in sys_.placed] == [["진입1"], ["진입1청산"]]
    return eng, sys_, clk, screen


async def test_stop_delay_counts_from_take_profit_placement() -> None:
    # Dly 2초: 익절 주문이 접수된 뒤 2초 동안은 손절선을 넘어도 안 내고, 지난 뒤 첫 시세에서 낸다
    eng, sys_, clk, _ = await _entry_filled(
        Tier(0.012, 100, 0.009, 0.002, 0.01, stop_delay_s=2.0))
    _hl_trade(sys_, 1320.0)
    await _settle()
    assert len(sys_.placed) == 2
    pos = eng.live_snapshot()[U.value]["positions"][0]
    assert pos["stop_delay_s"] == 2.0 and not pos["stop_armed"]
    clk.advance(1.9)
    _hl_trade(sys_, 1320.0)
    await _settle()
    assert len(sys_.placed) == 2                     # 아직 1.9초
    clk.advance(0.1)
    _hl_trade(sys_, 1320.0)
    await _settle()
    assert [o.tag for o in sys_.placed[-1]] == ["진입1손절"]
    assert sys_.canceled == [("O2", None, Venue.HYPERLIQUID)]


async def test_stop_unchecked_tier_never_stops() -> None:
    # '손절' 체크를 끈 단은 손절률이 적혀 있어도 손절 주문을 내지 않는다(익절만)
    eng, sys_, clk, _ = await _entry_filled(
        Tier(0.012, 100, 0.009, 0.002, 0.01, stop_on=False))
    clk.advance(10.0)
    _hl_trade(sys_, 1400.0)
    await _settle()
    assert len(sys_.placed) == 2 and sys_.canceled == []
    assert eng.live_snapshot()[U.value]["positions"][0]["stop_rate"] is None


async def test_stop_still_works_when_take_profit_could_not_be_placed() -> None:
    # 전량 체결됐는데 익절이 거부되면 그 시각부터 Dly를 세고 손절은 살아 있다(§4d-5) — 익절도 손절도
    # 없는 포지션을 남기지 않는다
    eng, sys_, clk, screen = _engine(_wall(8, 0, 1.2))
    st = screen.of(U)
    st.entries = [Tier(0.012, 100, 0.009, 0.002, 0.01, stop_delay_s=1.0)]
    st.stop_price_rate = 0.012
    sys_.place_fail = {"진입1청산"}
    eng._on_quote(_nxt(1_729_000.0))
    clk.advance(1.0)
    eng._on_quote(_nxt(1_729_000.0))
    await _settle()
    _hl_fill(sys_, "f1", "O1", 100.0, 1304.4)
    await _settle()
    assert [o.tag for b in sys_.placed for o in b] == ["진입1", "진입1청산"]
    _hl_trade(sys_, 1320.0)
    await _settle()
    assert len(sys_.placed) == 2                     # 딜레이 1초 전
    clk.advance(1.0)
    _hl_trade(sys_, 1320.0)
    await _settle()
    assert [o.tag for o in sys_.placed[-1]] == ["진입1손절"]
    assert sys_.canceled == []                       # 취소할 익절 주문이 없다


async def test_process_off_cancels_open_orders_and_ends_watch() -> None:
    # 개장매매 On → Off: 그 종목의 실행을 끄고, 장부에 열린 이 화면 주문(익절 등)을 모두 취소하고,
    # 익절·손절 감시를 끝낸다 — 그 뒤 손절선을 넘어도 주문이 안 나간다. 다른 출처·다른 종목 주문은
    # 건드리지 않는다
    eng, sys_, clk, screen = await _entry_filled(Tier(0.012, 100, 0.009, 0.002, 0.01))
    st = screen.of(U)
    other = OrderIntent(venue=Venue.HYPERLIQUID, underlying=U, instrument=Instrument.HL_PERP,
                        side=Side.BUY, qty=1, price=1300.0, source="자동M", tag="x")
    sys_.order_book.live["A9"] = other               # 다른 출처 주문
    sam = OrderIntent(venue=Venue.HYPERLIQUID, underlying=Underlying.SAMSUNG,
                      instrument=Instrument.HL_PERP, side=Side.BUY, qty=1, price=100.0,
                      source="NXT개장", tag="진입1청산")
    sys_.order_book.live["S1"] = sam                 # 다른 종목의 개장매매 주문
    sys_.order_book.live.pop("O1")                   # 전략주문은 전량 체결돼 닫혔다
    assert st.enabled
    eng.set_process(U, False)
    await _settle()
    assert not st.enabled and not st.run_entry and not st.run_exit
    assert sys_.canceled == [("O2", None, Venue.HYPERLIQUID)]
    snap = eng.live_snapshot()[U.value]
    assert snap["enabled"] is False and snap["positions"] == [] and snap["auto_pending"] == []
    last = snap["results"][-1]
    assert last["plain"] and last["info"] == "개장매매 Off — 감시 1건 종료, 주문 1건 취소 요청"
    assert results_summary([last]) == "개장매매 Off — 감시 1건 종료, 주문 1건 취소 요청"
    clk.advance(5.0)
    _hl_trade(sys_, 1400.0)                          # 손절선 훨씬 위 — 감시가 끝나 안 나간다
    await _settle()
    assert len(sys_.placed) == 2 and len(sys_.canceled) == 1
    # Off → On: 표시만 바뀐다(실행은 다시 눌러야 함)
    eng.set_process(U, True)
    assert st.enabled and not st.run_entry and not st.run_exit


async def test_process_off_counts_only_unfinished_watches() -> None:
    # 익절이 다 체결돼 끝난 단은 "감시 N건"에 세지 않는다(실측 2026-12-01: 끝난 단까지 세어 1건)
    eng, sys_, _clk, _ = await _entry_filled(Tier(0.012, 100, 0.009, 0.002, 0.01))
    sys_.order_book.live.pop("O1")
    _hl_fill(sys_, "t1", "O2", 100.0, 1290.0)        # 익절 주문 전량 체결
    sys_.order_book.live.pop("O2")
    await _settle()
    eng.set_process(U, False)
    await _settle()
    assert sys_.canceled == []
    assert eng._day(U).note == "개장매매 Off — 감시 0건 종료, 주문 0건 취소 요청"


async def test_process_off_reports_cancel_failure_without_retry() -> None:
    eng, sys_, _clk, _ = await _entry_filled(Tier(0.012, 100, 0.009, 0.002, 0.01))
    sys_.order_book.live.pop("O1")
    sys_.cancel_fail = {"O2"}
    eng.set_process(U, False)
    await _settle()
    assert sys_.canceled == [("O2", None, Venue.HYPERLIQUID)]   # 한 번만(L11)
    assert eng._day(U).note == "개장매매 Off — 감시 1건 종료, 주문 1건 취소 요청(실패 1건: #O2)"


async def test_order_answered_after_process_off_is_canceled_and_not_watched() -> None:
    # 전략주문 발주가 오가는 사이 개장매매를 끄면, 응답으로 주문번호를 받는 즉시 그 주문을 취소하고
    # 익절·손절을 걸지 않는다
    eng, sys_, clk, screen = _engine(_wall(8, 0, 1.2))
    st = screen.of(U)
    st.entries = [Tier(0.012, 100, 0.009, 0.002, 0.01)]
    st.stop_price_rate = 0.012
    gate = asyncio.Event()
    sys_.hold["진입1"] = gate
    eng._on_quote(_nxt(1_729_000.0))
    clk.advance(1.0)
    eng._on_quote(_nxt(1_729_000.0))
    await _settle()
    assert [[o.tag for o in b] for b in sys_.placed] == [["진입1"]]
    eng.set_process(U, False)                        # 응답 전 Off — 장부엔 아직 주문이 없다
    await _settle()
    assert sys_.canceled == []
    gate.set()
    await _settle()
    assert sys_.canceled == [("O1", None, Venue.HYPERLIQUID)]
    snap = eng.live_snapshot()[U.value]
    assert snap["positions"] == []
    # 화면 상태줄 이력에도 남는다(검토 2026-12-01 지적 3)
    assert snap["results"][-1]["info"] == (
        "개장매매 Off 뒤 접수된 진입1 #O1 취소 요청 — 체결된 수량은 직접 정리")
    _hl_fill(sys_, "f1", "O1", 100.0, 1304.4)        # 취소보다 먼저 체결됐어도 익절은 안 나간다
    await _settle()
    assert len(sys_.placed) == 1


async def test_take_profit_answered_after_process_off_is_canceled() -> None:
    eng, sys_, clk, screen = _engine(_wall(8, 0, 1.2))
    st = screen.of(U)
    st.entries = [Tier(0.012, 100, 0.009, 0.002, 0.01)]
    st.stop_price_rate = 0.012
    eng._on_quote(_nxt(1_729_000.0))
    clk.advance(1.0)
    eng._on_quote(_nxt(1_729_000.0))
    await _settle()
    gate = asyncio.Event()
    sys_.hold["진입1청산"] = gate
    _hl_fill(sys_, "f1", "O1", 100.0, 1304.4)        # 익절 발주 시작(응답 대기)
    await _settle()
    sys_.order_book.live.pop("O1")
    eng.set_process(U, False)
    await _settle()
    assert sys_.canceled == []                       # 익절은 아직 번호가 없다
    gate.set()
    await _settle()
    assert sys_.canceled == [("O2", None, Venue.HYPERLIQUID)]
    _hl_trade(sys_, 1400.0)
    await _settle()
    assert len(sys_.placed) == 2                     # 손절도 안 나간다


async def test_core_enable_command_and_run_guard_when_off() -> None:
    # 코어의 명령 처리와 같이 이벤트 루프 안에서 — Off는 취소 태스크를 띄운다
    state = CoreState()
    st = state.nxt_open.of(U)
    st.entries[0] = Tier(0.012, 100, 0.009, 0.002, 0.01)
    st.sum5_qty, st.exclude_qty, st.min_spread, st.stop_price_rate = 1.0, 0.0, 0.01, 0.012
    sys_ = FakeSystem()
    eng = NxtOpenEngine(state.nxt_open, sys_, clock=lambda: 1000.0,
                        wall=lambda: _wall(7, 50, 0.0))
    base = {"underlying": "sk_hynix"}
    # 코어를 켠 직후는 Off(사용자 2026-12-01 "접속 후 상태는 기본으로 Off") — 실행 켜기 거부
    assert not st.enabled
    out = _nxt_open_command(eng, state, {**base, "cmd": "nxt_open_run", "block": "entry",
                                         "value": True})
    assert out["errors"] == ["개장매매 Off — On으로 바꾼 뒤 켜세요"]
    assert _nxt_open_command(eng, state, {**base, "cmd": "nxt_open_enable", "value": True})["ok"]
    assert _nxt_open_command(eng, state, {**base, "cmd": "nxt_open_run", "block": "entry",
                                          "value": True})["ok"]
    assert _nxt_open_command(eng, state, {**base, "cmd": "nxt_open_enable", "value": False})["ok"]
    assert not st.enabled and not st.run_entry
    out = _nxt_open_command(eng, state, {**base, "cmd": "nxt_open_run", "block": "entry",
                                         "value": True})
    assert out["errors"] == ["개장매매 Off — On으로 바꾼 뒤 켜세요"]
    assert _nxt_open_command(eng, state, {**base, "cmd": "nxt_open_enable", "value": True})["ok"]
    assert st.enabled and not st.run_entry           # 켜도 실행은 다시 눌러야 한다
    # 엔진 없이도(시세 미접속) 표시는 바뀐다
    assert _nxt_open_command(None, state, {**base, "cmd": "nxt_open_enable", "value": False})["ok"]
    assert not st.enabled


def test_core_run_guard_skips_stop_rate_when_stop_unchecked() -> None:
    # '손절' 체크를 끈 완전한 단은 손절률·손절가율 없이도 켜진다(§4d-6). 켠 단은 그대로 필수
    state = CoreState()
    st = state.nxt_open.of(U)
    st.enabled = True
    st.sum5_qty, st.exclude_qty, st.min_spread = 1.0, 0.0, 0.01
    sys_ = FakeSystem()
    eng = NxtOpenEngine(state.nxt_open, sys_, clock=lambda: 1000.0,
                        wall=lambda: _wall(7, 50, 0.0))
    run = {"cmd": "nxt_open_run", "underlying": "sk_hynix", "block": "entry", "value": True}
    st.entries[0] = Tier(0.012, 100, 0.009, 0.002, None, stop_on=False)
    assert _nxt_open_command(eng, state, run)["ok"]
    st.run_entry = False
    st.entries[0] = Tier(0.012, 100, 0.009, 0.002, None, stop_on=True)
    assert _nxt_open_command(eng, state, run)["errors"] == ["진입1 손절률 없음"]
    st.entries[0] = Tier(0.012, 100, 0.009, 0.002, 0.01, stop_on=True)
    assert _nxt_open_command(eng, state, run)["errors"] == ["손절가율 없음"]


async def test_process_off_before_spawned_task_runs_sends_nothing() -> None:
    # 검토 2026-12-01 지적 1: 판정이 발주 태스크를 띄운 직후(태스크가 돌기 전) 개장매매를 끄면 그
    # 태스크는 주문을 내지 않는다 — 세대 번호를 띄우는 자리에서 잡는다. 익절·손절 태스크도 같다
    eng, sys_, clk, screen = _engine(_wall(8, 0, 1.2))
    st = screen.of(U)
    st.entries = [Tier(0.012, 100, 0.009, 0.002, 0.01)]
    st.stop_price_rate = 0.012
    eng._on_quote(_nxt(1_729_000.0))
    clk.advance(1.0)
    eng._on_quote(_nxt(1_729_000.0))                 # 판정 → 발주 태스크를 띄움(아직 안 돎)
    eng.set_process(U, False)                        # 같은 바퀴에서 Off
    await _settle()
    assert sys_.placed == [] and sys_.canceled == []
    # 익절 태스크: 전량 체결로 띄운 직후 Off
    eng2, sys2, clk2, screen2 = _engine(_wall(8, 0, 1.2))
    st2 = screen2.of(U)
    st2.entries = [Tier(0.012, 100, 0.009, 0.002, 0.01)]
    st2.stop_price_rate = 0.012
    eng2._on_quote(_nxt(1_729_000.0))
    clk2.advance(1.0)
    eng2._on_quote(_nxt(1_729_000.0))
    await _settle()
    sys2.order_book.live.pop("O1")
    _hl_fill(sys2, "f1", "O1", 100.0, 1304.4)        # 익절 태스크를 띄움(아직 안 돎)
    eng2.set_process(U, False)
    await _settle()
    assert [o.tag for b in sys2.placed for o in b] == ["진입1"]   # 익절은 나가지 않았다
    # 손절 태스크: 조건이 맞아 띄운 직후 Off
    eng3, sys3, _clk3, _ = await _entry_filled(Tier(0.012, 100, 0.009, 0.002, 0.01))
    sys3.order_book.live.pop("O1")
    _hl_trade(sys3, 1320.0)                          # 손절 태스크를 띄움(아직 안 돎)
    eng3.set_process(U, False)
    await _settle()
    assert [o.tag for b in sys3.placed for o in b] == ["진입1", "진입1청산"]   # 손절 안 나감
    assert sys3.canceled == [("O2", None, Venue.HYPERLIQUID)]                # 익절은 취소


async def test_process_off_cancels_engine_known_orders_without_source_tag() -> None:
    # 검토 2026-12-01 지적 5: 장부에 출처 표시 없이 들어온 주문이라도 엔진이 아는 번호(익절 등)면
    # Off가 취소한다
    eng, sys_, _clk, _ = await _entry_filled(Tier(0.012, 100, 0.009, 0.002, 0.01))
    sys_.order_book.live.pop("O1")
    tp = sys_.order_book.live["O2"]
    sys_.order_book.live["O2"] = tp.model_copy(update={"source": ""})
    eng.set_process(U, False)
    await _settle()
    assert sys_.canceled == [("O2", None, Venue.HYPERLIQUID)]


def test_core_enable_command_requires_value_and_skips_quote_plan() -> None:
    # 값이 빠진 명령은 거부(전부 취소가 되지 않게). 끄기·켜기 명령은 종목 자동 체크(구독 맞춤)를
    # 거치지 않는다 — 멈추는 스위치 앞에 LS 등록을 끼우지 않는다(검토 2026-12-01 지적 4·9)
    from kp_arb.core_server import auto_check_target

    state = CoreState()
    state.nxt_open.of(U).enabled = True
    out = _nxt_open_command(None, state, {"cmd": "nxt_open_enable", "underlying": "sk_hynix"})
    assert out["errors"] == ["value(true|false) 필요"] and state.nxt_open.of(U).enabled
    assert auto_check_target({"cmd": "nxt_open_enable", "underlying": "sk_hynix",
                              "value": False}) is None
    assert auto_check_target({"cmd": "nxt_open_enable", "underlying": "sk_hynix",
                              "value": True}) is None
    assert auto_check_target({"cmd": "nxt_open_run", "underlying": "sk_hynix",
                              "value": True}) is U
