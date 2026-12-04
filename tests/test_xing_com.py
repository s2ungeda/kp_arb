"""xingAPI COM 세션(xing_com) — 가짜 COM으로 스레드 경계·직렬화·시간 초과·이벤트 (라이브 없음)."""
from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from typing import Any

import pytest

from kp_arb.gateways.xing_com import (
    BACKLOG_N,
    ITER_EVENTS_N,
    LANE_ORDER,
    LANE_QUERY,
    REAL_FIELD_LIMIT,
    IterProbe,
    QueryResult,
    XingError,
    XingSession,
    XingTimeout,
    is_ok_code,
    iteration_needs_log,
    read_unified_quote,
    slow_iteration_text,
)

T1102 = ("BEGIN_FUNCTION_MAP\n.Func,현재가,t1102,attr;\nBEGIN_DATA_MAP\n"
         "t1102InBlock,입력,input;\nbegin\n"
         "단축코드,shcode,shcode,char,6;\nend\nt1102OutBlock,출력,output;\nbegin\n"
         "한글명,hname,hname,char,20;\n현재가,price,price,long,8;\nend\nEND_DATA_MAP\nEND_FUNCTION_MAP\n")
T0441 = ("BEGIN_FUNCTION_MAP\n.Func,잔고,t0441,attr;\nBEGIN_DATA_MAP\n"
         "t0441InBlock,입력,input;\nbegin\n"
         "계좌번호,accno,accno,char,11;\n비밀번호,passwd,passwd,char,8;\nend\n"
         "t0441OutBlock1,출력,output,occurs;\nbegin\n종목번호,expcode,expcode,char,32;\n"
         "잔고수량,jqty,jqty,long,18;\nend\nEND_DATA_MAP\nEND_FUNCTION_MAP\n")
CFOAT = ("BEGIN_FUNCTION_MAP\n.Func,선물주문,CFOAT00100,attr;\nBEGIN_DATA_MAP\n"
         "CFOAT00100InBlock1,입력,input;\nbegin\n계좌,AcntNo,AcntNo,char,20;\n"
         "종목,FnoIsuNo,FnoIsuNo,char,12;\nend\nCFOAT00100OutBlock2,출력2,output;\nbegin\n"
         "주문번호,OrdNo,OrdNo,long,10;\nend\nEND_DATA_MAP\nEND_FUNCTION_MAP\n")
H1 = ("BEGIN_FUNCTION_MAP\n.Func,호가,H1_,attr;\nBEGIN_DATA_MAP\nH1_InBlock,입력,input;\nbegin\n"
      "단축코드,shcode,shcode,char,6;\nend\nH1_OutBlock,출력,output;\nbegin\n"
      "종목코드,shcode,shcode,char,6;\n매수1,bidho1,bidho1,long,8;\nend\nEND_DATA_MAP\nEND_FUNCTION_MAP\n")
JH0 = ("BEGIN_FUNCTION_MAP\n.Func,주식선물호가,JH0,attr;\nBEGIN_DATA_MAP\n"
       "JH0_InBlock,입력,input;\nbegin\n단축코드,futcode,futcode,char,8;\nend\n"
       "JH0_OutBlock,출력,output;\nbegin\n종목코드,futcode,futcode,char,8;\n"
       "호가시간,hotime,hotime,char,6;\n매도1,offerho1,offerho1,double,8;\n"
       "매수1,bidho1,bidho1,double,8;\n매도잔량1,offerrem1,offerrem1,long,8;\n"
       "매수잔량1,bidrem1,bidrem1,long,8;\n매도2,offerho2,offerho2,double,8;\n"
       "총매도잔량,totofferrem,totofferrem,long,8;\nend\nEND_DATA_MAP\nEND_FUNCTION_MAP\n\n")


class FakeWaker:
    def __init__(self) -> None:
        self._e = threading.Event()

    def set(self) -> None:
        self._e.set()

    def wait(self, timeout_ms: int) -> None:
        self._e.wait(timeout_ms / 1000)
        self._e.clear()


