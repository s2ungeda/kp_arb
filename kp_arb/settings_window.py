"""전체 공통설정 창 — 코어 클라이언트 (DESIGN-settings §3).

HL 일일 한도(USDC) + 알람(체결·에러·WS끊김) 사운드 설정. 설정은 코어(core_state.json)에
저장(settings_global). 화면은 입력·표시만 — 전송·폴링은 뒷단 스레드, 화면은 결과만 읽는다.
"""
from __future__ import annotations

import queue
from typing import Any

from . import sound, win_state
from . import ui_theme as T
from .core_client import core_request, run_state_feed, watch_parent_exit


def quote_symbol_changes(seen: dict[str, bool] | None, core: object) -> dict[str, bool]:
    """코어 quote_symbols가 지난번(seen)과 달라진 종목만 — 처음(seen None)은 전부. 순수."""
    if not isinstance(core, dict):
        return {}
    now = {k: bool(v) for k, v in core.items()}
    if seen is None:
        return now
    return {k: v for k, v in now.items() if seen.get(k) is not v}


# 시세 구독 종목 체크 — (설정 키 = Underlying.value, 표시 이름). 순서 = 화면 순서
QUOTE_SYMBOLS: tuple[tuple[str, str], ...] = (("samsung", "삼성"), ("sk_hynix", "하이닉스"),
                                             ("hyundai", "현대차"))

_ALARMS: tuple[tuple[str, str], ...] = (
    ("sound_fill", "주문 체결 시"),
    ("sound_error", "에러 발생 시"),
    ("sound_ws", "WS 끊김"),
)
# LS(xing) 접속 끊김 때 할 일(DESIGN-settings §2a, 사용자 2026-10-14) — 설정 키 → 체크박스 글
_DISCONNECT_ACTIONS: tuple[tuple[str, str], ...] = (
    ("popup", "팝업(재접속 안내)"),
    ("telegram", "텔레그램"),
    ("sound", "사운드 (WS끊김)"),  # 알람 'WS 끊김' 줄의 wav를 쓴다는 뜻(사용자 2026-10-14)
)


def parse_balance_step(text: str) -> int:
    """비교잔고배수 입력(DESIGN-balance-watch §3) → 0 이상의 정수. 빈 칸 = 0. 소수·음수·글자는
    ValueError."""
    raw = text.replace(",", "").strip()
    if not raw:
        return 0
    if not raw.isdigit():
        raise ValueError("비교잔고배수는 0 이상의 정수")
    return int(raw)


def is_time_text(text: str) -> bool:
    """'HH:MM:SS'(또는 'HH:MM') 형식 검사(00~23시, 00~59분·초) — 외환선물 우선시간 입력용.
    순수 로직. (초 단위는 사용자 2026-09-28.)"""
    parts = text.split(":")
    if len(parts) not in (2, 3) or not all(p.isdigit() and len(p) == 2 for p in parts):
        return False
    return int(parts[0]) < 24 and all(int(p) < 60 for p in parts[1:])


def fx_month_label(code: str, ym: int, index: int) -> str:
    """원달러선물 콤보 표시 — '최근월물 A756A000 (10월)' / '차근월물 …'(사용자 2026-09-28). 순수."""
    kind = "최근월물" if index == 0 else "차근월물"
    return f"{kind} {code} ({ym % 100}월)"


def fx_month_code(label: str) -> str:
    """콤보 표시값 → 월물 코드(둘째 토막). 빈 값이면 빈 문자열. 순수."""
    parts = label.split()
    return parts[1] if len(parts) >= 2 else ""


def _fmt_amount(v: float) -> str:
    """금액을 3자리 콤마로 — 지수표현(5e+09) 방지. 정수면 소수점 없음."""
    return f"{int(v):,}" if float(v).is_integer() else f"{v:,.2f}"


