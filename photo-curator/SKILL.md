---
name: photo-curator
description: >-
  大量のローカル写真フォルダ（1,000 枚超、JPEG/HEIC/RAW(ORF/CR2/CR3/NEF/ARW/DNG/RW2/RAF)/PNG/動画 MP4/MOV）を解析し、
  撮影日時・撮影場所(GPS/逆ジオコーディング)・カメラ/レンズ/設定・動画の長さを抽出、ブレ/露出/連写重複を機械的に選別したうえで、
  Claude が構図（三分割・リーディングライン・主題・光・瞬間・背景）を目視評価してベストショットを選び、HTML ギャラリーを出力する。
  「写真の整理」「写真を選別して」「ベストショットを選んで」「いい写真を選んで」「アルバムを作りたい」「旅行写真をまとめて」
  「フォトブック/ブログ/SNS 用に写真を選んで」「撮影日時や撮影場所を調べたい」「EXIF を見たい」「ジオタグ」「構図を評価して」
  「この写真フォルダから良いのを」など、写真フォルダや多数の画像ファイルが話題に出たら、明示的に頼まれていなくても積極的にこのスキルを使うこと。
  Use for any request to sort, cull, rank, curate, map, or extract metadata from a folder of photos/videos.
---

# photo-curator

大量の写真から「人に見せたい数十枚」を選び、日時・場所・カメラ情報つきの HTML ギャラリーにする。

**設計思想**: 1,000 枚を全部 Claude が見るのはトークン的に不可能かつ無駄。そこで
1. **スクリプト**が全数を機械処理（メタデータ・サムネ・ブレ/露出・連写集約・シーン分割）して ~100 枚に絞り、
2. **Claude** はその候補だけをコンタクトシート（12 枚/1 画像）で見て構図・光・瞬間を判断し、
3. 最終候補だけ 1024px で確認して確定する。

機械は「技術的に破綻していないか」、Claude は「良い写真か・物語になっているか」を担当する。

## 前提ツール

- `uv`（Python スクリプトは PEP 723 の単一ファイル。依存は初回に自動インストール）
- `exiftool`（メタデータ一括抽出）、`ffmpeg`（動画フレーム）
- 無ければ nix で一時的に用意して実行する:
  ```
  nix shell nixpkgs#uv nixpkgs#exiftool nixpkgs#ffmpeg -c uv run <script> ...
  ```

スクリプトは `scripts/` にある（このファイルからの相対パス）。以下 `$S` = このスキルの `scripts` ディレクトリ、`$W` = 作業ディレクトリ。

## ワークフロー

### 1. ヒアリング（短く、まとめて 1 回で）

- **入力フォルダ**（複数可）と除外したいもの（例: `--exclude '*/converted/*'`）
- **用途**: 旅行アルバム（既定）/ ブログ / 印刷 / SNS / ポートフォリオ → `references/composition.md` の「用途別の調整」に従う
- **最終枚数**: 既定 20〜30 枚（1,000 枚なら 25 前後、200 枚なら 12〜15 前後）
- **逆ジオコーディング（地名化）をしてよいか**: 座標を OpenStreetMap Nominatim に送信する外部通信なので必ず確認。断られても GPS 座標と地図表示は使える。
- 作業ディレクトリ: 既定は scratchpad などの一時領域（例 `$SCRATCH/photo-curator/<フォルダ名>`）。**元フォルダには絶対に書き込まない**（全スクリプトは読み取り専用で、出力は `--work`/`--out` のみ）。

注意として伝える:
- **OneDrive 等のオンデマンドファイル**は読み込み時にダウンロードが走る（初回は 1 枚数秒かかることも、ディスク容量も消費）。WSL から `/mnt/c/...` を読む場合も同様。
- 出力ギャラリーには GPS 座標が含まれる（共有時に注意）。

### 2. scan → cull →（任意）geocode

```bash
uv run $S/scan.py <dir> [<dir2> ...] --work $W [--exclude GLOB ...] [--jobs 8]
uv run $S/cull.py --work $W --target <最終枚数の約4倍, 既定120>
uv run $S/geocode.py --work $W --lang ja      # 同意を得た場合のみ
```

- **scan.py**: 再帰的に探索（隠しフォルダ/.tmp* は除外）、exiftool を一括実行、RAW+JPEG 同名ペアは 1 項目（JPEG で表示・`raw_path` 付与）、iPhone の Live Photo の同名 MOV は写真に付属。サムネ `work/thumbs/<id>.jpg`（長辺 1024, 回転補正済み）と指標（ラプラシアン分散・4×4 タイル最大値・コントラスト正規化シャープネス・輝度・白飛び/黒つぶれ率・カラフルネス・dHash）を `work/catalog.json` に保存。**差分実行**: サイズと mtime が同じファイルは再利用するので、中断しても再実行すれば続きから。壊れたファイルは `error` に記録して続行。
  - 日時の優先順: EXIF DateTimeOriginal(+OffsetTime) → QuickTime CreationDate(オフセット付) → QuickTime CreateDate(UTC→撮影地の推定タイムゾーン。写真の OffsetTimeOriginal の最頻値、無ければシステム tz。`--video-tz +09:00` で上書き) → ファイル mtime。`datetime_source` に出所を記録。
  - `likely_non_photo`: ファイル名がスクリーンショット系、またはカメラ情報なし かつ（PNG/GIF/WebP・画面比 ≥1.95・LINE 等の受信画像名）。cull で除外される（`--include-non-photo` で含める）。
