"""パイプライン共通のモデル定義とヘルパー。"""
import datetime
import difflib
import json
import os
import re
import tempfile
import time
import unicodedata
from pathlib import Path
from urllib.parse import quote, unquote

import yaml

ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
MASTER_PATH = DATA_DIR / "master.yaml"


# ---- 読み込み ------------------------------------------------------------
def load_json(path, default=None):
    """JSON を読む。ファイルがなければ default。壊れている場合は例外にする。"""
    try:
        with open(path, encoding="utf-8-sig") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def load_yaml(path, default=None):
    """YAML を読む。ファイルがない・中身が空なら default。"""
    try:
        with open(path, encoding="utf-8-sig") as f:
            obj = yaml.safe_load(f)
    except FileNotFoundError:
        return default
    return default if obj is None else obj


def load_master(path=None):
    """data/master.yaml を読み込む。"""
    path = Path(path) if path else MASTER_PATH
    master = load_yaml(path)
    if not master:
        raise FileNotFoundError(f"マスタを読み込めません: {path}")
    return master


# ---- アトミック書き込み ----------------------------------------------------
def atomic_write_text(path, text):
    """同じフォルダの一時ファイルに書いてから os.replace で差し替える（改行は LF）。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o644)  # mkstemp は 0600 で作るので戻す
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


def dump_json(obj, path, compact=False):
    if compact:
        text = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    else:
        text = json.dumps(obj, ensure_ascii=False, indent=1)
    atomic_write_text(path, text)


def dump_yaml(obj, path):
    text = yaml.safe_dump(obj, allow_unicode=True, sort_keys=False, width=1000, default_flow_style=False)
    atomic_write_text(path, text)


# ---- 正規化と照合 ----------------------------------------------------------
_PUNCT = re.compile(r"[\s　・･\-‐－~～〜「」『』!！?？.,、。'’─―*]")


def norm(s):
    """表記ゆれを吸収した比較用文字列。"""
    return _PUNCT.sub("", unicodedata.normalize("NFKC", "" if s is None else str(s))).lower()


def _comparable(s):
    """norm が空になる文字列（記号だけの名前）は、元の文字列で比べる。"""
    return norm(s) or ("" if s is None else str(s)).strip()


def similar(a, b):
    x, y = _comparable(a), _comparable(b)
    if not x or not y:
        return 0.0
    return difflib.SequenceMatcher(None, x, y).ratio()


def best_match(name, candidates, get_name, threshold=0.8):
    """完全一致（正規化後）を優先し、なければ類似度 threshold 以上で最良のもの。"""
    candidates = list(candidates)
    n = _comparable(name)
    if not n:
        return None
    for c in candidates:
        if _comparable(get_name(c)) == n:
            return c
    scored = [(similar(name, get_name(c)), c) for c in candidates]
    scored = [x for x in scored if x[0] >= threshold]
    return max(scored, key=lambda x: x[0])[1] if scored else None


def split_tags(v):
    """「、」区切りの文字列（またはリスト）をリストにする。"""
    if isinstance(v, (list, tuple)):
        return [str(t).strip() for t in v if str(t).strip()]
    return [t.strip() for t in re.split("[、,，]", str(v or "")) if t.strip()]


def people_of(tags, known_idols=None, units=None):
    """タグ（ユニット名・アイドル名）を登場アイドルの集合に展開する。"""
    if units is None:
        units = load_master()["units"]
    members = {m for ms in units.values() for m in ms}
    out = set()
    for t in tags or []:
        if t in units:
            out |= set(units[t])
        elif t in members or (known_idols and t in known_idols):
            out.add(t)
    return out


# ---- 日付 ------------------------------------------------------------------
_DATE = re.compile(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?!\d)")


def to_date(v):
    """datetime / date / "YYYY-MM-DD"・"YYYY/M/D" を date にする。空なら None。"""
    if v is None or v == "":
        return None
    if isinstance(v, datetime.datetime):
        return v.date()
    if isinstance(v, datetime.date):
        return v
    m = _DATE.match(str(v).strip())
    if not m:
        raise ValueError(f"日付として解釈できません: {v!r}")
    return datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))


def iso(v):
    d = to_date(v)
    return d.isoformat() if d else ""


# ---- 画像 ------------------------------------------------------------------
def image_of(images, url):
    """registry.json の images から画像を引く。Excel が URL を %エンコードし直すことがあるので両方試す。"""
    if not images or not url:
        return None
    url = str(url).strip()
    for u in (url, unquote(url), quote(unquote(url), safe=":/%")):
        if u in images:
            return images[u]
    return None


# ---- ID --------------------------------------------------------------------
def normalize_title(name):
    """タイトル表記の統一。"""
    name = "" if name is None else str(name)
    return "W.I.N.G." if name == "W.I.N.G" else name


def kind_code(kind, master=None):
    """種別名（または短縮コード）を短縮コードにする。"""
    kinds = (master or load_master())["kinds"]
    if kind in kinds:
        return kinds[kind]
    if kind in kinds.values():
        return kind
    raise ValueError(f"未知の種別です: {kind!r}")


def make_id(kind, tags, date, name, master=None):
    """一意 ID: {kind_code}:{先頭タグ}:{日付}:{名前}。

    大量に作るときは master を渡すと、毎回の読み込みを省ける。
    """
    tags = split_tags(tags)
    first = tags[0] if tags else "_"
    return f"{kind_code(kind, master)}:{first}:{iso(date)}:{normalize_title(name)}"
