"""registry.json の画像のうち、正本から参照されていないもの（孤立画像）を調べる。

使い方:
  python -m pipeline.audit_sprites                              # 使用状況を報告
  python -m pipeline.audit_sprites --prune-registry --dry-run   # 削除される件数だけ確認
  python -m pipeline.audit_sprites --prune-registry             # 未使用の URL を registry.json から削除

参照元は cards.yaml・scenarios.yaml・curation.yaml の link と image_url。
シート画像（sprites/sheets/*.webp）は書き換えない。
"""
import argparse
import re
import sys
from pathlib import Path
from urllib.parse import quote, unquote

from .models import DATA_DIR, ROOT, dump_json, load_json, load_yaml

REGISTRY_PATH = ROOT / "sprites" / "registry.json"
URL_KEYS = ("link", "image_url")


def _url_key(url):
    """%エンコードの違いを吸収した URL。"""
    return quote(unquote(str(url).strip()), safe=":/?#&=")


def referenced_urls(data_dir):
    """正本が参照している URL（_url_key 済み）の集合。

    正本を読めないまま進むと全画像が未使用に見えるので、cards と scenarios は必須にする。
    """
    data_dir = Path(data_dir)
    items = []
    for filename in ("cards.yaml", "scenarios.yaml"):
        rows = load_yaml(data_dir / filename)
        if not rows:
            raise FileNotFoundError(f"正本を読み込めません: {data_dir / filename}")
        items.extend(rows)
    items.extend(v for v in load_yaml(data_dir / "curation.yaml", {}).values() if v)
    return {_url_key(x[k]) for x in items for k in URL_KEYS if x.get(k)}


def _sheet_order(name):
    """n2 が n10 より前に来る並び順。"""
    return [int(p) if p.isdigit() else p for p in re.split(r"(\d+)", name)]


def audit_sprites(data_dir=DATA_DIR, registry_path=REGISTRY_PATH, *, prune=False, dry_run=False):
    """使用状況の dict を返す。prune なら未使用の URL を registry.json から消す（dry_run では消さない）。"""
    registry = load_json(registry_path)
    if not registry:
        raise FileNotFoundError(f"registry.json を読み込めません: {registry_path}")
    images = registry["images"]
    refs = referenced_urls(data_dir)
    unused = [url for url in images if _url_key(url) not in refs]
    unused_set = set(unused)

    sheets = {name: {"used": 0, "registered": 0} for name in sorted(registry["sheets"], key=_sheet_order)}
    for url, (sheet, _) in images.items():
        count = sheets.setdefault(sheet, {"used": 0, "registered": 0})
        count["registered"] += 1
        count["used"] += url not in unused_set

    report = dict(total=len(images), used=len(images) - len(unused), unused=len(unused), unused_urls=unused,
                  sheets=sheets, unused_sheets=[n for n, c in sheets.items() if not c["used"]], pruned=0)
    if prune and unused and not dry_run:
        registry["images"] = {url: ref for url, ref in images.items() if url not in unused_set}
        dump_json(registry, registry_path)
        report["pruned"] = len(unused)
    return report


def main(argv=None, data_dir=DATA_DIR, registry_path=REGISTRY_PATH):
    sys.stdout.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(prog="python -m pipeline.audit_sprites")
    ap.add_argument("--prune-registry", action="store_true", help="未使用の URL を registry.json から削除する")
    ap.add_argument("--dry-run", action="store_true", help="registry.json を書き換えない")
    a = ap.parse_args(argv)

    r = audit_sprites(data_dir, registry_path, prune=a.prune_registry, dry_run=a.dry_run)
    print(f"登録 {r['total']}件 / 使用中 {r['used']}件 / 未使用 {r['unused']}件")
    print("シート別の使用率（使用数 / 登録数）:")
    for name, c in r["sheets"].items():
        rate = f"{c['used'] / c['registered']:.0%}" if c["registered"] else "-"
        print(f"  {name}: {c['used']} / {c['registered']}（{rate}）")
    print(f"完全未使用のシート {len(r['unused_sheets'])}件: {'、'.join(r['unused_sheets']) or 'なし'}")
    if a.prune_registry:
        if a.dry_run:
            print(f"（dry-run）削除対象 {r['unused']}件。registry.json は書き換えていません")
        else:
            print(f"registry.json から {r['pruned']}件を削除しました")
    return 0


if __name__ == "__main__":
    sys.exit(main())
