"""HL 블록 우선순위 수수료 분포 — 순수 로직(kp_arb/hl_block_fees.py)."""
from __future__ import annotations

from typing import Any

from kp_arb.hl_block_fees import (
    asset_id,
    bp_of,
    fee_bucket,
    find_block_at,
    format_block_line,
    format_fill,
    format_summary,
    format_users,
    merge_summaries,
    merge_users,
    priority_of,
    summarize_block,
    summarize_fills,
    tif_of,
    top_paid_assets,
)


def test_bp_conversion_and_buckets() -> None:
    # 공식 문서: p ÷ 10,000 = bp(p 80,000 = 8bp). 11-04 실측 최대 115,600 = 11.56bp
    assert bp_of(80_000) == 8.0 and bp_of(115_600) == 11.56
    assert fee_bucket(None) == "없음(na)"
    assert fee_bucket(0) == "p=0"
    assert fee_bucket(7) == "p 1~99(≈0, 줄서기)"
    assert fee_bucket(9_999) == "<1bp"
    assert fee_bucket(10_000) == "1~8bp" and fee_bucket(79_999) == "1~8bp"
    assert fee_bucket(80_000) == "≥8bp"


def test_priority_and_tif_parsing() -> None:
    assert priority_of({"grouping": {"p": 80000}}) == 80000
    assert priority_of({"grouping": "na"}) is None
    assert priority_of({}) is None
    assert tif_of({"t": {"limit": {"tif": "Ioc"}}}) == "Ioc"
    assert tif_of({"t": {"trigger": {"isMarket": True}}}) == "trigger"


def _tx(user: str, kind: str, orders: list[dict[str, object]] | None = None,
        grouping: object = "na") -> dict[str, object]:
    action: dict[str, object] = {"type": kind}
    if kind == "order":
        action["orders"] = orders or []
        action["grouping"] = grouping
    return {"user": user, "action": action}


def test_summarize_block_counts_by_tif_and_finds_mine() -> None:
    me = "0xABCDEF"
    block = {"blockTime": 1_793_746_801_216, "txs": [
        _tx("0x1", "cancel"),
        _tx("0x2", "order", [{"t": {"limit": {"tif": "Alo"}}}], {"p": 7}),
        _tx("0x3", "order", [{"t": {"limit": {"tif": "Ioc"}}}, {"t": {"limit": {"tif": "Ioc"}}}],
            {"p": 80000}),
        _tx(me.lower(), "order", [{"t": {"limit": {"tif": "Gtc"}}}]),
        _tx("0x4", "cancelByCloid"),
        _tx("0x5", "order", [{"t": {"limit": {"tif": "Ioc"}}}]),
    ]}
    s = summarize_block(1208130639, block, me)
    assert (s.n_tx, s.n_orders, s.n_cancels) == (6, 4, 2)
    assert s.by_tif["Ioc"] == {"≥8bp": 2, "없음(na)": 1}
    assert s.by_tif["Alo"] == {"p 1~99(≈0, 줄서기)": 1}
    assert s.by_tif["Gtc"] == {"없음(na)": 1}
    assert s.max_p == {"Alo": 7, "Ioc": 80000}
    assert [i for i, _a, _h in s.mine] == [3]
    line = format_block_line(s)
    assert "블록 1208130639" in line and "내 tx 위치 [3]" in line
    assert "주문     4(수수료 있음     3)" in line
    by_tif, max_p = merge_summaries([s, s])
    assert by_tif["Ioc"]["≥8bp"] == 4 and max_p["Ioc"] == 80000
    lines = format_summary(by_tif, max_p)
    assert lines[0].startswith("Ioc") and "≥8bp 4(66%)" in lines[0] and "최대 8.00bp" in lines[0]


def test_find_block_at_brackets_then_bisects() -> None:
    # 블록 시각 = 높이×70ms. 기준점이 멀리 떨어져 있어도 괄호를 넓힌 뒤 이진 탐색으로 맞춘다
    calls: list[int] = []

    def get_time(h: int) -> int:
        calls.append(h)
        return h * 70

    target = 1_000_000 * 70 + 5          # 1,000,000번 블록 직후 → 1,000,001이 첫 블록
    h = find_block_at(target, get_time, ref_height=900_000, ref_time_ms=900_000 * 70,
                      ms_per_block=60.0)  # 간격 추정이 틀려도(60 vs 70) 찾는다
    assert h == 1_000_001
    assert len(calls) < 60
    # 추정이 목표보다 뒤에 있는 경우(뒤로 괄호)
    calls.clear()
    h = find_block_at(target, get_time, ref_height=900_000, ref_time_ms=900_000 * 70,
                      ms_per_block=80.0)
    assert h == 1_000_001


