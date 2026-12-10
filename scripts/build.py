#!/usr/bin/env python3
"""국내 ETF 구성종목 주간 점검 -> docs/index.html 생성

흐름
  1) etfs.json 에 적힌 ETF 의 구성종목(PDF)을 가져와 data/<티커>/<YYYYMMDD>.csv 로 저장
  2) 직전 스냅샷과 비교 (신규 편입 / 편출 / 비중 변화)
  3) 결과를 정적 HTML(docs/index.html)로 렌더링

데이터 소스
  - pykrx  : KRX 에서 자동 수집. KRX 로그인 필요 -> 환경변수 KRX_ID / KRX_PW (로컬은 .env, Actions 는 Secrets)
  - inbox  : 운용사 사이트에서 받은 엑셀/CSV 를 data/inbox/<티커>_<YYYYMMDD>.csv|xlsx 로 올리면 반영
  두 방식은 같이 써도 됩니다. inbox 파일은 항상 먼저 처리합니다.

사용법
  python scripts/build.py            # 정상 실행
  python scripts/build.py --demo     # 가짜 데이터로 preview.html 생성 (디자인 확인용)
"""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
KST = timezone(timedelta(hours=9))
COLS = ["code", "name", "shares", "amount", "weight"]
TREND_WEEKS = 6  # 추이 표에 보여줄 최근 스냅샷 수

ALIASES = {
    "code": ["종목코드", "단축코드", "티커", "구성종목코드", "코드", "code"],
    "name": ["종목명", "구성종목명", "자산명", "name"],
    "shares": ["계약수", "수량", "주식수", "보유수량", "shares"],
    "amount": ["금액", "평가금액", "amount"],
    "weight": ["비중", "비중(%)", "구성비중", "비율", "weight"],
}


# --------------------------------------------------------------------------
# 데이터 정리
# --------------------------------------------------------------------------
def normalize(df: pd.DataFrame) -> pd.DataFrame:
    """소스마다 다른 컬럼명을 code/name/shares/amount/weight 로 통일."""
    df = df.copy()
    df.columns = [str(c).strip() for c in df.columns]

    rename, used = {}, set()
    for std, names in ALIASES.items():
        for c in df.columns:
            if c in names and c not in rename and std not in used:
                rename[c] = std
                used.add(std)
                break
    df = df.rename(columns=rename)

    if "code" not in df.columns:
        if "name" in df.columns:
            df["code"] = df["name"]
        else:
            df = df.rename(columns={df.columns[0]: "code"})
    if "name" not in df.columns:
        df["name"] = ""

    for c in ("shares", "amount", "weight"):
        if c not in df.columns:
            df[c] = 0
        df[c] = pd.to_numeric(
            df[c].astype(str).str.replace(r"[,%\s]", "", regex=True), errors="coerce"
        ).fillna(0)

    # 비중이 0~1 소수로 오는 경우, 또는 금액만 있는 경우 보정
    total_w = df["weight"].sum()
    if 0 < total_w <= 1.5:
        df["weight"] = df["weight"] * 100
    elif total_w == 0 and df["amount"].sum() > 0:
        df["weight"] = df["amount"] / df["amount"].sum() * 100

    df["code"] = df["code"].astype(str).str.strip()
    df["name"] = df["name"].fillna("").astype(str).str.strip()
    df = df[(df["code"] != "") & (df["code"].str.lower() != "nan")]
    return df[COLS].reset_index(drop=True)


