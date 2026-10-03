---
name: windows-disk-cleanup
description: >-
  Windows（＋WSL2）の C ドライブが逼迫したときに、読み取り専用の調査 → 消せる/退避できる/要判断の仕分け → ユーザー承認 →
  承認分だけ実行 → WSL の ext4.vhdx / Docker の docker_data.vhdx の compact、までを安全に進めるワークフロー。
  OneDrive の物理サイズ（ローカル実体 vs クラウドのみ vs 常に保持）判定、Downloads の古いインストーラー・zip と展開フォルダの重複・
  部分 MD5 による重複検出、yarn/pnpm/npm/playwright などの開発キャッシュ、iTunes/DJ ソフトのキャッシュ、hiberfil/pagefile/WinSxS、
  WSL 内の Rust target/・git worktree の残骸・nix の世代と dead path・pnpm store・各種キャッシュまで扱う。
  「C ドライブがいっぱい」「C ドライブの空きがない」「ディスク容量が足りない」「容量を空けたい」「ストレージを整理したい」
  「WSL の vhdx がでかい」「ext4.vhdx を縮めたい」「WSL が容量を食っている」「docker_data.vhdx を小さくしたい」
  「いらないファイルを選定して」「消していいファイルを探して」「退避できるものを探して」「外付けに逃がせるものは？」
  「OneDrive がディスクを食っている」「Downloads を整理したい」「キャッシュを消したい」など、Windows/WSL のディスク容量が話題に出たら、
  明示的に頼まれていなくても積極的にこのスキルを使うこと。
  Use for any request about a full C: drive, low disk space on Windows or WSL2, shrinking/compacting WSL vhdx files, or finding files to delete/move.
---

# windows-disk-cleanup

C: ドライブ逼迫時に「何を消してよいか」を根拠付きで洗い出し、ユーザーが承認したものだけを消し、最後に WSL の仮想ディスクを縮めて C: に空きを戻す。

**設計思想**
- **調査と実行を完全に分ける。** Phase 1〜2 は読み取りのみで、何も消さない。消すのは Phase 4 で、ユーザーが承認した許可リストの項目だけ。
- **「消してよい」根拠を必ず添える。** 再生成できるキャッシュなのか、クラウドに実体があるのか、どこからも参照されていないのか。根拠を書けないものは C（要判断）に回す。
- **WSL 内の削除だけでは C: は空かない。** ext4.vhdx は自動では縮まないので、Phase 5 の compact までやって初めて空きが戻る。

想定環境: Claude Code が WSL2 の中で動いていて、Windows 側には `powershell.exe`（interop）でアクセスする。Windows ネイティブの Claude Code でも Phase 1〜4 はそのまま使える（その場合 WSL 側の調査は `wsl.exe -e` 経由か省略）。

スクリプトは `scripts/` にある（このファイルからの相対パス）。以下、`$S` はこのスキルの `scripts` ディレクトリ、`$OUT` は出力置き場（scratchpad など。**リポジトリやユーザーのフォルダには書かない**）を指す。

## 絶対に守ること

1. **WSL の中から `wsl --shutdown` / `wsl --terminate` を実行しない。** Claude Code 自身が WSL ごと落ちる。compact はユーザーに Windows 側で実行してもらう（Phase 5）。`scripts/compact-vhdx.ps1` も WSL から起動しない（起動元に `wsl.exe` がいると自動で拒否する）。
2. **承認前に削除・移動・GC・prune・アンインストールをしない。** `npm cache clean`、`pnpm store prune`、`nix-collect-garbage`、`cargo clean`、`git worktree remove` なども「削除」に含める。
3. **`nix-collect-garbage -d` は使わない**（ユーザーが明示的に望んだ場合を除く）。全世代のロールバック先が消える。
4. **未コミットの変更がある git worktree は消さない。** 消すなら `target/` などのビルド成果物だけにする。
5. **処理中のものに触らない。** 走行中のビルドや変換ジョブ、他のエージェントが使っている一時ディレクトリは対象外にする。
6. **OneDrive のクラウドのみのファイルを読まない。** 中身を読むとダウンロードが走り、逆に容量を食う。ハッシュや `du` で実体を読む処理は、ローカル実体のあるファイルに限る。
7. **外部ストレージへの退避は「コピー → 検証 → 削除」の順。** 検証前に元を消さない。

