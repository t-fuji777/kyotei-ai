# kyotei-ai

競艇(ボートレース)3連単AI予測システム「アリテイ」。

## 構成

- データ源: 公式 mbrace 番組表(B)・競走成績(K) LZHファイル 直近5年分 + ファン手帳(期別成績) + 当日の直前情報・オッズ
- 学習(世代2 = 本番。`scripts/train.py` の `MODEL_GEN = 2`。2026-10-08〜): 45 + 履歴108 = 153特徴量、条件づけ分解ロジットの LightGBM 1本で3連単120通りを直接確率化。毎朝学習し直す。詳しくは下の「モデルの世代」
- 学習(世代1 = 切り戻し用。`MODEL_GEN = 1` に戻すと翌朝から世代1): LightGBM 3段二値モデル(1着/2着内/3着内、45特徴量) + 3段Plackett-Luce型で3連単120通りを確率化
- 厳選プラン: 上位3点買い。5R以降・安定水面の会場・TOP3合計確率がしきい値以上(世代2は45%)・3点すべて3.1倍以上。締切15分前に、直前に取り直したオッズで判定して確定の印(`tk`)を打つ。確定後は変えない(`scripts/common.py` の `stamp_plans`)。松プランは 2026-09-01 に終売
- 配信: GitHub Actions 自動実行 + GitHub Pages PWA (`docs/`)。厳選の確定と結果は Web Push で通知(`scripts/notify.py`、受け口は `push-worker/` の Cloudflare Worker)
- 的中実績: 前日結果と予測を突合して自動記録(`docs/accuracy.json`。全レース/注目・様子見/厳選)。購入額は、フライング・出遅れ・欠場の艇を含む買い目(返還)を引いた額で数える(厳選は 2026-12-27 から。返還の額は日の行の `sen_refund`)

## ワークフロー

| ファイル | 役割 | 起動 |
|---|---|---|
| daily.yml | 前日結果反映 + 学習・配布 + 較正表 + 当日予測 → `docs/predictions/` `docs/accuracy.json` `docs/calib.json` | 毎朝(予約を1時間おきに7回。番組表の公開後に最初に着弾した回が実行し、残りは省く) |
| auto-update.yml | 開催中の周回。直前情報の反映・オッズ・厳選の確定(打刻)・結果・通知・3連単の板の記録(`data/boards/`) | daily / watchdog / 自分自身が起動(5時間ごとに引き継ぎ)。7:00〜23:30 JST |
| watchdog.yml | 朝の公開とモデル配布の監視。欠落していれば daily を起動し、復旧しなければ Issue とメールで通知 | 1日4回 |
| tests.yml | 軽いテスト一式(下の「テスト」) | main への push(scripts / tests / 画面 / ワークフロー / constraints.txt が変わった時) |
| train.yml | 学習 → Release(`model-live`)へ配布 + `data/model/`(予備)更新 + `docs/model_report.json`。入力 `dry_run` で配布・commit を省いて所要時間とメモリだけ測れる | 手動 |
| backfill.yml | 期間指定でB/K取得・解析 → `data/races/entries_YYYY.csv.gz` | 手動 |
| notify-test.yml | プッシュ通知の設定の確認(文面を入れるとテスト通知を送る) | 手動 |
| sample.yml | 指定日の生B/Kテキストを `sample_raw/` に保存(パーサ検証用) | 手動 |

2026年6月の立ち上げ期に使っていた手動用のワークフロー(all / live / odds / results / accbackfill / assemble2)と、それ専用のスクリプト(update_live.py / fetch_odds_only.py / fetch_results_only.py)は 2026-12-26 に削除した。開催中の周回(auto-update)に置き換わって半年使っておらず、押すと周回の書き込みを古い状態で上書きしたり、過去の実績を今の数え方で書き換えたりする作りだったため。

## モデルの世代

| 世代 | 作り | 配布物の形 | 状態 |
|---|---|---|---|
| 1 | 45特徴量。二値モデル3本(1着 / 2着以内 / 3着以内)を3段の式で3連単120通りにする | 形1: `model_win.txt` `model_top2.txt` `model_top3.txt` + `meta.json`(約10MB) | 切り戻し用。`scripts/train.py` の `MODEL_GEN = 1` |
| 2 | 世代1の45 + 履歴108(選手の実力値・モーター・節間・展示の癖など。`scripts/features_hist.py`)= 153特徴量。1着→2着→3着の条件づけ分解ロジットを LightGBM 1本で学習し、120通りを直接出す | 形2: `model.txt` + `meta.json`(約7MB) | 本番(2026-10-08〜)。`MODEL_GEN = 2` |

