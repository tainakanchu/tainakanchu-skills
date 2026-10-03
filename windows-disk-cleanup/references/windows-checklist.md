# Windows 側のチェックポイント

`scripts/audit-windows.ps1` が自動で集計する項目と、目視・ユーザー確認が要る項目をまとめる。区分（A/B/C）は目安で、最終判断は根拠を確認してから行う。

パス表記: `%USERPROFILE%`（= `$env:USERPROFILE`）、`%LOCALAPPDATA%`、`%APPDATA%`、`%ProgramData%`。

## 1. OneDrive の物理サイズ判定

OneDrive フォルダのサイズをエクスプローラーや `du` で見ると、**クラウドのみのファイルも論理サイズで数えられる**。実際にディスクを使っているかはファイル属性のビットで判定する。

| 属性 | 値 | 意味 |
|---|---|---|
| Offline | `0x1000` | 実体がローカルに無い |
| RecallOnOpen | `0x40000` | 開くと取得される（クラウドのみ） |
| Pinned | `0x80000` | 「このデバイス上に常に保持する」 |
| Unpinned | `0x100000` | 「空き容量を増やす」が指定済み |
| RecallOnDataAccess | `0x400000` | データにアクセスすると取得される（クラウドのみ） |

- `Offline | RecallOnOpen | RecallOnDataAccess` のいずれかが立っていれば「クラウドのみ」、それ以外は「ローカル実体あり」として集計する。
- PowerShell の例（読み取りのみ。ファイルの中身は読まない）:
  ```powershell
  $cloud = 0x1000 -bor 0x40000 -bor 0x400000
  Get-ChildItem -LiteralPath $env:OneDrive -Recurse -File -Force -ErrorAction SilentlyContinue |
    Group-Object { if (([int]$_.Attributes -band $cloud) -ne 0) { 'cloud-only' } elseif (([int]$_.Attributes -band 0x80000) -ne 0) { 'local-pinned' } else { 'local' } } |
    ForEach-Object { '{0,-13} {1,8} files {2,10:N1} GB' -f $_.Name, $_.Count, (($_.Group | Measure-Object Length -Sum).Sum / 1GB) }
  ```
  ファイル数が多いと遅いので、`audit-windows.ps1 -Sections OneDrive` を優先する（C# で走査し、フォルダ別・年別に出す）。
- ReparsePoint 属性を持たないファイルは OneDrive の管理外（未同期）の可能性がある。`desktop.ini` 程度なら問題ないが、数が多ければ同期状態を確認する。
- **Pinned のままでは「空き容量を増やす」が効かない。** 先にフォルダの右クリックで「このデバイス上に常に保持する」を外してから「空き容量を増やす」を実行する。
- **大量にあるときは段階的に進める**（年単位・フォルダ単位など）。数百 GB を一度に解除すると同期処理が重くなる。
- 実行前に OneDrive の Web 側で件数・容量が揃っていること（＝クラウドに実体があること）をユーザーに確認してもらう。
- **クラウドのみのファイルは、開くと再ダウンロードされて容量を食う。** たとえば DAW のプロジェクトフォルダや動画素材がクラウドのみになっていると、作業で開いた瞬間に数十 GB 落ちてくる。空きが少ないときは、必要なプロジェクト単位でだけ「常に保持する」にするよう伝える。

## 2. Downloads

- **同名の zip と展開済みフォルダの併存**: 展開先の中身が揃っていれば zip は A。`audit-windows.ps1` は同じフォルダにある同名ディレクトリを検出する。
- **古いインストーラー**: `.exe` / `.msi` / `.iso` / `.msix`、プラグインやドライバのインストーラー zip（名前に setup / install など）。再取得できるものは A。ただしライセンス再認証やオフライン再インストールに必要なもの、配布終了したものは除く。
- **重複判定**: 20MB 以上のファイルを、サイズが同じもの同士で「先頭・中間・末尾」の部分 MD5 を比べる（`-HashDuplicates`）。**サイズの一致だけでは別物のことがある**（カメラの分割動画などは偶然同じサイズになる）。部分ハッシュが一致した組でも、消す側（どちらのパスを残すか）はユーザーに選んでもらう。
- 大容量の動画・素材アーカイブはユーザーが意図して置いていることが多い。不要物と決めつけず B（外部退避）として提示する。

## 3. 開発キャッシュ（A）

