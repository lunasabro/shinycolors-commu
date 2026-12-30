"""sprite_plan の画像を取得して WebP のスプライトシートにし、registry.json に登録する。

使い方:
  python -m pipeline.build_sprites --plan work/sprite_plan.json
  python -m pipeline.build_sprites --plan work/sprite_plan.json --dry-run   # 通信も書き込みもしない
  オプション: --registry sprites/registry.json  --delay 0.5  --report report.json

scripts/browser/make_sprite.js と scripts/register_sprite.py の置き換え。
取得に成功した画像だけを詰めて並べるので、シートに失敗分の空白は登録されない。
"""
import argparse
import http.client
import io
import math
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from PIL import Image, ImageOps

from .fetch_sources import USER_AGENT, HttpError, _encode_url, fetch_gamedbs_still_url
from .models import ROOT, dump_json, image_of, load_json

REGISTRY_PATH = ROOT / "sprites" / "registry.json"
SOURCES = {"brilliant": "img", "gamedbs": "page"}  # サイト → 取得元を持つキー
ROWS_PER_SHEET = 10
QUALITY = 72
DELAY = 0.5                        # リクエストの間隔（秒）
RETRIES = 3
TIMEOUT = 30
MAX_IMAGE_BYTES = 20 * 1024 * 1024


# ---- 取得 ------------------------------------------------------------------
def fetch_image_bytes(url, timeout=TIMEOUT, retries=RETRIES, delay=DELAY):
    """画像を GET する。通信エラー・408・429・5xx は指数バックオフで再試行する。"""
    if urlsplit(url).scheme not in ("http", "https"):
        raise ValueError(f"http(s) 以外の URL です: {url}")
    request = urllib.request.Request(_encode_url(url), headers={"User-Agent": USER_AGENT, "Accept": "image/*"})
    for attempt in range(retries + 1):
        time.sleep(delay)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as res:
                body = res.read(MAX_IMAGE_BYTES + 1)
            if len(body) > MAX_IMAGE_BYTES:
                raise ValueError(f"画像が大きすぎます: {url}")
            return body
        except urllib.error.HTTPError as e:
            error = HttpError(url, e.code, e.reason)
            e.close()
            retryable = e.code in (408, 429) or e.code >= 500
        except (OSError, http.client.HTTPException) as e:
            error = HttpError(url, None, e)
            retryable = True
        if not retryable or attempt == retries:
            raise error
        time.sleep(2 ** attempt)


def _load_tile(source, item, size, delay):
    """1件分の画像を取得して size にそろえる（中央を切り抜く cover）。"""
    if source == "gamedbs":
        time.sleep(delay)
        url = fetch_gamedbs_still_url(item["page"])
        if not url:
            raise ValueError("ページに still 画像がありません")
    else:
        url = item["img"]
    with Image.open(io.BytesIO(fetch_image_bytes(url, delay=delay))) as img:
        return ImageOps.fit(img.convert("RGB"), size, method=Image.Resampling.LANCZOS, centering=(0.5, 0.5))