def main() -> None:  # noqa: PLR0915 - 화면 조립은 한 함수가 읽기 쉽다
    """공통설정 창 실행."""
    import threading
    import tkinter as tk
    from tkinter import filedialog, ttk

    watch_parent_exit()  # 메인이 죽으면 이 창도 종료(고아 방지)
    root = tk.Tk()
    from .core_client import log_screen_timing
    log_screen_timing(root, __name__)  # 시동 계측: 화면 시작·표시 시각(screen 로그)
    root.title("공통설정")
    root.resizable(False, False)
    win_state.attach(root, "settings")
    T.apply_base(root)

    jobs: queue.Queue[tuple[dict[str, Any], str]] = queue.Queue()
    results: queue.Queue[tuple[str, dict[str, Any] | None]] = queue.Queue()
    state_box: dict[str, Any] = {"data": None, "loaded": False}

    def sender() -> None:
        while True:
            payload, label = jobs.get()
            results.put((label, core_request("/command", payload, timeout=10.0)))

    def poller() -> None:
        # 실시간(DESIGN §12.1 state 채널): 공유메모리 0.1초 읽기, 없거나 낡으면 HTTP 폴백.
        run_state_feed(state_box, log_tag="공통설정", channel="state",
                       fallback_path="/state", poll_s=1.0)

    threading.Thread(target=sender, daemon=True).start()
    threading.Thread(target=poller, daemon=True).start()

    def send(payload: dict[str, Any], label: str) -> None:
        jobs.put((payload, label))

    # ===== UI =====
    form = tk.Frame(root)
    form.pack(fill="x", padx=10, pady=10)
    status = tk.Label(root, text="-", anchor="w", relief="groove", fg=T.C_MUTED)
    status.pack(side="bottom", fill="x", padx=6, pady=(2, 6))

    def set_status(text: str, err: bool = False) -> None:
        status.config(text=text[:90], fg=T.C_ERR if err else T.C_MUTED)

    # HL 일일 한도
    tk.Label(form, text="HL 일일 한도(USDC)").grid(row=0, column=0, sticky="w", pady=2)
    e_limit = tk.Entry(form, width=18, justify="right", font=T.FONT_NUM)
    e_limit.grid(row=0, column=1, sticky="w", padx=6, pady=2)
    tk.Label(form, text="0 = 무제한", fg=T.C_MUTED).grid(
        row=0, column=2, columnspan=2, sticky="w")

    def _reformat_limit(*_ev: Any) -> None:
        # 타이핑하면 3자리마다 콤마 자동(소수부는 그대로 보존). 저장 시엔 콤마 제거해 전송.
        raw = e_limit.get().replace(",", "")
        int_part, _, dec_part = raw.partition(".")
        if int_part in ("", "-"):
            return
        try:
            n = int(int_part)
        except ValueError:
            return
        text = f"{n:,}" + (f".{dec_part}" if "." in raw else "")
        if text == e_limit.get():   # 변화 없으면(방향키 등) 커서 안 건드림
            return
        e_limit.delete(0, "end")
        e_limit.insert(0, text)
        e_limit.icursor("end")

    e_limit.bind("<KeyRelease>", _reformat_limit)

    # 리스크 한도(DESIGN-settings §1a, 사용자 2026-10-20) — HL 주문 전용. 가격한도는 오라클 대비 %,
    # 1회수량한도는 HL 수량(주문 수량 그대로). 0 = 없음.
    tk.Label(form, text="HL 리스크 한도").grid(row=1, column=0, sticky="w", pady=2)
    risk_row = tk.Frame(form)
    risk_row.grid(row=1, column=1, columnspan=3, sticky="w", padx=6, pady=2)
    tk.Label(risk_row, text="주문가격한도").pack(side="left")
    e_risk_pct = tk.Entry(risk_row, width=6, justify="right", font=T.FONT_NUM)
    e_risk_pct.pack(side="left", padx=(4, 0))
    tk.Label(risk_row, text="%  (오라클 대비)").pack(side="left", padx=(2, 12))
    tk.Label(risk_row, text="1회수량한도").pack(side="left")
    e_risk_qty = tk.Entry(risk_row, width=8, justify="right", font=T.FONT_NUM)
    e_risk_qty.pack(side="left", padx=(4, 0))
    tk.Label(risk_row, text="이상 거부 (HL 수량)  0 = 없음", fg=T.C_MUTED).pack(side="left",
                                                                          padx=(2, 0))

    # 이론가 연이자율(공통설정) — 화면은 %, 저장은 비율(/100). 환율=fx / 주식선물=eq.
    tk.Label(form, text="환율 이자율(%)").grid(row=3, column=0, sticky="w", pady=2)
    e_fx_rate = tk.Entry(form, width=8, justify="right", font=T.FONT_NUM)
    e_fx_rate.grid(row=3, column=1, sticky="w", padx=6, pady=2)
    tk.Label(form, text="선물 역산현물가", fg=T.C_MUTED).grid(row=3, column=2, sticky="w")
    # 환율 계산·동시호가 대응주문에 쓸 원달러선물 월물(사용자 2026-09-28) — 항목은 코어가 받아 온
    # 근·차근 월물. 만기일엔 사용자가 미리 차근으로 바꿔 둔다(코어는 월물을 스스로 안 바꿈).
    tk.Label(form, text="원달러선물").grid(row=4, column=0, sticky="w", pady=2)
    fx_row = tk.Frame(form)
    fx_row.grid(row=4, column=1, columnspan=3, sticky="w", padx=6, pady=2)
    cb_fx = ttk.Combobox(fx_row, values=[], width=24, state="readonly")
    cb_fx.pack(side="left")
    tk.Label(fx_row, text="역산현물가·환진입가·동시호가 대응주문 월물",
             fg=T.C_MUTED).pack(side="left", padx=(8, 0))
    tk.Label(form, text="주식선물 이자율(%)").grid(row=5, column=0, sticky="w", pady=2)
    e_eq_rate = tk.Entry(form, width=8, justify="right", font=T.FONT_NUM)
    e_eq_rate.grid(row=5, column=1, sticky="w", padx=6, pady=2)
    tk.Label(form, text="주식선물 이론가", fg=T.C_MUTED).grid(row=5, column=2, sticky="w")
    # 주식선물 배당율(DESIGN-settings §2, 사용자 2026-11-13) — 종목 × 월물(최근·차근) 6칸, 화면은 %,
    # 저장은 소수. 이론가엔 안 쓰고 체결쏴 주식선물 역산가·리스크방지, 동시호가 행 가격에 더한다.
    tk.Label(form, text="주식선물 배당율(%)").grid(row=6, column=0, sticky="w", pady=2)
    div_row = tk.Frame(form)
    div_row.grid(row=6, column=1, columnspan=3, sticky="w", padx=6, pady=2)
    # 표 꼴(사용자 2026-11-13 첨부 표): 열 = 종목, 행 = 최근월물·차근월물
    e_div: dict[tuple[str, str], tk.Entry] = {}
    div_names = {"samsung": "삼성전자", "sk_hynix": "SK하이닉스", "hyundai": "현대차"}
    for col, (key, _name) in enumerate(QUOTE_SYMBOLS, start=1):
        tk.Label(div_row, text=div_names.get(key, _name), fg=T.C_MUTED).grid(
            row=0, column=col, padx=(0, 6))
    for r, (month, label) in enumerate((("near", "최근월물"), ("next", "차근월물")), start=1):
        tk.Label(div_row, text=label).grid(row=r, column=0, sticky="w", padx=(0, 6))
        for col, (key, _name) in enumerate(QUOTE_SYMBOLS, start=1):
            ent = tk.Entry(div_row, width=8, justify="right", font=T.FONT_NUM)
            ent.insert(0, "0")
            ent.grid(row=r, column=col, sticky="w", padx=(0, 6), pady=1)
            e_div[(key, month)] = ent

    # 외환선물 우선시간(exec 결정 47, 2026-09-28) — 이 안은 원달러선물 역산현물가만, 밖은 LS 현물환
    # → 역산현물가. (옛 "현물환율 사용시간"은 뜻이 반대라 키까지 바꿨다.)
    tk.Label(form, text="외환선물 우선시간").grid(row=7, column=0, sticky="w", pady=2)
    spot_row = tk.Frame(form)
    spot_row.grid(row=7, column=1, columnspan=3, sticky="w", padx=6, pady=2)
    e_spot_s = tk.Entry(spot_row, width=9, justify="center", font=T.FONT_NUM)
    e_spot_s.pack(side="left")
    tk.Label(spot_row, text="~").pack(side="left", padx=4)
    e_spot_e = tk.Entry(spot_row, width=9, justify="center", font=T.FONT_NUM)
    e_spot_e.pack(side="left")
    tk.Label(spot_row, text="HH:MM:SS · 안=선물역산, 밖=현물→선물역산",
             fg=T.C_MUTED).pack(side="left", padx=(8, 0))
    # 2구간 — 바로 아랫줄(옆에 붙이면 창 폭이 늘어남). 비우면 미사용, 어느 구간이든 안이면 "안".
    tk.Label(form, text="  2구간").grid(row=8, column=0, sticky="w", pady=2)
    spot_row2 = tk.Frame(form)
    spot_row2.grid(row=8, column=1, columnspan=3, sticky="w", padx=6, pady=2)
    e_spot_s2 = tk.Entry(spot_row2, width=9, justify="center", font=T.FONT_NUM)
    e_spot_s2.pack(side="left")
    tk.Label(spot_row2, text="~").pack(side="left", padx=4)
    e_spot_e2 = tk.Entry(spot_row2, width=9, justify="center", font=T.FONT_NUM)
    e_spot_e2.pack(side="left")
    tk.Label(spot_row2, text="비우면 미사용", fg=T.C_MUTED).pack(side="left", padx=(8, 0))

    # 시세 원문 기록(DESIGN-ls-xing §8 임시 진단, 사용자 2026-10-02) — 기본 끔. 켜면 코어가 호가·
    # 체결 TR 원문을 logs\probe\quote_trade_날짜.jsonl에 남긴다(하루 수백 MB, 5일 지나면 삭제).
    var_probe = tk.BooleanVar(value=False)
    tk.Checkbutton(form, text="시세 원문 기록", variable=var_probe, anchor="w").grid(
        row=9, column=0, sticky="w", pady=(10, 2))
    tk.Label(form, text="호가·체결 TR 원문 → logs\\probe (분석용, 하루 수백 MB)",
             fg=T.C_MUTED).grid(row=9, column=1, columnspan=3, sticky="w", padx=6,
                                pady=(10, 2))
    # 시세 구독 종목(DESIGN-ls-xing §9, DESIGN-settings §3 — 사용자 2026-10-23): 체크된 종목만 LS
    # 실시간 등록, 끄면 바로 해제. 자동M·NXT 개장 화면에서 종목을 다루면(적·설정·실행) 코어가
    # 자동으로 켜는데, 이 창이 열려 있어도 보이게 코어 값이 바뀌면 체크를 따라간다(refresh).
    tk.Label(form, text="시세 구독 종목").grid(row=10, column=0, sticky="w", pady=2)
    qs_frame = tk.Frame(form)
    qs_frame.grid(row=10, column=1, columnspan=3, sticky="w", padx=6, pady=2)
    qs_vars: dict[str, tk.BooleanVar] = {}
    for key, name in QUOTE_SYMBOLS:
        qs_vars[key] = tk.BooleanVar(value=False)
        tk.Checkbutton(qs_frame, text=name, variable=qs_vars[key], anchor="w").pack(
            side="left", padx=(0, 10))
    # LS 시세 지연 기준(DESIGN-quote-lag §4, 사용자 2026-12-02) — 현재 시세 지연(지연 − 최근 30분
    # 최소)이 이 값 이상이면 "지연 중"(지금은 판단·리포트만, 주문은 안 막는다). 0 = 판단 안 함.
    tk.Label(qs_frame, text="시세 지연 기준").pack(side="left", padx=(14, 0))
    e_lag = tk.Entry(qs_frame, width=5, justify="right", font=T.FONT_NUM)
    e_lag.insert(0, "0")
    e_lag.pack(side="left", padx=(4, 0))
    tk.Label(qs_frame, text="초  0 = 판단 안 함, 1초 이상", fg=T.C_MUTED).pack(
        side="left", padx=(2, 0))
    # 알람 3줄 — [체크박스] 이벤트명  [wav 경로]  [찾아보기] [듣기]
    tk.Label(form, text="알람 (wav)").grid(row=11, column=0, sticky="w", pady=(10, 2))
    rows: dict[str, dict[str, Any]] = {}
    for i, (key, name) in enumerate(_ALARMS, start=11):  # 배당율 줄 삽입으로 +1(2026-11-13)
        var = tk.BooleanVar(value=False)
        tk.Checkbutton(form, text=name, variable=var, width=10, anchor="w").grid(
            row=i, column=0, sticky="w", pady=1)
        e_path = tk.Entry(form, width=36, font=T.FONT_BASE)
        e_path.grid(row=i, column=1, sticky="w", padx=6, pady=1)

        def _browse(entry: tk.Entry = e_path) -> None:
            path = filedialog.askopenfilename(
                title="wav 선택", filetypes=[("WAV 파일", "*.wav"), ("모든 파일", "*.*")])
            if path:
                entry.delete(0, "end")
                entry.insert(0, path)

        def _play(entry: tk.Entry = e_path) -> None:
            err = sound.play_wav(entry.get().strip())
            set_status(f"재생 실패: {err}" if err else "재생", err=err is not None)

        tk.Button(form, text="찾아보기", font=T.FONT_SMALL, command=_browse).grid(
            row=i, column=2, padx=2)
        tk.Button(form, text="듣기", font=T.FONT_SMALL, command=_play).grid(
            row=i, column=3, padx=2)
        rows[key] = {"var": var, "entry": e_path}

    # LS(xing) 접속 끊김 때 할 일 — 체크박스 3개(DESIGN-settings §2a, 사용자 2026-10-14).
    # 판정·행동은
    # 메인 창(코어가 죽어도 알리려고), 여기서는 켬/끔만 고른다. 사운드는 위 'WS 끊김' 줄의 wav.
    dc_row = 12 + len(_ALARMS)
    tk.Label(form, text="LS 끊김 때").grid(row=dc_row, column=0, sticky="w", pady=(10, 2))
    dc_frame = tk.Frame(form)
    dc_frame.grid(row=dc_row, column=1, columnspan=3, sticky="w", padx=6, pady=(10, 2))
    dc_vars: dict[str, tk.BooleanVar] = {}
    for key, name in _DISCONNECT_ACTIONS:
        dc_vars[key] = tk.BooleanVar(value=False)
        tk.Checkbutton(dc_frame, text=name, variable=dc_vars[key], anchor="w").pack(
            side="left", padx=(0, 10))

    # 자동종료(DESIGN-settings §2b, 사용자 2026-11-10) — 설정 시각을 지나는 순간 메인이
    # 화면·코어까지 확인창 없이 전부 종료. 판정·실행은 메인 창, 여기서는 켬/끔과 시각만.
    as_row = dc_row + 1
    tk.Label(form, text="자동종료").grid(row=as_row, column=0, sticky="w", pady=(6, 2))
    as_frame = tk.Frame(form)
    as_frame.grid(row=as_row, column=1, columnspan=3, sticky="w", padx=6, pady=(6, 2))
    var_as = tk.BooleanVar(value=False)
    tk.Checkbutton(as_frame, text="켬", variable=var_as, anchor="w").pack(
        side="left", padx=(0, 10))
    tk.Label(as_frame, text="시각").pack(side="left")
    e_as_time = tk.Entry(as_frame, width=10)
    e_as_time.pack(side="left", padx=(4, 0))
    tk.Label(as_frame, text="HH:MM:SS · 지나면 메인·화면·코어 모두 종료(확인창 없음)",
             fg=T.C_MUTED).pack(side="left", padx=(8, 0))

    # 잔고감시(DESIGN-balance-watch §3, 사용자 2026-11-11) — 입력만. 기준·현재 토탈잔고는 메인 창
    # '기준 N  잔고 : M' 한 줄. 판정·텔레그램은 코어.
    bw_row = as_row + 1
    tk.Label(form, text="잔고감시").grid(row=bw_row, column=0, sticky="w", pady=(6, 2))
    bw_frame = tk.Frame(form)
    bw_frame.grid(row=bw_row, column=1, columnspan=3, sticky="w", padx=6, pady=(6, 2))
    var_bw = tk.BooleanVar(value=True)  # 기본 켬·150(사용자 2026-11-11) — 코어 값이 오면 덮임
    tk.Checkbutton(bw_frame, text="켬", variable=var_bw, anchor="w").pack(
        side="left", padx=(0, 10))
    tk.Label(bw_frame, text="비교잔고배수").pack(side="left")
    e_bw_step = tk.Entry(bw_frame, width=8, justify="right")
    e_bw_step.insert(0, "150")
    e_bw_step.pack(side="left", padx=(4, 0))
    tk.Label(bw_frame, text="주 · 토탈잔고가 배수만큼 오르내리면 텔레그램",
             fg=T.C_MUTED).pack(side="left", padx=(8, 0))

    btn = tk.Button(root, text="저장", width=12, font=T.FONT_STRONG)
    btn.pack(pady=(0, 8))

    def do_save() -> None:
        try:
            limit = float(e_limit.get().replace(",", "").strip() or "0")
            risk_pct = float(e_risk_pct.get().strip() or "0") / 100.0  # % → 소수
            risk_qty = float(e_risk_qty.get().replace(",", "").strip() or "0")
            fx_rate = float(e_fx_rate.get().strip() or "0") / 100.0   # % → 비율
            eq_rate = float(e_eq_rate.get().strip() or "0") / 100.0
            dividend = {key: {month: float(e_div[(key, month)].get().strip() or "0") / 100.0
                              for month in ("near", "next")} for key, _n in QUOTE_SYMBOLS}
            lag_limit = float(e_lag.get().strip() or "0")
        except ValueError:
            set_status("한도·이자율·배당율·시세 지연 기준은 숫자로 입력하세요", err=True)
            return
        if lag_limit < 0 or 0 < lag_limit < 1:
            set_status("시세 지연 기준은 0(판단 안 함) 또는 1초 이상으로 입력하세요", err=True)
            return
        if any(q < 0 or q >= 1 for months in dividend.values() for q in months.values()):
            set_status("배당율은 0 이상 100 미만(%)으로 입력하세요", err=True)
            return
        spot_s, spot_e = e_spot_s.get().strip(), e_spot_e.get().strip()
        spot_s2, spot_e2 = e_spot_s2.get().strip(), e_spot_e2.get().strip()
        if not (is_time_text(spot_s) and is_time_text(spot_e)):
            set_status("외환선물 우선시간은 HH:MM:SS 형식으로 입력하세요", err=True)
            return
        if (spot_s2 or spot_e2) and not (is_time_text(spot_s2) and is_time_text(spot_e2)):
            set_status("외환선물 우선시간 2구간은 HH:MM:SS 둘 다 넣거나 둘 다 비우세요", err=True)
            return
        as_time = e_as_time.get().strip()
        if var_as.get() and not is_time_text(as_time):
            set_status("자동종료 시각은 HH:MM:SS 형식으로 입력하세요", err=True)
            return
        try:
            bw_step = parse_balance_step(e_bw_step.get())
        except ValueError as exc:
            set_status(str(exc), err=True)
            return
        if var_bw.get() and bw_step <= 0:
            set_status("잔고감시를 켜려면 비교잔고배수를 1 이상으로 입력하세요", err=True)
            return
        payload: dict[str, Any] = {
            "cmd": "settings_global", "hl_daily_limit_usdc": limit,
            "hl_price_limit_pct": risk_pct, "hl_max_qty_per_order": risk_qty,
            "fx_carry_rate": fx_rate, "eq_carry_rate": eq_rate,
            "fx_fut_start": spot_s, "fx_fut_end": spot_e,
            "fx_fut_start2": spot_s2, "fx_fut_end2": spot_e2,
            "quote_probe": bool(var_probe.get()), "dividend": dividend,
            "quote_lag_limit_s": lag_limit}
        if cb_fx.get():  # 콤보가 비었으면(코어 시세 미접속) 월물 설정은 건드리지 않는다
            payload["fx_futures_code"] = fx_month_code(cb_fx.get())
        for key, r in rows.items():
            payload[key] = {"enabled": bool(r["var"].get()),
                            "path": r["entry"].get().strip()}
        payload["ls_disconnect"] = {k: bool(v.get()) for k, v in dc_vars.items()}
        payload["auto_shutdown"] = {"enabled": bool(var_as.get()), "time": as_time}
        payload["balance_watch"] = {"enabled": bool(var_bw.get()), "step": bw_step}
        payload["quote_symbols"] = {k: bool(v.get()) for k, v in qs_vars.items()}
        send(payload, "저장")

    btn.config(command=do_save)

    # ===== 루프 (네트워크 없음 — 폴링 결과만 읽음) =====
    def _reschedule(fn: Any, ms: int) -> None:
        try:
            root.after(ms, fn)
        except tk.TclError:
            pass

    def drain_results() -> None:
        try:
            while True:
                label, result = results.get_nowait()
                if result is None:
                    set_status(f"{label} 실패 — 코어 미접속", err=True)
                elif not result.get("ok"):
                    set_status(f"{label} 거부 — {'; '.join(result.get('errors', []))}",
                               err=True)
                else:
                    set_status(f"{label}됨")
        except queue.Empty:
            pass
        _reschedule(drain_results, 200)

    def refresh() -> None:
        data = state_box.get("data") or {}
        settings = data.get("settings")
        if isinstance(settings, dict) and not state_box["loaded"]:
            state_box["loaded"] = True  # 최초 1회만 채움(사용자 편집 덮어쓰기 방지)
            e_limit.delete(0, "end")
            e_limit.insert(0, _fmt_amount(float(settings.get("hl_daily_limit_usdc", 0) or 0)))
            e_risk_pct.delete(0, "end")
            e_risk_pct.insert(0, f"{float(settings.get('hl_price_limit_pct', 0) or 0) * 100:g}")
            e_risk_qty.delete(0, "end")
            e_risk_qty.insert(0, f"{float(settings.get('hl_max_qty_per_order', 0) or 0):g}")
            e_fx_rate.delete(0, "end")
            e_fx_rate.insert(0, f"{float(settings.get('fx_carry_rate', 0.010) or 0) * 100:g}")
            e_eq_rate.delete(0, "end")
            e_eq_rate.insert(0, f"{float(settings.get('eq_carry_rate', 0.030) or 0) * 100:g}")
            div = settings.get("dividend") or {}
            for (key, month), ent in e_div.items():
                try:
                    q = float((div.get(key) or {}).get(month, 0.0) or 0.0) * 100
                except (TypeError, ValueError):
                    q = 0.0
                ent.delete(0, "end")
                ent.insert(0, f"{q:g}")
            for entry, key, default in ((e_spot_s, "fx_fut_start", "08:45:00"),
                                        (e_spot_e, "fx_fut_end", "15:45:00"),
                                        (e_spot_s2, "fx_fut_start2", ""),
                                        (e_spot_e2, "fx_fut_end2", "")):
                entry.delete(0, "end")
                entry.insert(0, str(settings.get(key) or default))
            var_probe.set(bool(settings.get("quote_probe", False)))
            e_lag.delete(0, "end")
            e_lag.insert(0, f"{float(settings.get('quote_lag_limit_s', 1.5) or 0):g}")
            for key, r in rows.items():
                snd = settings.get(key) or {}
                r["var"].set(bool(snd.get("enabled", False)))
                r["entry"].delete(0, "end")
                r["entry"].insert(0, str(snd.get("path", "")))
            dc = settings.get("ls_disconnect") or {}
            for key, v in dc_vars.items():
                v.set(bool(dc.get(key, False)))
            a_s = settings.get("auto_shutdown") or {}
            var_as.set(bool(a_s.get("enabled", False)))
            e_as_time.delete(0, "end")
            e_as_time.insert(0, str(a_s.get("time", "") or ""))
            b_w = settings.get("balance_watch") or {}
            var_bw.set(bool(b_w.get("enabled", True)))
            e_bw_step.delete(0, "end")
            e_bw_step.insert(0, str(b_w.get("step", 150)))
        # 시세 구독 종목 — 코어가 자동으로 켠 것(다른 화면의 종목 선택)이 열린 창에도 보이게, 코어
        # 값이 지난번과 다르면 그 종목 체크만 따라간다(사용자가 손대 둔 다른 종목은 안 덮음).
        if isinstance(settings, dict):
            qs = settings.get("quote_symbols") or {}
            changed = quote_symbol_changes(state_box.get("qs_core"), qs)
            for key, on in changed.items():
                if key in qs_vars:
                    qs_vars[key].set(on)
            state_box["qs_core"] = {k: bool(v) for k, v in qs.items()} if isinstance(
                qs, dict) else {}
        # 원달러선물 콤보 — 월물 목록은 시세 접속 뒤에야 오므로 설정값과 따로 채운다. 선택은
        # 최초 1회만 코어가 지금 쓰는 월물로 맞춘다(그 뒤엔 사용자 선택을 덮지 않음).
        fx = (data.get("live") or {}).get("fx_futures") or {}
        months = fx.get("months") or []
        if not fx.get("next_allowed", True):  # 차근은 최근월물 만기 5영업일 전부터(결정 75)
            months = months[:1]
        labels = [fx_month_label(str(m["code"]), int(m["ym"]), i) for i, m in enumerate(months)]
        if labels and state_box.get("fx_labels") != labels:
            state_box["fx_labels"] = labels
            cb_fx.config(values=labels)
        if labels and not state_box.get("fx_loaded"):
            state_box["fx_loaded"] = True
            using = str(fx.get("code") or "")
            cb_fx.set(next((lb for lb in labels if fx_month_code(lb) == using), labels[0]))
        _reschedule(refresh, 500)

    drain_results()
    refresh()
    while True:
        try:
            root.mainloop()
            break
        except KeyboardInterrupt:
            try:
                root.winfo_exists()
            except tk.TclError:
                break


if __name__ == "__main__":
    main()