def test_find_block_at_guess_beyond_chain_tip() -> None:
    # 첫 추정이 아직 없는 블록(체인 끝 너머)이어도 "목표보다 뒤"로 쳐서 아래로 좁혀 찾는다
    # (2026-11-23 운영: 최근 시각 조회가 "invalid block height"로 실패)
    tip = 1_000_500

    def get_time(h: int) -> int:
        return h * 70 if h <= tip else 2**62

    target = 1_000_000 * 70 + 5
    h = find_block_at(target, get_time, ref_height=900_000, ref_time_ms=900_000 * 70,
                      ms_per_block=60.0)  # 추정 1,016,667 = 끝(1,000,500) 너머
    assert h == 1_000_001


def test_run_survives_guess_beyond_tip(monkeypatch: Any) -> None:
    # run()이 탐색기의 "invalid block height"를 실패로 끝내지 않고 첫 블록을 찾는다(목 탐색기)
    import io
    from datetime import datetime

    from kp_arb import hl_block_fees_tool as tool

    tip = 1_000_050

    def fake_details(h: int) -> dict[str, Any]:
        if h > tip:
            raise tool.ExplorerError(f"탐색기 오류: invalid block height: {h}")
        return {"blockTime": base + h * 70, "txs": []}

    base = 1_790_000_000_000  # 2026년쯤(윈도우는 1970년 근처 시각을 못 다룬다)
    monkeypatch.setattr(tool, "block_details", fake_details)
    monkeypatch.setattr(tool, "asset_names", lambda: {})
    monkeypatch.setattr(tool, "_ref", [900_000, base + 900_000 * 70, 60.0])
    start = datetime.fromtimestamp((base + 1_000_000 * 70) / 1000)
    row = tool.run(start, 0.2, None, io.StringIO())
    assert row.error is None and row.blocks >= 1


def test_asset_filter_and_paid_asset_tally() -> None:
    # 자산 번호: 빌더 dex xyz(1번) 순번 22 = 110022(하이닉스 퍼프, 발주 패킷 실측), 본 dex는 순번
    assert asset_id(1, 22) == 110022 and asset_id(0, 211) == 211
    block = {"blockTime": 1, "txs": [
        _tx("0x1", "order", [{"a": 110034, "t": {"limit": {"tif": "Ioc"}}}], {"p": 115600}),
        _tx("0x2", "order", [{"a": 110034, "t": {"limit": {"tif": "Ioc"}}}], {"p": 100000}),
        _tx("0x3", "order", [{"a": 110022, "t": {"limit": {"tif": "Ioc"}}}], {"p": 82200}),
        _tx("0x4", "order", [{"a": 211, "t": {"limit": {"tif": "Ioc"}}}], {"p": 80000}),
        _tx("0x5", "order", [{"a": 110022, "t": {"limit": {"tif": "Alo"}}}], {"p": 7}),
        _tx("0x6", "cancel"),
    ]}
    # 필터 없음 — 전부
    s_all = summarize_block(1, block, None)
    assert s_all.n_orders == 5 and s_all.by_tif["Ioc"]["≥8bp"] == 4
    assert top_paid_assets([s_all], {110034: "xyz:SMSN", 110022: "xyz:SKHX"}) == [
        "110034(xyz:SMSN) 2건", "110022(xyz:SKHX) 1건", "211 1건"]
    # 우리 종목만 — 취소는 자산을 몰라 그대로 센다
    s_ours = summarize_block(1, block, None, assets={110034, 110022, 110045})
    assert s_ours.n_orders == 4 and s_ours.n_cancels == 1 and s_ours.n_tx == 6
    assert s_ours.by_tif["Ioc"]["≥8bp"] == 3 and s_ours.max_p["Ioc"] == 115600
    assert s_ours.by_tif["Alo"]["p 1~99(≈0, 줄서기)"] == 1
    # 하이닉스만
    s_one = summarize_block(1, block, None, assets={110022})
    assert s_one.by_tif["Ioc"] == {"≥8bp": 1} and s_one.max_p["Ioc"] == 82200


def test_user_behaviour_classification() -> None:
    # --who: 주소별로 묶어 메이커형(ALO 80%↑)·테이커형(IOC 80%↑)을 가른다. 신원은 모른다.
    alo = {"a": 110022, "t": {"limit": {"tif": "Alo"}}}
    ioc = {"a": 110022, "t": {"limit": {"tif": "Ioc"}}}
    gtc = {"a": 110022, "t": {"limit": {"tif": "Gtc"}}}
    block = {"blockTime": 1, "txs": [
        _tx("0xLP", "order", [alo], {"p": 5}), _tx("0xLP", "order", [alo], {"p": 5}),
        _tx("0xLP", "order", [alo, alo]), _tx("0xLP", "cancel"), _tx("0xLP", "cancel"),
        _tx("0xTAKER", "order", [ioc], {"p": 80000}), _tx("0xTAKER", "order", [ioc], {"p": 115600}),
        _tx("0xME", "order", [gtc]),
    ]}
    s = summarize_block(1, block, "0xME")
    users = merge_users([s, s])
    assert users["0xlp"].kind() == "메이커형(LP)" and users["0xlp"].n_orders == 8
    assert users["0xlp"].cancels == 4 and users["0xlp"].paid == 0   # p 5는 수수료로 안 침
    assert users["0xtaker"].kind() == "테이커형" and users["0xtaker"].paid == 4
    assert users["0xtaker"].max_p == 115600
    assert users["0xme"].kind() == "섞임"  # GTC만 — 메이커도 테이커도 아님
    lines = format_users(users, "0xME")
    assert lines[0].startswith("0xlp") and "메이커형(LP)" in lines[0] and "취소     4" in lines[0]
    assert any(line.endswith("← 나") for line in lines)
    assert "수수료 4건(최대 11.56bp)" in lines[1]
    # 종목 필터 땐 취소를 주소별로 안 센다(자산을 몰라서)
    s2 = summarize_block(1, block, None, assets={110022})
    assert s2.by_user["0xlp"].cancels == 0 and s2.n_cancels == 2


