"""NXT 개장 매매 화면 순수 부분 — 퍼센트↔소수, 설정 명령 본문, 결과·상태 글."""
from __future__ import annotations

from kp_arb.domain.enums import Underlying
from kp_arb.nxt_open_screen import (
    base_text,
    frac_of,
    missing_rates_text,
    monitor_text,
    opt_qty_of,
    opt_qty_text,
    pct_text,
    qty_text,
    results_summary,
    row_complete,
    row_locked,
    running_text,
    saved_under,
    settings_payload,
    status_text,
    tiers_payload,
    top_states,
)


def test_percent_text_roundtrip() -> None:
    assert pct_text(0.012) == "1.200" and pct_text(-0.004) == "-0.400" and pct_text(None) == ""
    assert frac_of("1.2") == 0.012 and frac_of(" -0.4 ") == -0.004
    assert frac_of("") is None and frac_of("x") is None
    # 모니터 수치는 체결쏴처럼 소수 2자리, 부호 없이
    assert monitor_text(0.0026) == "0.26" and monitor_text(-0.0005) == "-0.05"
    assert monitor_text(None) == "-"


def test_settings_payload_from_inputs() -> None:
    body = settings_payload(
        Underlying.SK_HYNIX, "08:00:00", "0.5", "5",
        entries=[("1.2", "100", "0.9"), ("1.0", "100", "0.7"), ("", "", "")],
        exits=[("-0.4", "100", "-0.2"), ("", "", ""), ("", "", "")])
    assert body["cmd"] == "nxt_open_settings" and body["underlying"] == "sk_hynix"
    assert body["open_hms"] == "08:00:00" and (body["start_s"], body["end_s"]) == (0.5, 5.0)
    # 2026-12-01(§4d): Dly(초)·'손절' 체크가 단에 붙는다 — 옛 모양의 행(3~5칸)은 Dly 없음·손절 켬
    assert body["entries"][0] == {"spread": 0.012, "qty": 100, "price_spread": 0.009,
                                  "target_profit": None, "stop_rate": None,
                                  "stop_delay_s": None, "stop_on": True}
    assert body["entries"][2] == {"spread": None, "qty": 0, "price_spread": None,
                                  "target_profit": None, "stop_rate": None,
                                  "stop_delay_s": None, "stop_on": True}
    # Dly는 0보다 클 때만 값(0.1 = 100ms), '손절' 체크는 그대로 실린다
    row = tiers_payload([("1.2", "100", "0.9", "0.5", "1.0", "0.1", False)])[0]
    assert row["stop_delay_s"] == 0.1 and row["stop_on"] is False
    assert tiers_payload([("1.2", "100", "0.9", "0.5", "1.0", "0", True)])[0][
        "stop_delay_s"] is None
    assert tiers_payload([("1.2", "100", "0.9", "0.5", "1.0", "", True)])[0][
        "stop_delay_s"] is None
    assert body["stop_price_rate"] is None  # 11-25 손절가율 — 빈 칸은 없음
    # 11-17 호가 필터 줄: 빈 칸은 없음(None) — 셋 다 필수라 코어가 실행 켜기를 거부(답 6 "가")
    assert (body["sum5_qty"], body["exclude_qty"], body["min_spread"]) == (None, None, None)
    assert body["exits"][0]["spread"] == -0.004
    # 10-29 추가 칸: 빈 칸은 기본값 07:59:55·3%(사용자 2026-10-29)
    assert body["hl_base_hms"] == "07:59:55" and body["range_limit"] == 0.03
    body2 = settings_payload(Underlying.SAMSUNG, "", "", "", [], [])  # 빈 칸은 기본값
    assert body2["open_hms"] == "08:00:00" and (body2["start_s"], body2["end_s"]) == (0.5, 5.0)
    assert body2["entries"] == []
    # 2026-10-29 추가 칸: 윗줄 HL기준시간·범위제한(%), 단의 목표수익률(%, 11-17 — 옛 청산가 자리)·
    # 손절률(%, 11-25 — 옛 자동청산 체크 자리)·윗줄 손절가율(%). 11-17 호가 필터 줄(5호가합·
    # 호가제외수량·최소호가스프레드 %)
    body3 = settings_payload(Underlying.SAMSUNG, "08:00:00", "0.5", "5",
                             entries=[("1.2", "100", "0.9", "0.5", "1.0")], exits=[],
                             hl_base_hms=" 07:58:00 ", range_limit="2.5",
                             sum5_qty="1,000", exclude_qty="30", min_spread="0.3",
                             stop_price_rate="1.5")
    assert body3["hl_base_hms"] == "07:58:00" and body3["range_limit"] == 0.025
    assert body3["entries"][0]["target_profit"] == 0.005
    assert body3["entries"][0]["stop_rate"] == 0.01 and "auto_exit" not in body3["entries"][0]
    assert body3["stop_price_rate"] == 0.015
    # 손절률·손절가율도 양수만 — 0·빈칸은 없음
    assert tiers_payload([("1.2", "100", "0.9", "0.5", "0")])[0]["stop_rate"] is None
    assert tiers_payload([("1.2", "100", "0.9", "0.5", "")])[0]["stop_rate"] is None
    assert settings_payload(Underlying.SAMSUNG, "", "", "", [], [],
                            stop_price_rate="0")["stop_price_rate"] is None
    assert (body3["sum5_qty"], body3["exclude_qty"], body3["min_spread"]) == (1000, 30, 0.003)
    # 필터 수량 칸은 0과 빈칸이 다르다 — 0은 0으로 보내고 "0"으로 되돌린다(호가제외수량 0 = 제외
    # 없음)
    assert opt_qty_of("0") == 0.0 and opt_qty_of("") is None and opt_qty_of("-1") is None
    assert opt_qty_of(" 1,000 ") == 1000.0 and opt_qty_of("x") is None
    assert opt_qty_text(0.0) == "0" and opt_qty_text(None) == "" and opt_qty_text(1000.0) == "1000"
    # 목표수익률은 양수만(사용자 2026-11-17) — 0은 없음
    assert tiers_payload([("1.2", "100", "0.9", "0", "1")])[0]["target_profit"] is None
    assert tiers_payload([("1,2", "1,000", "0.9")])[0]["qty"] == 1000
    # 수량 소수(사용자 2026-10-21 — HL 주문) — 칸 글은 뒤 0 없이
    assert tiers_payload([("1.2", "0.5", "0.9")])[0]["qty"] == 0.5
    assert qty_text(100.0) == "100" and qty_text(0.5) == "0.5" and qty_text(1.25) == "1.25"
    assert qty_text(0) == "" and qty_text(None) == ""