## Phase 1 調査（読み取りのみ）

### Windows 側の実行方法（WSL から）

- `/mnt/c` 経由の `du` / `find` は 9P 越しで非常に遅い（数百 GB で数十分〜）。**Windows 側の集計は `powershell.exe` で Windows ネイティブに走らせる。**
- 文字化け防止のため、ワンライナーでは先頭で UTF-8 出力を指定する:
  ```bash
  powershell.exe -NoProfile -Command "[Console]::OutputEncoding=[Text.Encoding]::UTF8; Get-PSDrive C | Format-List Used,Free"
  ```
- 監査スクリプトはこう起動する（`-ExecutionPolicy Bypass` は `\\wsl.localhost\...` 上の ps1 を実行するのに必要）:
  ```bash
  powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$(wslpath -w $S/audit-windows.ps1)" \
    -Sections Drive,System,Wsl,DevCache,AppCache,Browser > $OUT/audit-windows-1.md
  powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$(wslpath -w $S/audit-windows.ps1)" \
    -Sections OneDrive,Downloads,TopDirs -Depth 1 > $OUT/audit-windows-2.md
  ```
- **`<3>WSL (...) ERROR: UtilAcceptVsock:271: accept4 failed 110` で失敗することがある**（WSL interop の一時エラー。負荷が高いときに出やすい）。少し待ってリトライする。連続で失敗する場合は間隔を空けて数回試し、それでもだめなら WSL 側の調査を先に進めて後で戻る。
- `-Format Json -OutFile <Windowsパス>` で JSON も出せる（`-OutFile "$(wslpath -w $OUT/audit.json)"` のように WSL 側のパスも指定できる）。重い重複検出（部分 MD5）は `-HashDuplicates` を付けたときだけ動く。
- `-File` 経由では配列引数が 1 つの文字列で渡るため、`-Sections` はカンマ区切り、`-Roots` / `-DupRoots` はセミコロン区切りで指定する（スクリプト側で分割する）。
- 所要時間の目安: Drive〜Browser は 1〜2 分、OneDrive・Downloads・TopDirs はファイル数次第で数分〜。節ごとの秒数が末尾に出る。

### WSL 側

```bash
$S/audit-wsl.sh > $OUT/audit-wsl.md            # 既定: --root ~ --scan ~ --depth 1
$S/audit-wsl.sh --root ~ --root /nix --depth 2  # 大きいところをもう一段掘る
```

df と vhdx 実サイズの比較、du 上位、Rust `target/`（git ブランチ・未コミット数つき）、git worktree 一覧（未コミット数・ローカル main へのマージ済み判定）、node_modules（ハードリンク重複排除済みの合計）、キャッシュ類、nix の dead path と世代数・`.direnv` GC root を出す。

### 進め方

- **サイズ集計は深さ 1〜2 から始め、大きいところだけ掘る。** いきなり全ファイルを列挙しない。
- **Windows 側と WSL 側はサブエージェントで並列に調べるとよい。** それぞれに「読み取りのみ。削除・GC・prune・compact は一切しない」と明記して渡し、結果は候補表の形式で返させる。
- 各側のチェックポイントは `references/windows-checklist.md` と `references/wsl-checklist.md` を参照する。スクリプトが拾わない項目（DAW やサンプルの参照先、クラウド側の保存状況など）はここで個別に確認する。
- 調査中も他のプロセスが書き込んでいれば数値は動く。計測時刻と、調査開始時と終了時の空き容量を控えておく。

## Phase 2 仕分け

