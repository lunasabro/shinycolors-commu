# 運用手順（RUNBOOK）

コマンドはすべてリポジトリのルートで実行する。最初に `pip install -r requirements.txt`。

## 週次 PR のレビューとマージ

毎週日曜 23:59（JST）に `Weekly update` が動き、変更があればブランチ `auto/weekly-update` の PR を作る（開いている PR があれば更新する）。開始は混雑で遅れることがある。

### 最初に一度だけ

GitHub の Settings → Actions → General → Workflow permissions で **Allow GitHub Actions to create and approve pull requests** を有効にする。無効だと PR の作成で失敗する。

### 確認すること

PR の本文が更新レポートになっている。

| 項目 | 確認と対応 |
|---|---|
| 追加カード | 名前・アイドル・レアリティがおかしくないか |
| 一覧から削除（コミュなし） | 消えてよいカードか |
| 区分変更 | 正しいか。固定したいときは `coll_override`（後述） |
| 新規イベント候補 | 自動では追加されない。`data/scenarios.yaml` に足す |
| 未反映ピックアップ | wiki の一覧にまだ載っていないカード。通常は次回以降に入る |
| 似た名前・近似一致 | 同じカードが二重に登録されていないか、別のカードと取り違えていないか |
| 画像を取得できる見込みがないカード／警告 | 画像の取得に失敗したカードは次回また試す |
| エピソード増分取得 | 追加した話数がおかしくないか。「各話が見つからないページ」と 429 による中断の有無も見る |

`data.json` の差分は1行なので、中身は `data/` の差分とレポートで確認する。

GitHub の仕様で、Actions が作った PR では `CI` が自動で動かない。テストは `Weekly update` の中で PR を作る前に実行している。

### マージと公開の確認

1. PR をマージする。
2. 数分後に https://lunasabro.github.io/shinycolors-commu/ を開き、下部の「最終更新」が PR の日付になっているか確認する。

`auto/weekly-update` は毎回 `main` から作り直して force-push する。**このブランチに手で足したコミットは消える。** 手動の追記は、マージした後に `main` へ入れる。

### 手動で実行する

Actions → Weekly update → Run workflow（ブランチは `main`。ほかのブランチでは PR を作らない）。

- `dry_run`: 書き換えず、実行結果の Summary にレポートだけ出す。
- `window_days`: 登録済みカードの最新実装日から何日前までを追加対象にするか（既定 30、`all` で全期間）。
- `fetch_episodes`: 各話タイトルを取得する最大ページ数（既定 15、`0` で取得しない）。定期実行も 15。

## 各話タイトル（エピソード一覧）：`data/episodes.yaml`

行の ID ごとに、取得元と各話を持つ。`data.json` に取り込まれ、サイトの「収録コミュ」の表示と話タイトル検索に使う。

週次更新で未取得の分が少しずつ増える。手元で集める場合は次を実行する（`--dry-run` でも wiki にはアクセスする）。

```sh
python -m pipeline.run_update --fetch-episodes 15           # 通常の更新と一緒に集めて、data.json も作り直す
python -m pipeline.fetch_episodes --kind ev --limit 20      # 各話だけを集める（p / s / ev / all。0 で無制限）
python -m pipeline.fetch_episodes --ids "<id>" --refresh    # 指定した行を取り直す
```

- `run_update` の `--fetch-episodes` は既定が 0（取得しない）。`--offline` では取得しない。間隔は `--episodes-delay`（`fetch_episodes` では `--delay`）。
- `fetch_episodes` だけを実行した場合は `data.json` が変わらないので、後述の手順で作り直す。
- 取得に失敗したページと各話が 0 件のページは保存せず、次回また試す。これらも上限の件数に数えるので、毎回同じページが残って先へ進まないときは、上限を増やすか `--ids` で別の行を指定する。

## 手動の追記（キュレーション）

`data/` を直したら、`data.json` も作り直して一緒にコミットする。行が一致しないと検証で失敗する。

```sh
python -m pipeline.run_update --save-cache work   # 取得して反映（以後は --from-cache work で再利用できる）
python -m pipeline.validate
python -m unittest discover -s tests -v
git add data data.json sprites
```

この実行では、新しいカードの追加も一緒に行われる。

### 必読度を付ける：`data/curation.yaml`

キーは行の ID。`data/cards.yaml` か `data/scenarios.yaml` の `id` をそのまま使う。

```yaml
ev:アルストロメリア:2020-02-29:薄桃色にこんがらがって:
  must: 5            # 1〜5 の整数
```

