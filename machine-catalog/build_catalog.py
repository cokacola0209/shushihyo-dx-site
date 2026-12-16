#!/usr/bin/env python3
"""機種データベース（機種名カタログ）の生成スクリプト。

都道府県公安委員会が公開している検定遊技機の一覧・告示 (PDF) を読み取り、
アプリが読む machine_catalog.json を作る。扱うのは機種名・種別・メーカー・
検定日だけ（公開されている事実情報のみ）。

使い方:
    pip install pypdf
    python build_catalog.py --out machine_catalog.json

    # ネットに出ず、手元のPDFだけで作る（テスト用）
    python build_catalog.py --pdf-dir ./pdfs --no-fetch --out machine_catalog.json

手直しは overrides.json に書く（このスクリプトと同じフォルダ）:
    {
      "rename": {"LBTCSF4": "L本来の機種名"},   # 整形後の名前 → 正しい名前
      "hide":   ["Pいらない機種"]               # 候補に出さない機種（整形後の名前）
    }
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import pathlib
import re
import sys
import time
import urllib.parse
import urllib.request

SCHEMA_VERSION = 1
USER_AGENT = "shushihyo-machine-catalog/1.0 (weekly; public kentei list reader)"

# 情報源1: 静岡県警察「検定遊技機一覧表の公表」。年度ごとのPDFへのリンクが並ぶ。
# 2023年4月以降を担当（毎週の更新はここから取る）。
SHIZUOKA_INDEX = "https://www.pref.shizuoka.jp/police/shinse/seikatsu/fueiho/yugiki.html"

# 情報源2: 岡山県警察の月別告示PDF。静岡に無い 2020年1月〜2023年3月を担当。
# 過去分で内容が変わらないので、一度読めば取り直さない。
OKAYAMA_INDEX = "https://www.pref.okayama.jp/page/520070.html"
OKAYAMA_FROM = (2020, 1)
OKAYAMA_TO = (2023, 3)

KIND = r"(ぱ\s*ち\s*ん\s*こ\s*遊\s*技\s*機|回\s*胴\s*式\s*遊\s*技\s*機)"
ROW = re.compile(
    r"^\s*(\d+)\s+(.+?)\s*" + KIND + r"\s*(.*?)\s+(申請者に同じ|\S+)\s+"
    r"第\s*(\S+?)\s*号\s+令\s*和\s*(\d+)\s*年\s*(\d+)\s*月\s*(\d+)\s*日"
)


# ---------------------------------------------------------------- 取得


def fetch(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=60) as res:
        return res.read()


def fetch_shizuoka_pdfs(pdf_dir: pathlib.Path, done: set[str]) -> None:
    """一覧ページに載っているPDFを取得する。年度が終わったファイルは内容が
    変わらないので、読み取り済みなら取り直さない（進行中の年度だけ毎回取る）。"""
    html = fetch(SHIZUOKA_INDEX).decode("utf-8", "replace")
    links = sorted(set(re.findall(r'href="([^"]*kenteiyugiki[^"]*\.pdf)"', html)))
    if not links:
        raise SystemExit("一覧ページにPDFのリンクが見つかりません（ページ構成が変わった可能性）")
    pdf_dir.mkdir(parents=True, exist_ok=True)
    # ファイル名が毎月変わる「進行中の年度」を見分ける: 終了日が 0331 でないもの。
    for link in links:
        url = urllib.parse.urljoin(SHIZUOKA_INDEX, link)
        name = "shizuoka_" + url.rsplit("/", 1)[-1]
        m = re.match(r"shizuoka_(\d{8})-(\d{8})kentei", name)
        if m:
            finished = m.group(2).endswith("0331")
            # 進行中の年度は、開始日だけの名前で上書き保存する（古い版を残さない）。
            name = f"shizuoka_{m.group(1)}.pdf" if not finished else name
            if finished and (name in done or (pdf_dir / name).exists()):
                continue
        time.sleep(1.5)  # 相手サーバーに負荷をかけない
        (pdf_dir / name).write_bytes(fetch(url))
        print("fetched", name, file=sys.stderr)


def fetch_okayama_pdfs(pdf_dir: pathlib.Path, done: set[str]) -> None:
    """岡山の月別PDFのうち、対象期間でまだ読んでいない月だけ取得する。"""
    html = fetch(OKAYAMA_INDEX).decode("utf-8", "replace")
    html = to_halfwidth(html)
    pdf_dir.mkdir(parents=True, exist_ok=True)
    found = 0
    for href, label in re.findall(r'<a[^>]+href="([^"]+_misc\.pdf)"[^>]*>(.*?)</a>', html, re.S):
        text = re.sub(r"<[^>]+>|\s+", "", label)
        m = re.search(r"(令和|平成)(元|\d+)年(\d+)月", text)
        if not m:
            continue
        n = 1 if m.group(2) == "元" else int(m.group(2))
        year = (2018 if m.group(1) == "令和" else 1988) + n
        ym = (year, int(m.group(3)))
        if not (OKAYAMA_FROM <= ym <= OKAYAMA_TO):
            continue
        found += 1
        name = f"okayama_{ym[0]}{ym[1]:02d}.pdf"
        if name in done or (pdf_dir / name).exists():
            continue
        time.sleep(1.5)
        (pdf_dir / name).write_bytes(fetch(urllib.parse.urljoin(OKAYAMA_INDEX, href)))
        print("fetched", name, file=sys.stderr)
    if found == 0:
        raise SystemExit("岡山の一覧ページから対象月のPDFが見つかりません（ページ構成が変わった可能性）")


# ---------------------------------------------------------------- 読み取り

DATE = re.compile(r"令\s*和\s*(\d+|元)\s*年\s*(\d+)\s*月\s*(\d+)\s*日")
# 岡山: 列は2つ以上の空白で区切られる（型式名の中の空白は全角なので割れない）。
OKA_ROW = re.compile(KIND + r"\s{2,}(\S.*?)\s{2,}(\S.*?)\s{2,}[0-9A-Z０-９Ａ-Ｚ]{4,}")


def _iso(m: re.Match) -> str:
    n = 1 if m.group(1) == "元" else int(m.group(1))
    return f"{2018 + n}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"


# 行末で「…3月27」まで出て「日」が次の行に折り返す書式がある。
DATE_CUT = re.compile(r"令\s*和\s*(\d+|元)\s*年\s*(\d+)\s*月\s*(\d+)\s*$")
COMPANY = re.compile(r"株式会社|有限会社|合同会社|合資会社")


def parse_okayama_pdf(path: pathlib.Path) -> tuple[list[dict], list[str]]:
    import pypdf

    rows, bad = [], []
    notice_date = None  # 行に日付が無い書式では、告示の日付を使う
    for page in pypdf.PdfReader(str(path)).pages:
        lines = page.extract_text(extraction_mode="layout").split("\n")
        for i, line in enumerate(lines):
            d = DATE.search(line) or DATE_CUT.search(line.rstrip())
            m = OKA_ROW.search(line)
            kind = type_name = maker = None
            if m:
                kind, type_name, maker = m.group(1), m.group(2), m.group(3)
            elif (k := re.search(KIND, line)) and "種類" not in line:
                # 型式名や製造業者名が次の行へ折り返す書式（申請者欄が複数行のとき）。
                # この行と次の行の列から、会社名らしいものを製造業者、それ以外を
                # 型式名として拾う。
                after = re.split(r" {2,}", line[k.end():].strip())
                nxt = re.split(r" {2,}", lines[i + 1].strip())[1:] if i + 1 < len(lines) else []
                cands = [
                    c.strip()
                    for c in after + nxt
                    if c.strip()
                    and not re.search(r"年間|公示|検定の日|令\s*和", c)
                    and not re.fullmatch(r"[0-9A-Z０-９Ａ-Ｚ]{4,}", c.strip())
                ]
                names = [c for c in cands if not COMPANY.search(c)]
                makers = [c for c in cands if COMPANY.search(c)]
                if names:
                    kind, type_name = k.group(1), names[0]
                    maker = makers[0] if makers else ""
            if kind is None:
                if d:
                    notice_date = _iso(d)
                if re.search(KIND, line) and "種類" not in line:
                    bad.append(line.strip())
                continue
            date = _iso(d) if d else notice_date
            if date is None:
                bad.append(line.strip())
                continue
            rows.append(
                {
                    "kind": "p" if kind.startswith("ぱ") else "s",
                    "maker": re.sub(r"\s+", "", to_halfwidth(maker)),
                    "type_name": type_name.strip(),
                    "date": date,
                }
            )
    return rows, bad


def parse_shizuoka_pdf(path: pathlib.Path) -> tuple[list[dict], list[str]]:
    import pypdf

    rows, bad = [], []
    for page in pypdf.PdfReader(str(path)).pages:
        for line in page.extract_text(extraction_mode="layout").split("\n"):
            m = ROW.match(line)
            if not m:
                if re.match(r"^\s*\d+\s+\S", line):
                    bad.append(line.strip())
                continue
            year = 2018 + int(m.group(7))  # 令和N年 = 2018+N
            rows.append(
                {
                    "kind": "p" if m.group(3).startswith("ぱ") else "s",
                    "maker": re.sub(r"\s+", "", to_halfwidth(m.group(2))),
                    "type_name": m.group(4).strip(),
                    "date": f"{year}-{int(m.group(8)):02d}-{int(m.group(9)):02d}",
                }
            )
    return rows, bad


# ---------------------------------------------------------------- 名前の整形


def to_halfwidth(s: str) -> str:
    """全角英数記号を半角に（ローマ数字 Ⅵ などは NFKC だと VI になり、末尾の
    仕様記号と区別できなくなるので、NFKC は使わず全角ASCIIだけを変換する）。"""
    out = []
    for ch in s:
        o = ord(ch)
        if 0xFF01 <= o <= 0xFF5E:
            out.append(chr(o - 0xFEE0))
        elif ch == "　":
            out.append(" ")
        else:
            out.append(ch)
    return re.sub(r"\s+", " ", "".join(out)).strip()


# 先頭の種別記号（P / PA / e / S / L / LB など）。そのまま残す。
PREFIX = re.compile(r"^(?:[PeSL][AFB]?(?![a-z]))")
TOKEN = re.compile(r"(?<![A-Z])[A-Z][A-Z0-9]*$")
ATTACHED = re.compile(r"(?<=[^\x00-\x7F0-9]|\d)(?<![A-Z])[A-Z][A-Z0-9]{0,3}$")


def _title_ok(s: str) -> bool:
    s = s.strip(" /-._")
    if len(s) < 2:
        return False
    return len(s) >= 4 or any(ord(c) > 0x7F for c in s)


def strip_spec_code(title: str) -> str:
    """末尾の仕様記号（例: 犬夜叉2FK の FK）を落とす。タイトルの数字は残す。"""
    t = title
    # 末尾の英字始まりの塊を1つ落とす。タイトルが無くなる切り方は避け、
    # より右側（短い塊）で切り直す。
    for m in re.finditer(r"(?<![A-Z])[A-Z]", t):
        if not TOKEN.match(t, m.start()) and not re.fullmatch(r"[A-Z][A-Z0-9]*", t[m.start():]):
            continue
        head = t[: m.start()]
        if _title_ok(head):
            t = head
            break
    else:
        return title
    # 「L5-S」「FH-SH」のようにハイフンで2つに分かれた記号の前半も落とす。
    if t.endswith("-"):
        head = t[:-1]
        m = ATTACHED.search(head)
        if m and _title_ok(head[: m.start()]):
            t = head[: m.start()]
        else:
            t = head
    return t.rstrip(" /-._")


def display_name(type_name: str) -> str:
    s = to_halfwidth(type_name)
    m = PREFIX.match(s)
    prefix = m.group(0) if m else ""
    rest = s[len(prefix):]
    # 「L/いざ番長/SB8」「L 防振り FN」のような区切りは詰める。
    rest = rest.lstrip(" /")
    rest = strip_spec_code(rest)
    rest = rest.replace("/", " ").strip()
    rest = re.sub(r"\s+", " ", rest)
    # 仕様記号の前に付いていた区切り（全角・各種ハイフン）が残ったら落とす。
    rest = rest.rstrip(" -‐‑–—－")
    return prefix + rest


# ---------------------------------------------------------------- 組み立て


def build(rows: list[dict], overrides: dict) -> list[dict]:
    rename = overrides.get("rename", {})
    hide = set(overrides.get("hide", []))
    merged: dict[tuple[str, str], dict] = {}
    for r in rows:
        name = display_name(r["type_name"])
        name = rename.get(name, name)
        if not name or name in hide:
            continue
        key = (r["kind"], name)
        cur = merged.get(key)
        # スペック違い（甘デジ版など）は同じ名前にまとまる。検定日は最初のもの。
        if cur is None or r["date"] < cur["d"]:
            merged[key] = {"n": name, "k": r["kind"], "m": r["maker"], "d": r["date"]}
    return sorted(merged.values(), key=lambda e: (e["d"], e["k"], e["n"]))


def main() -> None:
    here = pathlib.Path(__file__).resolve().parent
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(here / "machine_catalog.json"))
    ap.add_argument("--pdf-dir", default=str(here / "pdfs"))
    ap.add_argument("--no-fetch", action="store_true", help="ネットから取得しない")
    args = ap.parse_args()

    pdf_dir = pathlib.Path(args.pdf_dir)
    # 読み取り済みの行の控え。年度・月が終わったPDFは内容が変わらないので、
    # 一度読んだらここから使い、次回以降は取り直さない（相手サーバーへの配慮と、
    # 過去のPDFが公開終了になっても機種が消えないようにするため）。
    rows_path = here / "rows.json"
    store: dict[str, list[dict]] = (
        json.loads(rows_path.read_text("utf-8")) if rows_path.exists() else {}
    )

    if not args.no_fetch:
        fetch_shizuoka_pdfs(pdf_dir, set(store))
        fetch_okayama_pdfs(pdf_dir, set(store))

    bad: list[str] = []
    for pdf in sorted(pdf_dir.glob("*.pdf")):
        parse = parse_okayama_pdf if pdf.name.startswith("okayama_") else parse_shizuoka_pdf
        r, b = parse(pdf)
        bad += [f"{pdf.name}: {x}" for x in b]
        if r:
            store[pdf.name] = r
    rows = [r for name in sorted(store) for r in store[name]]
    if not rows:
        raise SystemExit("PDFから1件も読み取れませんでした")
    # 読めない行が多いのは書式変更のサイン。壊れたデータを配信しないよう止める。
    if len(bad) > max(5, len(rows) * 0.05):
        raise SystemExit(f"読み取れない行が多すぎます（{len(bad)}行）。例: {bad[:3]}")
    for x in bad:
        print("読み取れない行:", x[:120], file=sys.stderr)
    rows_path.write_text(
        json.dumps(store, ensure_ascii=False, separators=(",", ":"), sort_keys=True), "utf-8"
    )

    ov_path = here / "overrides.json"
    overrides = json.loads(ov_path.read_text("utf-8")) if ov_path.exists() else {}
    machines = build(rows, overrides)

    out = pathlib.Path(args.out)
    prev = json.loads(out.read_text("utf-8")) if out.exists() else {}
    # 件数が大きく減るのは取得失敗のサイン。前回より1割以上減ったら止める。
    if prev.get("machines") and len(machines) < len(prev["machines"]) * 0.9:
        raise SystemExit(
            f"機種数が急減しました（{len(prev['machines'])} → {len(machines)}）。配信を止めます"
        )
    if prev.get("machines") == machines:
        print("変更なし", file=sys.stderr)
        return
    today = dt.date.today()
    data = {
        "schemaVersion": SCHEMA_VERSION,
        # アプリは dataVersion が大きい方を使う。内容が変わった日の通し日数。
        "dataVersion": max(today.toordinal(), int(prev.get("dataVersion", 0)) + 1),
        "updatedAt": today.isoformat(),
        "note": "機種名カタログ。出典: 都道府県公安委員会の検定遊技機一覧（公開情報）。"
        "n=機種名 k=種別(p=パチンコ,s=スロット) m=メーカー d=検定日。",
        "machines": machines,
    }
    out.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), "utf-8")
    print(f"{len(machines)}機種を書き出しました（読み取れない行 {len(bad)}）", file=sys.stderr)


if __name__ == "__main__":
    main()
