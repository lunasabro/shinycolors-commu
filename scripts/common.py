"""総覧スクリプト共通の定数とヘルパー。

マスタ定義（data/master.yaml）と汎用の処理は pipeline.models が持つ。
ここでは scripts/ から使う名前にして公開し、Excel 用の定数だけを定義する。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pipeline import models  # noqa: E402
from pipeline.models import (DATA_DIR, atomic_write_text, best_match, dump_json, image_of, iso,  # noqa: E402,F401
                             load_json, load_master, load_yaml, norm, normalize_title, similar, split_tags,
                             to_date)

MASTER = load_master()

# ---- ユニット構成・区分（data/master.yaml） --------------------------------
UNITS = MASTER["units"]
UNIT_OF = {m: u for u, ms in UNITS.items() for m in ms}
GACHA_TO_COLL = MASTER["gacha_to_coll"]
WIKI_COLLS = set(GACHA_TO_COLL.values())
COLLECTIONS = MASTER["collections"]
BRILLIANT_ONLY_COLLS = set(MASTER["brilliant_only_colls"])

# ---- 種別 ---------------------------------------------------------------
P, S = "プロデュースアイドル", "サポートアイドル"
EVENT, SCENARIO = "イベントシナリオ", "プロデュースシナリオ"
CARD_KINDS = (P, S)
KIND_OF = {"P": P, "S": S}

# ---- Excel の列（1始まり） ---------------------------------------------
COL = dict(tags=1, kind=2, rarity=3, name=4, date=5, must=6, memo=7, coll=8, link=9)
NCOLS = 9


def people_of(tags, known_idols=None):
    """タグ（ユニット名・アイドル名）を登場アイドルの集合に展開する。"""
    return models.people_of(tags, known_idols, units=UNITS)