区分:
- **A = 消して安全**: 再生成・再ダウンロードできる（キャッシュ、ビルド成果物、旧インストーラー、展開済み zip、同一内容の重複、ごみ箱）。
- **B = 退避推奨 or 条件付き**: クラウドや外部に移せば消せる、または次回ビルドが遅くなる・再取得に時間がかかるなどの代償がある（OneDrive のオンライン専用化、動画素材の外部退避、nix 旧世代、gradle キャッシュ）。
- **C = 要ユーザー判断**: 個人データ、参照されている可能性があるライブラリ、アプリやシステムの設定（DJ/DAW ライブラリ、スマホのバックアップ、メールのローカルコピー、hiberfil/pagefile、未マージの worktree）。

候補表のフォーマット（Windows と WSL で分けてもよい）:

| 場所 | サイズ | 種別 | 区分 | 根拠 | 実行方法 |
|---|---|---|---|---|---|
| `%LOCALAPPDATA%\Yarn\Cache` | 10GB | yarn キャッシュ | A | 再生成可能 | `yarn cache clean` |
| `~/work/<repo>-<branch>/target` | 8GB | Rust ビルド成果物 | A | worktree は clean、ブランチはマージ済み | `cargo clean` |
| `OneDrive\Pictures\...` | 150GB | 写真・動画（常に保持） | B | 同期済みでクラウドに実体あり | 「常に保持」解除 → 「空き容量を増やす」 |

そのあとに見込みを書く:
- **A だけ**: 約 N GB（内訳）
- **A + B**: 約 N GB（外部ストレージの空きが要るものは別記）
- **WSL 分は compact 後に C: へ戻る**（vhdx サイズ − 削減後の used の目安）

注意:
- サイズは論理サイズか実使用量かを明記する。OneDrive は属性ビットで「ローカル実体」と「クラウドのみ」に分ける。WSL の node_modules は pnpm のハードリンクで二重計上されやすい。nix は NAR サイズと du で 1.2 倍ほど違う。
- 現在の空きが少ない場合（目安 20〜30GB 未満）は、Windows Update や、クラウドのみのファイルを開いたときの再ダウンロードで空きを使い切る危険がある。報告の冒頭でそのリスクと、優先順（まず A、次にリスクの小さい B）を伝える。

## Phase 3 ユーザー承認

- AskUserQuestion などで範囲を確認する。例: 「A をすべて実行」「A のうち開発キャッシュだけ」「今回は調査結果だけ」。
- **B と C は項目ごとに個別に承認を得る。** まとめて「全部 OK」にしない。
- 承認結果から **許可リスト**（実行するコマンドを、フルパス入りで列挙）と **禁止リスト**（今回触らないもの）を作り、ユーザーに見せてから Phase 4 へ進む。

禁止リストに常に入れるもの（承認があっても慎重に扱う）:
- DJ / DAW のライブラリ本体（iTunes Media、rekordbox、Traktor の collection、DAW が参照するサンプルフォルダ）
- `C:\Windows\Installer`、`C:\Windows\WinSxS` の手動削除、`System Volume Information`
- 未コミットの変更がある worktree、処理中の一時ディレクトリ
- `nix-collect-garbage -d`、`wsl --unregister`（ディストリ丸ごと消える）

## Phase 4 実行

1. **実行前チェック**: 走行中のビルドやジョブがないか確認する（`pgrep -af 'cargo|rustc|node|pnpm|vite|gradle|nix'`、Windows 側は `Get-Process`）。iTunes・DJ ソフト・ブラウザなど、対象キャッシュを使うアプリは閉じてもらう。
2. **計測（前）**: C: の空き（`powershell.exe ... (Get-PSDrive C).Free`）、WSL の `df -B1 /`。
3. **許可リストだけを順に実行する。** 1 項目ずつ結果を確認し、想定外のエラー（アクセス拒否、使用中）が出たらスキップして報告に回す。禁止リストのパスが含まれていないか、`rm -rf` の対象パスを毎回目視で確認する。
4. Windows 側の削除は `powershell.exe` で `Remove-Item -LiteralPath '<path>' -Recurse -Force` を基本にする（`/mnt/c` 越しの `rm -rf` は遅く、使用中ファイルで止まる）。管理者権限が要る項目（`ProgramData` 配下、`powercfg /h off`、DISM）は、ユーザーに管理者 PowerShell で実行してもらうコマンドとして渡す。
5. **計測（後）**: 前後差を報告する。WSL 側は `df` の used が減っても C: は増えていないことを明記し、Phase 5 へつなぐ。

