"""マルチモーダル統合検索。

本文・話者名・背景・立ち絵・シーン全体の類似度を [0, 1] にそろえ、
使えるものだけの重みで加重平均する。

使い方:
  python -m matcher.search screenshot.png [--text ...] [--speaker ...] [--top 5] [--db ...]
"""

from __future__ import annotations

import argparse
import difflib
import json
import sys
import time
from pathlib import Path

import numpy as np
from PIL import Image

from pipeline.models import DATA_DIR, load_master, load_yaml, norm, split_tags

from .features import FeatureExtractor, VisualFeatureExtractor, cosine_batch
from .ocr import OcrBackend, extract_text_and_speaker, get_ocr_backend, resolve_speaker
from .store import DEFAULT_DB, MatcherStore, make_grams_list, normalize_commu_text

DEFAULT_WEIGHTS = {"text": 0.35, "speaker": 0.10, "bg": 0.22, "chara": 0.23, "scene": 0.10}
_VISUAL = ("bg", "chara", "scene")
_RECALL_SHARE = 0.7  # 本文スコアのうち再現率の割合（残りは F1）


# ---------------------------------------------------------------- カタログ


class CatalogLookup:
    """data/*.yaml から親（カード・シナリオ）と各話の情報を引く。"""

    def __init__(self, data_dir=DATA_DIR):
        data_dir = Path(data_dir)
        curation = load_yaml(data_dir / "curation.yaml", {})
        self._parents: dict[str, dict] = {}
        for filename in ("cards.yaml", "scenarios.yaml"):
            for row in load_yaml(data_dir / filename, []):
                cur = curation.get(row["id"]) or {}
                tags = cur["tags_override"] if "tags_override" in cur else row.get("tags")
                self._parents[row["id"]] = {
                    "id": row["id"],
                    "kind": str(row.get("kind") or ""),
                    "rarity": str(row.get("rarity") or ""),
                    "name": str(row.get("name") or ""),
                    "date": str(row.get("date") or ""),
                    "tags": split_tags(tags),
                    "must": cur.get("must"),
                }
        self._episodes: dict[tuple[str, str], dict] = {}
        for parent_id, entry in load_yaml(data_dir / "episodes.yaml", {}).items():
            for e in (entry or {}).get("episodes") or []:
                self._episodes[(parent_id, str(e["ep"]))] = {
                    "ep": str(e["ep"]),
                    "label": str(e.get("label") or ""),
                    "title": str(e.get("title") or ""),
                }

    def has(self, parent_id: str) -> bool:
        return parent_id in self._parents

    def __len__(self) -> int:
        return len(self._parents)

    def episodes(self, parent_id: str) -> list[dict]:
        """親の各話（ep 順）。登録がなければ []。"""
        found = [dict(e) for (pid, _), e in self._episodes.items() if pid == parent_id]
        return sorted(found, key=lambda e: e["ep"])

    def find(self, query: str, limit: int = 30) -> list[dict]:
        """空白区切りの全語を含む親を、名前に一致するもの・新しいものの順に返す。

        対象は名前・タグ・日付・種別・レア・ID。各要素は card() に episodes を足したもの。
        """
        words = [norm(w) or w.lower() for w in str(query or "").split()]
        matches = []
        for parent in self._parents.values():
            fields = (parent["name"], *parent["tags"], parent["date"], parent["kind"],
                      parent["rarity"], parent["id"])
            haystack = "\n".join(norm(f) or f.lower() for f in fields)
            if all(w in haystack for w in words):
                in_name = sum(w in norm(parent["name"]) for w in words)
                matches.append((in_name, parent["date"], parent["id"]))
        matches.sort(reverse=True)
        return [{**self.card(i), "episodes": self.episodes(i)} for _, _, i in matches[:limit]]

    def card(self, parent_id: str) -> dict:
        """親の情報。カタログにない ID は、id 以外が空の dict。"""
        found = self._parents.get(parent_id)
        if found is None:
            return {"id": parent_id, "kind": "", "rarity": "", "name": "", "date": "",
                    "tags": [], "must": None}
        return {**found, "tags": list(found["tags"])}

    def episode(self, parent_id: str, ep: str) -> dict:
        found = self._episodes.get((parent_id, ep))
        return dict(found) if found else {"ep": ep, "label": "", "title": ""}


# ---------------------------------------------------------------- 本文の類似度