ID に `: ` や ` #` を含むなど、YAML として読めないときは、キーを引用符で囲む。同じファイルで使えるほかの指定:

| キー | 内容 |
|---|---|
| `coll_override` | 区分をリストで固定する（週次更新で書き換わらなくなる） |
| `tags_override` | タグ（アイドル・ユニット）を差し替える |
| `image_url` | 画像を指定する（`sprites/registry.json` にあるカードページの URL） |

### イベント・シナリオを足す：`data/scenarios.yaml`

```yaml
- id: ev:ノクチル:2026-08-28:いつか風が止むその日まで
  kind: イベントシナリオ          # または プロデュースシナリオ
  name: いつか風が止むその日まで
  date: '2026-08-28'
  tags:
  - ノクチル                     # ユニット名かアイドル名。複数可
  image_url: https://brilliant.avalon-studio.work/noctchill/koito/nandemonainatsu.html
```

- `id` は `ev`（イベント）か `sc`（プロデュースシナリオ）に続けて `:先頭のタグ:日付:名前`。重複させない。
- `image_url` は報酬カードなどのカードページの URL。省略したイベントは、実装日の前後3日の報酬カードから自動で選ぶ。
- 画像が登録前だと「registry.json にない画像 URL」の警告が出る。

### ユニット・アイドル・区分を足す：`data/master.yaml`

並び順がそのままサイトの表示順になる。

| 追加するもの | 直す場所 |
|---|---|
| ユニット | `units`、`unit_logos`、各メンバーの `idol_colors`。ロゴは `assets/logos/<file>.webp` に置く（`aspect` は横÷縦） |
| アイドル | `units` の所属ユニット、`idol_colors` |
| 区分 | `collections`。wiki のガシャ種別から自動で付けるなら `gacha_to_coll`、BRILLI@NT のタグから付けるなら `brilliant_only_colls` |

種別（`kinds`）を増やす場合は YAML だけでは足りず、`pipeline/` と `assets/app.js` も直す。

### カードの手直し：`data/cards.yaml`

- このファイルは週次更新が書き直すので、コメントは残らない。
- wiki にあるカードを削除したり名前を変えたりすると、追加対象の期間内なら次の更新でまた追加される。
- 名前や日付を直しても `id` は自動で変わらない。`id` を変える場合は、`curation.yaml` と `commu_index.json` の参照も合わせる。

## ローカルでの確認

```sh
python -m pipeline.run_update --dry-run --report-md work/update_report.md   # 取得するが、書き換えない
python -m pipeline.run_update --save-cache work                             # 更新し、取得結果を保存する
python -m pipeline.run_update --from-cache work --dry-run                   # 保存した取得結果で確認する
python -m pipeline.run_update --offline --dry-run                           # 通信せず、data/ から作り直す場合を確認する
```

`--offline` では wiki の情報がないため、報酬カードから画像を選んでいるイベントの画像が外れる（「前回あった画像がなくなりました」と警告が出る）。この警告が出る状態で `data.json` をコミットしない。`--from-cache work` を使う。

そのほかの引数は `python -m pipeline.run_update --help`。`work/` は git に入らない。

## トラブルシューティング

エラーがあると終了コード 1 になり、PR は作られない。まず実行結果の Summary（ローカルなら `--report-md` の出力）を見る。失敗しても、それまでに書いたファイルは戻らないので、ローカルでは `git status` で確認する。

| 症状 | 対応 |
|---|---|
| `取得に失敗しました` | 時間をおいて再実行する。Actions でだけ続くなら、サイト側が Actions からのアクセスを拒んでいる可能性がある。ローカルで更新して PR を出す |
| `〜のカードが少なすぎます` | サイトの構造変更か障害。ページを確認し、構造が変わっていれば `pipeline/fetch_sources.py` を直す |
| `行数が急減しています` | `data.json` は書き換わらない。原因を確認し、意図した削除ならローカルで `--allow-row-drop` を付ける |
| `対応する行がない id です` | `curation.yaml` のキーを、今の `id` に合わせる |
| `画像を取得できません` | 次回また試す。続くならカードの `link` を確認する |
| PR の作成で権限エラー | 「最初に一度だけ」の設定を確認する |
| 定期実行が止まった | 公開リポジトリは、60日間動きがないと定期実行が無効になる。Actions の画面で有効にする |

公開後に問題が見つかったら、マージコミットを revert する。

## コミュ本文の追加（「スクショで探す」用）

本文の txt はリポジトリに入れない。リポジトリの外のフォルダ（以下 `<本文フォルダ>`）に置き、なくさないように保管する。索引は毎回このフォルダ全体から作り直す。