def test_summarize_fills_groups_pieces_by_tx_hash() -> None:
    # 체인 체결(userFillsByTime)은 조각마다 원인 주문의 tx 해시가 붙는다 — 해시별로 수량 가중
    # 평균가·조각 수·시각·수수료를 합친다(11-04 실측: 매도 100이 11조각 1083.727).
    fills = [
        {"hash": "0xaa", "oid": 1, "coin": "xyz:SKHX", "side": "A", "sz": "60", "px": "1084",
         "time": 1000, "crossed": True, "fee": "5", "feeToken": "USDC"},
        {"hash": "0xaa", "oid": 1, "coin": "xyz:SKHX", "side": "A", "sz": "40", "px": "1083",
         "time": 1000, "crossed": True, "fee": "3.4", "feeToken": "USDC"},
        {"hash": "0xbb", "oid": 2, "coin": "xyz:SKHX", "side": "B", "sz": "1", "px": "1082.6",
         "time": 2000, "crossed": False, "fee": "0.08", "feeToken": "USDC"},
        {"hash": "", "oid": 3, "sz": "1", "px": "1"},  # 해시 없는 조각은 뺀다
    ]
    out = summarize_fills(fills)
    assert set(out) == {"0xaa", "0xbb"}
    a = out["0xaa"]
    assert (a.qty, a.pieces, a.crossed, a.fee) == (100.0, 2, True, 8.4)
    assert round(a.avg_px, 3) == 1083.6
    line = format_fill(a)
    assert line.startswith("체결 매도 100 @평균 1,083.600 (2조각, ")
    assert "테이커) 수수료 8.4000 USDC #1" in line
    assert "메이커" in format_fill(out["0xbb"])


def test_weekdays_and_day_table_for_multi_day_fee_survey() -> None:
    # 사용자 2026-11-18 "block_fees.bat는 건건이 봐야 해서 여러 날 보기 힘들다 / 내 주문 빼고 특정
    # 시간대 수수료만": 날짜 범위 → 평일 목록, 하루 합계 → 표 한 줄(IOC만), 표에 합계·실패 줄
    from collections import Counter
    from datetime import date

    from kp_arb.hl_block_fees import DayRow, day_row, format_day_table, weekdays_between

    days = weekdays_between(date(2026, 11, 13), date(2026, 11, 17))  # 금~화: 토·일 제외
    assert [d.day for d in days] == [13, 16, 17]
    assert weekdays_between(date(2026, 11, 17), date(2026, 11, 16)) == []
    by_tif = {"Ioc": Counter({"없음(na)": 6, "<1bp": 2, "1~8bp": 2}), "Alo": Counter({"p=0": 9})}
    r1 = day_row("2026-11-13", 27, by_tif, {"Ioc": 82200, "Alo": 0})
    assert (r1.blocks, sum(r1.ioc.values()), r1.max_p) == (27, 10, 82200)
    r2 = day_row("2026-11-16", 30, {"Alo": Counter({"p=0": 1})}, {})   # IOC 없음
    r3 = DayRow("2026-11-17", 0, error="HTTPError: 429")
    lines = format_day_table([r1, r2, r3])
    assert lines[0].startswith("위치 = ")                     # 설명 줄 → 머리 → 구분선 → 날짜들
    assert lines[1].startswith("날짜       블록     IOC  없음   p≈0  <1bp 1~8bp  ≥8bp 최대bp |")
    assert "2026-11-13   27      10   60%    0%   20%   20%    0%   8.22" in lines[3]
    assert "2026-11-16   30       0     -     -     -     -     -      -" in lines[4]
    assert lines[5] == "2026-11-17 실패: HTTPError: 429"
    assert lines[-1].startswith("합계         57      10   60%    0%   20%   20%    0%   8.22 |")


