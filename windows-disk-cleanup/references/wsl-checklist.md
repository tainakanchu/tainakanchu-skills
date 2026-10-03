# WSL 側のチェックポイント

`scripts/audit-wsl.sh` が自動で集計する項目と、判断のポイントをまとめる。すべての数値は `du -x`（実使用量）基準。

## 1. vhdx の場所と状態

- ディストリ一覧: `wsl.exe -l -v`（WSL 内から実行してよい。出力が UTF-16 で崩れるときは `WSL_UTF8=1 wsl.exe -l -v`）。
- vhdx の場所:
  - `%LOCALAPPDATA%\wsl\{GUID}\ext4.vhdx`（`wsl --install` で入れたもの）
  - `%LOCALAPPDATA%\Packages\<ディストリのパッケージ名>\LocalState\ext4.vhdx`（Microsoft Store 版）
  - 正確にはレジストリ `HKCU:\Software\Microsoft\Windows\CurrentVersion\Lxss\*` の `BasePath` と `DistributionName` で引く（`compact-vhdx.md` のスニペット）。
- Docker Desktop の `%LOCALAPPDATA%\Docker\wsl\disk\docker_data.vhdx` も確認する。WSL 内に docker が無くても、Docker Desktop 側で数 GB〜数十 GB 使っていることがある。
- **vhdx の実サイズと `df -B1 /` の used を比べる。** 差（vhdx − used）が「今 compact したら戻る量」の目安。差が小さければ、先に中身を消さないと compact しても戻らない。
- 使っていない別ディストリ（Stopped のまま）は `wsl --unregister <distro>` で丸ごと回収できるが、**中身が全部消える破壊的操作**なので C。必要なら先に `wsl --export`。

## 2. 肥大の典型

### Rust の `target/`

- 1 プロジェクトで数十 GB になる。**git worktree ごとに `target/` が複製される**ので、worktree を多用すると合計が膨れる。
- `target/debug/incremental` だけでも大きい。常用のプロジェクトは incremental だけ消す（次回ビルドは少し遅くなる程度）。
- 使っていない worktree は `cargo clean`（または `rm -rf <worktree>/target`）。ソースは失われない（A）。
- `audit-wsl.sh` は `CACHEDIR.TAG` のある `target/` を探し、git ブランチと未コミット数を添えて出す。

### git worktree の残骸

- `git worktree list --porcelain` で一覧。`prunable` は実体が消えた登録だけの残骸（`git worktree prune` で掃除。これも承認対象）。
- マージ済み判定はローカルの main/master 基準になりがち。**リモートや PR の状態も確認してから** worktree 本体を消す。
- **未コミットの変更がある worktree は消さない。** 消すのは target などのビルド成果物だけにする。
- ごみ箱（`~/.local/share/Trash`）に worktree の残骸が溜まっていることがある。

### nix

- `nix-store --gc --print-dead` で dead path（今すぐ GC で消える分）を見積もる。消すのは `nix-store --gc`（または `-d` なしの `nix-collect-garbage`）で A。
- 世代の削除は B:
  - `nix-env --delete-generations +N`（直近 N 世代を残す）
  - `home-manager expire-generations "-7 days"`
  - その後に `nix-store --gc`。旧世代が参照していたパスが dead になってから消える。
- **`nix-collect-garbage -d` は全旧世代を消す（ロールバック不能になる）ので、デフォルトでは使わない。**
- **`.direnv` の GC root に注意。** nix-direnv は各プロジェクトの `.direnv/` に GC root を作るので、使っていないプロジェクトの dev shell がずっと残る。消すなら使わないプロジェクトの `.direnv` を消してから GC（B）。
- nix の数値は NAR サイズと du で 1.2 倍ほど違う。非 root では見えない GC root（censored）があり、見積もりは下限になる。

### pnpm / npm / その他のキャッシュ

- pnpm store（`~/.local/share/pnpm/store`）: `pnpm store prune` で参照されていない分だけ消える（B。量は事前に分からない）。
- **node_modules は pnpm のハードリンクで二重計上される。** node_modules を 1 つずつ `du` して足すと実際の数倍に見える。合計は 1 回の `du` にまとめて測る（同一呼び出し内のハードリンクは 1 回だけ数えられる）。node_modules を消しても、store と共有しているリンクの分は空かない。
- `~/.npm/_cacache`、`~/.npm/_npx`: `npm cache clean --force`、`rm -rf ~/.npm/_npx`（A）。
- `~/.cache` 配下: pnpm（メタデータ）、ms-playwright、puppeteer、pip、uv、HuggingFace など。モデル類は再ダウンロードが重いので C 寄り。
- `~/.gradle/caches`、`~/.cargo/registry`、`~/.m2`、`~/go/pkg/mod`: 次回ビルドで再取得（B）。
- mise / asdf のインストール済みランタイム: `mise prune` で未使用バージョンを削除（B）。
- ごみ箱 `~/.local/share/Trash`: 中身を確認して空にする（A）。
- journal: `journalctl --disk-usage` → `sudo journalctl --vacuum-size=100M`（A）。

## 3. 安全側のルール

- 未コミットの変更がある worktree は消さない。target だけ消す。
- **処理中の一時ディレクトリは触らない。** `/tmp` などで計測中にサイズが増減しているものは、別プロセスが書き込み中の可能性がある。
- 実行前に `pgrep -af 'cargo|rustc|node|pnpm|gradle|nix'` などで走行中のビルドが無いか確認する。
- WSL 内で消しても C: は空かない。最後に `compact-vhdx.md` の手順まで案内する。