| 場所 | 実行方法 |
|---|---|
| `%LOCALAPPDATA%\Yarn\Cache` | `yarn cache clean` |
| `%LOCALAPPDATA%\pnpm\store`、`%USERPROFILE%\.pnpm-store` | `pnpm store prune`（参照されていない分だけ消える。使用中プロジェクトのハードリンク元なので丸ごと消さない） |
| `%LOCALAPPDATA%\pnpm-cache` | 削除 |
| `%LOCALAPPDATA%\npm-cache`、`%APPDATA%\npm-cache` | `npm cache clean --force`（`_npx` も削除可） |
| `%LOCALAPPDATA%\ms-playwright` | `npx playwright uninstall --all`（必要時に再 DL） |
| `%LOCALAPPDATA%\pip\Cache`、`%LOCALAPPDATA%\uv\cache` | `pip cache purge`、`uv cache clean` |
| `%USERPROFILE%\.nuget\packages`、`.gradle\caches`、`.cargo\registry` | B: 次回ビルドで再取得 |
| ブラウザキャッシュ（Edge / Chrome の `User Data\*\Cache`、`Code Cache`、`GPUCache`、`Service Worker\CacheStorage`） | ブラウザ設定の「閲覧データの削除」でキャッシュのみ |

## 4. アプリのキャッシュ

- **iTunes**
  - `%APPDATA%\Apple Computer\iTunes\iPad Software Updates`（iPhone も同様）: ファームウェアのダウンロード。A（iTunes を閉じて削除）。
  - `%ProgramData%\Apple Computer\iTunes\iPad Temporary Files`（iPhone も同様）: 一時ファイル。A（管理者権限）。
  - `%APPDATA%\Apple Computer\MobileSync\Backup`（Store 版は `%USERPROFILE%\Apple\MobileSync\Backup`）: 端末バックアップ。C。古い世代だけを iTunes / Apple Devices の「バックアップを管理」から消す。
- **DJ ソフトの旧バージョンの解析キャッシュ**
  - 例: Traktor は `Documents\Native Instruments\Traktor <version>` をバージョンごとに作り、それぞれに波形キャッシュ `Stripes\` と `Transients\` を持つ。現行バージョン（`collection.nml` の更新日が最新のもの）以外のキャッシュは A。
  - **削除前に旧フォルダの `collection.nml` と `Backup\` を別の場所にコピーしておく。** 小さいので残してよい。
  - rekordbox の解析データ（`%APPDATA%\Pioneer\rekordbox\share\PIONEER\USBANLZ`）は再解析に時間がかかるので基本は残す（C）。
- メールクライアントのローカルコピー（Thunderbird の Profiles など）: IMAP ならサーバーに実体がある。オフライン保存の設定を減らす（C）。
- Docker Desktop: `docker system prune -a` → Docker Desktop の「Clean / Purge data」→ `docker_data.vhdx` の compact（C、`compact-vhdx.md`）。

## 5. システム

| 対象 | 区分 | 方法 |
|---|---|---|
| `hiberfil.sys` | C | 休止状態・高速スタートアップを使わないなら管理者で `powercfg /h off` |
| `pagefile.sys` | C | **削除は非推奨。** 自動管理で肥大していれば「システム → 詳細設定 → パフォーマンス → 仮想メモリ」で固定値にする |
| `C:\Windows\WinSxS` | C | 手で消さない。管理者で `DISM /Online /Cleanup-Image /AnalyzeComponentStore` → `DISM /Online /Cleanup-Image /StartComponentCleanup`。ハードリンクのため単純な合計は過大に見える |
| `C:\Windows.old`、`$WINDOWS.~BT`、`$Windows.~WS` | B | 「ディスクのクリーンアップ」→「以前の Windows のインストール」。以前のバージョンに戻せなくなる |
| `C:\Windows\SoftwareDistribution\Download` | A | 「ディスクのクリーンアップ」→「Windows Update のクリーンアップ」 |
| `C:\Windows\Temp`、`LiveKernelReports`、`Minidump`、WER | A | 管理者で削除、またはディスクのクリーンアップ |
| `C:\Windows\Installer` | 禁止 | 触らない |

## 6. 注意

- **ライブラリは絶対パスで参照されている。** iTunes Media、rekordbox（`master.db`）、Traktor（`collection.nml`）、DAW のサンプルフォルダやプロジェクトは、ファイルの絶対パスを保持している。移動するとリンクが切れるので、外部に移すなら
  - ドライブレターとフォルダ構成を維持する（外付けドライブに固定のドライブレターを割り当てる）か、
  - 各ソフトの再ロケート機能でパスを付け替える
  ことを事前にユーザーと決める。
- 音楽ライブラリの重複削除は、手間とリスクの割に得られる容量が小さいことが多い。まず簡易判定（同名・同サイズ）で見込みを出してから提案する。
- **外部退避はコピーを検証してから削除する。** 件数・合計サイズ・必要なら部分ハッシュを突き合わせる。
- サイズは論理サイズ。圧縮・スパースファイルの実割り当ては異なる（vhdx は `audit-windows.ps1` が Allocated も出す）。
- 管理者でない状態で調査すると、`ProgramData` や `C:\Windows` 配下はアクセス拒否で小さく出る。数値は下限として扱う。