- 予測側は読み込んだモデルの形で経路を選ぶので、どちらの形の資産・予備でも動く。
- 各レースには買い目を作ったモデルの世代 `g` を書き、厳選のしきい値と較正表はレースの世代で引く(`scripts/common.py` の `SENGEN_CFG_BY_GEN`)。同じ日に世代の違う買い目が混ざっても、各レースは自分の世代の数字で判定される。
- 世代2の較正表の種(`data/calib_seed_gen2.json`。学習に使っていない試験期間の予測から作る)は train.py が書き、daily が commit する。当日分の特徴量の保存 `data/feat_cache/` は gitignore。
- 世代2の厳選のしきい値(`top3p_min` 0.45、`cand_top4p_min` 0.43)は、取り直し後のデータで「学習に使っていない検証期間で世代1と同じ本数になる値」として 2026-10-06 に決めた(検証 0.4534・試験 0.4493)。
- 学習のたびに自己検査(`train.py` の `self_check`)が走り、予測の経路で作った特徴量が学習の表と一致しなければ配布しない(前回のモデルで動き続け、2日続くと watchdog が知らせる)。
- 健全性の基準値(`scripts/health_thresholds.json`)は 2026-11-03 に世代2の確率の出方に合わせて更新した。

## モデルの置き場

学習済みモデルは毎朝ほぼ全体が変わるため、git には積まず GitHub Release に置く(`scripts/model_store.py`)。

- Release `model-live`(prerelease)の資産 `model-YYYYMMDD-HHMM-<sha256先頭12桁>.tar.gz`: 毎日のモデル。daily が配布し、直近7個を残す。中身のファイル名は世代(形)で違う(上の表)
- `data/model/live_pointer.json`: 現行の資産名と sha256(参照先)。開催中ループなどはこれを見て資産を `data/model_live/` へ取得する。項目 `format`(無ければ 1)で形が分かる
- `data/model/`: 凍結した予備(30日ごとに更新)。資産を取得できない時はこれで動く。2026-11-03 に世代2の形へ替えた。予備の形は勝手には替えない(`model_store.py freeze` は形が違うモデルでは `--allow-format-change` が無い限り何もしない。train.yml の入力 `allow_format_change`)
- `data/model_build/` `data/model_live/` `data/feat_cache/`: 学習の出力・取得物・当日分の特徴量の保存(gitignore)

運用上の注意:

- 特徴量(`scripts/features.py` の `FEATURES` / `FEATURES_V2`、`scripts/features_hist.py`)を変えたら train.yml を手動実行する(取得済みの版や予備が新しいコードと合わなくなるため)
- 世代を切り替える前に、train.yml を `dry_run: true`(必要なら `model_gen`)で1回動かし、Actions 上の学習時間・メモリ・自己検査を確かめる(要約に出る)
- リポジトリ設定で immutable releases を有効にしない(資産を追加・整理できなくなる)
- 履歴を書き換える時は、先に `model-live` のリリースとタグを消す(タグが古い履歴を保持する。次の daily が作り直す)

## ライブラリと実行部品の版

- Actions で入れる Python のライブラリは `constraints.txt` で版を固定している(各 yml の pip install に `-c constraints.txt`)。無人で動くので、新しい版が出た朝に黙って動きが変わらないようにするため。上げる時は `constraints.txt` を書き換えて push する(tests.yml が同じ版で全部のテストを回す。入った版は tests の実行結果の注記 `versions` に出る)。
- Python は各 yml の `python-version: "3.12"`。上げる時は `constraints.txt` も対応する版へ一緒に上げる。
- 通知の送信に使う pywebpush と、その中で使う py-vapid / cryptography / http-ece / aiohttp も `constraints.txt` で固定している(2026-12-27)。
- 実行部品(`actions/checkout` など)は Node 24 で動く版を使う。
- 手元で動かす時の依存は `requirements.txt`(版は固定していない)。

## 初期セットアップ手順

1. backfill.yml を実行(例: start=20210601, end=今日)
2. train.yml を実行
3. daily.yml を手動実行して当日予測を確認
4. Settings → Pages → Branch: main / Folder: /docs を有効化

## スクリプト

