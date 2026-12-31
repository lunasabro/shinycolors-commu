"""取得 → カタログ同期 → シナリオ同期 → スプライト生成 → data.json 再生成 → 検証 をまとめて行う。

使い方:
  python -m pipeline.run_update                                  # 通常の更新
  python -m pipeline.run_update --dry-run --report-md report.md  # 書き換えずに確認
  python -m pipeline.run_update --from-cache work                # 取得済みのキャッシュから
  python -m pipeline.run_update --offline                        # 正本から data.json を作り直すだけ
  python -m pipeline.run_update --fetch-episodes 15              # 未取得の各話タイトルも集める

検証エラーや途中の失敗があれば終了コード 1（レポートはその場合も書き出す）。
失敗しても、そこまでに書いたファイルは戻さない。

シナリオ同期（sync_scenarios）の追加対象は、登録済みの最新日付の60日前以降（--window-days の影響は受けない）。
--offline では実行しない。

--dry-run はリポジトリを一時フォルダに写して同じ手順を実行するので、検証の対象は更新後の内容になる。
情報の取得（--from-cache なしの場合）は行うが、画像はダウンロードしない。
--fetch-episodes は --from-cache でも wiki にアクセスする（--offline では実行しない）。
"""
import argparse
import re
import shutil
import sys
import tempfile
from pathlib import Path

from .build_site_data import build_site_data
from .build_sprites import build_sprites
from .fetch_episodes import _non_negative, fetch_episodes
from .fetch_sources import fetch_all, load_cache
from .models import ROOT, atomic_write_text, dump_json, load_json, load_master, load_yaml
from .sync_catalog import _window, sync_catalog
from .sync_scenarios import sync_scenarios
from .validate import check_row_drop, validate_all

MAX_ITEMS = 100  # レポートの1項目に載せる件数（PR 本文の長さ制限対策）
BUILD_WARNINGS = (("event_no_image", "画像のないイベント"),
                  ("unregistered_urls", "registry.json にない画像 URL"),
                  ("orphan_curation", "対応する行がない curation"))


def _stage(root, stage):
    """検証と更新に必要なファイルだけを stage に写す。

    data は丸ごと写すので、excluded_cards.yaml や episodes_state.yaml も含まれる。
    """
    for name in ("data", "sprites", "assets/logos"):
        if (root / name).is_dir():
            shutil.copytree(root / name, stage / name)
    for name in ("data.json", "commu_index.json"):
        if (root / name).is_file():
            shutil.copy2(root / name, stage / name)


def _lost_images(prev, data):
    # prev と data の行は {cols, rows} の形
    """前回は画像があったのに、今回なくなった行。id 列のない旧形式とも比べられるようにする。"""
    def images(d):
        out = {}
        for values in d["rows"]:
            row = dict(zip(d["cols"], values))
            key = f'{row["kind"]} {row["date"]} 【{row["name"]}】{"・".join(row["tags"])}'
            out[key] = row["img"]
        return out

    if not prev:
        return []
    new = images(data)
    return [k for k, v in images(prev).items() if v and k in new and not new[k]]