# --------------------------------------------------------------------------
# KRX 로그인 정보
# --------------------------------------------------------------------------
def load_dotenv(path: Path) -> None:
    """로컬 실행용: 프로젝트 루트의 .env (KEY=VALUE) 를 읽는다. 이미 있는 환경변수는 덮어쓰지 않음."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def krx_credentials_ready() -> bool:
    return bool(os.environ.get("KRX_ID")) and bool(os.environ.get("KRX_PW"))


KRX_ERROR_HINTS = {
    "CD007": "KRX 비밀번호 오류 누적으로 계정이 잠겼습니다. data.krx.co.kr 에서 비밀번호를 재설정한 뒤 Secrets 를 갱신하세요.",
    "CD010": "KRX 비밀번호 변경 시기가 지났습니다. KRX 에서 비밀번호를 바꾼 뒤 Secrets 를 갱신하세요.",
    "CD011": "다른 곳에서 같은 계정으로 로그인 중입니다. 다른 브라우저/기기에서 로그아웃한 뒤 다시 실행하세요.",
}


def explain_krx_error(e: Exception) -> str:
    msg = str(e)
    for code, hint in KRX_ERROR_HINTS.items():
        if code in msg:
            return f"{code}: {hint}"
    return ""


# --------------------------------------------------------------------------
# 수집
# --------------------------------------------------------------------------
def fetch_pykrx(ticker: str, ymd: str) -> pd.DataFrame | None:
    from pykrx import stock  # 지연 import: inbox 만 쓸 때는 설치 안 되어도 됨

    try:
        df = stock.get_etf_portfolio_deposit_file(ticker, ymd)
    except TypeError:  # 버전에 따라 날짜 인자가 없을 수 있음
        df = stock.get_etf_portfolio_deposit_file(ticker)
    if df is None or len(df) == 0:
        return None
    df = df.reset_index()
    df = df.rename(columns={df.columns[0]: "code"})
    df = normalize(df)
    return fill_names(df)


def fill_names(df: pd.DataFrame) -> pd.DataFrame:
    """종목명이 비어 있으면 pykrx 로 보충 (실패하면 코드를 그대로 이름으로 사용)."""
    if (df["name"] != "").all():
        return df
    try:
        from pykrx import stock

        for i, row in df.iterrows():
            if row["name"]:
                continue
            name = ""
            if re.fullmatch(r"\d{6}", row["code"]):
                name = stock.get_market_ticker_name(row["code"]) or ""
                if not isinstance(name, str):
                    name = ""
            df.at[i, "name"] = name or row["code"]
    except Exception as e:  # noqa: BLE001
        print(f"  ! 종목명 보충 실패: {e}")
        df["name"] = df.apply(lambda r: r["name"] or r["code"], axis=1)
    return df


def fetch_latest_pykrx(ticker: str, today: datetime):
    """오늘부터 최대 8일 전까지 거슬러 올라가며 가장 최근 영업일 데이터를 찾는다."""
    for back in range(0, 8):
        d = today - timedelta(days=back)
        if d.weekday() >= 5:
            continue
        ymd = d.strftime("%Y%m%d")
        df = fetch_pykrx(ticker, ymd)
        if df is not None and len(df):
            return ymd, df
    return None, None


def read_table(path: Path) -> pd.DataFrame:
    if path.suffix.lower() in (".xlsx", ".xls"):
        return pd.read_excel(path, dtype=str)
    for enc in ("utf-8-sig", "cp949"):
        try:
            return pd.read_csv(path, encoding=enc, dtype=str)
        except UnicodeDecodeError:
            continue
    raise ValueError(f"인코딩을 읽을 수 없습니다: {path}")


def ingest_inbox(data_dir: Path, ticker: str) -> list[str]:
    """data/inbox/<티커>_<YYYYMMDD>.(csv|xlsx) 를 스냅샷으로 변환."""
    added = []
    inbox = data_dir / "inbox"
    if not inbox.exists():
        return added
    for p in sorted(inbox.glob(f"{ticker}_*")):
        m = re.search(r"_(\d{8})\.(csv|xlsx|xls)$", p.name, re.I)
        if not m:
            continue
        ymd = m.group(1)
        try:
            df = fill_names(normalize(read_table(p)))
            save_snapshot(data_dir, ticker, ymd, df)
            added.append(ymd)
            print(f"  inbox -> {ticker}/{ymd}.csv ({len(df)}종목)")
        except Exception as e:  # noqa: BLE001
            print(f"  ! inbox 파일 처리 실패 {p.name}: {e}")
    return added


# --------------------------------------------------------------------------
# 저장 / 로드
# --------------------------------------------------------------------------
def save_snapshot(data_dir: Path, ticker: str, ymd: str, df: pd.DataFrame) -> None:
    d = data_dir / ticker
    d.mkdir(parents=True, exist_ok=True)
    df.to_csv(d / f"{ymd}.csv", index=False, encoding="utf-8-sig")


def list_snapshots(data_dir: Path, ticker: str) -> list[str]:
    d = data_dir / ticker
    if not d.exists():
        return []
    return sorted(p.stem for p in d.glob("*.csv") if re.fullmatch(r"\d{8}", p.stem))


def load_snapshot(data_dir: Path, ticker: str, ymd: str) -> pd.DataFrame:
    df = pd.read_csv(data_dir / ticker / f"{ymd}.csv", dtype={"code": str}, encoding="utf-8-sig")
    df["name"] = df["name"].fillna("")
    return df


def etf_display_name(etf: dict) -> str:
    if etf.get("name"):
        return etf["name"]
    try:
        from pykrx import stock

        n = stock.get_etf_ticker_name(etf["ticker"])
        if isinstance(n, str) and n:
            return n
    except Exception:  # noqa: BLE001
        pass
    return etf["ticker"]


# --------------------------------------------------------------------------
# 비교
# --------------------------------------------------------------------------
def compare(cur: pd.DataFrame, prev: pd.DataFrame | None, thr: float) -> pd.DataFrame:
    if prev is None:
        out = cur.copy()
        out["name_p"] = ""
        out["weight_p"] = 0.0
        out["status"] = "none"
        out["delta"] = 0.0
        return out

    m = cur.merge(prev, on="code", how="outer", suffixes=("", "_p"), indicator=True)
    m["name"] = m["name"].fillna(m["name_p"])
    for c in ("weight", "weight_p", "shares", "shares_p"):
        m[c] = m[c].fillna(0.0)
    m["delta"] = m["weight"] - m["weight_p"]

    def status(r):
        if r["_merge"] == "left_only":
            return "new"
        if r["_merge"] == "right_only":
            return "out"
        if r["delta"] >= thr:
            return "up"
        if r["delta"] <= -thr:
            return "down"
        return "same"

    m["status"] = m.apply(status, axis=1)
    return m


# --------------------------------------------------------------------------
# HTML
# --------------------------------------------------------------------------
CSS = """
:root{
  --bg:#f2f4f7; --panel:#ffffff; --ink:#18232f; --sub:#5d6b7a; --line:#dde2e8;
  --up:#d1322c; --up-bg:#fbe9e8; --down:#1f5fc4; --down-bg:#e6eefb;
  --new:#0e7a5f; --new-bg:#def3ec; --out:#6b4aa8; --out-bg:#ece6f6; --bar:#b9c6d6;
}
@media (prefers-color-scheme:dark){
  :root{
    --bg:#11171d; --panel:#18212a; --ink:#e6ebf0; --sub:#93a0ae; --line:#2a3541;
    --up:#ff6b64; --up-bg:#3a1f1f; --down:#6aa3ff; --down-bg:#1b2b45;
    --new:#4cd1a6; --new-bg:#15332b; --out:#b69cf0; --out-bg:#2a2340; --bar:#3a4a5c;
  }
}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{margin:0;background:var(--bg);color:var(--ink);line-height:1.55;
  font-family:Pretendard,"Apple SD Gothic Neo","Malgun Gothic","Noto Sans KR",system-ui,sans-serif}
