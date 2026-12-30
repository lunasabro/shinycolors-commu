"""コミュ本文のフォルダから、サイトの「スクショで探す」用の索引 commu_index.json を作る。

  python scripts/build_commu_index.py 本文フォルダ [-o commu_index.json] [--force]

本文はそのまま公開しない。台詞を3文字ずつに区切り、それぞれを18ビットの値に変えた集合だけを書き出す。
値は多くの3文字で重なるので、索引から本文を組み立て直すのは難しい（不可能ではない）。
区切り方と値の計算は assets/shot-search.js と同じでなければならない。

本文ファイルの1行目は「# <id>」か「# <id>|<タイトル>」。以前の「# 種別|名前|実装日[|タイトル]」は、
当てはまる ID が1つだけなら読み替える。索引が0件になるか、前回の半分未満に減るときは書き換えない（--force で回避）。
"""
import argparse
import base64
import glob
import os
import re
import sys
import unicodedata

from common import DATA_DIR, MASTER, dump_json, iso, load_json, load_yaml, normalize_title
from commu_text import read_text

BITS = 18
N = 3
KEEP = re.compile(r"[^ぁ-ゖァ-ヺー々〆一-鿿a-z0-9]")


def norm(s):
    return KEEP.sub("", unicodedata.normalize("NFKC", s).lower())


def fnv1a(s):
    h = 0x811C9DC5
    for ch in s:
        h ^= ord(ch)
        h = (h * 0x01000193) & 0xFFFFFFFF
    return h


def grams(text):
    t = norm(text)
    return sorted({fnv1a(t[i:i + N]) & ((1 << BITS) - 1) for i in range(len(t) - N + 1)})


def load_items(data_path):
    """data.json と data/*.yaml にある行を {id: (種別, 名前, 実装日)} にまとめる"""
    items = {}
    for name in ("cards.yaml", "scenarios.yaml"):
        for x in load_yaml(DATA_DIR / name, default=[]):
            items[x["id"]] = (x["kind"], normalize_title(x["name"]), iso(x.get("date")))
    data = load_json(data_path)
    if data is None:
        sys.exit(f"{data_path} がありません")
    c = {k: i for i, k in enumerate(data["cols"])}
    if "id" not in c:
        sys.exit(f"{data_path} に id 列がありません")
    for r in data["rows"]:
        items[r[c["id"]]] = (r[c["kind"]], normalize_title(r[c["name"]]), iso(r[c["date"]]))
    return items


def resolve(head, items, by_old_key):
    """1行目から（候補の ID の一覧, タイトル）を返す。候補が1つなら確定、0なら該当なし、2つ以上は曖昧"""
    parts = [p.strip() for p in head.removeprefix("#").split("|")]
    if parts[0] in items:
        return [parts[0]], "|".join(parts[1:])
    if len(parts) < 3 or parts[0] not in MASTER["kinds"]:
        return [], ""
    try:
        date = iso(parts[2])
    except ValueError:
        return [], ""
    return by_old_key.get((parts[0], normalize_title(parts[1]), date), []), "|".join(parts[3:])


def check_shrink(out, count):
    """索引を壊しそうなときは止める"""
    if count == 0:
        sys.exit("索引が0件になるので書き換えません（意図どおりなら --force）")
    try:
        old = load_json(out)
        before = 0 if old is None else len(old["entries"])
    except (ValueError, KeyError, TypeError) as e:
        sys.exit(f"いまの索引 {out} を読めないので件数を比べられません（作り直すなら --force）: {e}")
    if count * 2 < before:
        sys.exit(f"索引が {before}件 → {count}件 と半分未満に減るので書き換えません（意図どおりなら --force）")


def main():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    ap = argparse.ArgumentParser()
    ap.add_argument("textdir")
    ap.add_argument("-o", "--out", default=os.path.join(root, "commu_index.json"))
    ap.add_argument("--data", default=os.path.join(root, "data.json"))
    ap.add_argument("--force", action="store_true", help="0件や大幅な減少でも索引を書き換える")
    a = ap.parse_args()

    items = load_items(a.data)
    by_old_key = {}
    for item_id, old_key in items.items():
        by_old_key.setdefault(old_key, []).append(item_id)

    entries, missing, ambiguous = [], [], []
    for path in sorted(glob.glob(os.path.join(glob.escape(a.textdir), "*.txt"))):
        head, shared, sections = read_text(path)
        ids, title = resolve(head, items, by_old_key)
        if not ids:
            missing.append(f"{os.path.basename(path)}: {head or '（空のファイル）'}")
            continue
        if len(ids) > 1:
            ambiguous.append(f"{os.path.basename(path)}: {head}\n  候補: " + " / ".join(sorted(ids)))
            continue
        # 共通部分と、選択肢ごとの続きを別々の項目にする（どの選択肢の続きかを結果に出せるように）
        for choice, lines in [("", shared), *sections.items()]:
            g = grams("\n".join(lines))
            if not g:
                continue
            e = {"key": ids[0], "title": title, "choice": choice,
                 "g": base64.b64encode(b"".join(v.to_bytes(3, "big") for v in g)).decode()}
            entries.append({k: v for k, v in e.items() if v != ""})

    for m in missing:
        print(f"総覧にない行（1行目を確認）: {m}", file=sys.stderr)
    if ambiguous:
        sys.exit("当てはまる行が複数あります。1行目を「# <id>」か「# <id>|<タイトル>」に直してください\n"
                 + "\n".join(ambiguous))
    if not a.force:
        check_shrink(a.out, len(entries))

    dump_json({"bits": BITS, "n": N, "entries": entries}, a.out, compact=True)
    print(f"{a.out}: {len(entries)}件", file=sys.stderr)


if __name__ == "__main__":
    main()