def _update(root, a, result):
    """root を更新し、経過を result に入れる。"""
    data_dir = root / "data"
    registry_path = root / "sprites" / "registry.json"
    data_json = root / "data.json"
    wiki = None
    fallback = False

    # 1. 取得 / 2. カタログ同期
    plan = None
    if not a.offline:
        sources = (load_cache(a.from_cache) if a.from_cache
                   else fetch_all(a.save_cache, allow_wiki_fail=a.allow_wiki_fail))
        wiki = sources["wiki"]
        fallback = wiki is None
        if fallback:
            reason = sources.get("wiki_error")
            result["warnings"].append("wikiwiki.jp を取得できなかったため BRILLI@NT フォールバックモードで更新しました"
                                      + (f"（{reason}）" if reason else ""))
        _, plan, result["sync"] = sync_catalog(
            wiki, sources["brilliant"], sources["gamedbs"], data_dir=data_dir,
            registry_path=registry_path, window_days=a.window_days)
        failed = result["sync"]["detail_failed"]
        if failed:
            result["warnings"].append(f"カード詳細を読めず追加できなかったカードがあります（{len(failed)}件）")
        # シナリオ同期。--dry-run の root は一時フォルダなので、そこには書いて後の生成と検証に反映する
        _, result["scenarios"] = sync_scenarios(
            wiki, load_yaml(data_dir / "cards.yaml", []), sources["brilliant"],
            load_json(registry_path, {}).get("images"), root=root)

    # 3. スプライト生成
    if plan and any(plan.values()):
        if a.skip_sprites:
            result["sprites_skipped"] = sum(map(len, plan.values()))
        else:
            sprites = result["sprites"] = build_sprites(plan, registry_path, dry_run=a.dry_run)
            for f in sprites["failed"]:
                result["warnings"].append(f"画像を取得できません: {f['link']}（{f['reason']}）")

    # 各話タイトルの増分取得（同期で増えた行も対象。失敗しても更新は続ける）
    if a.fetch_episodes > 0:
        if a.offline:
            result["warnings"].append("--offline のため、エピソードは取得していません")
        elif fallback:
            result["warnings"].append("wikiwiki.jp を取得できないため、エピソードは取得していません")
        else:
            try:
                got = result["episodes"] = fetch_episodes(
                    data_dir, limit=a.fetch_episodes, delay=a.episodes_delay, dry_run=a.dry_run,
                    master=load_master(data_dir / "master.yaml"))
            except Exception as e:
                result["warnings"].append(f"エピソードの取得に失敗しました: {type(e).__name__}: {e}")
            else:
                if got["aborted"]:
                    result["warnings"].append("429 が続くため、エピソードの取得を中断しました")
                if got["interrupted"]:
                    result["warnings"].append("エピソードの取得が中断されました")

    # 4. data.json
    prev = load_json(data_json)
    data, report = build_site_data(data_dir=data_dir, registry_path=registry_path, wiki=wiki,
                                   today=a.today, prev=prev, preserve_updated=a.preserve,
                                   keep_event_images=fallback)
    for key, label in BUILD_WARNINGS:
        result["warnings"].extend(f"{label}: {x}" for x in report[key])
    lost = _lost_images(prev, data)
    if lost:
        hint = "（--offline では wiki の報酬カードから画像を引けません）" if a.offline else ""
        result["warnings"].extend(f"前回あった画像がなくなりました{hint}: {x}" for x in lost)

    drop = check_row_drop(len(prev["rows"]) if prev else 0, len(data["rows"]))
    if drop and not a.allow_row_drop:
        result["errors"].append(f"{drop}。data.json は書き換えていません（意図した削除なら --allow-row-drop）")
        return
    result["rows"] = len(data["rows"])
    result["data_changed"] = data != prev
    dump_json(data, data_json, compact=True)


def run(a):
    """更新と検証を行い、結果の dict を返す。"""
    result = dict(dry_run=a.dry_run, sync=None, scenarios=None, sprites=None, sprites_skipped=0, episodes=None, rows=None,
                  data_changed=None, errors=[], warnings=[])
    root = Path(a.root).resolve()
    with tempfile.TemporaryDirectory(prefix="run_update_") as tmp:
        if a.dry_run:
            stage = Path(tmp)
            _stage(root, stage)
            root = stage
        try:
            _update(root, a, result)
        except Exception as e:  # 失敗の内容もレポートに残す
            result["errors"].append(f"更新に失敗しました: {type(e).__name__}: {e}")
        # 5. 検証
        errors, warnings = validate_all(root)
    result["errors"] += errors
    result["warnings"] += [w for w in warnings if w not in result["warnings"]]
    return result


# ---- レポート ----------------------------------------------------------------
def _escape(text):
    """カード名などが Markdown・HTML・メンションとして解釈されないようにする。"""
    text = re.sub(r"\s+", " ", str(text))
    text = re.sub(r"([\\`*_\[\]~|])", r"\\\1", text)
    # 置換後の "&#64;" を二重に変換しないように、1回で置き換える
    return re.sub(r"[&<@#]", lambda m: f"&#{ord(m.group())};", text)