main{max-width:980px;margin:0 auto;padding:32px 20px 64px}
h1{font-size:1.5rem;margin:0 0 4px;letter-spacing:-.01em}
h2{font-size:1.2rem;margin:0}
h3{font-size:1rem;margin:28px 0 10px}
.lead{color:var(--sub);margin:0 0 28px;font-size:.92rem}
.etf{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:22px 22px 26px;margin-bottom:28px}
.etf header{display:flex;flex-wrap:wrap;align-items:baseline;gap:6px 14px}
.code{color:var(--sub);font-variant-numeric:tabular-nums}
.dates{color:var(--sub);font-size:.88rem;margin:4px 0 14px}
.summary{display:flex;flex-wrap:wrap;gap:8px 22px;margin:0 0 6px;padding:0;list-style:none;font-size:.95rem}
.summary b{font-variant-numeric:tabular-nums;font-size:1.05rem}
.notice{background:var(--up-bg);color:var(--up);border-radius:6px;padding:10px 12px;margin:12px 0;font-size:.9rem}
.scroll{overflow-x:auto}
table{width:100%;border-collapse:collapse;font-size:.92rem;font-variant-numeric:tabular-nums}
th,td{padding:8px 10px;border-bottom:1px solid var(--line);text-align:right;white-space:nowrap}
th:first-child,td:first-child{text-align:left}
th{font-weight:600;color:var(--sub);font-size:.84rem}
td.name{white-space:normal;min-width:150px}
td.name small{color:var(--sub);margin-left:6px}
.tag{display:inline-block;padding:1px 8px;border-radius:99px;font-size:.8rem;font-weight:600}
.tag.new{color:var(--new);background:var(--new-bg)}
.tag.out{color:var(--out);background:var(--out-bg)}
.tag.up{color:var(--up);background:var(--up-bg)}
.tag.down{color:var(--down);background:var(--down-bg)}
.pos{color:var(--up)} .neg{color:var(--down)} .zero{color:var(--sub)}
td.w{min-width:170px}
.wcell{display:flex;align-items:center;justify-content:flex-end;gap:8px}
.bar{display:block;height:6px;border-radius:3px;background:var(--bar);flex:none}
details summary{cursor:pointer;font-weight:600;margin:28px 0 10px}
details summary:focus-visible{outline:2px solid var(--down);outline-offset:3px}
.empty{color:var(--sub);margin:6px 0}
footer{color:var(--sub);font-size:.82rem;margin-top:8px}
@media (max-width:560px){main{padding:20px 12px 48px}.etf{padding:16px 12px 20px}}
"""

TAG_LABEL = {"new": "신규 편입", "out": "편출", "up": "비중 확대", "down": "비중 축소"}


def esc(x) -> str:
    return html.escape(str(x))


def ymd_fmt(ymd: str) -> str:
    return f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:]}"


def w_fmt(x: float) -> str:
    return f"{x:.2f}%"


def delta_html(x: float) -> str:
    if abs(x) < 0.005:
        return '<span class="zero">0.00%p</span>'
    cls = "pos" if x > 0 else "neg"
    return f'<span class="{cls}">{x:+.2f}%p</span>'


def code_label(code: str, name: str) -> str:
    if name and name != code:
        return f'{esc(name)}<small>{esc(code)}</small>'
    return esc(code)


def render_etf(etf, name, snaps, cmp_df, cur_date, prev_date, trend, thr, warning):
    h = [f'<section class="etf" id="etf-{esc(etf["ticker"])}">']
    h.append(f'<header><h2>{esc(name)}</h2><span class="code">{esc(etf["ticker"])}</span></header>')

    if cur_date is None:
        h.append('<p class="empty">저장된 데이터가 없습니다.</p>')
        if warning:
            h.append(f'<div class="notice">{esc(warning)}</div>')
        h.append("</section>")
        return "\n".join(h)

    if prev_date:
        h.append(f'<p class="dates">기준일 {ymd_fmt(cur_date)}, 비교일 {ymd_fmt(prev_date)}</p>')
    else:
        h.append(f'<p class="dates">기준일 {ymd_fmt(cur_date)}. 비교할 이전 데이터가 아직 없습니다.</p>')
    if warning:
        h.append(f'<div class="notice">{esc(warning)}</div>')

    counts = cmp_df["status"].value_counts().to_dict()
    if prev_date:
        h.append(
            '<ul class="summary">'
            f'<li>신규 편입 <b>{counts.get("new", 0)}</b></li>'
            f'<li>편출 <b>{counts.get("out", 0)}</b></li>'
            f'<li>비중 확대 <b>{counts.get("up", 0)}</b></li>'
            f'<li>비중 축소 <b>{counts.get("down", 0)}</b></li>'
            f'<li>보유 종목 <b>{int((cmp_df["status"] != "out").sum())}</b></li>'
            "</ul>"
        )

        # 변동 내역
        h.append(f"<h3>변동 내역 (비중 변화 {thr:g}%p 이상)</h3>")
        ch = cmp_df[cmp_df["status"].isin(["new", "out", "up", "down"])].copy()
        if ch.empty:
            h.append('<p class="empty">기준 이상으로 달라진 종목이 없습니다.</p>')
        else:
            ch["abs"] = ch["delta"].abs()
            ch = ch.sort_values("abs", ascending=False)
            h.append('<div class="scroll"><table><thead><tr><th>종목</th><th>구분</th>'
                     "<th>비교일 비중</th><th>기준일 비중</th><th>변화</th></tr></thead><tbody>")
            for _, r in ch.iterrows():
                h.append(
                    f'<tr><td class="name">{code_label(r["code"], r["name"])}</td>'
                    f'<td><span class="tag {r["status"]}">{TAG_LABEL[r["status"]]}</span></td>'
                    f'<td>{w_fmt(r["weight_p"])}</td><td>{w_fmt(r["weight"])}</td>'
                    f'<td>{delta_html(r["delta"])}</td></tr>'
                )
            h.append("</tbody></table></div>")

    # 최근 추이
    if trend is not None and len(trend.columns) >= 2:
        h.append("<h3>상위 10종목 비중 추이</h3>")
        h.append('<div class="scroll"><table><thead><tr><th>종목</th>')
        for c in trend.columns:
            h.append(f"<th>{ymd_fmt(c)[2:]}</th>")
        h.append("</tr></thead><tbody>")
        for (code, nm), row in trend.iterrows():
            h.append(f'<tr><td class="name">{code_label(code, nm)}</td>')
            for v in row:
                h.append(f"<td>{'-' if pd.isna(v) else w_fmt(v)}</td>")
            h.append("</tr>")
        h.append("</tbody></table></div>")

    # 전체 구성종목
    held = cmp_df[cmp_df["status"] != "out"].sort_values("weight", ascending=False)
    maxw = max(held["weight"].max(), 0.01) if len(held) else 1
    h.append(f'<details open><summary>전체 구성종목 ({len(held)})</summary>')
    h.append('<div class="scroll"><table><thead><tr><th>종목</th><th>비중</th>'
             "<th>수량</th><th>전 비교일 대비</th></tr></thead><tbody>")
    for _, r in held.iterrows():
        bar = f'<span class="bar" style="width:{r["weight"] / maxw * 100:.0f}px"></span>'
        d = delta_html(r["delta"]) if prev_date and r["status"] != "new" else (
            '<span class="tag new">신규</span>' if prev_date else "-")
        h.append(
            f'<tr><td class="name">{code_label(r["code"], r["name"])}</td>'
            f'<td class="w"><span class="wcell">{bar}{w_fmt(r["weight"])}</span></td>'
            f'<td>{r["shares"]:,.0f}</td><td>{d}</td></tr>'
        )
    h.append("</tbody></table></div></details>")
    h.append("</section>")
    return "\n".join(h)


def render_page(sections: list[str], generated: str) -> str:
    return f"""<!doctype html>