def _text_similarity(query: str, query_grams: set, frame: str, frame_grams: set) -> float:
    """正規化済みの本文どうしの類似度。

    3-gram の再現率を主にする（打ち込んだ一部分だけでも高くなる）。F1 を混ぜて、
    同じ再現率なら長さの近いフレームを上にする。
    """
    if not query or not frame:
        return 0.0
    if query == frame:
        return 1.0
    if len(query) < 3 or len(frame) < 3:
        short, long = sorted((query, frame), key=len)
        if short in long:
            score = 0.5 + 0.5 * len(short) / len(long)
            # フレーム側が短いときは、クエリのごく一部が当たっただけのことがある
            return score if short == query else len(short) / len(long)
        return difflib.SequenceMatcher(None, query, frame).ratio() * 0.5
    common = len(query_grams & frame_grams)
    if not common:
        return 0.0
    recall = common / len(query_grams)
    f1 = 2 * common / (len(query_grams) + len(frame_grams))
    return _RECALL_SHARE * recall + (1 - _RECALL_SHARE) * f1


# ---------------------------------------------------------------- エンジン


class MatcherEngine:
    def __init__(
        self,
        store: MatcherStore,
        catalog: CatalogLookup | None = None,
        extractor: FeatureExtractor | None = None,
        ocr_backend: OcrBackend | None = None,
    ):
        self.store = store
        self.catalog = catalog or CatalogLookup()
        self.extractor = extractor or VisualFeatureExtractor()
        self._ocr_backend = ocr_backend
        self._master = load_master()
        self._speaker_memo: dict[str, str] = {}
        self._cache: dict | None = None

    # ---- キャッシュ

    def invalidate_cache(self) -> None:
        """DB を書き換えたら呼ぶ。次の検索で読み直す。"""
        self._cache = None

    def _load_cache(self) -> dict:
        if self._cache is None:
            cache = self.store.load_search_cache()
            cache["grams"] = [set(make_grams_list(m["text_norm"])) for m in cache["meta"]]
            cache["speaker_norm"] = [self._speaker(m["speaker"]) for m in cache["meta"]]
            self._cache = cache
        return self._cache

    def _speaker(self, name: str) -> str:
        if name not in self._speaker_memo:
            self._speaker_memo[name] = resolve_speaker(name, self._master)
        return self._speaker_memo[name]

    @property
    def ocr_backend(self) -> OcrBackend:
        if self._ocr_backend is None:
            self._ocr_backend = get_ocr_backend()
        return self._ocr_backend

    # ---- 検索

    def search(
        self,
        image: Image.Image | None = None,
        text: str = "",
        speaker: str = "",
        top_k: int = 10,
        weights: dict | None = None,
        use_ocr: bool = True,
        group_by_episode: bool = True,
    ) -> dict:
        """スコア順の候補を返す。

        text / speaker を指定すると OCR の結果より優先する。breakdown の値が
        None の項目は、そのフレームの採点に使っていない。
        """
        started = time.perf_counter()
        weights = self._weights(weights)
        text, speaker = str(text or ""), str(speaker or "")
        backend_name = game_rect = None
        visual: dict = {}

        if image is not None:
            features = self.extractor.extract_all(image)
            game_rect = features["game_rect"]
            visual = {k: features[k] for k in _VISUAL if np.any(features[k])}
            if use_ocr and not (text and speaker):
                read = extract_text_and_speaker(features["regions"], self.ocr_backend, self._master)
                backend_name = read["ocr_backend"]
                text = text or read["text"]
                speaker = speaker or read["speaker"]

        cache = self._load_cache()
        n = len(cache["meta"])
        query_text = normalize_commu_text(text)
        query_speaker = self._speaker(speaker)

        # scores[k]: 類似度 (N,)、used[k]: そのフレームの採点に使うか (N,)
        scores: dict[str, np.ndarray] = {}
        used: dict[str, np.ndarray] = {}
        if query_text:
            grams = set(make_grams_list(query_text))
            scores["text"] = np.array(
                [_text_similarity(query_text, grams, m["text_norm"], g)
                 for m, g in zip(cache["meta"], cache["grams"])],
                dtype=np.float64,
            )
            used["text"] = np.ones(n, dtype=bool)
        if query_speaker:
            names = cache["speaker_norm"]
            scores["speaker"] = np.array([s == query_speaker for s in names], dtype=np.float64)
            used["speaker"] = np.array([bool(s) for s in names], dtype=bool)
        for key, vec in visual.items():
            similarity = cosine_batch(cache[f"{key}_matrix"], vec) if n else np.zeros(0)
            scores[key] = np.clip(similarity, 0.0, 1.0).astype(np.float64)
            used[key] = np.ones(n, dtype=bool)

        total = np.zeros(n)
        weight_sum = np.zeros(n)
        for key, values in scores.items():
            w = weights[key] * used[key]
            total += w * values
            weight_sum += w
        final = np.divide(total, weight_sum, out=np.zeros(n), where=weight_sum > 0)

        # 同点なら、多くの手がかりで裏付けられた方、次に登録順
        order = np.lexsort((cache["ids"], -weight_sum, -np.round(final, 6)))
        hits: list[dict] = []
        seen: set = set()
        for i in order:
            if len(hits) >= top_k or final[i] <= 0:
                break
            meta = cache["meta"][i]
            if group_by_episode:
                key = (meta["parent_id"], meta["ep"])
                if key in seen:
                    continue
                seen.add(key)
            breakdown = {
                k: round(float(scores[k][i]), 4) if k in scores and used[k][i] else None
                for k in DEFAULT_WEIGHTS
            }
            hits.append(self._hit(meta, float(final[i]), breakdown))

        return {
            "query": {
                "text": text,
                "speaker": speaker,
                "ocr_backend": backend_name,
                "has_image": image is not None,
                "game_rect": game_rect,
            },
            "total_frames": n,
            "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
            "hits": hits,
        }

    @staticmethod
    def _weights(overrides: dict | None) -> dict:
        overrides = overrides or {}
        unknown = set(overrides) - set(DEFAULT_WEIGHTS)
        if unknown:
            raise ValueError(f"未知の重みです: {', '.join(sorted(unknown))}")
        weights = {**DEFAULT_WEIGHTS, **overrides}
        if any(not w >= 0 for w in weights.values()):
            raise ValueError("重みは 0 以上にしてください")
        return weights

    def _hit(self, meta: dict, score: float, breakdown: dict) -> dict:
        parent_id, ep = meta["parent_id"], meta["ep"]
        episode = self.catalog.episode(parent_id, ep)
        return {
            "frame_id": meta["id"],
            "parent_id": parent_id,
            "ep": ep,
            "ep_id": f"{parent_id}#{ep}" if ep else parent_id,
            "ep_label": episode["label"],
            "ep_title": meta["ep_title"] or episode["title"],
            "card": self.catalog.card(parent_id),
            "speaker": meta["speaker"],
            "text": meta["text"],
            "score": round(score, 4),
            "breakdown": breakdown,
        }