class FakeSession:
    sink: Any = None

    def __init__(self, fac: FakeFactory) -> None:
        self.fac = fac
        self.connected = False

    def ConnectServer(self, host: str, port: int) -> bool:  # noqa: N802
        self.fac.calls.append(("connect", host, port))
        self.connected = not self.fac.connect_fail
        return self.connected

    def Login(self, uid: str, pw: str, cert: str, stype: int, dlg: bool) -> bool:  # noqa: N802
        self.fac.calls.append(("login", uid, stype))  # 비번은 기록 안 함
        code, msg = self.fac.login_result
        self.sink("login", code, msg)  # xing은 이벤트로 결과를 준다(같은 스레드에서 흉내)
        return True

    def GetLastError(self) -> int:  # noqa: N802
        return -1

    def GetErrorMessage(self, code: int) -> str:  # noqa: N802
        return f"err{code}"

    def GetAccountListCount(self) -> int:  # noqa: N802
        return len(self.fac.accounts)

    def GetAccountList(self, i: int) -> str:  # noqa: N802
        return self.fac.accounts[i]


class FakeQuery:
    sink: Any = None
    ResFileName = ""
    IsNext = False

    def __init__(self, fac: FakeFactory) -> None:
        self.fac = fac
        self.fields: dict[tuple[str, str, int], str] = {}
        self.counts: dict[str, int] = {}
        self.out: dict[str, Any] = {}

    def SetBlockCount(self, block: str, n: int) -> None:  # noqa: N802
        self.counts[block] = n

    def SetFieldData(self, block: str, fld: str, i: int, v: str) -> None:  # noqa: N802
        self.fields[(block, fld, i)] = v

    def Request(self, nxt: bool) -> int:  # noqa: N802
        self.fac.requests.append((self.ResFileName, dict(self.fields), nxt))
        tr = Path(self.ResFileName).stem
        if tr in self.fac.request_fail:
            return -21
        behaviour = self.fac.responses.get(tr)
        if behaviour is None:
            return 1  # 응답 없음(시간 초과 시험)
        code, msg, out = behaviour
        self.out = out
        # xing 순서: OnReceiveMessage → (성공이면) OnReceiveData
        self.sink("message", False, code, msg)
        if is_ok_code(code):
            self.sink("data", tr)
        return 1

    def GetErrorMessage(self, rc: int) -> str:  # noqa: N802
        return f"reqerr{rc}"

    def GetBlockCount(self, block: str) -> int:  # noqa: N802
        rows = self.out.get(block, [])
        return len(rows) if isinstance(rows, list) else 1

    def GetFieldData(self, block: str, fld: str, i: int) -> str:  # noqa: N802
        rows = self.out.get(block, {})
        row = rows[i] if isinstance(rows, list) else rows
        return str(row.get(fld, ""))

    def GetTRCountPerSec(self, tr: str) -> int:  # noqa: N802
        return 10

    def GetTRCountBaseSec(self, tr: str) -> int:  # noqa: N802
        return 1

    def GetTRCountLimit(self, tr: str) -> int:  # noqa: N802
        return 200

    def GetTRCountRequest(self, tr: str) -> int:  # noqa: N802
        return 3


class FakeReal:
    sink: Any = None
    ResFileName = ""

    def __init__(self, fac: FakeFactory) -> None:
        self.fac = fac
        self.keys: list[tuple[str, str, str]] = []
        self.advised = 0
        self.unadvised: list[str] = []
        self.fields: dict[str, str] = {}

    def SetFieldData(self, block: str, fld: str, v: str) -> None:  # noqa: N802
        self.keys.append((block, fld, v))

    def AdviseRealData(self) -> None:  # noqa: N802
        self.advised += 1

    def UnadviseRealData(self) -> None:  # noqa: N802
        self.advised = 0

    def UnadviseRealDataWithKey(self, key: str) -> None:  # noqa: N802
        self.unadvised.append(key)

    def GetFieldData(self, block: str, fld: str) -> str:  # noqa: N802
        return self.fields.get(fld, "")


class FakeFactory:
    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self.requests: list[tuple[str, dict[tuple[str, str, int], str], bool]] = []
        self.connect_fail = False
        self.login_result = ("0000", "로그인 성공")
        self.accounts = ["20142871002", "55501234567"]
        self.responses: dict[str, tuple[str, str, dict[str, Any]]] = {}
        self.request_fail: set[str] = set()
        self.reals: dict[str, FakeReal] = {}
        self.queries: list[FakeQuery] = []
        self.thread_ids: list[int] = []

    def init_thread(self) -> None:
        self.thread_ids.append(threading.get_ident())

    def uninit_thread(self) -> None:
        pass

    def make_waker(self) -> FakeWaker:
        return FakeWaker()

    def pump(self) -> None:
        pass

    def create_session(self) -> FakeSession:
        self.session = FakeSession(self)
        return self.session

    def create_query(self) -> FakeQuery:
        q = FakeQuery(self)
        self.queries.append(q)
        return q

    def create_real(self) -> FakeReal:
        r = FakeReal(self)
        self._last_real = r
        return r