def test_missing_rates_text_blocks_run_with_a_dialog() -> None:
    # 사용자 2026-11-25 "목수율, 손절율 빈칸이면 사용자 알림 주고 실행 X" — 완전한 단만 본다
    rows = [("1.2", "100", "0.9", "", ""), ("1.0", "100", "0.7", "0.2", ""),
            ("0.8", "", "0.5", "", "")]                            # 3단은 수량이 비어 무효
    assert missing_rates_text(rows, "진입") == "진입1 목수률·손절률, 진입2 손절률을 입력하세요."
    assert missing_rates_text([("-0.4", "10", "-0.2", "0", "1")], "청산") == (
        "청산1 목수률을 입력하세요.")                               # 0도 빈칸
    assert missing_rates_text([("1.2", "100", "0.9")], "진입") == (
        "진입1 목수률·손절률을 입력하세요.")
    ok = [("1.2", "100", "0.9", "0.2", "1.0"), ("", "", "", "", "")]
    assert missing_rates_text(ok, "진입") is None
    # 윗줄 손절가율도 빈칸(0 포함)이면 같이 알린다(사용자 같은 날) — 완전한 단이 있을 때만
    assert missing_rates_text(ok, "진입", "") == "손절가율을 입력하세요."
    assert missing_rates_text(ok, "진입", "0") == "손절가율을 입력하세요."
    assert missing_rates_text(ok, "진입", "1.2") is None
    assert missing_rates_text(rows, "진입", " ") == (
        "진입1 목수률·손절률, 진입2 손절률, 손절가율을 입력하세요.")
    assert missing_rates_text([("", "", "", "", "")], "진입", "") is None


def test_result_and_status_text() -> None:
    res = [{"block": "entry", "index": 0, "side": "sell", "qty": 100, "price": 1303.5,
            "order_id": "123", "error": None},
           {"block": "entry", "index": 1, "side": "sell", "qty": 100, "price": 0.0,
            "order_id": None, "error": "주문가 계산 불가(S·환율 없음)"}]
    assert results_summary(res) == "진입1 #123 100@1303.5, 진입2 실패 주문가 계산 불가(S·환율 없음)"
    assert results_summary([]) == ""
    # 자동청산 주문(§4a, 2026-10-29)은 "진입1청산"; HL 기준가 글(§4b-5)
    assert results_summary([{"block": "entry", "index": 0, "auto": True, "order_id": "124",
                             "qty": 100, "price": 1294.4}]) == "진입1청산 #124 100@1294.4"
    # 손절 주문(§4c, 2026-11-25)은 "진입1손절"
    assert results_summary([{"block": "entry", "index": 0, "stop": True, "order_id": "125",
                             "qty": 60, "price": 1320.1}]) == "진입1손절 #125 60@1320.1"
    assert base_text({}) == "HL기준 -"
    assert base_text({"hl_base": 1332.5, "sell_limit": 1292.525, "buy_limit": 1372.475}) == (
        "HL기준 1,332.5 ↓1,292.5 ↑1,372.5")
    assert status_text({"window": "none"}) == "대기"
    assert status_text({"window": "open", "t0": "08:00:00.512"}) == "창 열림 08:00:00.512"
    assert status_text({"window": "closed", "t0": "08:00:00.5", "fired": True,
                        "fired_at": "08:00:01.2", "note": "", "results": res[:1]}) == (
        "발주 08:00:01.2 진입1 #123 100@1303.5")
    # 여러 건이면 마지막 한 건만(사용자 2026-10-23 "하나씩만") — 앞 건은 상태줄 콤보 이력에
    assert status_text({"fired": True, "fired_at": "08:00:03.0", "results": res}) == (
        "발주 08:00:03.0 진입2 실패 주문가 계산 불가(S·환율 없음)")
    note = "오늘 판정 없음(개장 밖)"
    assert status_text({"window": "none", "note": note}) == note