<html lang="ko">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>ETF 구성종목 주간 점검</title>
<link rel="stylesheet" href="https://cdn.jsdelivr.net/gh/orioncactus/pretendard@v1.3.9/dist/web/static/pretendard.min.css">
<style>{CSS}</style>
</head>
<body>
<main>
<h1>ETF 구성종목 주간 점검</h1>
<p class="lead">한국 시장 관례에 맞춰 비중이 늘면 빨강, 줄면 파랑으로 표시합니다.</p>
{chr(10).join(sections)}
<footer>생성 시각 {esc(generated)} (KST)</footer>
</main>
</body>
</html>
"""


# --------------------------------------------------------------------------
# 메인 흐름
# --------------------------------------------------------------------------
def run(data_dir: Path, out_path: Path, config: dict, offline: bool = False) -> None:
    thr = float(config.get("change_threshold", 0.3))
    now = datetime.now(KST)
    sections, problems = [], []

    for etf in config["etfs"]:
        t = etf["ticker"]
        print(f"[{t}]")
        warning = ""

        ingest_inbox(data_dir, t)

        if not offline and etf.get("source", "pykrx") == "pykrx" and not krx_credentials_ready():
            warning = ("KRX_ID / KRX_PW 가 설정되지 않아 KRX 에서 수집하지 못했습니다. "
                       "저장소 Secrets 에 등록하세요 (README 참고).")
            print("  ! KRX_ID / KRX_PW 환경변수가 없습니다. 수집을 건너뜁니다.")
        elif not offline and etf.get("source", "pykrx") == "pykrx":
            try:
                ymd, df = fetch_latest_pykrx(t, now)
                if df is None:
                    warning = "KRX 에서 구성종목을 가져오지 못했습니다. 아래는 마지막으로 저장된 데이터입니다."
                else:
                    save_snapshot(data_dir, t, ymd, df)
                    print(f"  pykrx -> {t}/{ymd}.csv ({len(df)}종목)")
            except Exception as e:  # noqa: BLE001
                hint = explain_krx_error(e)
                warning = (f"수집 중 오류가 발생했습니다 ({type(e).__name__}). "
                           + (hint + " " if hint else "")
                           + "아래는 마지막으로 저장된 데이터입니다.")
                print(f"  ! pykrx 실패: {e}")
        if warning:
            problems.append(f"{t}: {warning}")

        snaps = list_snapshots(data_dir, t)
        name = etf_display_name(etf) if not offline else (etf.get("name") or t)
        if not snaps:
            sections.append(render_etf(etf, name, snaps, None, None, None, None, thr, warning))
            continue

        cur_date = snaps[-1]
        prev_date = snaps[-2] if len(snaps) >= 2 else None
        cur = load_snapshot(data_dir, t, cur_date)
        prev = load_snapshot(data_dir, t, prev_date) if prev_date else None
        cmp_df = compare(cur, prev, thr)

        # 상위 10종목 추이
        trend = None
        recent = snaps[-TREND_WEEKS:]
        if len(recent) >= 2:
            top = cur.sort_values("weight", ascending=False).head(10)
            frames = {}
            for d in recent:
                s = load_snapshot(data_dir, t, d).set_index("code")["weight"]
                frames[d] = s
            tr = pd.DataFrame(frames).reindex(top["code"])
            tr.index = pd.MultiIndex.from_arrays([top["code"].values, top["name"].values])
            trend = tr

        sections.append(render_etf(etf, name, snaps, cmp_df, cur_date, prev_date, trend, thr, warning))

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(render_page(sections, now.strftime("%Y-%m-%d %H:%M")), encoding="utf-8")
    print(f"-> {out_path}")

    # GitHub Actions 화면에 경고로 표시
    for p in problems:
        print(f"::warning::{p}")


def make_demo(data_dir: Path) -> dict:
    """디자인 확인용 가짜 스냅샷 3주치."""
    import random

    random.seed(7)
    base = [(f"{100000 + i * 137:06d}", f"샘플종목{i + 1}") for i in range(14)]
    weights = {c: random.uniform(2, 14) for c, _ in base}
    dates = ["20261119", "20261126", "20261203", "20261210"]
    for k, d in enumerate(dates):
        rows = []
        pool = base[: 12 + (k % 3)]  # 주마다 편입/편출 발생
        for c, n in pool:
            weights[c] = max(0.3, weights[c] + random.uniform(-1.2, 1.2))
            rows.append([c, n, int(random.uniform(1e3, 5e4)), 0, weights[c]])
        df = pd.DataFrame(rows, columns=COLS)
        df["weight"] = df["weight"] / df["weight"].sum() * 100
        save_snapshot(data_dir, "999999", d, df)
    return {"change_threshold": 0.5, "etfs": [{"ticker": "999999", "name": "데모 ETF"}]}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--demo", action="store_true", help="가짜 데이터로 preview.html 생성")
    ap.add_argument("--offline", action="store_true", help="수집 없이 저장된 데이터로만 HTML 생성")
    args = ap.parse_args()

    if args.demo:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = make_demo(Path(tmp))
            run(Path(tmp), ROOT / "preview.html", cfg, offline=True)
        return 0

    load_dotenv(ROOT / ".env")  # pykrx 는 import 시점에 KRX_ID/KRX_PW 로 로그인하므로 먼저 읽어 둔다
    config = json.loads((ROOT / "etfs.json").read_text(encoding="utf-8"))
    run(ROOT / "data", ROOT / "docs" / "index.html", config, offline=args.offline)
    return 0


if __name__ == "__main__":
    sys.exit(main())