@pytest.fixture
def res_dir(tmp_path: Path) -> Path:
    for name, text in (("t1102", T1102), ("t0441", T0441), ("CFOAT00100", CFOAT), ("H1_", H1),
                       ("JH0", JH0)):
        (tmp_path / f"{name}.res").write_bytes(text.encode("cp949"))
    return tmp_path


async def _session(res_dir: Path, fac: FakeFactory | None = None,
                   clock: Any = None) -> tuple[XingSession, FakeFactory]:
    fac = fac or FakeFactory()
    s = XingSession(fac, res_dir, clock=clock) if clock else XingSession(fac, res_dir)
    await s.start()
    return s, fac


async def test_login_runs_on_com_thread_and_returns_accounts(res_dir: Path) -> None:
    s, fac = await _session(res_dir)
    try:
        accts = await s.login("hts.example", 20001, "user", "pw", "certpw")
        assert accts == fac.accounts and s.logged_in
        assert fac.thread_ids and fac.thread_ids[0] != threading.get_ident()  # COM은 다른 스레드
        assert ("connect", "hts.example", 20001) in fac.calls
        assert ("login", "user", 0) in fac.calls
        # 로그인 거부·접속 실패는 XingError
        fac.login_result = ("2005", "비밀번호 오류")
        with pytest.raises(XingError, match="2005"):
            await s.login("h", 1, "u", "p", "c")
        fac.connect_fail = True
        with pytest.raises(XingError, match="접속 실패"):
            await s.login("h", 1, "u", "p", "c")
    finally:
        s.close()


async def test_query_fills_fields_and_reads_blocks_like_rest(res_dir: Path) -> None:
    s, fac = await _session(res_dir)
    try:
        fac.responses["t1102"] = ("00000", "정상",
                                  {"t1102OutBlock": {"hname": "삼성", "price": "70100"}})
        r = await s.query("t1102", {"t1102InBlock": {"shcode": "005930"}})
        assert isinstance(r, QueryResult) and r.rsp_cd == "00000"
        assert r.as_body() == {"t1102OutBlock": {"hname": "삼성", "price": "70100"},
                               "rsp_cd": "00000", "rsp_msg": "정상"}
        res_file, fields, nxt = fac.requests[0]
        assert res_file.endswith("t1102.res")
        assert fields == {("t1102InBlock", "shcode", 0): "005930"}
        assert nxt is False
        # occurs 블록은 list, 행 수는 GetBlockCount
        fac.responses["t0441"] = ("00000", "", {"t0441OutBlock1": [
            {"expcode": "A1167000", "jqty": "3"}, {"expcode": "A5067000", "jqty": "1"}]})
        r2 = await s.query("t0441", {"t0441InBlock": {"accno": "2014", "passwd": "x"}})
        assert r2.blocks["t0441OutBlock1"][1] == {"expcode": "A5067000", "jqty": "1"}
        # 거부: OnReceiveMessage만 오고 데이터 없음 → 본문에 코드·문구만
        fac.responses["t1102"] = ("01427", "가격범위", {})
        r3 = await s.query("t1102", {"t1102InBlock": {"shcode": "005930"}})
        assert r3.rsp_cd == "01427" and r3.blocks == {}
        # Request() 자체 실패
        fac.request_fail.add("t1102")
        with pytest.raises(XingError, match="요청 실패"):
            await s.query("t1102", {"t1102InBlock": {"shcode": "005930"}})
        # Res 없음
        with pytest.raises(XingError, match="Res 파일 없음"):
            await s.query("t9999", {})
    finally:
        s.close()