def test_ioc_block_positions_by_fee_group() -> None:
    # 사용자 2026-11-18 "수수료 높은 주문이 먼저 체결됐다고 볼 수 있나 → 그 열 추가": IOC마다
    # 블록 안 상대 위치(0 맨 앞~1 맨 뒤)를 수수료 묶음(≥1bp / <1bp / 무료)별로 모아 평균
    # — 하루 줄·표 열
    from collections import Counter

    from kp_arb.hl_block_fees import (
        day_row,
        format_day_table,
        format_positions,
        ioc_positions,
        pos_group,
        summarize_block,
    )

    assert [pos_group(p) for p in (None, 0, 99, 100, 9_999, 10_000, 90_000)] == [
        "무료", "무료", "무료", "<1bp", "<1bp", "≥1bp", "≥1bp"]
    ioc = {"t": {"limit": {"tif": "Ioc"}}}
    block = {"blockTime": 1, "txs": [
        _tx("0x1", "order", [ioc], {"p": 20_000}),   # 위치 0/4 = 0.00 (≥1bp)
        _tx("0x2", "cancel"),
        _tx("0x3", "order", [ioc]),             # 위치 2/4 = 0.50 (무료)
        _tx("0x4", "order", [ioc], {"p": 500}),      # 위치 3/4 = 0.75 (<1bp)
        _tx("0x5", "order", [ioc]),             # 위치 4/4 = 1.00 (무료)
    ]}
    s = summarize_block(7, block)
    assert s.ioc_pos == {"≥1bp": [0.0], "무료": [0.5, 1.0], "<1bp": [0.75]}
    pos = ioc_positions([s, s])
    assert pos == {"≥1bp": (2, 0.0), "<1bp": (2, 0.75), "무료": (4, 0.75)}
    assert format_positions(pos) == (
        "IOC 블록 안 평균 위치(0%=맨 앞): ≥1bp 0%(2건) / <1bp 75%(2건) / 무료 75%(4건)")
    assert format_positions({}) == "IOC 블록 안 평균 위치(0%=맨 앞): IOC 없음"
    # 표: 날짜 줄·합계 줄의 위치 열(건수 가중 평균), 없는 묶음은 "-"
    r1 = day_row("2026-11-13", 1, {"Ioc": Counter({"없음(na)": 2})}, {},
                 {"≥1bp": (2, 0.0), "무료": (2, 0.5)})
    r2 = day_row("2026-11-16", 1, {"Ioc": Counter({"없음(na)": 6})}, {}, {"무료": (6, 0.9)})
    lines = format_day_table([r1, r2])
    assert lines[3].endswith("|       0%        -      50%")
    assert lines[4].endswith("|        -        -      90%")
    assert lines[-1].endswith("|       0%        -      80%")     # (2×0.5 + 6×0.9) / 8