def test_row_complete_decides_which_tiers_lock_while_running() -> None:
    # 사용자 2026-10-21: 실행 중 완전한 단만 잠금, 반만 채운 단은 열어 둠. 완전한 단이 하나도 없으면
    # 켜기 전에 알림
    assert row_complete("0.2", "1", "-0.5") and row_complete("0.1", "0.5", "0")
    assert not row_complete("0.2", "", "-0.5") and not row_complete("", "", "")
    assert not row_complete("0.1", "0", "0.3") and not row_complete("0.1", "1", "")


def test_running_text_names_underlying_and_sets_for_close_dialog() -> None:
    # 사용자 2026-10-22: 삼성이 켜진 채 하이닉스 화면에서 닫으면 묻는데, 무엇이 도는지 보이게
    assert running_text({"samsung": {"run_entry": True, "run_exit": True}}) == "삼성 진입·청산"
    assert running_text({"samsung": {"run_exit": True},
                         "sk_hynix": {"run_entry": True}}) == "하이닉스 진입, 삼성 청산"
    assert running_text({"samsung": {"run_entry": False}}) == "" and running_text({}) == ""


def test_fired_tier_is_unlocked_while_running() -> None:
    # 사용자 2026-10-23: 실행 중 완전한 단은 잠그되, 오늘 발주된 단은 풀어 준다(다시 안 나가니
    # 고쳐도 됨)
    assert row_locked(True, True, False) and not row_locked(True, True, True)
    assert not row_locked(True, False, False) and not row_locked(False, True, False)


def test_saved_underlying_restored_only_if_still_in_combo() -> None:
    # 사용자 2026-10-21 "종목콤보 저장이 안 됨" — 창 저장(win_state)의 보던 종목, 없는 이름은 무시
    assert saved_under({"under": "삼성"}) == "삼성"
    assert saved_under({"under": "현대차"}) is None and saved_under({}) is None
    assert saved_under({"under": 3}) is None


def test_top_row_locks_all_but_underlying_while_running() -> None:
    # 사용자 2026-10-21: 진입 or 청산 실행 중이면 종목 콤보 빼고 윗줄(호가단위·적·기준수량·시간)
    # 입력 불가
    locked = top_states(True)
    # 종목 콤보 제외(hl_base·range는 10-29 추가 칸, sum5·excl·min_sprd는 11-17 호가 필터 줄).
    # 호가단위는 10-30부터 글자뿐이라 잠글 게 없다
    assert set(locked) == {"apply", "ref", "open", "start", "end", "hl_base", "range",
                           "stop_px", "sum5", "excl", "min_sprd"}  # stop_px = 11-25 손절가율
    assert all(v == "disabled" for v in locked.values())
    free = top_states(False)
    assert all(free[k] == "normal" for k in ("apply", "ref", "open", "start", "end",
                                             "hl_base", "range", "sum5", "excl", "min_sprd"))


def test_dly_text_and_missing_rates_with_stop_check() -> None:
    # 2026-12-01(§4d): Dly(초) 칸 변환, '손절' 체크를 끈 단은 손절률·손절가율을 요구하지 않는다
    from kp_arb.nxt_open_screen import dly_of, dly_text, missing_rates_text, results_summary

    assert (dly_of("0.1"), dly_of("2"), dly_of("0"), dly_of(""), dly_of("x")) == (
        0.1, 2.0, None, None, None)
    assert (dly_text(0.1), dly_text(2.0), dly_text(None), dly_text(0)) == ("0.1", "2", "", "")
    off = ("1.2", "100", "0.9", "0.5", "", "", False)   # 손절 끔 — 손절률 빈칸이어도 됨
    on = ("1.0", "100", "0.7", "0.5", "", "", True)
    assert missing_rates_text([off], "진입", "") is None
    assert missing_rates_text([off, on], "진입", "") == "진입2 손절률, 손절가율을 입력하세요."
    assert missing_rates_text([("1.2", "100", "0.9", "", "", "", False)], "진입", "") == (
        "진입1 목수률을 입력하세요.")
    assert results_summary([{"plain": True, "info": "개장매매 Off — 감시 1건 종료"}]) == (
        "개장매매 Off — 감시 1건 종료")