async def test_order_lane_is_separate_and_timeout_is_result_unknown(res_dir: Path) -> None:
    fake_now = [100.0]
    s, fac = await _session(res_dir, clock=lambda: fake_now[0])
    try:
        # 조회 차선은 응답이 안 오는 상태(t1102 응답 미정의) — 주문 차선은 따로 돌아야 한다
        pending = asyncio.ensure_future(
            s.query("t1102", {"t1102InBlock": {"shcode": "005930"}}, timeout_s=5.0))
        await asyncio.sleep(0.05)
        fac.responses["CFOAT00100"] = ("00039", "매도 주문이 완료되었습니다.",
                                      {"CFOAT00100OutBlock2": {"OrdNo": "605"}})
        r = await asyncio.wait_for(
            s.query("CFOAT00100",
                    {"CFOAT00100InBlock1": {"AcntNo": "2014", "FnoIsuNo": "A1167000"}},
                    lane=LANE_ORDER), 1.0)
        assert r.rsp_cd == "00039" and r.blocks["CFOAT00100OutBlock2"]["OrdNo"] == "605"
        assert len(fac.queries) == 2  # 차선마다 XAQuery 하나
        # 조회는 아직 대기 중 → 시계를 넘기면 시간 초과(XingTimeout)
        assert not pending.done()
        fake_now[0] = 106.0
        with pytest.raises(XingTimeout):
            await asyncio.wait_for(pending, 1.0)
        # 같은 차선의 다음 요청은 정상
        fac.responses["t1102"] = ("00000", "", {"t1102OutBlock": {"hname": "h", "price": "1"}})
        assert (await s.query("t1102", {"t1102InBlock": {"shcode": "1"}})).rsp_cd == "00000"
        assert await s.limits("t1102") == (10, 1, 200, 3)
        assert LANE_QUERY in s._queries
    finally:
        s.close()


async def test_query_object_reused_per_lane_replaced_after_timeout(res_dir: Path) -> None:
    # 검토 2026-11-03 §5A: 차선당 XAQuery 하나를 재사용(요청마다 sink만 교체). 응답 없이 정리된
    # 요청의 객체만 버리고 새로 만든다 — 그 객체의 늦은 응답은 옛 순번이라 무시(★7 (b) 유지)
    fake_now = [100.0]
    s, fac = await _session(res_dir, clock=lambda: fake_now[0])
    try:
        fac.responses["t1102"] = ("00000", "", {"t1102OutBlock": {"hname": "h", "price": "1"}})
        for _ in range(3):
            assert (await s.query("t1102", {"t1102InBlock": {"shcode": "1"}})).rsp_cd == "00000"
        assert len(fac.queries) == 1  # 세 번 요청, 객체 하나
        del fac.responses["t1102"]  # 응답 없음 → 시간 초과
        pending = asyncio.ensure_future(
            s.query("t1102", {"t1102InBlock": {"shcode": "2"}}, timeout_s=5.0))
        await asyncio.sleep(0.05)
        fake_now[0] = 106.0
        with pytest.raises(XingTimeout):
            await asyncio.wait_for(pending, 1.0)
        assert LANE_QUERY in s._stale and LANE_QUERY not in s._queries
        fac.responses["t1102"] = ("00000", "", {"t1102OutBlock": {"hname": "h", "price": "2"}})
        r = await s.query("t1102", {"t1102InBlock": {"shcode": "3"}})
        assert r.rsp_cd == "00000" and len(fac.queries) == 2  # 늦은 응답 위험 객체는 버리고 새로
        assert LANE_QUERY not in s._stale
        stale = fac.queries[0]
        stale.sink("message", False, "00000", "늦은 응답")  # 옛 객체의 늦은 이벤트 — 무시
        stale.sink("data", "t1102")
        await asyncio.sleep(0.05)
        assert (await s.query("t1102", {"t1102InBlock": {"shcode": "4"}})).rsp_cd == "00000"
        assert len(fac.queries) == 2  # 다시 재사용
    finally:
        s.close()


async def test_realtime_advise_and_event_to_asyncio(res_dir: Path) -> None:
    s, fac = await _session(res_dir)
    got: list[tuple[str, str, dict[str, str]]] = []
    s.on_real.append(lambda tr, key, f: got.append((tr, key, f)))
    states: list[tuple[str, str, str]] = []
    s.on_session.append(lambda k, c, m: states.append((k, c, m)))
    try:
        await s.advise("H1_", "005930")
        await s.advise("H1_", "000660")
        await s.advise("H1_", "005930")  # 중복은 한 번만
        await s.advise("H1_", "U005930   ")  # Res 길이(6)보다 길면 잘라서 넣는다(CUR 8자리 키 대비)
        r = fac._last_real
        assert r.keys == [("H1_InBlock", "shcode", "005930"), ("H1_InBlock", "shcode", "000660"),
                          ("H1_InBlock", "shcode", "U00593")]
        assert r.advised == 3 and r.ResFileName.endswith("H1_.res")
        # COM 스레드에서 이벤트 → asyncio 콜백(필드 dict)
        r.fields = {"shcode": "005930", "bidho1": "70000"}
        s._call(lambda: r.sink("real", "H1_"))
        for _ in range(50):
            if got:
                break
            await asyncio.sleep(0.01)
        assert got == [("H1_", "", {"shcode": "005930", "bidho1": "70000"})]
        # 세션 끊김 이벤트
        s._call(lambda: fac.session.sink("disconnect"))
        for _ in range(50):
            if states:
                break
            await asyncio.sleep(0.01)
        assert states == [("disconnect", "", "")] and not s.logged_in
        await s.unadvise_all()
        assert r.advised == 0
    finally:
        s.close()


