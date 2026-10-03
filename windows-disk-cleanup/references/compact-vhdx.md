# vhdx compact 手順（ユーザーに渡す手順書の元）

WSL2 の ext4.vhdx（と Docker Desktop の docker_data.vhdx）は、中のファイルを消しても自動では縮まない。C: に空きを戻すには compact が要る。

> **重要: この手順は Windows 側で実行する。WSL の中（Claude Code のターミナルを含む）から `wsl --shutdown` を打つと、そのセッション自体が落ちる。**
> Claude はこの手順書を渡し、ユーザーが実行して戻ってきたら再計測する。

## 0. 前提の確認

- Windows のエディション: Home には Hyper-V モジュールが無く `Optimize-VHD` が使えない。**diskpart を使う**（Pro でも diskpart で問題ない）。
- 管理者権限の PowerShell（またはコマンドプロンプト）が必要。
- C: に数 GB の空きがあるとよい（compact 自体は大きな一時領域を使わない）。
- 事前に WSL 内で不要ファイルを消しておく。vhdx サイズと `df` の used の差が、戻ってくる量の目安。

## 1. WSL 内で fstrim（任意・Claude が実行してよい）

```bash
sudo fstrim -av
```

未使用ブロックをディスクに通知する。効かない環境もあるが害はない。

## 2. バックアップ（任意・推奨）

```powershell
wsl --export <distro> D:\backup\<distro>.tar
```

外部ドライブなど C: 以外に置く。compact は通常安全だが、sparse 化（後述）をするなら必ず取る。

## 3. WSL と Docker を止める（Windows の PowerShell で）

```powershell
wsl --shutdown
wsl -l -v        # すべて Stopped になったことを確認
```

Docker Desktop を使っているなら、タスクトレイから終了する（起動したままだと WSL の VM を再起動してしまう）。WSL に接続しているエディタ（VS Code など）も閉じる。

## 4. vhdx のパスを特定する

```powershell
Get-ChildItem HKCU:\Software\Microsoft\Windows\CurrentVersion\Lxss | ForEach-Object {
  $p = Get-ItemProperty $_.PSPath
  if ($p.BasePath) {
    $base = $p.BasePath -replace '^\\\\\?\\', ''
    $name = if ($p.VhdFileName) { $p.VhdFileName } else { 'ext4.vhdx' }
    $vhd  = Join-Path $base $name
    [pscustomobject]@{
      Distro = $p.DistributionName
      SizeGB = if (Test-Path -LiteralPath $vhd) { [math]::Round((Get-Item -LiteralPath $vhd).Length / 1GB, 1) } else { $null }
      Path   = $vhd
    }
  }
} | Format-Table -AutoSize

# Docker Desktop
Get-Item "$env:LOCALAPPDATA\Docker\wsl\disk\docker_data.vhdx" -ErrorAction SilentlyContinue | Select-Object FullName, @{n='SizeGB';e={[math]::Round($_.Length/1GB,1)}}
```

典型的な場所は `%LOCALAPPDATA%\wsl\{GUID}\ext4.vhdx` か `%LOCALAPPDATA%\Packages\<パッケージ名>\LocalState\ext4.vhdx`。

## 5. diskpart で compact（管理者）

```text
diskpart
DISKPART> select vdisk file="<上で調べた ext4.vhdx のフルパス>"
DISKPART> attach vdisk readonly
DISKPART> compact vdisk
DISKPART> detach vdisk
DISKPART> exit
```

- 所要時間は数分〜数十分。進捗が 100% になるまで待つ。
- `attach` で「使用中」と出たら、WSL / Docker / エディタがまだ動いている。手順 3 からやり直す。
- Docker の `docker_data.vhdx` も、Docker Desktop 側で `docker system prune -a` などを済ませ、Docker を完全終了してから同じ手順で compact できる。

### 補助スクリプト

`scripts/compact-vhdx.ps1` が手順 3〜5 をまとめて行う（一覧表示 → 選択 → 確認 → `wsl --shutdown` → diskpart → 前後のサイズ表示）。

- **Windows のフォルダ（例: `%USERPROFILE%\Downloads`）にコピーしてから、管理者 PowerShell で実行する。** WSL から起動した場合や `\\wsl$` 上のパスで実行した場合は、自動で中止する。
- 例:
  ```powershell
  powershell -NoProfile -ExecutionPolicy Bypass -File .\compact-vhdx.ps1 -DryRun            # 何をするかの表示だけ
  powershell -NoProfile -ExecutionPolicy Bypass -File .\compact-vhdx.ps1 -Distro <distro>   # 対象を指定
  powershell -NoProfile -ExecutionPolicy Bypass -File .\compact-vhdx.ps1 -IncludeDocker     # Docker の vhdx も候補に
  ```

## 6. 再開と再計測

WSL を起動（ターミナルを開く）して Claude Code に戻る。Claude は C: の空きと vhdx サイズを再計測して報告する。

## 7. 再発防止（任意。どちらもバックアップを取ってから）

- **sparse VHD にする**: 中身を消すと vhdx が自動で縮むようになる。
  ```powershell
  wsl --shutdown
  wsl --manage <distro> --set-sparse true
  ```
  WSL 2.x 以降の機能。バージョンによっては `--allow-unsafe` を求められる（データ破損のリスクがあるとして既定で止められている）。その場合は必ず `wsl --export` でバックアップを取ってから行う。
- **新しく作る vhdx を sparse にする**: `%USERPROFILE%\.wslconfig` に追記して `wsl --shutdown`。
  ```ini
  [experimental]
  sparseVhd=true
  ```
  既存の vhdx には効かない（上の `--set-sparse` が必要）。
- 運用: 使い終わった worktree は片付け、`target/` は定期的に `cargo clean`。キャッシュが膨らむ前に `audit-wsl.sh` で様子を見る。