def test_explorer_error_response_is_reported_not_keyerror(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    # 2026-11-18 실측: 탐색기 일일 한도("More than 100 archived blocks queried in one day")를
    # 넘으면 블록 대신 {"type": "error", "message": …}가 와서 KeyError 'blockTime'으로 보였다
    # → 사유 그대로 ExplorerError, 한도 문구 판정(순수)
    import pytest

    from kp_arb import hl_block_fees_tool as tool

    monkeypatch.setattr(tool, "rpc", lambda payload: {
        "type": "error", "message": "More than 100 archived blocks queried in one day"})
    with pytest.raises(tool.ExplorerError, match="archived blocks"):
        tool.block_details(1)
    assert tool.quota_exceeded("탐색기 오류: More than 100 archived blocks queried in one day")
    assert not tool.quota_exceeded("탐색기 오류: unknown block")
    assert tool.beyond_tip("탐색기 오류: invalid block height: 1231402135")
    assert not tool.beyond_tip("탐색기 오류: More than 100 archived blocks queried in one day")
    monkeypatch.setattr(tool, "rpc", lambda payload: {"blockDetails": {"blockTime": 5, "txs": []}})
    assert tool.block_details(1)["blockTime"] == 5


def test_competitors_ahead_of_my_order_in_block() -> None:
    # 개장매매 2번(사용자 2026-11-18 "개장매매 2번 진행해"): 내 주문 tx 앞에 선 같은 종목 주문 —
    # IOC/그 밖, 같은 방향 IOC, 그중 수수료 낸 것(bp×수량). 다른 종목·내 뒤의 주문은 안 센다
    from kp_arb.hl_block_fees import competitors_ahead, format_ahead, summarize_block

    me = "0xME"
    ioc = {"t": {"limit": {"tif": "Ioc"}}}
    alo = {"t": {"limit": {"tif": "Alo"}}}

    def order(a: int, buy: bool, sz: str, tif: dict[str, object]) -> dict[str, object]:
        return {"a": a, "b": buy, "s": sz, **tif}

    txs = [
        _tx("0x1", "order", [order(110022, False, "5", ioc)], {"p": 20_000}),   # 같은 방향 2bp
        _tx("0x2", "order", [order(110022, True, "3", ioc)]),                    # 반대 방향
        _tx("0x3", "order", [order(110034, False, "9", ioc)], {"p": 50_000}),   # 다른 종목
        _tx("0x4", "cancel"),
        _tx("0x5", "order", [order(110022, False, "7", alo)]),                   # ALO
        _tx("0x6", "order", [order(110022, False, "1", ioc)], {"p": 50}),       # p≈0(무료 취급)
        _tx(me, "order", [order(110022, False, "100", ioc)]),                    # 내 주문(위치 6)
        _tx("0x8", "order", [order(110022, False, "4", ioc)], {"p": 80_000}),   # 내 뒤
    ]
    ahead = competitors_ahead(txs, 6)
    assert [(c.index, c.tif, c.same_side, c.p) for c in ahead] == [
        (0, "Ioc", True, 20_000), (1, "Ioc", False, None), (4, "Alo", True, None),
        (5, "Ioc", True, 50)]
    assert format_ahead(ahead) == (
        "앞선 같은 종목 주문 4건(IOC 3, ALO/GTC 1) — 같은 방향 IOC 2건, 그중 수수료 낸 것 1건"
        " [2bp×5]")
    assert format_ahead([]) == "앞선 같은 종목 주문 없음(블록 안 그 종목 첫 주문)"
    assert competitors_ahead(txs, 3) == []                      # 내 tx가 주문이 아니면 빈 목록
    s = summarize_block(9, {"blockTime": 1, "txs": txs}, me)
    assert list(s.mine_ahead) == [6] and len(s.mine_ahead[6]) == 4


def test_send_book_ref_and_format() -> None:
    # 발주 때 bbo(§8): 가져갈 쪽 1호가(매수 → 매도호가, 매도 → 매수호가)와 평균 체결가 비교
    from kp_arb.hl_block_fees import SendBook, format_send_book

    sb = SendBook("0x01", "buy", bbo_bid=803.3, bbo_ask=803.5, bbo_ms=1_000_000,
                  name="sk_hynix", qty=30.0, logged_ms=1_000_050)
    lines = format_send_book(sb, 1_000_412, 803.917)
    # 호가 나이: 발주 때(로그 줄 시각 − bbo 시각)와 블록 기준 둘 다
    assert lines[0] == ("발주 때 bbo 803.3/803.5 — 호가 나이: 발주 때 50 ms(PC 시계 오차 포함) / "
                        "블록 기준 412 ms")
    assert "발주 때 매도 1호가 803.5 대비 +0.417 (+5.2bp" in lines[1]   # 매수: 평균 − 매도 1호가
    assert "낡음" not in lines[1] and len(lines) == 2
    # 블록보다 3초 넘게 앞선 호가는 낡음 표시(구독을 뗀 종목의 마지막 값 등)
    assert "낡음" in format_send_book(sb, 1_000_000 + 3_001, 803.917)[1]
    # 한 tx에 주문이 여럿이면 줄 머리에 종목·방향·수량
    assert format_send_book(sb, 1_000_412, None, label=True)[0].startswith(
        "[sk_hynix 매수 30] 발주 때 bbo")
    # 매도는 가져갈 쪽이 매수호가, 불리 = 매수 1호가 − 평균
    sell = SendBook("0x02", "sell", bbo_bid=803.2, bbo_ask=803.5, bbo_ms=1_000_000)
    lines = format_send_book(sell, 1_000_100, 802.8)
    assert "발주 때 매수 1호가 803.2 대비 +0.400" in lines[1]
    assert "발주 때 모름" in lines[0]                         # 로그 줄 시각을 모르면 모름
    # 체결이 없거나 가져갈 쪽 1호가를 모르면 호가 줄만
    assert len(format_send_book(sell, 1_000_100, None)) == 1
    assert len(format_send_book(SendBook("0x03", "buy", bbo_bid=1.0), 5, 2.0)) == 1


def test_run_prints_send_book_under_my_order(monkeypatch: Any, tmp_path: Any) -> None:
    # 도구(run)가 hl_order 로그의 발주호가 줄을 cloid로 내 주문에 이어 찍는다(목 탐색기·목 체결)
    import io
    from datetime import datetime

    from kp_arb import hl_block_fees_tool as tool
    from kp_arb.hl_block_fees import FillSummary

    base = 1_790_000_000_000
    me = "0xme"
    h0 = 1_000_000

    def fake_details(h: int) -> dict[str, Any]:
        txs: list[dict[str, Any]] = []
        if h == h0 + 1:
            txs = [{"user": me, "hash": "0xhash", "action": {
                "type": "order", "grouping": "na", "orders": [
                    {"a": 110022, "b": True, "p": "811.49", "s": "30", "c": "0xc1",
                     "t": {"limit": {"tif": "Gtc"}}}]}}]
        return {"blockTime": base + h * 70, "txs": txs}

    start = datetime.fromtimestamp((base + h0 * 70 + 5) / 1000)
    logs = tmp_path / "logs"
    logs.mkdir()
    bbo_ms = base + (h0 + 1) * 70 - 412
    (logs / f"hl_order_{start:%Y%m%d}.log").write_text(
        f"{start:%Y-%m-%d %H:%M:%S},000 INFO 발주호가 cloid=0xc1 sk_hynix buy 30 | "
        f"bbo 803.2/803.5 | bbo시각 {bbo_ms}\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(tool, "block_details", fake_details)
    monkeypatch.setattr(tool, "asset_names", lambda: {110022: "xyz:SKHX"})
    monkeypatch.setattr(tool, "_ref", [h0 - 10, base + (h0 - 10) * 70, 70.0])
    monkeypatch.setattr(tool, "my_fills", lambda me_, t0, t1: {"0xhash": FillSummary(
        oid=1, coin="xyz:SKHX", side="B", qty=30.0, avg_px=803.917, pieces=7,
        first_ms=1, last_ms=1, crossed=True, fee=1.98, fee_token="USDC")})
    asked: list[str] = []  # 블록 안 체결 순서(§9)의 체결 조회 — 실제 API 대신 목

    def fake_fills(user: str, t0: int, t1: int) -> list[dict[str, Any]]:
        asked.append(user)
        return [{"hash": "0xhash", "coin": "xyz:SKHX", "side": "B", "px": "803.917",
                 "sz": "30", "time": 1, "crossed": True, "oid": 1}]

    monkeypatch.setattr(tool, "user_fills", fake_fills)
    monkeypatch.setattr(tool, "PATH_GAP_S", 0.0)
    out = io.StringIO()
    tool.run(start, 0.1, me, out)
    text = out.getvalue()
    assert asked == ["0xme"]  # 같은 종목 주문을 낸 주소가 나뿐 → 내 체결만 조회
    assert "== 블록 안 체결 순서 — 블록 1000001 " in text and "← 내 주문 블록 ==" in text
    assert "Gtc → 체결 30 @ 803.917" in text and "== 블록별 체결가 흐름" in text
    # --nopath(path=False)면 다른 주소 체결 조회를 하지 않는다
    asked.clear()
    quiet = io.StringIO()
    tool.run(start, 0.1, me, quiet, path=False)
    assert asked == [] and "블록 안 체결 순서" not in quiet.getvalue()
    assert "      발주 때 bbo 803.2/803.5 — 호가 나이: 발주 때 " in text
    assert "블록 기준 412 ms\n" in text
    assert "평균 체결 803.917 — 발주 때 매도 1호가 803.5 대비 +0.417" in text


def _order_tx(user: str, txh: str, buy: bool, sz: str, px: str, tif: str = "Ioc",
              p: int | None = None, asset: int = 110022) -> dict[str, Any]:
    return {"user": user, "hash": txh, "action": {
        "type": "order", "grouping": {"p": p} if p else "na", "orders": [
            {"a": asset, "b": buy, "p": px, "s": sz, "t": {"limit": {"tif": tif}}}]}}


def _fill(txh: str, px: str, sz: str, side: str = "B", coin: str = "xyz:SKHX") -> dict[str, Any]:
    return {"hash": txh, "coin": coin, "side": side, "px": px, "sz": sz, "time": 5,
            "crossed": True, "oid": 1, "fee": "0.1", "feeToken": "USDC"}


def test_taker_orders_and_tx_fills() -> None:
    # 블록 안 체결 가격 변화(§9): 같은 종목의 IOC·GTC 주문만(ALO·다른 종목·취소 제외), 블록 순서대로
    from kp_arb.hl_block_fees import taker_orders, tx_fills

    txs = [
        _order_tx("0xAA", "0xh1", True, "4.5", "804.5", p=12862),
        _order_tx("0xbb", "0xh2", True, "1", "804", tif="Alo"),          # ALO 제외
        {"user": "0xcc", "hash": "0xh3", "action": {"type": "cancel", "cancels": []}},
        _order_tx("0xdd", "0xh4", False, "2", "803", tif="Gtc"),
        _order_tx("0xee", "0xh5", True, "3", "10", asset=7),             # 다른 종목 제외
    ]
    got = taker_orders(txs, {110022})
    assert [(o.index, o.user, o.txh, o.buy, o.tif, o.p, o.sz, o.px) for o in got] == [
        (0, "0xaa", "0xh1", True, "Ioc", 12862, 4.5, 804.5),
        (3, "0xdd", "0xh4", False, "Gtc", None, 2.0, 803.0)]
    # 정정(modify·batchModify)으로 바뀐 IOC·GTC 주문도 넣는다(호가에 닿으면 체결) — ALO 정정은 제외
    def order(buy: bool, px: str, tif: str, asset: int = 110022) -> dict[str, Any]:
        return {"a": asset, "b": buy, "p": px, "s": "2", "t": {"limit": {"tif": tif}}}

    mods = [
        {"user": "0xF1", "hash": "0xm1", "action": {
            "type": "modify", "oid": 1, "order": order(True, "805", "Gtc")}},
        {"user": "0xf2", "hash": "0xm2", "action": {"type": "batchModify", "modifies": [
            {"oid": 2, "order": order(False, "803", "Alo")},
            {"oid": 3, "order": order(False, "802", "Ioc")},
            {"oid": 4, "order": order(True, "1", "Gtc", asset=7)}]}},
        {"user": "0xf3", "hash": "0xm3", "action": {"type": "modify", "oid": 5}},  # 주문 없음
    ]
    assert [(o.index, o.user, o.txh, o.buy, o.tif, o.px) for o in taker_orders(mods, {110022})] == [
        (0, "0xf1", "0xm1", True, "Gtc(정정)", 805.0),
        (1, "0xf2", "0xm2", False, "Ioc(정정)", 802.0)]
    # 한 주소의 체결 조각 → 그 종목만 tx 해시별(최저·최고·평균)
    fills = [_fill("0xh1", "805.1", "1"), _fill("0xh1", "805.4", "3"),
             _fill("0xh1", "999", "9", coin="xyz:SMSN"), _fill("0xzz", "1", "1")]
    by_tx = tx_fills(fills, "xyz:SKHX")
    fs = by_tx["0xh1"]
    assert (fs.qty, fs.lo_px, fs.hi_px, fs.pieces) == (4.0, 805.1, 805.4, 2)
    assert abs(fs.avg_px - 805.325) < 1e-9 and "0xzz" in by_tx


def test_format_path_row_summary_flow_and_heights() -> None:
    from kp_arb.hl_block_fees import (
        PathRow,
        format_path_block,
        format_path_flow,
        format_path_row,
        format_path_summary,
        path_heights,
        taker_orders,
        tx_fills,
    )

    txs = [
        _order_tx("0x1111111111aa", "0xa", True, "4.5", "804.5", p=12862),   # 체결 없음
        _order_tx("0x2222222222bb", "0xb", True, "9", "806", p=5000),        # 일부 체결
        _order_tx("0x3333333333cc", "0xc", True, "1", "806"),                # 조회 실패
        _order_tx("0xme", "0xm", True, "30", "813.51", tif="Gtc"),           # 나
        _order_tx("0x4444444444dd", "0xd", False, "2", "803"),               # 반대 방향
    ]
    orders = taker_orders(txs, {110022})
    fb = tx_fills([_fill("0xb", "805.1", "2"), _fill("0xb", "805.3", "3")], "xyz:SKHX")["0xb"]
    fm = tx_fills([_fill("0xm", "805.61", "10"), _fill("0xm", "805.9", "20")], "xyz:SKHX")["0xm"]
    fd = tx_fills([_fill("0xd", "803.2", "2", side="A")], "xyz:SKHX")["0xd"]
    rows: list[PathRow] = [(orders[0], None, False, False), (orders[1], fb, False, False),
                           (orders[2], None, False, True), (orders[3], fm, True, False),
                           (orders[4], fd, False, False)]
    assert format_path_row(rows[0]).endswith("매수 4.5 지정 804.5 Ioc 1.2862bp → 체결 없음")
    assert "0x11111111…" in format_path_row(rows[0])
    assert format_path_row(rows[1]).endswith(
        "매수 9 지정 806 Ioc 0.5bp → 체결 5 @ 805.1~805.3 (평균 805.220, 2조각 — 일부)")
    assert format_path_row(rows[2]).endswith("→ 체결 조회 실패")
    line = format_path_row(rows[3])
    assert " 나 " in line and "Gtc → 체결 30 @ 805.61~805.9" in line and "일부" not in line
    assert format_path_row(rows[4]).endswith(
        "매도 2 지정 803 Ioc → 체결 2 @ 803.2 (평균 803.200, 1조각)")
    # 블록 한 개의 줄들: 체결된 주문·내 주문만 한 줄씩, 체결 없는 주문·조회 실패는 건수만
    assert format_path_block(rows) == [
        format_path_row(rows[1]), format_path_row(rows[3]), format_path_row(rows[4]),
        "(체결 없는 주문 1건 생략 — 주소 1개, 매수 지정 804.5)",
        "(체결 조회 실패 1건 — 주소 1개)"]
    assert format_path_block(rows, show_all=True) == [format_path_row(r) for r in rows]
    mine_empty: PathRow = (orders[3], None, True, False)       # 내 주문은 체결이 없어도 보인다
    two_sided: list[PathRow] = [(orders[0], None, False, False), (orders[0], None, False, False),
                                (orders[4], None, False, False), mine_empty]
    assert format_path_block(two_sided) == [
        format_path_row(mine_empty),
        "(체결 없는 주문 3건 생략 — 주소 2개, 매수 지정 804.5, 매도 지정 803)"]
    assert format_path_block([]) == []
    # 내 방향(매수) 요약: 내 앞 같은 방향 3건 중 체결 1건, 조회 실패 1건. 반대 방향은 세지 않는다
    assert format_path_summary(rows) == [
        "매수: 내 앞 같은 방향 주문 3건 — 그중 체결 1건(수량 합 5, 가격 805.1~805.3), "
        "조회 실패 1건 / 내 체결 805.61~805.9"]
    assert format_path_summary(rows[:3]) == []                # 내 주문이 없는 블록은 요약 없음
    assert format_path_summary([rows[0], rows[3]]) == [
        "매수: 내 앞 같은 방향 주문 1건 — 체결된 것 없음 / 내 체결 805.61~805.9"]
    # 블록별 흐름: 방향마다 한 줄, 체결이 한 번도 없는 방향은 줄이 없다
    flow = format_path_flow([("09:01:37.359", [rows[0]]), ("09:01:37.429", rows)])
    assert flow == [
        "매수 체결: 09:01:37.359 체결 없음 → 09:01:37.429 805.1~805.9(35)?",
        "매도 체결: 09:01:37.359 체결 없음 → 09:01:37.429 803.2(2)"]
    assert format_path_flow([("t", [rows[0]])]) == ["체결 없음"]
    # 앞뒤 블록: 받아 둔 블록만, 겹치면 한 번
    assert path_heights([10, 12], {8, 9, 10, 11, 12, 14}, 1) == [9, 10, 11, 12]
    assert path_heights([10], {9, 10, 11}, 0) == [10]
    assert path_heights([10], {10}, 3) == [10]


def test_fill_path_lines_covers_neighbor_blocks(monkeypatch: Any) -> None:
    # 도구: 내 주문 블록과 앞뒤 블록의 체결 순서 — 주소당 한 번만 조회(목), 상한 밖은 조회 실패 표시
    from kp_arb import hl_block_fees_tool as tool

    me = "0xME"
    blocks = {
        100: {"blockTime": 1_790_000_000_000, "txs": [
            _order_tx("0xaa", "0xa0", True, "5", "804")]},
        101: {"blockTime": 1_790_000_000_070, "txs": [
            _order_tx("0xaa", "0xa1", True, "4", "804.5"),
            _order_tx("0xbb", "0xb1", True, "3", "804.4"),
            _order_tx(me, "0xm1", True, "30", "813.51", tif="Gtc")]},
        102: {"blockTime": 1_790_000_000_140, "txs": []},
        103: {"blockTime": 1_790_000_000_210, "txs": [
            _order_tx("0xcc", "0xc3", True, "9", "900")]},      # around=1 밖 — 보이지 않는다
    }
    calls: list[tuple[str, int, int]] = []

    def fake_fills(user: str, t0: int, t1: int) -> list[dict[str, Any]] | None:
        calls.append((user, t0, t1))
        return {"0xme": [_fill("0xm1", "805.61", "30")],
                "0xaa": [_fill("0xa0", "804", "5")],
                "0xbb": None}[user]                              # 0xbb는 조회 실패

    monkeypatch.setattr(tool, "user_fills", fake_fills)
    monkeypatch.setattr(tool, "PATH_GAP_S", 0.0)
    lines = tool.fill_path_lines(blocks, [101], me, {110022: "xyz:SKHX"}, around=1)
    text = "\n".join(lines)
    # 주소당 한 번, 세 블록(100~102) 구간 ±1초로 묶어서. 0xcc(블록 103)는 조회하지 않는다
    assert [c[0] for c in calls] == ["0xme", "0xaa", "0xbb"]
    assert {(c[1], c[2]) for c in calls} == {(1_790_000_000_000 - 1000, 1_790_000_000_140 + 1000)}
    assert "블록 100 " in text and "블록 102 " in text and "블록 103" not in text
    assert "블록 101 " in text and "xyz:SKHX ← 내 주문 블록 ==" in text
    assert "매수 5 지정 804 Ioc → 체결 5 @ 804 (평균 804.000, 1조각)" in text      # 앞 블록
    # 체결 없는 주문·조회 못 한 주문은 한 줄씩 늘어놓지 않고 건수만
    assert "→ 체결 없음" not in text and "→ 체결 조회 실패" not in text
    assert "(체결 없는 주문 1건 생략 — 주소 1개, 매수 지정 804.5)" in text
    assert "(체결 조회 실패 1건 — 주소 1개)" in text
    # --all(show_all)이면 주문마다 한 줄
    full = "\n".join(tool.fill_path_lines(blocks, [101], me, {110022: "xyz:SKHX"}, around=1,
                                          show_all=True))
    assert "매수 4 지정 804.5 Ioc → 체결 없음" in full
    assert "매수 3 지정 804.4 Ioc → 체결 조회 실패" in full
    assert "(이 종목의 IOC·GTC 주문 없음)" in text                                  # 뒤 블록
    assert "매수: 내 앞 같은 방향 주문 2건 — 체결된 것 없음, 조회 실패 1건 / 내 체결 805.61" in text
    assert "매수 체결: " in text and " 804(5) → " in text and "805.61(30)?" in text
    # 내 주문이 없으면 아무것도 조회하지 않는다
    calls.clear()
    assert tool.fill_path_lines(blocks, [], me, {110022: "xyz:SKHX"}) == []
    assert calls == []