def _uh1_levels(n: int, **override: str) -> dict[str, str]:
    """UH1 칸 n단계 — 1단계는 KRX 매수·NXT 매도만, 2단계부터 넷 다 있음."""
    data = {"ex_shcode": "U005930   ", "shcode": "005930", "hotime": "100000", "volume": "123"}
    for i in range(1, n + 1):
        data.update({f"offerho{i}": str(70_200 + 100 * (i - 1)),
                     f"bidho{i}": str(70_100 - 100 * (i - 1)),
                     f"krx_offerrem{i}": "0" if i == 1 else "80", f"nxt_offerrem{i}": "30",
                     f"unt_offerrem{i}": "30" if i == 1 else "110",
                     f"krx_bidrem{i}": "50", f"nxt_bidrem{i}": "0" if i == 1 else "40",
                     f"unt_bidrem{i}": "50" if i == 1 else "90"})
    data.update(override)
    return data


def test_read_unified_quote_reads_five_levels_then_stops_when_both_exchanges_found() -> None:
    # DESIGN-ls-xing §9: UH1은 단계별 8칸을 **5단계까지 늘** 읽고(사용자 2026-11-12 "5호가로 —
    # 주식만", 호가창용), 그 뒤로는 KRX·NXT 매도·매수 1호가가 다 나올 때까지만(최대 10단계, COM
    # 호출 절감). 빈 단계(가격 0)면 끝. Res에 없는 칸은 안 읽는다.
    data = _uh1_levels(8)
    calls: list[str] = []

    def get(f: str) -> str:
        calls.append(f)
        return data[f]

    got = read_unified_quote(get, data.keys())
    assert got["offerho5"] == "70600" and "offerho6" not in got and "volume" not in got
    assert len(calls) == 3 + 8 * 5                      # 머리 셋 + 다섯 단계 = 43칸
    # 5단계 안에 KRX 매수 1호가가 없으면(6단계부터) 나올 때까지 더 읽는다
    calls.clear()
    late = _uh1_levels(8, **{f"krx_bidrem{i}": "0" for i in range(1, 6)})
    got1 = read_unified_quote(lambda f: late[f], late.keys())
    assert got1["krx_bidrem6"] == "50" and "offerho7" not in got1
    # 옛 규칙(min_levels=1, 10-27)은 넷 다 나온 2단계에서 끝
    got_old = read_unified_quote(lambda f: data[f], data.keys(), min_levels=1)
    assert "offerho2" in got_old and "offerho3" not in got_old
    # 빈 단계(가격 둘 다 0)면 거기서 끝 — 마감 뒤 KRX처럼 한쪽이 끝까지 없어도 멈춘다
    empty = _uh1_levels(8, offerho3="0", bidho3="0")
    got2 = read_unified_quote(lambda f: empty[f], empty.keys())
    assert "offerho4" not in got2 and got2["offerho3"] == "0"
    # 단계가 3개뿐(Res가 짧음)이면 3단계에서 끝
    three = _uh1_levels(3)
    got3 = read_unified_quote(lambda f: three[f], three.keys())
    assert got3["offerho3"] == "70400" and "offerho4" not in got3
    # Res에 없는 칸(모의 등)은 건너뛴다
    few = {k: v for k, v in data.items() if not k.startswith(("krx_", "nxt_"))}
    got4 = read_unified_quote(lambda f: few[f], few.keys(), levels=2)
    assert "krx_offerrem1" not in got4 and got4["unt_offerrem2"] == "110"