外部退避の手順（B を承認された場合）:
- `robocopy <src> <dst> /E /COPY:DAT /R:1 /W:1 /LOG:<log>` などでコピーし、件数と合計サイズ（必要なら部分ハッシュ）を突き合わせてから元を消す。
- ライブラリソフトが絶対パスで参照している場所は、移動するとリンクが切れる。ドライブレターを維持するか、各ソフトで再ロケートする手順をユーザーと確認する。

## Phase 5 vhdx の compact（ユーザーに Windows 側で実行してもらう）

WSL 内でファイルを消しても ext4.vhdx は縮まない。C: に空きを戻すには compact が要る。**ただし `wsl --shutdown` が必要で、WSL 内から実行すると Claude Code 自身が落ちる。** だから Claude は手順書を渡すところまでを担当する。

1. （WSL 内で、Claude が実行してよい）`sudo fstrim -av` で未使用ブロックを通知する。任意。
2. 手順書を作ってユーザーに渡す。内容は `references/compact-vhdx.md` に従う。要点:
   - 任意でバックアップ: `wsl --export <distro> <外部ドライブ>\backup.tar`
   - Windows の PowerShell で `wsl --shutdown`、Docker Desktop も終了
   - 管理者で diskpart: `select vdisk file="..."` → `attach vdisk readonly` → `compact vdisk` → `detach vdisk`
   - Windows 11 Home には Hyper-V モジュールが無く `Optimize-VHD` が使えないので diskpart を使う
   - 補助スクリプト: `scripts/compact-vhdx.ps1`（Windows のフォルダにコピーして、管理者 PowerShell から実行。`-DryRun` で中身の確認だけもできる）
   - vhdx のパスはレジストリ `HKCU:\Software\Microsoft\Windows\CurrentVersion\Lxss\*` の `BasePath` から引く（`references/compact-vhdx.md` にスニペット）
3. 再発防止として sparse VHD（`wsl --manage <distro> --set-sparse true` または `.wslconfig` の `[experimental] sparseVhd=true`）を紹介する。どちらもバックアップを取ってから行うよう明記する。
4. ユーザーが compact を終えて Claude Code を再開したら、C: の空きと vhdx サイズを再計測して最終報告する。

## 報告テンプレート

```
## ディスク整理の結果
- C: 空き: 調査開始 X GB → 実行後 Y GB（WSL compact 前） → compact 後 Z GB
- 実行した項目: N 件 / 合計 M GB（スキップ: 理由つきで列挙）
- 残った候補: B/C のうち未承認のもの（次回の判断材料）
- 次にやること: vhdx compact 手順（未実施なら）、再発防止策
```

## トラブルシュート

- **`accept4 failed 110`**: WSL interop の一時エラー。時間を空けてリトライする。`cd /tmp` してから実行すると通ることもある。
- **PowerShell の出力が文字化けする**: `[Console]::OutputEncoding=[Text.Encoding]::UTF8` を先頭に付ける。ps1 は ASCII のみで書く（Windows PowerShell 5.1 は BOM なし UTF-8 の ps1 を ANSI として読む）。
- **`/mnt/c` の集計が終わらない**: Windows 側は `audit-windows.ps1` か PowerShell のワンライナーで集計する。
- **管理者権限が無いので一部が小さく出る**: `audit-windows.ps1` の Drive 節に管理者かどうかが出る。`ProgramData` や `C:\Windows` 配下の数値は下限と考える。
- **compact しても数 GB しか減らない**: 先に中身を消していない（vhdx − used が小さい）か、fstrim されていない。`sudo fstrim -av` 後にもう一度 compact する。
- **OneDrive の「空き容量を増やす」が効かない**: 「このデバイス上に常に保持する」（Pinned）が付いたまま。先に解除する。
