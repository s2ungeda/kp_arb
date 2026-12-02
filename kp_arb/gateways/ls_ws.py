"""LS Open API WebSocket 클라이언트 (DESIGN.md §5.1).

블록 1-4 범위: 실시간 호가(H1_/NH1) + 체결(SC0~SC4) + 장운영(JIF) 구독,
연결 끊김 시 자동 재연결·재구독, on_quote / on_fill / on_market_status 이벤트 노출.

라이브 없음: 실제 WS는 주입된 ``WSConnector``/``WSConnection``(Protocol) 뒤로 격리.
테스트는 가짜 WS 서버(녹화 프레임)만 사용한다.

[라이브 정합 v6.3/v6.6] 실측 프레임 기준:
- H1_/NH1 body: ``bidho1``/``offerho1``(1호가, 문자열), ``hotime``(HHMMSS), ``shcode``(종목코드).
- JIF는 **시장 단위**(tr_key="0" 전체) — 종목코드로 구독하면 아무 프레임도 오지 않는다.
  body = ``{jangubun(시장구분), jstatus(상태코드)}``. 해석은 SessionService.
- **체결통보(SC0~SC4)는 tr_type="1"(계좌 등록)** — "3"으로 보내면 ACK만 오고 등록되지 않는다.
  SC1(체결) body 실필드: ``ordno``(주문번호)·``execno``(체결번호)·``execqty``·``execprc``·
  ``exectime``(HHMMSSmmm). SC0=접수, SC2=정정, SC3=취소, SC4=거부 → ``OrderEvent``로 분화.
- **선물 통보(v6.7 실측)**: O01=접수(``ordno`` 패딩 없음), C01=체결(``ordno`` 10자리 zero-pad,
  ``chevol``·``chetime``·``cheprice``는 **원화의 1/100 단위**), H01=정정취소(원주문=``ordordno``).
  주문번호 패딩이 프레임마다 달라 ``_norm_ordno``로 정규화해 매칭한다.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping
from typing import Any, Protocol

from pydantic import BaseModel

from ..domain.enums import Account, Instrument, Underlying, Venue
from ..domain.models import Quote
from ..order_log import ws_order_raw
from ..ws_status import WsStatus

_LOG = logging.getLogger("kp_arb.ls_ws")

QUOTE_TRS: frozenset[str] = frozenset({"H1_", "NH1", "UH1"})  # KRX/NXT/통합 호가
FUTURES_QUOTE_TR = "JH0"   # 주식선물 호가 (body 필드는 H1_와 동일 가정 — 장중 실확인 예정)
STOCK_TRADE_TRS: tuple[str, ...] = ("S3_", "NS3", "US3")  # 체결: KRX/NXT/통합
# 종목·월물에 따라 바뀌는 시세 TR — apply_plan(§9)이 다루는 범위. 종목과 무관한 CUR·JIF·통보는 밖.
# 주식 호가는 통합(UH1) 하나(2026-10-27 오후) — 단계별 KRX·NXT·통합 잔량이 따로 와 한 건에서
# Quote 셋(uni/krx/nxt)을 만든다. H1_/NH1은 더 안 쓰지만 남은 등록을 지우도록 계획 범위엔 둔다.
# DC0(야간 원달러선물)는 11-04에 계획(quote_plan)에 되살리면서 여기를 빠뜨려, 2초마다 "없음 → 등록"
# 으로 판정되고 월물을 바꿔도 해제되지 않았다(운영 로그 하루 2만5천 줄, 2026-12-01 수정).
# 계획이 내는 TR은 전부 여기 있어야 한다 — tests/test_quote_plan이 대조한다.
PLAN_TRS: frozenset[str] = frozenset({"NS3", "UYS", "UH1", "H1_", "NH1", "VI_", "UVI", "JH0", "YJC",
                                      "FC9", "DC0", "YF9", "JX0"})
UNIFIED_QUOTE_TR = "UH1"
# UH1 Quote 셋 — (market, 잔량 칸 접두). krx/nxt는 그 거래소 잔량이 0보다 큰 첫 단계가 1호가.
UNIFIED_MARKETS: tuple[tuple[str, str], ...] = (("uni", "unt_"), ("krx", "krx_"), ("nxt", "nxt_"))
FUTURES_TRADE_TR = "JC0"   # 주식선물 체결 (동일 가정)
# 통화(원달러)선물 체결 — 명목상 "KOSPI200선물" TR이지만 tr_key에 USD선물 단축코드를 넣어 공용.
# 구 FC0/FH0는 **2026-06-23 폐지**(LS 공식 답변) → 등록하면 rsp_cd 10002 거부.
# 주간(08:45~15:45) FC9(체결)/FH9(호가)/YF9(예상), 야간 KRX파생(18:00~06:00) DC0/DH0/DYC.
# (사용자 제공 정리표, 2026-09-03)
FX_TRADE_TR = "FC9"          # 주간 통화선물 체결
FX_EXPECTED_TR = "YF9"       # 주간 통화선물 예상체결(동시호가 주문 — DESIGN-auction-order)
FX_NIGHT_TRADE_TR = "DC0"    # 야간 KRX파생 체결(같은 단축코드)
FX_SPOT_TR = "CUR"         # 원달러 현물환율 실시간(투자정보)
# CUR tr_key — LS 문서(현물정보USD실시간): tr_key Length 8, 샘플 "USD     "(USD+공백 패딩).
# 4자리 "USD "로 보내면 등록은 '정상처리'되지만 어떤 종목에도 안 맞아 데이터가 안 온다
# (2026-09-03 실측: 낮 내내 미수신 → 하나고시 백업만 사용). 8자리(규격)+6자리(base_id 길이)
# 둘 다 등록해 어느 쪽이든 받고, 실측으로 확정되면 하나로 줄인다(중복 수신은 같은 값이라 무해).
# 2026-09-28 실측: LS가 CUR 키를 10009 "tr_key의 길이를 확인"으로 거부하고 **연결까지 끊어**
# 주식 WS가 2~4초마다 재연결을 되풀이(오전 480회). 09-22까지 8자리로 잘 받았는데 오늘 첫 시동부터
# 8자리가 거부됨(8·6 둘을 보내면 거부 1건 뒤 바로 끊김 = 먼저 보낸 8자리; 8자리만 보내도 거부)
# — 서버 쪽 규격 변경. xing Res(CUR.res)의 base_id 길이는 6이고 xing 모의는 6자리로 오늘 수신됐다.
# → **후보를 순서대로 하나씩** 등록한다: 6(Res) → 8(옛 문서) → 3(공백 없음). 거부(10009)되면
#   그 키를 버리고 다음 접속에서 다음 후보를 등록. 전부 거부되면 CUR 없이 연결을 유지(환율은
#   선물 역산현물가로, exec 결정 47). 거부 한 키 때문에 주식 시세 전체가 끊기는 일을 막는 게 목적.
# 2026-09-28 09:30 실측 확정: 6자리가 첫 접속에 정상 응답·CUR 수신(1359.10). 8·3은 규격이 또 바뀔 때
# 대비한 예비 후보로 둔다.
FX_SPOT_KEYS = ("USD".ljust(6), "USD".ljust(8), "USD")
EXPECTED_TRS: tuple[str, ...] = ("YS3", "NYS", "UYS", "YJC")  # 예상체결: KRX/NXT/통합/선물
# NXT 시세는 전용 TR(NH1/NS3)이 아니라 **통합 TR(UH1/US3/UYS)**로 온다(RTD 실측 이관).
# 통합 TR의 tr_key는 "U"+6자리코드+공백3(총 10자). 모의(29443)는 U/N계열 미중계 —
# H1_/S3_(KRX 전용)를 함께 구독해 모의·운영 모두 동작. KRX 전용 체결(S3_)은
# 이론가 기준가(ETF·선물·HL)용으로도 항상 필요(ETF 이론가.md §4-1).
FILL_TRS: frozenset[str] = frozenset({"SC1", "C01"})  # 체결: 주식 SC1 / 선물 C01
ORDER_EVENT_TRS: dict[str, str] = {
    "SC0": "ack", "SC2": "amend", "SC3": "cancel", "SC4": "reject",  # 주식
    "O01": "ack", "H01": "cancel",                                    # 선물(H01=정정취소 공용)
}
# 선물 접수 통보(O01) trcode1 → 사건 종류(실측 2026-09-28 xing 모의: 신규 FO01 / 취소 FO03,
# 정정은 같은 체계의 FO02로 봄 — 미실측). 없는 값은 접수(ack).
# FO03은 취소 **접수**(cancel_ack)일 뿐 확정이 아니다 — 운영 실측 2026-09-30 09:32:48 #3908: 체결
# (48.277)이 먼저 났는데 취소 접수 O01(48.790)을 취소 확정으로 읽어 선주문을 정리해 버렸고, 뒤이은
# 체결 통보(48.801)는 주인 없는 체결이 되어 HL 헤지가 나가지 않았다(SF 매도 1계약 노출). 확정은 H01.
_O01_KIND_BY_TRCODE: dict[str, str] = {"FO01": "ack", "FO02": "amend", "FO03": "cancel_ack"}
# 선물 정정·취소 확정 통보(H01) 거부 코드 — "0000"(또는 없음)이면 확정, 그 밖은 거부(실측
# 2026-09-30: 체결 뒤 도착한 취소는 trcode TTRODP11321·rejcode 0804·qty 0으로 왔다. 정상 확정은
# TTRODP11301·rejcode 0000·qty 1)
_H01_OK_REJCODES: frozenset[str] = frozenset({"", "0000"})
STOCK_FILL_TRS: tuple[str, ...] = ("SC0", "SC1", "SC2", "SC3", "SC4")     # 주식계좌 토큰 WS
FUTURES_FILL_TRS: tuple[str, ...] = ("O01", "C01", "H01")                  # 선물옵션계좌 토큰 WS
ACCOUNT_TRS: tuple[str, ...] = STOCK_FILL_TRS + FUTURES_FILL_TRS
STATUS_TR = "JIF"
# 종목 VI(변동성완화장치) 발동/해제 실시간 — tr_key 6자리 종목코드, body {vi_gubun, shcode,
# time, svi_recprice, dvi_recprice, vi_trgprice, ref_shcode, exchname(거래소명 3자)}
# (Res 파일 C:\meme\Res\VI_.res, 2026-10-29 확인). vi_gubun: "0" 해제, "1" 정적 발동,
# "2" 동적 발동, "3" 정적&동적(Res 코드표). 운영 수신은 미실측 — 거래소명·가격은 로그 확인용.
VI_TR = "VI_"
# KRX+NXT 통합 VI(exec 결정 89, 2026-11-09) — 키는 UH1과 같은 "U"+코드+공백3(Res UVI.res key=10
# ex_shcode). body에 KRX 쪽(krx_vi_gubun/krx_svi_recprice/krx_dvi_recprice/krx_vi_trgprice/
# krx_time)과 NXT 쪽(nxt_…)이 나란히 실린다 → 거래소별 ViEvent로 가른다. VI_는 KRX 코드 키라
# NXT VI가 안 왔다(11-06 08:00 NXT 프리마켓 VI 2분 동안 주식 선주문이 나가 해제 단일가 160주 체결).
UVI_TR = "UVI"
# 주식선물 가격제한폭확대(exec 결정 91) — 적용 단계(±10→20→30%)와 적용 상한가·하한가. 키 = 선물
# 단축코드 8자(JH0와 같음). 실서버 수신 미실측 — 첫 프레임 원문 로그.
FUTURES_LIMIT_TR = "JX0"


def _unified_key(code: str) -> str:
    """통합 TR(UH1/US3/UYS) 구독 키 — "U"+6자리코드+공백3 (총 10자, RTD 실측)."""
    return f"U{code}   "


def _nxt_key(code: str) -> str:
    """NXT 전용 TR(NH1/NS3) 구독 키 — "N"+6자리코드+공백3(LS 카탈로그 예시 "N000880   ")."""
    return f"N{code}   "


def _subs_text(subs: Iterable[tuple[str, str]]) -> str:
    """로그용 — "US3/'U005930   ', JH0/'A116B000'"."""
    return ", ".join(f"{tr}/{key!r}" if key else tr for tr, key in subs)


def _norm_code(raw: str) -> str:
    """프레임의 종목코드 정규화 — 통합 TR은 "U005930   ", NXT 전용은 "N005930   " 형태일 수 있음."""
    code = raw.strip()
    if len(code) >= 7 and code[0] in "UN":
        code = code[1:].strip()
    return code


class PriceLimitEvent(BaseModel):
    """주식선물 가격제한폭 확대(JX0, exec 결정 91) — 적용 상한가·하한가와 단계."""

    underlying: Underlying
    instrument: Instrument
    code: str
    upper: float
    lower: float
    up_step: str = ""
    dn_step: str = ""


class ViEvent(BaseModel):
    """종목 VI 발동/해제(VI_). active = 발동 중(vi_gubun이 "0"이 아님)."""

    underlying: Underlying
    code: str
    gubun: str
    active: bool
    time: str = ""
    exchange: str = ""  # 거래소명(exchname, 3자) — KRX·NXT 어느 쪽 VI인지 로그 확인용(2026-10-29)
    market: str = "krx"  # 판정용 거래소 "krx"|"nxt"(결정 89, 2026-11-09) — UVI는 쪽마다 한 건
    trigger_price: str = ""  # VI 발동가(vi_trgprice)
    static_base: str = ""  # 정적 VI 기준가(svi_recprice)
    dynamic_base: str = ""  # 동적 VI 기준가(dvi_recprice)


def _depth(body: dict[str, Any], px_prefix: str, qty_prefix: str,
           levels: int = 10) -> list[tuple[float, float]]:
    """호가 다단계 추출 — 가격 0(빈 단계)은 제외. 실측: bidho1~10/offerho1~10."""
    out: list[tuple[float, float]] = []
    for i in range(1, levels + 1):
        try:
            px = float(body.get(f"{px_prefix}{i}", 0) or 0)
        except (TypeError, ValueError):
            break
        if px <= 0:
            break
        qty = float(body.get(f"{qty_prefix}{i}", 0) or 0)
        out.append((px, qty))
    return out


def _norm_ordno(raw: object) -> str:
    """주문번호 정규화 — 프레임마다 zero-pad가 달라("10963" vs "0000010996") 매칭용."""
    text = str(raw).strip()
    try:
        return str(int(text))
    except ValueError:
        return text


def _to_float(text: str) -> float | None:
    try:
        return float(text)
    except ValueError:
        return None


class Fill(BaseModel):
    """체결 이벤트(DESIGN.md §10 fills). 추후 StateStore에서 재사용 가능."""

    fill_id: str
    order_id: str
    qty: float
    price: float
    fee: float = 0.0
    ts: float
    # 통보를 낸 거래소 — 주문 키 (거래소, 계좌, 번호)의 첫 칸(결정 92, 사용자 2026-11-17 "일관성을
    # 위해서는 거래소·계좌·주문번호 셋이 키"). 파서가 반드시 채운다(LS/HL).
    venue: Venue
    # 통보의 계좌(LS: accno → Account, 모르면 TR 종류로 주식/선물 계좌; HL은 None) · 종목코드(대조).
    # LS 주문번호는 계좌마다 따로 매겨져 주식·선물 번호가 겹친다(운영 사고 2026-10-14, 결정 73)
    account: Account | None = None
    symbol: str = ""


class MarketStatus(BaseModel):
    """장운영(JIF) 이벤트. SessionService(블록 2-1)가 SessionPhase로 해석."""

    tr_key: str
    body: dict[str, Any] = {}


class OrderEvent(BaseModel):
    """주문 이벤트(SC0 접수 / SC2 정정 / SC3 취소 / SC4 거부). OrderBook 상태 전이용.

    선물(O01/H01)은 접수와 확정이 나뉜다: 취소 접수 = ``cancel_ack``(상태 변화 없음), 확정 =
    ``cancel``, 확정 거부 = ``cancel_reject``(원주문이 이미 체결·취소됨 — 상태 변화 없음).
    """

    kind: str            # "ack" | "amend" | "cancel" | "reject" | "cancel_ack" | "cancel_reject"
    order_id: str        # ordno
    venue: Venue         # 통보를 낸 거래소 — 주문 키 (거래소, 계좌, 번호)(결정 92)
    org_order_id: str | None = None  # 정정/취소 통보의 원주문(orgordno)
    account: Account | None = None   # 통보의 계좌(결정 73) — 장부 키의 둘째 칸
    symbol: str = ""                 # 종목코드(대조용)
    # 취소 **확정 수량**(exec 결정 69) — 선물 H01 `qty`(실정정취소수량) / 주식 SC3 `canccnfqty`
    # (취소확인수량). 장부는 이 수량과 남은 수량을 대조해 주문을 닫는다(적으면 차이만큼 체결 대기)
    qty: float | None = None
    body: dict[str, Any] = {}


class TradeTick(BaseModel):
    """체결(현재가) 이벤트 — 주식 S3_(KRX)/US3(통합), 선물 JC0."""

    underlying: Underlying
    instrument: Instrument
    price: float
    change_pct: float | None = None  # 등락률(%, drate — ETF 이론가의 핵심 입력, 문서 §2)
    ts: float = 0.0
    market: str = "krx"  # "krx" | "nxt" | "hl"
    side: str | None = None   # "buy" | "sell" — 체결 방향(HL trades B/A; HL 체결 창 표시용)
    qty: float | None = None  # 체결 수량(HL sz) — 체결 창 표시용


class ExpectedPrice(BaseModel):
    """예상체결가 이벤트(YS3/UYS 주식·ETF, YJC 선물) — 동시호가 시간대."""

    underlying: Underlying
    price: float
    ts: float = 0.0
    instrument: Instrument = Instrument.KR_STOCK
    change_pct: float | None = None  # 예상등락률(%, jnilydrate — 부호 보정됨, 문서 §2)


class WSClosed(Exception):
    """커넥터가 세션을 명시적으로 종료(더 이상 재연결 안 함) — 테스트/셧다운용.

    운영 커넥터(라이브)는 절대 던지지 않는다: 서버 graceful close는 run()이 반환하고
    `_guarded_ws`가 재연결로 이어붙인다. 테스트 가짜 커넥터가 프레임 소진을 알려 무한
    재시작을 끊는 용도(이게 없으면 재시작 루프가 테스트에서 폭주한다).
    """


class WSConnection(Protocol):
    """단일 WS 세션. 구독 메시지 전송 + 프레임 비동기 수신."""

    async def send(self, message: str) -> None: ...
    def __aiter__(self) -> AsyncIterator[str]: ...


class WSConnector(Protocol):
    """WS 세션 팩토리. 재연결 시마다 새 세션을 생성."""

    async def connect(self) -> WSConnection: ...


class LSWebSocketClient:
    """LS WS 클라이언트. 구독 상태를 보존하고 끊기면 재연결·재구독한다."""

    def __init__(
        self,
        connector: WSConnector,
        *,
        token: str = "",
        token_provider: Callable[[], Awaitable[str]] | None = None,
        etf_symbols: dict[Underlying, str] | None = None,
        max_reconnects: int = 3,
        reconnect_backoff_s: float = 0.0,
        status: WsStatus | None = None,
        clock: Callable[[], float] | None = None,
        account_numbers: dict[str, Account] | None = None,
    ) -> None:
        self._connector = connector
        self._token = token
        # 계좌번호 → Account(결정 73). 통보의 accno를 풀어 체결·주문 이벤트에 싣는다. 없거나 모르는
        # 번호면 TR 종류로(SC* = 주식 계좌, O01/C01/H01 = 선물옵션 계좌)
        self._account_numbers: dict[str, Account] = dict(account_numbers or {})
        # WS 세션 현황(Phase 8-3) — 연결/끊김·수신카운트. 미주입 시 자체 생성.
        self.status = status or WsStatus(
            venue="LS", name="LS", kind="시세/주문", expects_stream=True)
        self._clock = clock or time.monotonic
        # 재연결 시 새 토큰 발급용(옵션) — LS 토큰은 유효기간(약 1일)이 있어
        # 자정 이후 재접속은 옛 토큰으로 거부된다. 없으면 고정 token 재사용.
        self._token_provider = token_provider
        # ETF 종목코드(config.yaml 주입) — 호가 구독·해석에 사용.
        self._etf_symbols = dict(etf_symbols or {})
        self._etf_underlying = {v: k for k, v in self._etf_symbols.items()}
        # 선물 종목코드(t8401 조회값) → (종목, 근|차근) — 선물 호가 구독·해석에 사용(§5.11).
        self._futures_underlying: dict[str, tuple[Underlying, Instrument]] = {}
        self._max_reconnects = max_reconnects
        self._reconnect_backoff_s = reconnect_backoff_s
        self._subs: list[tuple[str, str, str]] = []  # (tr_cd, tr_key, tr_type) 희망 구독 상태
        self._ack_ok = 0  # 이번 접속에서 정상 처리된 구독 응답 수 — 전부 오면 한 줄 요약
        # CUR 키 후보(FX_SPOT_KEYS) — 거부되면 앞에서부터 버리고 다음 후보로(2026-09-28)
        self._fx_spot_candidates: list[str] = list(FX_SPOT_KEYS)
        self._conn: WSConnection | None = None
        # 선물 취소·정정 주문번호 → 원주문번호(O01 FO02/FO03의 orgordno). 뒤에 오는 확정 통보
        # H01에는 원주문 칸(ordordno)이 비어 있어(xing 실측 2026-09-28) 여기서 찾는다
        self._org_by_cancel: dict[tuple[Account | None, str], str] = {}  # (계좌, 취소번호)
        # 원주문을 못 찾은 H01(취소 확정이 취소 접수보다 먼저 온 경우 — 운영 2026-10-12 30건) 보관.
        # 뒤에 O01/FO03이 와서 대응이 생기면 그때 취소 확정으로 흘린다. 키 = 취소주문번호
        self._pending_h01: dict[tuple[Account | None, str], dict[str, Any]] = {}
        self.on_quote: list[Callable[[Quote], None]] = []
        self.on_trade: list[Callable[[TradeTick], None]] = []          # 체결(현재가)
        self.on_expected: list[Callable[[ExpectedPrice], None]] = []   # 예상체결가
        self.on_fill: list[Callable[[Fill], None]] = []
        self.on_order_event: list[Callable[[OrderEvent], None]] = []
        self.on_market_status: list[Callable[[MarketStatus], None]] = []
        # 통화선물 체결가 (FC0) — (월물코드, 가격). 근/차근 구분 위해 코드 동반(§9.1).
        self.on_fx_price: list[Callable[[str, float], None]] = []
        # 통화선물 1호가 — (월물코드, 매수1호가, 매도1호가). 자동M 환진입가(§9a)용.
        self.on_fx_quote: list[Callable[[str, float, float], None]] = []
        self.on_fx_spot: list[Callable[[float], None]] = []  # 원달러 현물환율(원/달러) 실시간
        self.on_fx_expected: list[Callable[[str, float], None]] = []  # (코드, 예상체결가) YF9
        # 구독 등록 전송과 계획 변경(apply_plan)이 겹치지 않게 — 접속 직후 전체 등록 중에 계획이
        # 바뀌면 해제할 것을 등록 뒤에 해제하도록 순서를 지킨다(§9)
        self._sub_lock = asyncio.Lock()
        self._exchname_unknown_logged = False
        self.on_vi: list[Callable[[ViEvent], None]] = []  # 종목 VI 발동/해제(체결쏴 주식 정지)
        self.on_price_limit: list[Callable[[PriceLimitEvent], None]] = []  # JX0(결정 91)
        self._fx_codes: set[str] = set()
        self.on_raw: list[Callable[[str], None]] = []  # 진단: 모든 원시 프레임
        # 재연결(최초 연결 제외) 후 재구독까지 끝나면 발화 — OrderBook 재스냅샷용(Phase 8-4).
        self.on_reconnect: list[Callable[[], None]] = []

    # --- 구독 등록(희망 상태). 실제 전송은 connect 시 _resubscribe ---

    def subscribe_quotes(self, underlying: Underlying) -> None:
        codes = [underlying.krx_code]
        etf = self._etf_symbols.get(underlying)
        if etf is not None:
            codes.append(etf)  # 단일종목 레버리지 ETF 호가도 함께 구독
        for code in codes:
            self._add("H1_", code)                  # KRX 전용 (모의에서도 동작)
            self._add("UH1", _unified_key(code))    # 통합(KRX+NXT) — 운영 전용
        # NXT 전용 호가(NH1) — 체결쏴 주식이 거래소 NXT를 고르면 그 시세만 본다(주식 API가 통합
        # 주문을 지원하지 않음, 사용자 2026-09-17). 모의는 N계열 미중계(ACK만) — 무해.
        self._add("NH1", _nxt_key(underlying.krx_code))

    def subscribe_futures_quotes(
        self, symbols: dict[Underlying, str],
        instrument: Instrument = Instrument.KR_STOCK_FUTURE,
    ) -> None:
        """주식선물 호가(JH0)+체결(JC0)+예상체결(YJC) 구독. symbols = t8401 자동 조회.

        instrument로 근(KR_STOCK_FUTURE)/차근(KR_STOCK_FUTURE_NEXT)을 구분해 프레임을 해석한다.
        """
        for underlying, code in symbols.items():
            self._futures_underlying[code] = (underlying, instrument)
            self._add(FUTURES_QUOTE_TR, code)
            self._add(FUTURES_TRADE_TR, code)
            self._add("YJC", code)

    def register_futures_codes(
        self, symbols: Mapping[Underlying, str],
        instrument: Instrument = Instrument.KR_STOCK_FUTURE,
    ) -> None:
        """주식선물 코드 → (종목, 근/차근) 대응만 등록(구독 없음). 프레임 해석(JH0/YJC)에 필요하고
        실제 등록은 apply_plan(§9)이 월물 선택에 따라 한다."""
        for underlying, code in symbols.items():
            self._futures_underlying[code] = (underlying, instrument)

    def planned(self) -> list[tuple[str, str]]:
        """지금 등록(희망) 중인 계획 범위(PLAN_TRS)의 (TR, 키) — 순서 유지."""
        return [(tr, key) for tr, key, _t in self._subs if tr in PLAN_TRS]

    async def apply_plan(self, wanted: Iterable[tuple[str, str]]) -> tuple[
            list[tuple[str, str]], list[tuple[str, str]]]:
        """구독 계획 적용(DESIGN-ls-xing §9) — 계획 범위(PLAN_TRS)의 (TR, 키)를 wanted로 맞춘다.

        차이만 등록·해제: 접속 중이면 바로 보내고(WS는 tr_type 3/4, xing은 advise/unadvise), 접속
        전이면 희망 목록만 바꿔 접속 때 한꺼번에 나간다. 돌려주는 값 = (추가, 해제).
        """
        from ..quote_plan import plan_diff

        async with self._sub_lock:
            want = list(wanted)
            add, remove = plan_diff(self.planned(), want)
            gone = set(remove)
            self._subs = [sub for sub in self._subs
                          if not (sub[0] in PLAN_TRS and (sub[0], sub[1]) in gone)]
            for tr, key in add:
                self._add(tr, key)
            self._fx_codes = {key for tr, key, _t in self._subs if tr == FX_TRADE_TR}
            if add or remove:
                _LOG.info("%s 구독 계획 — 등록 %d건 %s / 해제 %d건 %s (계획 %d건)",
                          self.status.name, len(add), _subs_text(add) or "-", len(remove),
                          _subs_text(remove) or "-", len(want))
                await self._send_plan_changes(add, remove)
        return add, remove

    async def _send_plan_changes(self, add: list[tuple[str, str]],
                                 remove: list[tuple[str, str]]) -> None:
        """접속 중이면 변경분을 바로 전송(WS: 등록 3 / 해제 4). 접속 전이면 아무것도 안 한다."""
        conn = self._conn
        if conn is None or not self.status.connected:
            return
        for tr, key in add:
            await conn.send(self._register_msg(tr, key, "3"))
        for tr, key in remove:
            await conn.send(self._register_msg(tr, key, "4"))

    def subscribe_fx(self, code: str) -> None:
        """통화선물(원달러) 체결 구독 → on_fx_price. 환율이론가 계산용 (DESIGN §6.1)."""
        self._fx_codes.add(code)
        self._add(FX_TRADE_TR, code)        # 주간 FC9
        self._add(FX_NIGHT_TRADE_TR, code)  # 야간 DC0 — 같은 코드로 등록, 시간대별로 오는 쪽이 옴

    def subscribe_fx_spot(self) -> None:
        """원달러 현물환율(CUR) 실시간 구독 → on_fx_spot. tr_key='USD'+공백 패딩(길이 후보 순서).

        주간 HL 환산에 쓰는 현물환율을 LS 실시간으로 받는다(엑셀 시세!N11 LS현물CUR).
        키는 후보(FX_SPOT_KEYS) 중 **첫 것 하나만** 등록하고, LS가 거부하면 `_drop_fx_spot_key`가
        다음 후보로 바꾼다.
        """
        if self._fx_spot_candidates:
            self._add(FX_SPOT_TR, self._fx_spot_candidates[0])

    def _drop_fx_spot_key(self, header: dict[str, Any]) -> None:
        """CUR 등록 거부 → 지금 키를 버리고 다음 후보를 등록 목록에 넣는다(다음 접속부터 적용).

        LS는 키 길이 거부 뒤 연결을 끊으므로(실측 2026-09-28) 재접속 때 새 후보가 나간다.
        후보가 다 떨어지면 CUR 없이 연결을 유지한다 — 환율은 선물 역산현물가로(exec 결정 47).
        """
        import logging

        log = logging.getLogger("kp_arb.ls_ws")
        if not self._fx_spot_candidates:
            return
        bad = self._fx_spot_candidates.pop(0)
        self._subs = [s for s in self._subs if not (s[0] == FX_SPOT_TR and s[1] == bad)]
        if self._fx_spot_candidates:
            nxt = self._fx_spot_candidates[0]
            self._add(FX_SPOT_TR, nxt)
            log.warning("%s CUR 키 %r 거부(%s) → 다음 접속에 후보 %r 등록",
                        self.status.name, bad, header.get("rsp_cd", ""), nxt)
        else:
            log.warning("%s CUR 키 %r 거부(%s) — 후보 전부 소진, CUR 없이 연결 유지(환율은 역산가)",
                        self.status.name, bad, header.get("rsp_cd", ""))

    def subscribe_trades(self, underlying: Underlying) -> None:
        """주식·ETF 체결(현재가)·예상체결 구독 — KRX(S3_/YS3) + 통합(US3/UYS, NXT 포함)."""
        code = underlying.krx_code
        self._add("S3_", code)   # KRX 전용 체결 — 이론가 기준가용(항상 필요)
        self._add("YS3", code)
        self._add("US3", _unified_key(code))  # 통합 체결(NXT 포함) — 운영 전용
        self._add("UYS", _unified_key(code))
        self._add("NS3", _nxt_key(code))      # NXT 전용 체결(현재가) — 체결쏴 주식 NXT용
        etf = self._etf_symbols.get(underlying)
        if etf is not None:
            # ETF 자신의 체결(현재가)·예상체결 — 괴리율 분자·동시호가 표시용
            self._add("S3_", etf)
            self._add("US3", _unified_key(etf))
            self._add("YS3", etf)
            self._add("UYS", _unified_key(etf))

    def subscribe_fills(self) -> None:
        """주식+선물 체결통보 전부 구독(단일 연결용 — 계좌 통보는 해당 토큰 계좌 것만 온다)."""
        self.subscribe_stock_fills()
        self.subscribe_futures_fills()

    def subscribe_stock_fills(self) -> None:
        # 계좌 이벤트는 tr_type "1"로 등록해야 수신된다(실측 — "3"은 ACK만 옴).
        for tr in STOCK_FILL_TRS:
            self._add(tr, "", tr_type="1")

    def subscribe_futures_fills(self) -> None:
        for tr in FUTURES_FILL_TRS:
            self._add(tr, "", tr_type="1")

    def subscribe_market_status(self) -> None:
        # JIF는 시장 단위 — tr_key "0"(전체). 종목코드 구독은 무응답(실측).
        self._add(STATUS_TR, "0")

    def subscribe_vi(self, underlying: Underlying) -> None:
        """종목 VI 발동/해제 구독 — 통합 UVI(키 "U"+코드+공백3, KRX·NXT 둘 다; 결정 89) + 실서버
        수신 대조용 VI_(tr_key 6자리 KRX 코드, 대조 뒤 제거 — DESIGN-ls-xing §9 2026-11-09)."""
        self._add(UVI_TR, _unified_key(underlying.krx_code))
        self._add(VI_TR, underlying.krx_code)

    def _add(self, tr_cd: str, tr_key: str, *, tr_type: str = "3") -> None:
        if (tr_cd, tr_key, tr_type) not in self._subs:
            self._subs.append((tr_cd, tr_key, tr_type))

    # --- 실행 루프 ---

    async def run(self) -> None:
        """연결 → 재구독 → 프레임 디스패치. 끊기면 재연결, 깨끗이 끝나면 종료.

        데이터가 한 프레임이라도 흐르면 재시도 카운터를 초기화 — 장시간 운영 중
        간헐적 끊김이 여러 번 나도 평생 누적 한도에 걸리지 않는다. 한도는
        '연속' 실패(접속 폭풍·서버 점검)에만 적용된다. 접속 자체 실패(OSError)도
        재연결 대상.
        """
        attempts = 0
        while True:
            try:
                if self._token_provider is not None:
                    self._token = await self._token_provider()  # 만료 대비 새 토큰
                conn = await self._connector.connect()
                self._conn = conn
                self.status.on_connect()
                await self._resubscribe(conn)
                if self.status.connects > 1:  # 재연결(최초 아님) → 재동기 훅
                    for on_reconnect in self.on_reconnect:
                        on_reconnect()
                async for raw in conn:
                    attempts = 0  # 데이터 수신 = 정상 연결 — 연속 실패 카운터 초기화
                    self.status.on_message(self._clock())
                    try:
                        self._dispatch(raw)
                    except Exception:  # noqa: BLE001 - 프레임 1건 문제로 스트림을 죽이지 않음
                        import logging

                        logging.getLogger("kp_arb.ls_ws").warning(
                            "프레임 처리 실패 — 건너뜀: %.300s", raw, exc_info=True
                        )
            except (ConnectionError, OSError):
                if self.status.connected:
                    self.status.on_disconnect()
                attempts += 1
                if attempts > self._max_reconnects:
                    raise
                if self._reconnect_backoff_s > 0:
                    await asyncio.sleep(self._reconnect_backoff_s)
                continue
            else:
                self.status.on_disconnect()  # 스트림 정상 종료 = 서버가 닫음 = 끊김
                return

    async def _resubscribe(self, conn: WSConnection) -> None:
        async with self._sub_lock:
            await self._register_all(conn)

    async def _register_all(self, conn: WSConnection) -> None:
        self._ack_ok = 0  # 접속마다 응답 수 다시 셈
        for tr_cd, tr_key, tr_type in self._subs:
            await conn.send(self._register_msg(tr_cd, tr_key, tr_type))
        import logging

        # 접속마다 구독 목록 1줄 — "구독이 안 나갔나 / 나갔는데 안 오나"를 로그로 가르기 위함
        # (2026-09-03 현물환율 CUR 미수신 조사). 키 공백 패딩이 보이게 repr.
        logging.getLogger("kp_arb.ls_ws").info(
            "%s 구독 %d건: %s", self.status.name, len(self._subs),
            ", ".join(f"{tr}/{key!r}" if key else tr for tr, key, _t in self._subs))

    def _register_msg(self, tr_cd: str, tr_key: str, tr_type: str) -> str:
        # tr_type: 1=계좌 등록(SC*), 3=시세 등록(H1_/JIF 등)
        return json.dumps(
            {
                "header": {"token": self._token, "tr_type": tr_type},
                "body": {"tr_cd": tr_cd, "tr_key": tr_key},
            }
        )

    # --- 프레임 파싱/디스패치 ---

    def _dispatch(self, raw: str) -> None:
        msg = json.loads(raw)
        for raw_handler in self.on_raw:
            raw_handler(raw)
        header = msg.get("header", {})
        tr_cd = header.get("tr_cd")
        if not isinstance(msg.get("body"), dict):
            # 등록 ACK/시스템 프레임(body 없음) — 데이터는 아니지만 **등록 거부 여부가 여기 온다**.
            # 조용히 버리면 "구독했는데 안 온다"의 원인을 영영 모른다(2026-09-03 CUR 미수신 조사).
            import logging

            rsp_cd = str(header.get("rsp_cd", "") or "")
            log = logging.getLogger("kp_arb.ls_ws")
            if rsp_cd and rsp_cd != "00000":
                log.warning("%s 구독 응답 거부 %s: %s", self.status.name, tr_cd, header)
                if tr_cd == FX_SPOT_TR:
                    self._drop_fx_spot_key(header)
            else:
                # 정상 응답은 건별로 DEBUG만(응답에 종목키가 없어 44줄이 똑같이 보임 —
                # 사용자 2026-09-07). 전부 오면 INFO 한 줄 요약. 요약이 없으면 응답 누락.
                self._ack_ok += 1
                log.debug("%s 구독 응답 %s %s", self.status.name, tr_cd,
                          header.get("rsp_msg", ""))
                if self._subs and self._ack_ok == len(self._subs):
                    log.info("%s 구독 응답 정상 %d건 (요청 %d건 전부)",
                             self.status.name, self._ack_ok, len(self._subs))
            return
        if tr_cd == UNIFIED_QUOTE_TR:
            for uq in self._parse_unified_quotes(msg):
                for handler in self.on_quote:
                    handler(uq)
        elif tr_cd in QUOTE_TRS:
            quote = self._parse_quote(msg)
            if quote is not None:
                for handler in self.on_quote:
                    handler(quote)
        elif tr_cd == FUTURES_QUOTE_TR:
            fut_quote = self._parse_futures_quote(msg)
            if fut_quote is not None:
                for handler in self.on_quote:
                    handler(fut_quote)
        elif tr_cd in STOCK_TRADE_TRS or tr_cd == FUTURES_TRADE_TR:
            tick = self._parse_trade(tr_cd, msg)
            if tick is not None:
                for trade_handler in self.on_trade:
                    trade_handler(tick)
        elif tr_cd in EXPECTED_TRS:
            expected = self._parse_expected(msg)
            if expected is not None:
                for expected_handler in self.on_expected:
                    expected_handler(expected)
        elif tr_cd in FILL_TRS:
            ws_order_raw(Venue.LS, raw)  # 체결통보(SC1/C01) 원본 상시 기록
            fill = self._parse_fill(tr_cd, msg)
            for fill_handler in self.on_fill:
                fill_handler(fill)
        elif tr_cd in ORDER_EVENT_TRS:
            ws_order_raw(Venue.LS, raw)  # 주문상태(접수/취소·O01/H01 등) 원본 상시 기록
            event = self._parse_order_event(tr_cd, msg)
            if tr_cd == "H01" and event.org_order_id is None:
                # 원주문 모름 = 취소 접수(O01/FO03)가 아직 안 옴. 버리지 말고 접수가 올 때까지 보관
                # (순서가 거꾸로 와도 같은 결과가 나오게 — 운영 2026-10-12: 버려서 세트가 갇힘)
                if len(self._pending_h01) >= self._PENDING_H01_CAP:
                    del self._pending_h01[next(iter(self._pending_h01))]
                self._pending_h01[(event.account, event.order_id)] = msg
                _LOG.warning(
                    "LS 취소 확정 H01 #%s — 원주문을 아직 모름(접수 통보 전), 보관",
                            event.order_id)
                return
            for event_handler in self.on_order_event:
                event_handler(event)
            held = None
            if event.kind == "cancel_ack":
                held = self._pending_h01.pop((event.account, event.order_id), None)
            if held is not None:  # 보관해 둔 H01을 이제 원주문과 함께 흘린다
                late = self._parse_order_event("H01", held)
                _LOG.warning(
                    "LS 취소 확정 H01 #%s → 원주문 #%s (접수 통보 뒤에 처리)",
                            late.order_id, late.org_order_id)
                for event_handler in self.on_order_event:
                    event_handler(late)
        elif tr_cd == STATUS_TR:
            status = self._parse_status(msg)
            for status_handler in self.on_market_status:
                status_handler(status)
        elif tr_cd in (FX_TRADE_TR, FX_NIGHT_TRADE_TR):
            fx = self._parse_fx(msg)
            if fx is not None:
                for fx_handler in self.on_fx_price:
                    fx_handler(*fx)
                fxq = self._parse_fx_quote(msg)
                if fxq is not None:
                    for fx_quote_handler in self.on_fx_quote:
                        fx_quote_handler(fx[0], *fxq)
        elif tr_cd == FX_EXPECTED_TR:
            fxe = self._parse_fx_expected(msg)
            if fxe is not None:
                for fx_expected_handler in self.on_fx_expected:
                    fx_expected_handler(*fxe)
        elif tr_cd == FX_SPOT_TR:
            spot = self._parse_fx_spot(msg)
            if spot is not None:
                for spot_handler in self.on_fx_spot:
                    spot_handler(spot)
        elif tr_cd == VI_TR:
            vi = self._parse_vi(msg)
            if vi is not None:
                for vi_handler in self.on_vi:
                    vi_handler(vi)
        elif tr_cd == UVI_TR:
            for vi in self._parse_uvi(msg):
                for vi_handler in self.on_vi:
                    vi_handler(vi)
        elif tr_cd == FUTURES_LIMIT_TR:
            lim = self._parse_price_limit(msg)
            if lim is not None:
                for lim_handler in self.on_price_limit:
                    lim_handler(lim)
        # 알 수 없는 tr_cd는 무시

    def _parse_vi(self, msg: dict[str, Any]) -> ViEvent | None:
        """VI_ body → ViEvent. 취급 종목이 아니면 None. 필드는 Res(VI_.res) 기준(운영 실측
        2026-11-06 09:00:25 KRX VI) — 거래소명·발동가·기준가는 로그 확인용. market은 거래소명이
        NXT면 "nxt", 아니면 "krx"(VI_는 KRX 코드 키라 사실상 KRX만 온다)."""
        body = msg.get("body") or {}
        code = _norm_code(str(body.get("shcode") or msg.get("header", {}).get("tr_key", "")))
        underlying = Underlying.from_krx_code(code)
        if underlying is None:
            return None
        gubun = str(body.get("vi_gubun", "")).strip()

        def field(name: str) -> str:
            return str(body.get(name, "")).strip()

        exch = field("exchname")
        return ViEvent(underlying=underlying, code=code, gubun=gubun,
                       active=gubun not in ("", "0"), time=field("time"),
                       exchange=exch, market="nxt" if exch.upper().startswith("NXT") else "krx",
                       trigger_price=field("vi_trgprice"),
                       static_base=field("svi_recprice"), dynamic_base=field("dvi_recprice"))

    def _parse_uvi(self, msg: dict[str, Any]) -> list[ViEvent]:
        """UVI(KRX+NXT 통합 VI, 결정 89) body → 거래소별 ViEvent 목록. 한 메시지에 KRX 쪽(krx_*)과
        NXT 쪽(nxt_*)이 나란히 오므로 구분 칸이 빈 쪽은 빼고 쪽마다 한 건. 실서버 수신 미실측이라
        첫 프레임 원문을 1회 남긴다."""
        body = msg.get("body") or {}
        raw = str(body.get("ex_shcode") or body.get("shcode")
                  or msg.get("header", {}).get("tr_key", ""))
        code = _norm_code(raw)[:6]
        underlying = Underlying.from_krx_code(code)
        if underlying is None:
            return []
        if not getattr(self, "_uvi_first_logged", False):
            self._uvi_first_logged = True
            import logging
            logging.getLogger("kp_arb.ls_ws").info("[실측] UVI 첫 수신 body=%s", body)

        def field(name: str) -> str:
            return str(body.get(name, "")).strip()

        out: list[ViEvent] = []
        for market, pre in (("krx", "krx_"), ("nxt", "nxt_")):
            gubun = field(f"{pre}vi_gubun")
            if not gubun:
                continue
            out.append(ViEvent(
                underlying=underlying, code=code, gubun=gubun, active=gubun != "0",
                time=field(f"{pre}time"), exchange=market.upper(), market=market,
                trigger_price=field(f"{pre}vi_trgprice"),
                static_base=field(f"{pre}svi_recprice"), dynamic_base=field(f"{pre}dvi_recprice")))
        return out

    def _parse_price_limit(self, msg: dict[str, Any]) -> PriceLimitEvent | None:
        """JX0 body → PriceLimitEvent(exec 결정 91). 칸은 Res(JX0.res): futcode·upstep·dnstep·
        uplmtprice·dnlmtprice. 취급 선물 코드가 아니면 None. 실서버 수신 미실측 — 첫 프레임 원문
        1회 로그."""
        body = msg.get("body") or {}
        code = str(body.get("futcode") or msg.get("header", {}).get("tr_key", "")).strip()
        key = self._futures_underlying.get(code)
        if key is None:
            return None
        if not getattr(self, "_jx0_first_logged", False):
            self._jx0_first_logged = True
            import logging
            logging.getLogger("kp_arb.ls_ws").info("[실측] JX0 첫 수신 body=%s", body)
        try:
            upper = float(str(body.get("uplmtprice", "")).strip())
            lower = float(str(body.get("dnlmtprice", "")).strip())
        except ValueError:
            return None
        if upper <= 0 or lower <= 0:
            return None
        return PriceLimitEvent(underlying=key[0], instrument=key[1], code=code,
                               upper=upper, lower=lower,
                               up_step=str(body.get("upstep", "")).strip(),
                               dn_step=str(body.get("dnstep", "")).strip())

    def _parse_fx_spot(self, msg: dict[str, Any]) -> float | None:
        """CUR(원달러 현물환율) body → 환율. 필드는 ``price``(현재가, 실측 2026-08-21).

        body 예: {base_id:'USD', price:'1318.20', bid/offer, time/ctime, ...}.
        """
        try:
            rate = float(str((msg.get("body") or {})["price"]).replace(",", ""))
        except (KeyError, TypeError, ValueError):
            return None
        return rate if rate > 0 else None

    def _parse_fx(self, msg: dict[str, Any]) -> tuple[str, float] | None:
        # FC9/DC0 체결가 필드는 'price' 가정 — 첫 프레임 원문을 1회 남겨 실측 확인(아래 로그).
        body = msg["body"]
        if not getattr(self, "_fx_first_logged", False):
            self._fx_first_logged = True
            import logging

            logging.getLogger("kp_arb.ls_ws").info(
                "[실측] %s 첫 수신 body=%r", msg.get("header", {}).get("tr_cd"), body)
        code = str(body.get("focode") or body.get("shcode")
                   or msg.get("header", {}).get("tr_key", ""))
        if self._fx_codes and code not in self._fx_codes:
            return None
        try:
            price = float(body["price"])
        except (KeyError, TypeError, ValueError):
            return None
        return (code, price) if price > 0 else None

    @staticmethod
    def _parse_fx_quote(msg: dict[str, Any]) -> tuple[float, float] | None:
        """FC9/DC0 body의 1호가(bidho1/offerho1, 실측 2026-09-04) → (매수1호가, 매도1호가)."""
        body = msg["body"]
        try:
            bid, ask = float(body["bidho1"]), float(body["offerho1"])
        except (KeyError, TypeError, ValueError):
            return None
        return (bid, ask) if bid > 0 and ask > 0 else None

    def _parse_fx_expected(self, msg: dict[str, Any]) -> tuple[str, float] | None:
        """YF9(원달러선물 예상체결) body → (코드, 예상체결가). Res 실측: yeprice/futcode."""
        body = msg.get("body") or {}
        code = str(body.get("futcode") or body.get("shcode")
                   or msg.get("header", {}).get("tr_key", "")).strip()
        try:
            price = float(body["yeprice"])
        except (KeyError, TypeError, ValueError):
            return None
        return (code, price) if code and price > 0 else None

    def _market_of_exchname(self, raw: object) -> str:
        """US3 거래소명(exchname) → "krx"|"nxt". 모르는 값은 "uni"(한 번만 경고) — §9."""
        name = str(raw or "").strip().upper()
        if "NXT" in name or "넥스트" in name:
            return "nxt"
        if "KRX" in name or "한국" in name:
            return "krx"
        if not self._exchname_unknown_logged:
            self._exchname_unknown_logged = True
            _LOG.warning("%s US3 거래소명(exchname) 해석 불가 %r — 통합(uni)으로 둔다",
                         self.status.name, raw)
        return "uni"

    def _stock_instrument(self, msg: dict[str, Any]) -> tuple[Instrument, Underlying] | None:
        """호가 프레임의 종목코드(shcode, 없으면 tr_key) → (주식|ETF, 종목). 둘 다 아니면 None."""
        body = msg["body"]
        code = _norm_code(str(body.get("shcode") or msg.get("header", {}).get("tr_key", "")))
        etf_underlying = self._etf_underlying.get(code)
        if etf_underlying is not None:
            return Instrument.KR_ETF, etf_underlying
        stock_underlying = Underlying.from_krx_code(code)
        if stock_underlying is None:
            return None
        return Instrument.KR_STOCK, stock_underlying

    def _parse_unified_quotes(self, msg: dict[str, Any]) -> list[Quote]:
        """UH1(통합 호가) 한 건 → Quote 셋(DESIGN-ls-xing §9, 2026-10-27 오후). 단계마다 가격은
        통합 하나, 잔량은 KRX·NXT·통합 셋이라 **거래소별 1호가 = 그 거래소 잔량이 0보다 큰 첫
        단계**. 어느 거래소가 양쪽(매도·매수) 다 없으면(마감 뒤 KRX 등) 그 Quote는 안 만든다. 통합
        (uni)은 1단계 그대로."""
        resolved = self._stock_instrument(msg)
        if resolved is None:
            return []
        instrument, underlying = resolved
        body = msg["body"]
        try:
            ts = float(body["hotime"])
        except (KeyError, TypeError, ValueError):
            return []
        out: list[Quote] = []
        for market, pre in UNIFIED_MARKETS:
            asks = _depth(body, "offerho", f"{pre}offerrem")
            bids = _depth(body, "bidho", f"{pre}bidrem")
            if market != "uni":
                asks = [lv for lv in asks if lv[1] > 0]
                bids = [lv for lv in bids if lv[1] > 0]
                if not asks or not bids:
                    continue  # 거래소별 1호가는 양쪽 다 있어야(체결쏴 상대호가용)
            elif not asks and not bids:
                continue
            # 통합(uni)은 한쪽만 있어도 만든다(없는 쪽 0) — 현재가 규칙 ②(한쪽만 있으면 그쪽,
            # 사용자 2026-10-28)를 코어가 적용할 수 있게
            out.append(Quote(
                underlying=underlying, instrument=instrument,
                bid=bids[0][0] if bids else 0.0, ask=asks[0][0] if asks else 0.0, ts=ts,
                bid_qty=bids[0][1] if bids else 0.0, ask_qty=asks[0][1] if asks else 0.0,
                market=market, bids=bids, asks=asks))
        return out

    def _parse_quote(self, msg: dict[str, Any]) -> Quote | None:
        body = msg["body"]
        resolved = self._stock_instrument(msg)
        if resolved is None:
            return None
        instrument, underlying = resolved
        # 실측 필드: bidho1~10/offerho1~10(호가), bidrem/offerrem(잔량), hotime(HHMMSS).
        # 통합(UH1)의 잔량은 unt_bidrem/unt_offerrem (RTD 실측 이관).
        tr_cd = msg.get("header", {}).get("tr_cd", "")
        rem = "unt_" if tr_cd == "UH1" else ""
        return Quote(
            underlying=underlying,
            instrument=instrument,
            bid=float(body["bidho1"]),
            ask=float(body["offerho1"]),
            ts=float(body["hotime"]),
            bid_qty=float(body.get(f"{rem}bidrem1", 0) or 0),
            ask_qty=float(body.get(f"{rem}offerrem1", 0) or 0),
            market={"NH1": "nxt", "UH1": "uni"}.get(tr_cd, "krx"),
            bids=_depth(body, "bidho", f"{rem}bidrem"),
            asks=_depth(body, "offerho", f"{rem}offerrem"),
        )

    def _parse_futures_quote(self, msg: dict[str, Any]) -> Quote | None:
        # JH0 body 필드는 H1_와 동일(bidho1/offerho1/hotime/shcode) 가정 — 장중 실확인 예정.
        body = msg["body"]
        code = str(body.get("shcode") or msg.get("header", {}).get("tr_key", ""))
        key = self._futures_underlying.get(code)
        if key is None:
            return None
        underlying, instrument = key
        try:
            return Quote(
                underlying=underlying,
                instrument=instrument,
                bid=float(body["bidho1"]),
                ask=float(body["offerho1"]),
                ts=float(body.get("hotime", 0) or 0),
                bid_qty=float(body.get("bidrem1", 0) or 0),
                ask_qty=float(body.get("offerrem1", 0) or 0),
                bids=_depth(body, "bidho", "bidrem"),   # JH0 문서상 10호가(빈 단계에서 멈춤)
                asks=_depth(body, "offerho", "offerrem"),
            )
        except (KeyError, ValueError):
            return None  # 필드 가정이 다르면 조용히 무시(on_raw로 실프레임 확인)

    def _parse_trade(self, tr_cd: str, msg: dict[str, Any]) -> TradeTick | None:
        # S3_/JC0 체결가 필드는 'price' 가정(장중 실확인 예정) — 다르면 무시+on_raw로 확인.
        body = msg["body"]
        code = _norm_code(str(body.get("shcode") or msg.get("header", {}).get("tr_key", "")))
        if tr_cd == FUTURES_TRADE_TR:
            fut_key = self._futures_underlying.get(code)
            if fut_key is None:
                return None
            underlying, instrument = fut_key
        else:
            etf_u = self._etf_underlying.get(code)
            spot_u = etf_u if etf_u is not None else Underlying.from_krx_code(code)
            if spot_u is None:
                return None
            underlying = spot_u
            instrument = Instrument.KR_ETF if etf_u is not None else Instrument.KR_STOCK
        if "price" not in body:
            return None
        try:
            drate = body.get("drate")
            return TradeTick(underlying=underlying, instrument=instrument,
                             price=float(body["price"]),
                             ts=float(body.get("chetime", 0) or 0),
                             market=(self._market_of_exchname(body.get("exchname"))
                                     if tr_cd == "US3" else
                                     {"NS3": "nxt"}.get(tr_cd, "krx")),
                             change_pct=float(drate) if drate not in (None, "") else None)
        except ValueError:
            return None

    def _parse_expected(self, msg: dict[str, Any]) -> ExpectedPrice | None:
        # YS3 실측 필드: yeprice(예상체결가), shcode. UYS(통합)·YJC(선물)도 동일 가정.
        # 예상등락률: jnilydrate + 부호 jnilysign(4·5=음수) — ETF 이론가.md §2.
        body = msg["body"]
        code = _norm_code(str(body.get("shcode") or body.get("focode")
                              or msg.get("header", {}).get("tr_key", "")))
        fut_key = self._futures_underlying.get(code)
        etf_underlying = self._etf_underlying.get(code)
        if fut_key is not None:
            underlying, instrument = fut_key
        elif etf_underlying is not None:
            underlying, instrument = etf_underlying, Instrument.KR_ETF
        else:
            stock = Underlying.from_krx_code(code)
            if stock is None:
                return None
            underlying, instrument = stock, Instrument.KR_STOCK
        price_raw = body.get("yeprice") or body.get("price")
        if price_raw in (None, ""):
            return None
        change_pct: float | None = None
        rate_raw = body.get("jnilydrate")
        if rate_raw not in (None, ""):
            try:
                change_pct = float(rate_raw)
                if str(body.get("jnilysign") or "") in ("4", "5"):
                    change_pct = -abs(change_pct)
            except ValueError:
                change_pct = None
        try:
            return ExpectedPrice(underlying=underlying, instrument=instrument,
                                 price=float(price_raw), change_pct=change_pct)
        except ValueError:
            return None

    def _account_of(self, tr_cd: str, body: dict[str, Any]) -> Account:
        """통보의 계좌(결정 73) — accno가 등록된 번호면 그 계좌, 아니면 TR 종류로(주식 SC* /
        선물옵션 O01·C01·H01 — 원달러선물 계좌(KR_FX)는 accno로만 가릴 수 있다)."""
        accno = str(body.get("accno", "")).strip()
        acct = self._account_numbers.get(accno)
        if acct is not None:
            return acct
        return Account.KR_STOCK if tr_cd.startswith("SC") else Account.KR_DERIV

    @staticmethod
    def _symbol_of(body: dict[str, Any]) -> str:
        for key in ("expcode", "Isuno", "isuno", "shtnIsuno", "shcode"):
            v = str(body.get(key, "")).strip()
            if v:
                return v
        return ""

    def _parse_fill(self, tr_cd: str, msg: dict[str, Any]) -> Fill:
        body = msg["body"]
        account, symbol = self._account_of(tr_cd, body), self._symbol_of(body)
        if tr_cd == "C01":
            # 선물 체결 실측: chevol/chetime, cheprice는 원화의 1/100(실측: 3000.00=300,000원).
            return Fill(
                fill_id=str(body.get("yakseq") or body.get("seq", "")),
                order_id=_norm_ordno(body["ordno"]),
                qty=float(body["chevol"]),
                price=float(body["cheprice"]) * 100.0,
                fee=0.0,
                ts=float(body["chetime"]),
                venue=Venue.LS, account=account, symbol=symbol,
            )
        # 주식 SC1 실측 필드: ordno/execno/execqty/execprc/exectime(HHMMSSmmm).
        return Fill(
            fill_id=str(body["execno"]),
            order_id=_norm_ordno(body["ordno"]),
            qty=float(body["execqty"]),
            price=float(body["execprc"]),
            fee=0.0,  # 수수료 필드(cmsnamtexecamt)는 모의에서 공백 — 라이브 확정 시 반영
            ts=float(body["exectime"]),
            venue=Venue.LS, account=account, symbol=symbol,
        )

    def _parse_order_event(self, tr_cd: str, msg: dict[str, Any]) -> OrderEvent:
        body = msg["body"]
        # 원주문 필드: 주식(SC*)=orgordno / 선물(H01)=ordordno.
        org = _norm_ordno(body.get("orgordno") or body.get("ordordno") or "")
        ordno = _norm_ordno(body.get("ordno", ""))
        kind = ORDER_EVENT_TRS[tr_cd]
        account = self._account_of(tr_cd, body)
        if tr_cd == "O01":
            # 선물 접수 통보의 trcode1 = 주문 종류(FO01 신규·FO02 정정·FO03 취소). 취소·정정 접수는
            # 아직 확정이 아니다(취소보다 체결이 먼저면 뒤에 거부가 온다 — 실측 2026-09-30 #3908).
            # 확정 통보 H01엔 원주문 칸이 비어 있어(xing 실측 09-28) 여기서 (취소주문 → 원주문)을
            # 기억해 둔다.
            kind = _O01_KIND_BY_TRCODE.get(str(body.get("trcode1", "")).strip(), kind)
            if kind in ("cancel_ack", "amend") and org not in ("", "0") and ordno:
                self._remember_cancel((account, ordno), org)
        elif tr_cd == "H01":
            # 정정·취소 확정 통보 — rejcode 0000·수량>0이면 확정, 아니면 거부(원주문은 그대로 —
            # 이미 체결·취소됐다는 뜻. 체결 통보 C01이 정리한다). 원주문은 ordordno, 비어 있으면
            # 취소 접수 때 기억한 것.
            if org in ("", "0"):
                org = self._org_by_cancel.get((account, ordno), "")
            rej = str(body.get("rejcode", "")).strip()
            qty_raw = str(body.get("qty", "")).strip()
            qty_zero = qty_raw != "" and _to_float(qty_raw) == 0.0
            if rej not in _H01_OK_REJCODES or qty_zero:
                kind = "cancel_reject"
        qty: float | None = None
        if kind == "cancel":  # 확정 수량(결정 69): H01 qty=실정정취소수량 / SC3 canccnfqty
            field = "qty" if tr_cd == "H01" else "canccnfqty"
            raw = str(body.get(field, "")).strip()
            qty = _to_float(raw) if raw else None
            if qty is None:  # 비어 오면 장부가 남은 전부로 닫는다 — 실측에서 바로 알 수 있게
                _LOG.warning("LS 취소 확정 %s #%s — 확정 수량 칸(%s) 비어 있음 → 남은 수량 전부로 "
                             "닫음", tr_cd, ordno, field)
        return OrderEvent(
            kind=kind,
            order_id=ordno,
            venue=Venue.LS,
            org_order_id=org if org not in ("", "0") else None,
            qty=qty,
            account=account, symbol=self._symbol_of(body),
            body=body,
        )

    _CANCEL_MAP_CAP = 4000  # 하루 취소 수천 건(운영 09-29 7,000건) — 오래된 것부터 버림
    _PENDING_H01_CAP = 200  # 접수 통보가 끝내 안 오는 H01(다른 프로그램의 취소 등)은 오래된 것부터

    def _remember_cancel(self, cancel_key: tuple[Account | None, str], org_no: str) -> None:
        if len(self._org_by_cancel) >= self._CANCEL_MAP_CAP:
            del self._org_by_cancel[next(iter(self._org_by_cancel))]
        self._org_by_cancel[cancel_key] = org_no

    def _parse_status(self, msg: dict[str, Any]) -> MarketStatus:
        return MarketStatus(tr_key=msg.get("header", {}).get("tr_key", ""), body=msg["body"])