async def test_unadvise_one_key_and_jh0_reads_only_first_level(res_dir: Path) -> None:
    # DESIGN-ls-xing §9(2026-10-23): 구독 계획이 바뀌면 키 하나만 해제(UnadviseRealDataWithKey),
    # 안 등록한 키는 무시. JH0는 68칸 중 1호가 여섯 칸만 GetFieldData(COM 호출 절감).
    s, fac = await _session(res_dir)
    got: list[dict[str, str]] = []
    s.on_real.append(lambda tr, key, f: got.append(f))
    try:
        await s.advise("JH0", "A116B000")
        await s.advise("JH0", "A116C000")
        r = fac._last_real
        await s.unadvise("JH0", "A116C000")
        await s.unadvise("JH0", "A999X000")  # 등록 안 한 키 — 아무것도 안 함
        assert r.unadvised == ["A116C000"] and r.advised == 2
        await s.advise("JH0", "A116C000")  # 해제한 키는 다시 등록된다
        assert r.advised == 3
        r.fields = {"futcode": "A116B000", "hotime": "090000", "offerho1": "301000",
                    "bidho1": "300500", "offerrem1": "3", "bidrem1": "5",
                    "offerho2": "301500", "totofferrem": "999"}
        s._call(lambda: r.sink("real", "JH0"))
        for _ in range(50):
            if got:
                break
            await asyncio.sleep(0.01)
        assert got == [{"futcode": "A116B000", "hotime": "090000", "offerho1": "301000",
                        "bidho1": "300500", "offerrem1": "3", "bidrem1": "5"}]
        # 주식 호가 H1_도 같은 제한(사용자 2026-10-23 "3" — 우선호가 대신 H1_/NH1, 1호가 칸만)
        assert "H1_" in REAL_FIELD_LIMIT and "NH1" in REAL_FIELD_LIMIT
        assert {"shcode", "ex_shcode", "hotime", "offerho1", "bidho1"} <= REAL_FIELD_LIMIT["NH1"]
        assert "offerho2" not in REAL_FIELD_LIMIT["H1_"]
    finally:
        s.close()


async def test_disconnect_clears_realtime_keys_so_relogin_readvises(res_dir: Path) -> None:
    # 검토 2026-10-13 ★5: 끊김(disconnect/logout) 뒤 재로그인하면 _advise_all이 같은 키를 다시
    # advise하는데,
    # 등록 키가 남아 있어 전부 "이미 등록"으로 건너뛰었다 — 서버 등록은 세션과 함께 죽었으므로
    # 재등록이
    # 안 나가 시세·계좌 통보가 끊긴 채였다. 끊김 이벤트에서 키를 비워 다시 AdviseRealData가 나간다.
    s, fac = await _session(res_dir)
    try:
        await s.advise("H1_", "005930")
        await s.advise("H1_", "000660")
        r = fac._last_real
        assert r.advised == 2
        await s.advise("H1_", "005930")              # 같은 세션 — 중복은 안 보냄
        assert r.advised == 2
        s._call(lambda: s._on_session_event("disconnect"))
        for _ in range(50):
            if not s.logged_in:
                break
            await asyncio.sleep(0.01)
        assert not s.logged_in
        await s.advise("H1_", "005930")              # 재로그인 뒤 재등록 — 실제로 나간다
        await s.advise("H1_", "000660")
        assert r.advised == 4 and r.ResFileName.endswith("H1_.res")
    finally:
        s.close()


def test_slow_iteration_text_lists_top_kinds() -> None:
    # COM 스레드 한 바퀴 진단 글(사용자 2026-10-23 "스레드가 왜 멈춘 거지") — 종류별 많은 순
    text = slow_iteration_text(10.2, 9.9, {"JH0": 480, "US3": 700, "order응답": 6}, 0.3, 4, 2, 57)
    assert text == ("xing COM 스레드 한 바퀴 10.20s — 펌프 9.90s 이벤트 1186건"
                    "(US3 700, JH0 480, order응답 6) 명령 0.30s 4개, 남은 명령 2개, 인계 대기 57건")
    assert "이벤트 0건(없음)" in slow_iteration_text(1.5, 1.5, {}, 0.0, 0, 0)
    assert slow_iteration_text(1.5, 1.5, {}, 0.0, 0, 0).endswith("인계 대기 0건")