# ---- 保存 ------------------------------------------------------------------
def _atomic_save_webp(image, path):
    """同じフォルダの一時ファイルに書いてから os.replace で差し替える。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            image.save(f, "WEBP", quality=QUALITY)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o644)
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:  # Windows: ウイルス対策などが一時的に掴んでいることがある
                if attempt == 4:
                    raise
                time.sleep(0.2 * (attempt + 1))
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def _next_number(registry, sheets_dir):
    """n<連番> の次の番号。registry にない残りファイルも上書きしないように、両方を見る。"""
    names = list(registry["sheets"]) + [p.stem for p in sheets_dir.glob("n*.webp")]
    return 1 + max((int(n[1:]) for n in names if re.fullmatch(r"n[0-9]+", n)), default=0)


def _write_sheet(tiles, registry, registry_path):
    """tiles [(link, 画像)] を1枚のシートにして保存し、registry.json に登録する。"""
    width, height = registry["tile"]
    cols = registry["cols"]
    rows = math.ceil(len(tiles) / cols)
    sheet = Image.new("RGB", (width * cols, height * rows))
    for i, (_, tile) in enumerate(tiles):
        sheet.paste(tile, ((i % cols) * width, (i // cols) * height))

    sheets_dir = registry_path.parent / "sheets"
    name = f"n{_next_number(registry, sheets_dir)}"
    _atomic_save_webp(sheet, sheets_dir / f"{name}.webp")
    # シートを保存できてから登録する
    registry["sheets"][name] = rows
    for i, (link, _) in enumerate(tiles):
        registry["images"][link] = [name, i]
    dump_json(registry, registry_path)
    return name, rows


# ---- 本体 ------------------------------------------------------------------
def _load_registry(path):
    registry = load_json(path)
    if not registry:
        raise FileNotFoundError(f"registry.json を読み込めません: {path}")
    tile, cols = registry.get("tile"), registry.get("cols")
    if not (isinstance(tile, list) and len(tile) == 2 and all(isinstance(v, int) and v > 0 for v in tile)):
        raise ValueError(f"registry.json の tile が不正です: {tile!r}")
    if not (isinstance(cols, int) and cols > 0):
        raise ValueError(f"registry.json の cols が不正です: {cols!r}")
    for key in ("sheets", "images"):
        if not isinstance(registry.get(key), dict):
            raise ValueError(f"registry.json の {key} がありません")
    return registry


def _pending_items(sprite_plan, images):
    """(取得対象 [(source, item)], 登録済み・重複で飛ばす link) を返す。通信前に形式を全部確かめる。"""
    unknown = set(sprite_plan) - set(SOURCES)
    if unknown:
        raise ValueError(f"sprite_plan に未知のサイトがあります: {sorted(unknown)}")
    pending, skipped, seen = [], [], set()
    for source, key in SOURCES.items():
        for item in sprite_plan.get(source, []):
            if not item.get("link") or not item.get(key):
                raise ValueError(f"sprite_plan の {source} には link と {key} が必要です: {item!r}")
            link = item["link"]
            if link in seen or image_of(images, link) is not None:
                skipped.append(link)
            else:
                pending.append((source, item))
            seen.add(link)
    return pending, skipped


def build_sprites(sprite_plan, registry_path=REGISTRY_PATH, dry_run=False, *, delay=DELAY):
    """sprite_plan の画像をシートにして登録する。

    戻り値は {requested, added, skipped, failed, sheets}。
    sheets は今回作った {シート名: 行数}。dry_run では通信も書き込みもせず、pending に対象の link を入れる。
    シートは満杯になるごとに保存・登録するので、途中で止まってもそこまでの分は残る。
    """
    registry_path = Path(registry_path)
    registry = _load_registry(registry_path)
    pending, skipped = _pending_items(sprite_plan, registry["images"])
    result = dict(requested=len(pending) + len(skipped), added=0, skipped=skipped, failed=[], sheets={})
    if dry_run:
        result["pending"] = [item["link"] for _, item in pending]
        return result

    size = tuple(registry["tile"])
    per_sheet = registry["cols"] * ROWS_PER_SHEET
    tiles = []

    def flush():
        name, rows = _write_sheet(tiles, registry, registry_path)
        result["sheets"][name] = rows
        result["added"] += len(tiles)
        tiles.clear()

    for n, (source, item) in enumerate(pending, 1):
        try:
            tiles.append((item["link"], _load_tile(source, item, size, delay)))
        except Exception as e:  # 1件の失敗（通信・壊れた画像など）で全体を止めない
            reason = f"{type(e).__name__}: {e}"
            result["failed"].append({"source": source, "link": item["link"], "reason": reason})
            print(f"警告: 画像を取得できません: {item['link']} ({reason})", file=sys.stderr)
        if len(tiles) == per_sheet:
            flush()
        if n % 20 == 0:
            print(f"  {n}/{len(pending)}件", file=sys.stderr)
    if tiles:
        flush()
    return result


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(prog="python -m pipeline.build_sprites")
    ap.add_argument("--plan", required=True, help="sync_catalog --plan が出力した sprite_plan.json")
    ap.add_argument("--registry", default=str(REGISTRY_PATH))
    ap.add_argument("--delay", type=float, default=DELAY, help=f"リクエストの間隔（秒、既定: {DELAY}）")
    ap.add_argument("--report", help="結果の JSON 出力先")
    ap.add_argument("--dry-run", action="store_true", help="通信も書き込みもしない")
    a = ap.parse_args(argv)

    plan = load_json(a.plan)
    if plan is None:
        ap.error(f"sprite_plan がありません: {a.plan}")
    result = build_sprites(plan, a.registry, a.dry_run, delay=max(a.delay, 0))
    if a.report:
        dump_json(result, a.report)

    if a.dry_run:
        print(f"対象 {len(result['pending'])}件 / 登録済み・重複 {len(result['skipped'])}件（dry-run）")
        return 0
    sheets = ", ".join(f"{k}({v}行)" for k, v in result["sheets"].items()) or "なし"
    print(f"登録 {result['added']}件 / 登録済み・重複 {len(result['skipped'])}件 / "
          f"失敗 {len(result['failed'])}件 / 新しいシート: {sheets}")
    # 取得対象があるのに1件も成功しなければ失敗扱い
    return 1 if result["failed"] and not result["added"] else 0


if __name__ == "__main__":
    sys.exit(main())