# ---------------------------------------------------------------- CLI


def _format(result: dict) -> str:
    query = result["query"]
    lines = [
        f"話者: {query['speaker'] or '-'} / 本文: {query['text'].replace(chr(10), ' ') or '-'}"
        f" / OCR: {query['ocr_backend'] or '未使用'}",
        f"{result['total_frames']} フレームから {len(result['hits'])} 件（{result['elapsed_ms']} ms）",
    ]
    for rank, hit in enumerate(result["hits"], 1):
        card = hit["card"]
        name = f"{card['rarity']} {card['name']}".strip() or hit["parent_id"]
        episode = " ".join(x for x in (hit["ep"], hit["ep_label"], hit["ep_title"]) if x)
        detail = " ".join(f"{k}={v:.2f}" for k, v in hit["breakdown"].items() if v is not None)
        lines.append(f"{rank:2d}. {hit['score']:.3f}  {name} / {episode or '話不明'}  [{detail}]")
        lines.append(f"      {hit['parent_id']}")
        if hit["text"]:
            body = hit["text"].replace("\n", " ")
            lines.append(f"      {hit['speaker']}「{body}」")
    return "\n".join(lines)


def main(argv=None) -> int:
    sys.stdout.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(prog="python -m matcher.search", description="コミュ画面の照合")
    ap.add_argument("image", nargs="?", help="スクリーンショット")
    ap.add_argument("--text", default="", help="本文（OCR より優先）")
    ap.add_argument("--speaker", default="", help="話者名（OCR より優先）")
    ap.add_argument("--top", type=int, default=5, help="表示する件数")
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("--no-ocr", dest="ocr", action="store_false", help="OCR を使わない")
    ap.add_argument("--all-frames", action="store_true", help="同じ話の重複をまとめない")
    ap.add_argument("--json", action="store_true", help="結果を JSON で出力する")
    a = ap.parse_args(argv)
    if not (a.image or a.text or a.speaker):
        ap.error("画像か --text か --speaker を指定してください")
    if not Path(a.db).is_file():
        ap.error(f"DB がありません: {a.db}（python -m matcher.ingest で登録してください）")

    image = None
    if a.image:
        try:
            with Image.open(a.image) as opened:
                image = opened.convert("RGB")
        except OSError as e:
            ap.error(f"画像を読めません: {e}")

    with MatcherStore(a.db) as store:
        result = MatcherEngine(store).search(
            image=image, text=a.text, speaker=a.speaker, top_k=a.top, use_ocr=a.ocr,
            group_by_episode=not a.all_frames,
        )
    print(json.dumps(result, ensure_ascii=False, indent=1) if a.json else _format(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