def test_iter_probe_splits_handler_time_and_longest_gap() -> None:
    # 사용자 2026-12-04 "COM 스레드 멈춤 원인을 찾으려면?": 펌프 시간을 처리 함수 안/밖으로 가른다
    now = [0.0]
    p = IterProbe(clock=lambda: now[0])
    p.start()
    now[0] = 0.01
    t = p.enter("JH0")                 # 빈 구간 0.01
    now[0] = 0.03
    p.leave("JH0", t)                  # 처리 0.02
    now[0] = 1.23
    t = p.enter("order응답")           # 빈 구간 1.20 — 가장 긴 것
    now[0] = 1.24
    t2 = p.enter("UH1")                # 처리 중에 겹쳐 들어온 이벤트는 바깥 것에 포함
    now[0] = 1.27
    p.leave("UH1", t2)
    now[0] = 1.28
    p.leave("order응답", t)            # 처리 0.05 — 가장 긴 1건
    now[0] = 1.30
    p.end()
    assert p.handler_s == pytest.approx(0.07)
    assert (p.max_kind, p.max_s) == ("order응답", pytest.approx(0.05))
    assert (p.gap_before, p.gap_s) == ("order응답", pytest.approx(1.20))
    assert p.text(0.03) == (" | 처리 함수 0.07s(최장 order응답 0.05s) "
                            "빈 구간 최장 1.20s(order응답 앞) 스레드 CPU 0.03s")
    p.start()                          # 다음 바퀴 — 이벤트 없이 펌프만 오래
    now[0] = 2.50
    p.end()
    assert p.text() == " | 처리 함수 0.00s 빈 구간 최장 1.20s(펌프 끝 앞)"


def test_iteration_needs_log_on_time_or_events_or_backlog() -> None:
    # 시세 큐 카운트 진단(사용자 2026-10-27): 시간·바퀴당 이벤트·인계 대기 중 하나라도 문턱 이상
    assert not iteration_needs_log(0.3, 50, 10)
    assert iteration_needs_log(1.0, 0, 0)                 # 느린 바퀴
    assert iteration_needs_log(0.1, ITER_EVENTS_N, 0)     # 바퀴당 이벤트(윈도 큐 밀림)
    assert iteration_needs_log(0.1, 0, BACKLOG_N)         # 인계 대기(루프 밀림)
    assert iteration_needs_log(0.1, 5, 5, events_n=5)     # 문턱은 조정 가능(환경변수)
    assert not iteration_needs_log(0.1, 150, 0, events_n=1000)