- `scripts/common.py` 取得・LZH解凍・B/Kパーサ、厳選の条件と確定の印(`stamp_plans`)、払戻の目安
- `scripts/parse_fan.py` / `scripts/fetch_fan.py` ファン手帳(期別成績)の解析・取得
- `scripts/build_dataset.py` / `scripts/entries_io.py` 日次データセット構築・読み込み(読み込みの時に欠場 K0/K1 の行を除く。欠場の艇のいるレースは5行以下になり、学習の行列には入らない)
- `scripts/features.py` 特徴量(選手成績365/180/90日窓、会場×枠など45項目。世代2はこれに `features_hist.py` の履歴108項目を足す)
- `scripts/features_hist.py` 世代2の履歴特徴量(実力値・モーター・節間・展示の癖など108項目)
- `scripts/model_v2.py` 世代2のモデル(条件づけ分解ロジット。1レース156行 → 120通り)
- `scripts/train.py` 学習・バックテスト・自己検査(`MODEL_GEN` で世代1 / 世代2を切り替え)
- `scripts/predict_today.py` 当日予測JSON生成、直前情報での再予測(`--live` `--live-window`)
- `scripts/model_store.py` 学習済みモデルの配布(Release)・取得・検証・予備更新
- `scripts/update_results.py` 前日の結果反映・的中実績更新 / `scripts/recompute_sengen.py` 厳選の実績の手動再集計
- `scripts/build_calib.py` 表示する的中率の較正表(`docs/calib.json`)
- `scripts/update_all.py` 開催中の周回の本体(オッズ・打刻・結果・板の記録)。`scripts/fetch_odds.py` `scripts/fetch_result.py` `scripts/fetch_beforeinfo.py` `scripts/boards.py` `scripts/merge_dayfile.py` `scripts/publish_stamps.sh` を使う
- `scripts/notify.py` 厳選の確定と結果のプッシュ通知
- `scripts/daily_gate.py` daily の同日再実行を省く判定 / `scripts/ensure_loop.sh` 開催中の周回が動いていなければ起動
- `scripts/block_watch.py` 開催中の周回の実行機が boatrace.jp から拒否(403)されていないかの判定。拒否されていたら周回は5時間の引き継ぎを待たずに後継へ交代する(2026-12-12・12-26 の朝に、拒否された実行機で約3時間なにも取れなかったため。2026-12-26 追加)
- `scripts/healthcheck.py` + `scripts/health_thresholds.json` watchdog の判定

`cloudflare-worker/` は朝の起動用だった旧 Worker(2026-09 から停止。今は使っていない)。`push-worker/` がプッシュ通知の受け口で稼働中。

## テスト

`tests/` のテストは pytest ではなく1本ずつ直接動かす(通れば最後に `ALL OK`(front_push_test.mjs は「全N件 成功」)が出て終了コード 0)。リポジトリの根で:

```
PYTHONUTF8=1 python -X utf8 tests/test_parse_b.py   # Python のテスト(Windows では PYTHONUTF8=1 を付ける)
node tests/front_push_test.mjs                       # アプリ側(docs/index.html, docs/sw.js)のテスト
```

手元の依存は `pip install -r requirements.txt`(`test_workflows_gen2.py` が yml の構造まで見るには `pyyaml` も)。

- 軽いテスト(通信なし・リポジトリの中身だけで動く・合計1〜2分)は `.github/workflows/tests.yml` が自動で回す。動くのは main への push で `scripts/` `tests/` `docs/index.html` `docs/sw.js` `.github/workflows/` `constraints.txt` のどれかが変わった時(Actions から手動実行も可)。開催中ループや daily の「auto results」の commit(`docs/predictions/` など)では動かない。回すもの: `test_parse_b` `test_daily_gate` `test_record_rules` `test_update_all_stamps` `test_gen_rules` `test_build_calib` `test_fetch_before` `test_features_rookie` `test_workflows_gen2` `test_notify_push` `test_model_store` `test_train_v2 --quick` `test_merge_dayfile` `test_boards` `test_year_boundary`、node の `front_push_test.mjs` `front_gen_test.mjs`。1本ずつ手順に分け、途中で1本落ちても残りを回し、1本でも落ちればワークフローは失敗(要約に結果の一覧が出る。落ちた手順のログを見る)。
- コードを push した後は tests.yml の結果を必ず見る(2026-11-03 に予備モデルを入れ替えた時、見ずに進めて1か月落ちたままだった)。
- `test_notify_integration.py`(実物の pywebpush / py_vapid を通し、127.0.0.1 に立てた偽の配信サーバーへ送る)は、tests.yml が「本番と同じ一式」を入れた別の環境で回す(2026-12-27 から。以前は手元だけの扱いで、通知の文面を変えた10月から期待値が古いまま落ちていた)。手元で回す時は pywebpush を入れた環境で(入っていなければ「飛ばした」と出て終わる)。
- 重いテストは手元だけで回す(tests.yml では回さない):
  - `test_features_hist.py` `test_model_v2.py` `test_predict_v2.py`: 実験フォルダ(環境変数 `KYOTEI_REBUILD_DIR`)の成果物や main のクローンが要り、全期間の履歴の特徴量を何度も作るので 2〜4分・作業メモリ 4GB 台。`test_predict_v2.py` の世代1のモデルは、予備が形1だった最後の commit から取る(浅いクローンでは動かない)
  - `test_train_v2.py` を `--quick` 無しで: entries での世代2の学習(約3〜6分・作業メモリ 3GB 台)

## 免責

予測は参考情報です。的中・回収を保証するものではありません。