1. 拡張機能（[extension/README.md](extension/README.md)）かスクロール撮影で、コミュのログを取る。
2. 初回だけ `scripts/ocr` で `npm install`。
3. 画像から読み取る場合は次を実行する。キーは行の `id`。選択肢があるコミュは、選択肢ごとのログで `--choice` を付けて繰り返す。

```sh
python scripts/commu_text.py ログ画像.png --key "<id>" --title "タイトル" --out <本文フォルダ>
python scripts/build_commu_index.py <本文フォルダ>
```

拡張機能が保存した txt は、1行目を `# <id>|タイトル` にして `<本文フォルダ>` に入れる。

4. `python -m pipeline.validate` を通して、`commu_index.json` をコミットする。

## ローカル照合エンジン（matcher/）

手元のスクリーンショットがどのカード・イベントの何話かを調べる。サイトとは独立していて、DB の既定は `work/matcher.db`（git に入らない。消すと登録し直しになる）。

### 登録

`--parent-id` は `data/cards.yaml` か `data/scenarios.yaml` の `id`。

```sh
python -m matcher.ingest images --parent-id "<id>" --ep ep01 shots/    # ファイルかフォルダ
python -m matcher.ingest images --parent-id "<id>" --ep ep01 --replace shots/  # その話を入れ替える
python -m matcher.ingest jsonl records.jsonl
python -m matcher.ingest stats
python -m matcher.ingest delete --parent-id "<id>" --ep ep01           # --ep を省くと全話
```

- `images` は `--no-ocr` で OCR を省ける（視覚特徴だけ登録する）。
- カタログにない ID は、`--allow-unknown-id` を付けないと登録しない。
- `jsonl` は 1 行 1 フレームで、`parent_id` と、`text` か `image_path` が必要。ほかに `ep`、`ep_title`、`seq`、`speaker` を指定できる。`image_path` の相対パスは jsonl のあるフォルダが基準。1 行でも不正なら全件登録しない。`jsonl` では画像を OCR しない。

```json
{"parent_id": "<id>", "ep": "ep01", "speaker": "櫻木真乃", "text": "…", "image_path": "shots/001.png"}
```

### 自動収集（無操作）

コミュ画面（右下に「早送り×4」がある画面）を監視し、台詞の表示が止まって内容が変わったコマを保存する。画面の取得は Windows 専用。

**Web UI から（おすすめ）**

1. `python -m matcher.server` を起動し、「自動収集」タブを開く。
2. 「自動収集を開始」を押して、ゲームのコミュを再生する。カードと話が分かっていれば、先にプリセットで選ぶ。
3. 読み終わったら「停止」を押す。
4. 「未分類セッション」でサムネイルを確認し、カードと話を選んで「このカード・話で一括確定」を押す。要らないものは「破棄」（元に戻せない）。

確定した分は、すぐに検索に出る。記録中のセッションは、コミュが終わるか停止するまで確定・破棄できない。

**コマンドから**

```sh
python -m matcher.watch                                   # 未分類で保存（Ctrl+C で終了）
python -m matcher.watch --parent-id "<id>" --ep ep01      # 保存先を指定
python -m matcher.watch --fullscreen --interval 0.4       # 画面全体を撮る
```

ほかの引数は `--window`（ウィンドウ名の一部。既定は `シャイニーカラーズ`）、`--ocr`、`--db`、`--no-check-commu`。コマンドで保存した未分類も、Web UI の「自動収集」タブで確定する。

- コミュ以外の画面がしばらく続くと、そこでセッションを区切る（既定は連続 8 フレーム）。
- OCR でコミュ冒頭の話タイトルを読めて、`data/episodes.yaml` の 1 件に絞れたときは、そのセッションを自動で確定する。同梱の RapidOCR モデルは中国語・英語向けなので、日本語のタイトルは読めないことがあり、その場合は未分類のまま残る。

### 検索

```sh
python -m matcher.server                      # --port 8765 --db <path> --ocr auto|rapidocr|tesseract|null
python -m matcher.search screenshot.png --top 5
python -m matcher.search --text "台詞" --speaker 真乃
```

- `--text` と `--speaker` は OCR の結果より優先する。
- サーバーには認証がない。`--host` は既定の `127.0.0.1` のままにする。
- OCR は `rapidocr-onnxruntime`、なければ `scripts/ocr`（`npm install` が必要）を使う。どちらもなければ、画像の特徴と手で入力した文字だけで探す。

## サイトの見た目を直したとき

`assets/` を直したら、`index.html` の `?v=` を新しい値にする（古い JS がキャッシュに残るのを防ぐ）。