def test_note_iteration_logs_backlog_and_event_count(
    res_dir: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    s = XingSession(FakeFactory(), res_dir)
    with caplog.at_level("WARNING", logger="kp_arb.xing"):
        s._iter_counts.update({"US3": s._iter_events_n})      # 빠른 바퀴인데 이벤트가 문턱만큼
        s._note_iteration(0.0, 0.1, 0.2, 0)
        assert len(caplog.records) == 1 and "인계 대기 0건" in caplog.records[0].message
        s._iter_counts.clear()
        s._real_sent, s._real_done = 1000, 1000 - s._backlog_n  # 루프가 못 따라옴
        s._note_iteration(10.0, 10.1, 10.2, 0)
        assert len(caplog.records) == 2
        assert f"인계 대기 {s._backlog_n}건" in caplog.records[1].message
        s._real_done = 1000
        s._note_iteration(20.0, 20.1, 20.2, 0)                # 다 따라잡음 — 조용
        assert len(caplog.records) == 2


def test_backlog_env_override(res_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KP_XING_ITER_EVENTS_N", "7")
    monkeypatch.setenv("KP_XING_BACKLOG_N", "abc")           # 못 읽으면 기본값
    s = XingSession(FakeFactory(), res_dir)
    assert s._iter_events_n == 7 and s._backlog_n == BACKLOG_N


def test_note_iteration_warns_only_when_slow_and_rate_limited(
    res_dir: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    s = XingSession(FakeFactory(), res_dir)
    with caplog.at_level("WARNING", logger="kp_arb.xing"):
        s._iter_counts.update({"JH0": 3})
        s._note_iteration(0.0, 0.2, 0.3, 1)        # 0.3s — 정상
        assert not caplog.records
        s._note_iteration(0.0, 1.4, 1.6, 2)        # 1.6s — 경고
        assert len(caplog.records) == 1 and "한 바퀴 1.60s" in caplog.records[0].message
        msg = caplog.records[0].message
        assert "JH0 3" in msg and "명령 0.20s 2개" in msg
        assert "처리 함수 0.00s" in msg and "빈 구간 최장" in msg   # 나눠 잰 값이 같은 줄에
        s._note_iteration(2.0, 3.5, 4.0, 0)        # 느리지만 5초 안 — 경고 생략
        assert len(caplog.records) == 1
        s._note_iteration(7.0, 8.5, 9.0, 0)        # 5초 지남 — 다시 경고
        assert len(caplog.records) == 2


async def test_order_lane_rotates_objects_so_trailing_event_after_reject_is_ignored(
    res_dir: Path,
) -> None:
    # 운영 2026-12-04 10:59:06: 취소가 거부된 뒤 LS가 한 번 더 보내는 빈 data 이벤트가, 같은 객체로
    # 이미 나간 신규 주문의 응답으로 읽혀 "접수 · 주문번호 빈 값"이 됐고 진짜 응답(#12065)은 늦은
    # 응답으로 버려졌다. 주문 차선은 요청마다 다음 객체를 쓰므로 뒤따라온 이벤트는 앞 객체로 간다
    s, fac = await _session(res_dir)
    body = {"CFOAT00100InBlock1": {"AcntNo": "2014", "FnoIsuNo": "A506C000"}}
    try:
        fac.responses["CFOAT00100"] = ("03416", "정정취소가능수량이 없습니다.", {})
        rejected = await s.query("CFOAT00100", body, lane=LANE_ORDER)
        assert rejected.rsp_cd == "03416"
        first = fac.queries[0]
        # 다음 주문은 응답이 아직 안 온 상태로 나가 있다
        del fac.responses["CFOAT00100"]
        pending = asyncio.ensure_future(s.query("CFOAT00100", body, lane=LANE_ORDER))
        await asyncio.sleep(0.05)
        assert len(fac.queries) == 2 and fac.queries[1] is not first  # 다른 객체로 나감
        second = fac.queries[1]
        # 거부된 앞 요청의 뒤따라오는 빈 이벤트 — 앞 객체로 온다 → 무시, 뒤 주문은 계속 대기
        s._call(lambda: first.sink("data", ""))
        await asyncio.sleep(0.05)
        assert not pending.done()

        # 뒤 주문의 진짜 응답
        def _real() -> None:
            second.out = {"CFOAT00100OutBlock2": {"OrdNo": "12065"}}
            second.sink("message", False, "00040", "매수 주문이 완료되었습니다.")
            second.sink("data", "CFOAT00100")

        s._call(_real)
        r = await asyncio.wait_for(pending, 1.0)
        assert r.rsp_cd == "00040" and r.blocks["CFOAT00100OutBlock2"]["OrdNo"] == "12065"
    finally:
        s.close()


async def test_order_ring_wraps_and_replaces_only_timed_out_slot(res_dir: Path) -> None:
    # 한 바퀴 돌면 처음 객체를 다시 쓴다(새로 만들지 않음). 시간 초과로 끝난 요청의 자리만 새 객체
    fake_now = [100.0]
    fac = FakeFactory()
    s = XingSession(fac, res_dir, clock=lambda: fake_now[0], order_ring=3)
    await s.start()
    body = {"CFOAT00100InBlock1": {"AcntNo": "2014", "FnoIsuNo": "A506C000"}}
    try:
        fac.responses["CFOAT00100"] = ("00040", "", {"CFOAT00100OutBlock2": {"OrdNo": "1"}})
        for _ in range(7):
            assert (await s.query("CFOAT00100", body, lane=LANE_ORDER)).rsp_cd == "00040"
        assert len(fac.queries) == 3  # 일곱 번 보냈어도 객체는 셋
        ring = list(s._order_ring)
        # 여덟 번째(자리 1)는 응답 없음 → 시간 초과 → 그 자리만 비운다
        del fac.responses["CFOAT00100"]
        pending = asyncio.ensure_future(
            s.query("CFOAT00100", body, lane=LANE_ORDER, timeout_s=5.0))
        await asyncio.sleep(0.05)
        fake_now[0] = 106.0
        with pytest.raises(XingTimeout):
            await asyncio.wait_for(pending, 1.0)
        assert s._order_ring[1] is None
        assert s._order_ring[0] is ring[0] and s._order_ring[2] is ring[2]
        # 다시 그 자리에 올 때 새로 만든다
        fac.responses["CFOAT00100"] = ("00040", "", {"CFOAT00100OutBlock2": {"OrdNo": "2"}})
        for _ in range(3):
            assert (await s.query("CFOAT00100", body, lane=LANE_ORDER)).rsp_cd == "00040"
        assert len(fac.queries) == 4 and s._order_ring[1] is fac.queries[3]
    finally:
        s.close()