def _section(title, items, level=2):
    lines = [f"{'#' * level} {title}（{len(items)}件）", ""]
    lines += [f"- {_escape(x)}" for x in items[:MAX_ITEMS]] or ["なし"]
    if len(items) > MAX_ITEMS:
        lines.append(f"- …ほか {len(items) - MAX_ITEMS}件")
    return lines + [""]


def render_markdown(result):
    """PR 本文や Job Summary に使う Markdown を作る。"""
    status = "❌ 失敗" if result["errors"] else "✅ 成功"
    lines = [f"# コミュ総覧の更新レポート{'（dry-run）' if result['dry_run'] else ''}", "",
             f"**{status}** / エラー {len(result['errors'])}件 / 警告 {len(result['warnings'])}件", ""]
    if result["rows"] is not None:
        changed = "あり" if result["data_changed"] else "なし"
        lines += [f"data.json: {result['rows']}行、差分{changed}", ""]
    if result["errors"]:
        lines += _section("エラー", result["errors"])

    sync = result["sync"]
    if sync is None:
        lines += ["カタログ同期は実行していません。", ""]
    else:
        if sync.get("mode") == "brilliant_fallback":
            lines += ["> **BRILLI@NT フォールバックモード**: wikiwiki.jp を取得できなかったため、コミュ数の判定・"
                      "新規イベントと未反映ピックアップの検知・各話タイトルの取得はしていません。", ""]
        lines += _section("追加カード", sync["added"])
        for key, title in (("needs_commu_check", "コミュの有無を確認してください（サポート）"),
                           ("detail_failed", "詳細ページを読めず追加しなかったカード")):
            if sync.get(key):
                lines += _section(title, sync[key])
        lines += ["## 除外カード", ""]
        lines += _section("一覧から削除（コミュなし）", sync["removed_no_commu"], 3)
        lines += _section("追加しなかった（コミュなし）", sync["excluded_no_commu"], 3)
        if sync.get("skipped_excluded"):
            lines += [f"除外リスト（コミュなし）によりスキップ: {len(sync['skipped_excluded'])}件", ""]
        lines += _section("区分変更", sync["coll_changed"])
        lines += _section("新規イベント候補", sync["new_events"])
        lines += _section("未反映ピックアップ", sync["unlisted_pickups"])

    scenarios = result["scenarios"]
    lines += ["## シナリオ同期", ""]
    if scenarios is None:
        lines += ["シナリオ同期は実行していません。", ""]
    else:
        lines += _section("追加イベントシナリオ", scenarios["added_events"], 3)
        lines += _section("追加プロデュースシナリオ", scenarios["added_scenarios"], 3)
        lines += [f"画像の補完: {scenarios['images_filled']}件", ""]

    lines += ["## スプライト生成結果", ""]
    sprites = result["sprites"]
    if result["sprites_skipped"]:
        lines.append(f"--skip-sprites のため生成していません（対象 {result['sprites_skipped']}件）")
    elif sprites is None:
        lines.append("対象の画像はありません" if sync is not None else "実行していません")
    elif "pending" in sprites:
        lines.append(f"dry-run のため生成していません（対象 {len(sprites['pending'])}件）")
    else:
        sheets = "、".join(f"{k}（{v}行）" for k, v in sprites["sheets"].items()) or "なし"
        lines.append(f"登録 {sprites['added']}件 / 登録済み・重複 {len(sprites['skipped'])}件 / "
                     f"失敗 {len(sprites['failed'])}件 / 新しいシート: {sheets}")
    lines.append("")

    episodes = result["episodes"]
    if episodes is not None:
        lines += ["## エピソード増分取得", "",
                  f"取得 {len(episodes['saved'])}件 / 追加 {episodes['episodes_added']}話 / "
                  f"各話なし {len(episodes['empty'])}件 / 失敗 {len(episodes['failed'])}件 / "
                  f"上限超えで未着手 {episodes['remaining']}件 / 再試行待ち {episodes.get('deferred', 0)}件", "",
                  f"429 による中断: {'あり' if episodes['aborted'] else 'なし'}", ""]
        if result["dry_run"]:
            lines += ["dry-run のため data/episodes.yaml には保存していません。", ""]
        for key, title in (("empty", "各話が見つからないページ"), ("failed", "取得に失敗したページ")):
            if episodes[key]:
                lines += _section(title, episodes[key], 3)

    if sync is not None:
        for key, title in (("fuzzy_candidates", "似た名前の登録済みカード（要確認）"),
                           ("fuzzy_matches", "近似一致で対応づけたカード（要確認）"),
                           ("kept_no_commu_with_curation", "コミュなしだが curation があるので残したカード"),
                           ("no_image", "画像を取得できる見込みがないカード"),
                           ("older_unregistered", "追加対象の期間より古い未登録カード")):
            if sync[key]:
                lines += _section(title, sync[key])
        lines += [f"カードページの追加: {sync['links_added']}件", ""]
    lines += _section("警告", result["warnings"])
    return "\n".join(lines)


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="replace")
    ap = argparse.ArgumentParser(prog="python -m pipeline.run_update")
    ap.add_argument("--root", default=str(ROOT), help="リポジトリのルート")
    source = ap.add_mutually_exclusive_group()
    source.add_argument("--offline", action="store_true", help="取得・同期・画像生成をしない")
    source.add_argument("--from-cache", metavar="DIR", help="取得せず、キャッシュから読む")
    source.add_argument("--save-cache", metavar="DIR", help="取得結果を保存する")
    ap.add_argument("--window-days", type=_window, default=30, help="追加対象の日数。all で全期間（既定: 30）")
    ap.add_argument("--allow-wiki-fail", action="store_true",
                    help="wiki を取得できなくても、BRILLI@NT の情報だけで更新する")
    ap.add_argument("--skip-sprites", action="store_true", help="画像を生成しない")
    ap.add_argument("--today", help="meta.updated に入れる日付（既定: 今日）")
    ap.add_argument("--preserve-updated-if-unchanged", dest="preserve", action="store_true", default=True,
                    help="更新日以外に差分がなければ、前回の更新日を残す（既定）")
    ap.add_argument("--no-preserve-updated-if-unchanged", dest="preserve", action="store_false",
                    help="差分がなくても更新日を今日にする")
    ap.add_argument("--allow-row-drop", action="store_true", help="行数が5%%を超えて減っても data.json を書く")
    ap.add_argument("--dry-run", action="store_true", help="リポジトリを書き換えない")
    ap.add_argument("--report-md", metavar="PATH", help="Markdown レポートの出力先")
    ap.add_argument("--fetch-episodes", type=_non_negative(int), default=0, metavar="N",
                    help="未取得の各話タイトルを最大 N ページ集める（既定: 0 で取得しない）")
    ap.add_argument("--episodes-delay", type=_non_negative(float), default=4.0, metavar="SEC",
                    help="エピソード取得のリクエスト間隔の秒数（既定: 4.0）")
    a = ap.parse_args(argv)

    result = run(a)
    if a.report_md:
        atomic_write_text(a.report_md, render_markdown(result))

    for message in result["errors"]:
        print(f"エラー: {message}")
    for message in result["warnings"]:
        print(f"警告: {message}")
    if result["sync"] is not None:
        print(f"追加 {len(result['sync']['added'])}件 / 削除 {len(result['sync']['removed_no_commu'])}件 / "
              f"区分変更 {len(result['sync']['coll_changed'])}件")
    scenarios = result["scenarios"]
    if scenarios is not None:
        print(f"シナリオ: イベント追加 {len(scenarios['added_events'])}件 / "
              f"プロデュース追加 {len(scenarios['added_scenarios'])}件 / 画像補完 {scenarios['images_filled']}件")
        for item in scenarios["added_events"] + scenarios["added_scenarios"]:
            print(f"  {item}")
    print(f"エラー {len(result['errors'])}件 / 警告 {len(result['warnings'])}件"
          + ("（dry-run: リポジトリは書き換えていません）" if a.dry_run else ""))
    return 1 if result["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