- **cull.py**: 時刻順に並べ、45 分以上の空白 or 2 km 以上の移動でシーン分割。シーン内で連写/類似（90 秒以内かつ dHash 距離 ≤12、または距離 ≤6）をグループ化して代表 1 枚に集約。tech_score（シーン中央値比のシャープネス＋露出＋彩度）で順位付けし、シーンの枚数の平方根に比例して `--target` 枚を配分（どのシーンも最低 1 枚）。出力:
  - `work/sheets/sheet_NNN.jpg` — 候補のコンタクトシート（時系列、4×3、`#12` の大きなラベル、シーン id・時刻・`x3`=類似カット数）
  - `work/sheets/videos_NNN.jpg` — 動画（`V3` ラベル、長さ付き）
  - `work/sheets/rejects_NNN.jpg` — ブレ判定で落としたもの（`R2` ラベル）
  - `work/sheets/index.json`（ラベル→id）、`work/shortlist.json`、`work/scenes.json`、`work/cull_stats.json`
  - 時間がずれたカメラ混在などでシーンがおかしければ `--scene-gap-min` / `--scene-jump-km` を調整して再実行（数秒）。
- **geocode.py**: 座標を約 100 m 単位（`--precision 3`）に丸めて重複排除し、1 req/秒で問い合わせ。`work/geocache.json` にキャッシュ。`place`（例「京都府 京都市東山区」）を catalog とシーンに書く。**geocode の後に cull を再実行すると、シーン名にも地名が入る**。

完了後、`cull_stats.json` と scan のログ（件数・GPS 付き枚数・エラー数）をユーザーに 2〜3 行で報告してから目視審査へ進む。

### 3. 目視審査（Claude の仕事の本体）

まず `references/composition.md` を読む。

**パス 1 — コンタクトシートで一次選考**
- `work/sheets/sheet_*.jpg` を Read ツールで**全部**見る（1 枚 ≈ 12 カット）。`scenes.json` を横に置き、シーンの流れを掴みながら。
- 最終枚数の **約 2 倍**を候補にする。各候補のラベルと一言メモ（何が良いか）を控える。
- `videos_*.jpg` も見て、掲載する動画を数本選ぶ（記録性・雰囲気が良いもの）。
- `rejects_*.jpg` は 1〜2 枚なのでざっと見て、意図的なブレ・シルエット・夜景など救える作品があれば候補に戻す。
- ラベル→id は `sheets/index.json` の `labels` で引く。

**パス 2 — 最終候補を 1 枚ずつ確認**
- 候補の `work/thumbs/<id>.jpg`（1024px）を Read で見て、ピント（特に人物の目）・水平・端の処理・表情を確認し、確定する。
- 同一シーンで似た候補が残ったら、ここで並べて比較して 1 枚に絞る。
- 必要に応じて catalog の `camera`, `width/height`（印刷用途の解像度）, `place` を参照する。

**バランス**: 日・シーンごとに最低 1 枚、引き/寄り/人物/縦横を混ぜる、ほぼ同じ絵は 1 枚に。highlight は別シーンから 3〜5 枚。

**トークン予算の目安**: シート 1 枚 ≈ 1.5〜2k トークン、サムネ 1 枚 ≈ 1k。1,000 枚 → 候補 120 枚 = シート 10 枚 + 最終確認 50 枚で ≈ 70k。予算が厳しければ `--target` を下げる（60〜80）か `--sheet-cols 5 --sheet-rows 4` で 1 枚の密度を上げる（ラベルは読めるが細部は見えにくくなる）。

### 4. picks.json → ギャラリー

`references/picks-schema.md` に従って `$W/picks.json` を書く（Write ツール）。コメントは「なぜ良いか」を具体的に（構図・光・瞬間のどれが効いているか）。シーンには `scenes` でタイトルを付けるとタイムラインが読みやすくなる。

```bash
uv run $S/build_gallery.py --work $W --picks $W/picks.json --out <出力先> [--title "..."] [--copy-originals]
```

- 出力先の既定提案: 元フォルダの外（例 `~/Pictures/curated/<名前>` や scratchpad）。ユーザーの指定を優先。
- `index.html` + `img/`（長辺 2048px と 480px）。単一 HTML・相対パスなので、フォルダごと渡せばどこでも開ける（地図タイルと Leaflet のみオンライン時に読み込み）。
- `--copy-originals` で採用写真の元ファイル（RAW ペア含む）を `originals/` にコピー。無指定時、元ファイルへのリンクは `file://` パス。
- 内容: ヘッダ（期間・件数）、ハイライト、ベストショット一覧＋ライトボックス（←/→/Esc、スワイプ）、日→シーンのタイムライン、地図、動画、選別統計。ライト/ダーク対応。

### 5. 報告

- `index.html` のパス。WSL なら `wslpath -w <path>` で Windows パスも併記（エクスプローラ/ブラウザで開ける）。`wslview <path>` で直接開ける場合もある。
- 選定のサマリ: 何枚から何枚、シーン構成、highlight の 3〜5 枚とその理由を一言ずつ。
- 統計（除外したスクショ数、ブレ判定数、類似集約数、エラー数）と、日時が mtime 由来のファイルがあればその旨。
- プライバシー注意: ギャラリーには GPS 座標と Google マップリンクが含まれる。共有するなら位置情報の扱いに注意。

## トラブルシュート

- `exiftool not found` → 上記 nix shell 経由で実行。
- 処理が遅い → OneDrive のダウンロード待ちが大半。`--jobs` を増やしても回線律速。中断しても差分実行で再開できる。
- 一部ファイルが `error` → `catalog.json` の `error` を確認（壊れた/未対応 RAW 等）。全体は止まらない。
- 動画の時刻が 9 時間ずれる → `--video-tz` で明示して `scan.py --rescan`。
- 似た写真が集約されない / されすぎる → `cull.py --burst-hamming` / `--dup-hamming` を調整。
