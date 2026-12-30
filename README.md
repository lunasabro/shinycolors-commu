# シャニマスコミュ総覧

シャニマスのコミュがあるカード・イベント・シナリオの一覧ページ。
https://lunasabro.github.io/shinycolors-commu/

## 仕組み

正本は `data/` の YAML。毎週日曜 23:59（JST）に GitHub Actions が次の処理をして、変更があればプルリクエストを作る。マージするとサイトに反映される。

1. wiki・BRILLI@NT・シャニマスギャラリーから情報を取得する
2. `data/cards.yaml` に新しいカードを足し、区分とカードページを補う
3. 新しいカードの画像を `sprites/` に追加する
4. `data.json` を作り直して検証する

あわせて、wiki の各ページから各話タイトル（エピソード一覧）を少しずつ（週に最大 15 ページ）集めて `data/episodes.yaml` に保存する。サイトでは各行の「収録コミュ」に表示され、話タイトルでも検索できる。

イベントとシナリオ、必読度は手で書く。手順は [RUNBOOK.md](RUNBOOK.md)。

## 中身

```
index.html            ページの骨組み
assets/
  app.js              一覧の表示と絞り込み（data.json を読む）
  shot-search.js      「スクショで探す」（台詞を読み取って commu_index.json と照らし合わせる）
  style.css           見た目
  logos/              ユニットロゴ（公式サイトのもの。余白を切った webp）
data/
  cards.yaml          カード（週次更新が追記する）
  scenarios.yaml      イベント・プロデュースシナリオ（手で書く）
  curation.yaml       必読度などの手動指定（手で書く）
  master.yaml         ユニット・イメージカラー・ロゴ・区分・種別の定義
  episodes.yaml       各話タイトル（取得すると作られる）
data.json             表示データ（生成物。手で直さない）
commu_index.json      スクショ検索の索引（生成物。本文は入っていない）
pipeline/
  run_update.py       取得から検証までをまとめて実行する入口
  fetch_sources.py    3サイトからの取得（html_dom.py で解析）
  sync_catalog.py     cards.yaml の更新
  fetch_episodes.py   各話タイトルの増分取得
  build_sprites.py    画像の取得とスプライトの作成
  build_site_data.py  data.json の生成
  validate.py         正本・画像・生成物の検証
  models.py           共通の定義と補助関数
  migrate_from_excel.py  以前の Excel からの移行用（通常は使わない）
sprites/
  sheets/*.webp       カード画像。240×135 を横10枚ずつ並べた1枚絵
  registry.json       カードページURL → 画像の位置
tests/                データの整合性とパイプラインのテスト
.github/workflows/
  ci.yml              main への push と PR で検証・テスト・JS の構文チェック
  weekly-update.yml   週次更新（手動実行もできる）
extension/            コミュ記録（拡張機能）。詳しくは extension/README.md
scripts/
  commu_text.py       コミュのログ画像から本文を読み取る
  build_commu_index.py 本文からスクショ検索の索引を作る
  common.py           上の2つが使う補助
  ocr/                文字読み取り（Tesseract.js）。使う前に `npm install`
matcher/              ローカル専用のマルチモーダル照合エンジン（下の節）
  layout.py           16:9 画面の検出と領域の切り出し
  features.py         背景・立ち絵・シーン全体の特徴抽出
  ocr.py              OCR と話者名の正規化
  store.py            SQLite（work/matcher.db）
  ingest.py           正解フレームの登録
  search.py           検索
  watch.py            コミュ画面の自動保存
  server.py, ui.html  Web UI と API
```

## スクショの照合（matcher/、ローカル専用）

本文・話者名に加えて背景と立ち絵・衣装も比べるので、同じ台詞の場面を見分ける手がかりになる。サイトには含まれず、登録した本文とサムネイルは `work/matcher.db`（git に入らない）にだけ保存する。

```sh
python -m matcher.server                                          # Web UI（http://127.0.0.1:8765/）
python -m matcher.ingest images --parent-id "<id>" --ep ep01 shots/  # 画像を登録
python -m matcher.ingest jsonl records.jsonl                      # まとめて登録
python -m matcher.search screenshot.png                           # コマンドで検索
python -m matcher.watch                                           # コミュ画面を自動で保存（Windows）
```

コミュを読み進めるだけで、止まった画面が自動で保存される。どのカードか決まらなかった分は、Web UI の「自動収集」タブの「未分類セッション」でカードと話を選んで一括確定する。

詳しい手順は [RUNBOOK.md](RUNBOOK.md#ローカル照合エンジンmatcher)。OCR がなくても画像だけで検索でき、台詞を手で入力することもできる。

## ローカルで動かす

Python 3.12（Actions と同じ版）で、リポジトリのルートから実行する。Node.js があると、索引のハッシュ照合テストも実行される。

```sh
pip install -r requirements.txt

python -m pipeline.run_update --dry-run   # 書き換えずに、更新内容を確認する
python -m pipeline.run_update             # 更新する
python -m pipeline.run_update --fetch-episodes 15  # 各話タイトルも集める
python -m pipeline.validate               # 検証
python -m unittest discover -s tests -v   # テスト
```

## 公開する範囲と権利

- コミュの本文は公開しない。リポジトリにも入れない。サイトに置くのは、台詞を3文字ずつ区切って値に変えた索引だけ。
- 必読度は作成者の主観。
- 画像の権利は BANDAI NAMCO Entertainment Inc. に帰属します。
