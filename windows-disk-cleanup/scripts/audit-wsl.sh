#!/usr/bin/env bash
# audit-wsl.sh - WSL2 ディストリ内のディスク使用状況を読み取り専用で集計し、Markdown で出力する。
#
# 何も削除・変更しない（du / find / git status / nix-store --print-* などの読み取りのみ）。
#
# 使い方:
#   audit-wsl.sh [--root DIR]... [--scan DIR] [--depth N] [--top N] [--timeout SEC]
#                [--no-nix] [--no-windows] [--big-files] [--out FILE]
#
#   --root DIR    du の上位を出すルート（複数可。既定: $HOME）
#   --scan DIR    target/ node_modules/ git worktree を探すルート（既定: $HOME）
#   --depth N     --root からの深さ（既定: 1。大きいところだけ 2 で掘る）
#   --top N       各表の行数（既定: 20）
#   --timeout S   重いコマンド 1 つあたりの上限秒（既定: 900）
#   --no-nix      nix の集計（--print-dead / GC roots）を省略
#   --no-windows  powershell.exe 経由の vhdx サイズ取得を省略
#   --big-files   / 配下の 500MB 以上の単体ファイルも探す（全走査なので遅い）
#   --out FILE    stdout ではなくファイルへ書く
set -u
export LC_ALL=C.UTF-8

ROOTS=()
SCAN="$HOME"
DEPTH=1
TOP=20
TMO=900
DO_NIX=1
DO_WIN=1
DO_BIG=0
OUT=""

while [ $# -gt 0 ]; do
  case "$1" in
    --root) ROOTS+=("$2"); shift 2 ;;
    --scan) SCAN="$2"; shift 2 ;;
    --depth) DEPTH="$2"; shift 2 ;;
    --top) TOP="$2"; shift 2 ;;
    --timeout) TMO="$2"; shift 2 ;;
    --no-nix) DO_NIX=0; shift ;;
    --no-windows) DO_WIN=0; shift ;;
    --big-files) DO_BIG=1; shift ;;
    --out) OUT="$2"; shift 2 ;;
    -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done
[ ${#ROOTS[@]} -eq 0 ] && ROOTS=("$HOME")

if [ -n "$OUT" ]; then exec >"$OUT"; fi

log() { echo "[audit-wsl] $*" >&2; }
TMPD=$(mktemp -d "${TMPDIR:-/tmp}/audit-wsl.XXXXXX")
trap 'rm -rf "$TMPD"' EXIT

# バイト数 -> 人間向け表記（GiB/MiB）
h() {
  awk -v b="${1:-0}" 'BEGIN{
    if (b=="" || b<0) { print "n/a"; exit }
    if (b>=1073741824) printf "%.1fG", b/1073741824;
    else if (b>=1048576) printf "%.0fM", b/1048576;
    else printf "%.0fK", b/1024 }'
}
# du -sx のバイト数（失敗時 0）
dus() { timeout "$TMO" du -sxB1 "$@" 2>/dev/null | awk '{s+=$1} END{print s+0}'; }
mdpath() { local p="$1"; case "$p" in "$HOME"*) p="~${p#"$HOME"}" ;; esac; printf '%s' "$p"; }

echo "# WSL disk audit (read-only)"
echo
echo "Generated: $(date '+%Y-%m-%dT%H:%M:%S'), distro: ${WSL_DISTRO_NAME:-unknown}, kernel: $(uname -r)"
echo "Sizes: du = actual disk usage (GiB). Class hints: A=safe/regenerable, B=conditional, C=user decision."
echo

# ------------------------------------------------------------------ 1. df と vhdx
log "df / vhdx"
echo "## 1. Filesystem and vhdx"
echo
read -r FS_SIZE FS_USED FS_AVAIL < <(df -B1 --output=size,used,avail / | tail -1)
echo "- \`/\`: size $(h "$FS_SIZE") / **used $(h "$FS_USED")** / avail $(h "$FS_AVAIL") (the ext4 size is virtual; real disk use is the vhdx file on C:)"

if [ "$DO_WIN" = 1 ] && command -v powershell.exe >/dev/null 2>&1; then
  PS='[Console]::OutputEncoding=[Text.Encoding]::UTF8; Get-ChildItem HKCU:\Software\Microsoft\Windows\CurrentVersion\Lxss -ErrorAction SilentlyContinue | ForEach-Object { $p = Get-ItemProperty $_.PSPath; if ($p.BasePath) { $b = $p.BasePath -replace "^\\\\\?\\",""; $n = if ($p.VhdFileName) { $p.VhdFileName } else { "ext4.vhdx" }; $f = Join-Path $b $n; if (Test-Path -LiteralPath $f) { $i = Get-Item -LiteralPath $f -Force; "{0}`t{1}`t{2}" -f $p.DistributionName, $i.Length, ((([int]$i.Attributes) -band 0x200) -ne 0) } } }'
  VHD_OUT=""
  for _ in 1 2 3 4 5; do
    # accept4 failed 110 (WSL interop の一時エラー) が出ることがあるのでリトライする
    VHD_OUT=$(cd /tmp && timeout 60 powershell.exe -NoProfile -Command "$PS" 2>"$TMPD/ps.err" | tr -d '\r') && [ -n "$VHD_OUT" ] && break
    sleep 10
  done
  if [ -n "$VHD_OUT" ]; then
    echo
    echo "| Distro | vhdx size | sparse | note |"
    echo "|---|---:|:-:|---|"
    while IFS=$'\t' read -r name size sparse; do
      [ -z "$name" ] && continue
      note=""
      if [ "$name" = "${WSL_DISTRO_NAME:-}" ]; then
        gap=$(( size - FS_USED ))
        note="this distro: vhdx - used = $(h "$gap") (rough upper bound returned by compact *now*)"
      fi
      echo "| $name | $(h "$size") | $sparse | $note |"
    done <<<"$VHD_OUT"
  else
    echo "- vhdx size: could not query Windows (interop error: $(tr -d '\r' <"$TMPD/ps.err" | head -1)). Run scripts/audit-windows.ps1 -Sections Wsl instead."
  fi
else
  echo "- vhdx size: skipped (--no-windows or powershell.exe not found)"
fi
echo
echo "Deleting files inside WSL does **not** shrink the vhdx. Free space returns to C: only after compact (references/compact-vhdx.md)."
echo

# ------------------------------------------------------------------ 2. du 上位
log "du (single pass)"
echo "## 2. Largest directories"
echo
# / を 1 回だけ走査し、必要な深さまでの行を拾う（-x で /mnt/c などの別 FS は除外）
maxd=1
for r in "${ROOTS[@]}"; do
  r=$(readlink -f "$r"); d=$(awk -F/ '{print NF-1}' <<<"$r"); [ "$r" = "/" ] && d=0
  [ $((d + DEPTH)) -gt $maxd ] && maxd=$((d + DEPTH))
done
timeout "$TMO" du -x -B1 -d "$maxd" / 2>/dev/null >"$TMPD/du.txt"
[ -s "$TMPD/du.txt" ] || echo "- du timed out or failed (raise --timeout)"
echo "### \`/\` (depth 1)"
echo
echo "| Size | Path |"; echo "|---:|---|"
awk -F'\t' '{p=$2; if (p=="/") next; n=gsub("/","/",p); if (n==1) print $1"\t"$2}' "$TMPD/du.txt" | sort -rn | head -n "$TOP" |
  while IFS=$'\t' read -r b p; do echo "| $(h "$b") | \`$p\` |"; done
echo
for r in "${ROOTS[@]}"; do
  r=$(readlink -f "$r"); d=$(awk -F/ '{print NF-1}' <<<"$r"); [ "$r" = "/" ] && d=0
  echo "### \`$(mdpath "$r")\` (depth $DEPTH)"
  echo
  echo "| Size | Path |"; echo "|---:|---|"
  awk -F'\t' -v root="$r" -v d0="$d" -v dep="$DEPTH" '{
      p=$2; if (p==root) next; if (root!="/" && index(p, root"/")!=1) next;
      n=gsub("/","/",p); if (n>d0 && n<=d0+dep) print $1"\t"$2 }' "$TMPD/du.txt" | sort -rn | head -n "$TOP" |
    while IFS=$'\t' read -r b p; do echo "| $(h "$b") | \`$(mdpath "$p")\` |"; done
  echo
done

if [ "$DO_BIG" = 1 ]; then
  log "big files"
  echo "### Files >= 500MB (excluding /nix/store)"
  echo
  timeout "$TMO" find / -xdev \( -path /nix/store -o -path /proc \) -prune -o -type f -size +500M -printf '%s\t%p\n' 2>/dev/null |
    sort -rn | head -n "$TOP" | while IFS=$'\t' read -r b p; do echo "- $(h "$b") \`$(mdpath "$p")\`"; done
  echo
fi

# ------------------------------------------------------------------ 3. Rust target/
log "target dirs"
echo "## 3. Rust target/ directories (under $(mdpath "$SCAN"))"
echo
# cargo は target/ 直下に CACHEDIR.TAG を置く。node_modules / .git / nix は辿らない
timeout "$TMO" find "$SCAN" -xdev \( -name node_modules -o -name .git -o -name .direnv -o -path "$HOME/.cache" -o -path "$HOME/.local/share/Trash" \) -prune \
  -o -type d -name target -print -prune 2>/dev/null >"$TMPD/targets.raw"
: >"$TMPD/targets.txt"
while IFS= read -r t; do
  [ -f "$t/CACHEDIR.TAG" ] || [ -d "$t/debug" ] || [ -d "$t/release" ] || continue
  b=$(dus "$t"); inc=$(dus "$t"/*/incremental)
  printf '%s\t%s\t%s\n' "$b" "$inc" "$t" >>"$TMPD/targets.txt"
done <"$TMPD/targets.raw"
if [ -s "$TMPD/targets.txt" ]; then
  total=$(awk -F'\t' '{s+=$1} END{print s+0}' "$TMPD/targets.txt")
  echo "Total: **$(h "$total")** in $(wc -l <"$TMPD/targets.txt") dirs. Class A (\`cargo clean\` or delete \`target/*/incremental\` only). Next build is slower."
  echo
  echo "| target | incremental | git branch | uncommitted | path |"
  echo "|---:|---:|---|---:|---|"
  sort -rn "$TMPD/targets.txt" | head -n "$TOP" | while IFS=$'\t' read -r b inc t; do
    dir=$(dirname "$t"); br="-"; dirty="-"
    if top=$(git -C "$dir" rev-parse --show-toplevel 2>/dev/null); then
      br=$(git -C "$top" branch --show-current 2>/dev/null); [ -z "$br" ] && br="(detached)"
      dirty=$(git -C "$top" status --porcelain 2>/dev/null | wc -l)
    fi
    echo "| $(h "$b") | $(h "$inc") | \`$br\` | $dirty | \`$(mdpath "$t")\` |"
  done
else
  echo "- none found"
fi
echo

# ------------------------------------------------------------------ 4. git worktree
log "git worktrees"
echo "## 4. git worktrees (repos up to depth 4 under $(mdpath "$SCAN"))"
echo
timeout "$TMO" find "$SCAN" -xdev -maxdepth 4 \( -name node_modules -o -name target -o -name .cache \) -prune -o -type d -name .git -print 2>/dev/null >"$TMPD/repos.txt"
found=0
while IFS= read -r g; do
  repo=$(dirname "$g")
  n=$(git -C "$repo" worktree list 2>/dev/null | wc -l)
  [ "$n" -le 1 ] && continue
  found=1
  def=""
  for c in main master; do git -C "$repo" show-ref --verify --quiet "refs/heads/$c" && { def=$c; break; }; done
  echo "### \`$(mdpath "$repo")\` ($n worktrees, merged check vs local \`${def:-?}\`)"
  echo
  echo "| path | branch | uncommitted | merged into ${def:-?} | prunable |"
  echo "|---|---|---:|:-:|:-:|"
  git -C "$repo" worktree list --porcelain 2>/dev/null | awk '
    /^worktree /{ if (p!="") print p"\t"b"\t"pr; p=substr($0,10); b="(detached)"; pr="" }
    /^branch /{ b=substr($0,8); sub("refs/heads/","",b) }
    /^prunable/{ pr="yes" }
    END{ if (p!="") print p"\t"b"\t"pr }' |
  while IFS=$'\t' read -r wt br pr; do
    if [ -d "$wt" ]; then dirty=$(git -C "$wt" status --porcelain 2>/dev/null | wc -l); else dirty="(missing)"; fi
    merged="-"
    if [ -n "$def" ] && [ "$br" != "(detached)" ] && [ "$br" != "$def" ]; then
      if git -C "$repo" merge-base --is-ancestor "refs/heads/$br" "refs/heads/$def" 2>/dev/null; then merged="yes"; else merged="no"; fi
    fi
    echo "| \`$(mdpath "$wt")\` | \`$br\` | $dirty | $merged | ${pr:--} |"
  done
  echo
done <"$TMPD/repos.txt"
[ "$found" = 0 ] && echo "- no repo with extra worktrees found" && echo
echo "Never remove a worktree with uncommitted changes. \`merged=yes\` is based on local branches only; check remote / PR status too."
echo

# ------------------------------------------------------------------ 5. node_modules
log "node_modules"
echo "## 5. node_modules (under $(mdpath "$SCAN"))"
echo
timeout "$TMO" find "$SCAN" -xdev \( -name .git -o -name target -o -path "$HOME/.cache" -o -path "$HOME/.local/share" \) -prune \
  -o -type d -name node_modules -print -prune 2>/dev/null >"$TMPD/nm.txt"
cnt=$(wc -l <"$TMPD/nm.txt")
if [ "$cnt" -gt 0 ]; then
  # 1 回の du にまとめるとハードリンク（pnpm）を重複排除して数えられる。個別の値は引数順に依存する
  tr '\n' '\0' <"$TMPD/nm.txt" | timeout "$TMO" xargs -0 du -sxB1 -c 2>/dev/null >"$TMPD/nm.du"
  tot=$(awk -F'\t' '$2=="total"{s=$1} END{print s+0}' "$TMPD/nm.du")
  echo "- $cnt dirs, **$(h "$tot")** (deduplicated across hard links in one du call)."
  echo "- pnpm node_modules are hard links into the pnpm store: summing separate \`du\` runs double counts. Deleting a node_modules frees only links not shared with the store."
  echo
  echo "| Size (dedup, order dependent) | Path |"; echo "|---:|---|"
  awk -F'\t' '$2!="total"' "$TMPD/nm.du" | sort -rn | head -n "$TOP" | while IFS=$'\t' read -r b p; do echo "| $(h "$b") | \`$(mdpath "$p")\` |"; done
else
  echo "- none found"
fi
echo

# ------------------------------------------------------------------ 6. キャッシュ類
log "caches"
echo "## 6. Caches and misc"
echo
echo "| Size | Class | Path | Suggested action (not executed) |"
echo "|---:|:-:|---|---|"
cache_row() { # path class action
  [ -e "$1" ] || return 0
  local b; b=$(dus "$1"); [ "$b" -lt 1048576 ] && return 0
  printf '%s\t| %s | %s | `%s` | %s |\n' "$b" "$(h "$b")" "$2" "$(mdpath "$1")" "$3" >>"$TMPD/cache.rows"
}
: >"$TMPD/cache.rows"
cache_row "$HOME/.local/share/Trash" A 'empty Trash (check contents first)'
cache_row "$HOME/.npm/_cacache" A '`npm cache clean --force`'
cache_row "$HOME/.npm/_npx" A '`rm -rf ~/.npm/_npx`'
cache_row "$HOME/.cache/pnpm" A '`rm -rf ~/.cache/pnpm` (metadata cache)'
cache_row "$HOME/.local/share/pnpm/store" B '`pnpm store prune` (frees only unreferenced packages)'
cache_row "$HOME/.cache/yarn" A '`yarn cache clean`'
cache_row "$HOME/.yarn/berry/cache" A '`yarn cache clean --all`'
cache_row "$HOME/.cache/ms-playwright" B 'delete; re-download on next test run'
cache_row "$HOME/.cache/puppeteer" B 'delete; re-download on next run'
cache_row "$HOME/.cache/pip" A '`pip cache purge`'
cache_row "$HOME/.cache/uv" A '`uv cache clean`'
cache_row "$HOME/.cache/huggingface" C 'models: re-download is large; delete unused models only'
cache_row "$HOME/.cache/go-build" A '`go clean -cache`'
cache_row "$HOME/go/pkg/mod" B '`go clean -modcache`'
cache_row "$HOME/.gradle/caches" B '`rm -rf ~/.gradle/caches` (re-download on next build)'
cache_row "$HOME/.gradle/wrapper" B 'remove old distributions'
cache_row "$HOME/.m2/repository" B 'delete; re-download on next build'
cache_row "$HOME/.cargo/registry" B '`cargo cache -a` or delete registry/cache'
cache_row "$HOME/.cargo/git" B 'delete; re-fetched on build'
cache_row "$HOME/.rustup/toolchains" C '`rustup toolchain list` and uninstall unused'
cache_row "$HOME/.local/share/mise/installs" B '`mise prune` (unused versions)'
cache_row "$HOME/.cache/mise" A 'delete'
cache_row "$HOME/.vscode-server" C 'old extension versions under extensions/'
cache_row "$HOME/.cache/JetBrains" A 'delete'
cache_row "/var/log/journal" A '`sudo journalctl --vacuum-size=100M`'
cache_row "/var/cache/apt" A '`sudo apt-get clean`'
cache_row "/tmp" C 'check for running jobs before touching anything'
cache_row "/var/tmp" C 'check before deleting'
sort -rn "$TMPD/cache.rows" | cut -f2-
echo
# ~/.cache の中身（上記に無いものも拾う）
if [ -d "$HOME/.cache" ]; then
  echo "\`~/.cache\` breakdown:"
  echo
  timeout "$TMO" du -xB1 -d1 "$HOME/.cache" 2>/dev/null | sort -rn | sed -n "2,$((TOP + 1))p" |
    while IFS=$'\t' read -r b p; do [ "$b" -ge 52428800 ] && echo "- $(h "$b") \`$(mdpath "$p")\`"; done
  echo
fi
if command -v docker >/dev/null 2>&1; then
  echo "\`docker system df\`:"; echo; echo '```'; timeout 60 docker system df 2>&1 | head -20; echo '```'; echo
fi
if command -v journalctl >/dev/null 2>&1; then
  echo "- journal: $(journalctl --disk-usage 2>/dev/null | tail -1)"
  echo
fi

# ------------------------------------------------------------------ 7. nix
if [ "$DO_NIX" = 1 ] && command -v nix-store >/dev/null 2>&1; then
  log "nix (print-dead / roots)"
  echo "## 7. nix"
  echo
  store=$(awk -F'\t' '$2=="/nix"{print $1}' "$TMPD/du.txt")
  echo "- /nix (du): $(h "${store:-0}")"
  timeout "$TMO" nix-store --gc --print-dead 2>/dev/null >"$TMPD/dead.txt"
  ndead=$(wc -l <"$TMPD/dead.txt")
  dead=0
  if [ "$ndead" -gt 0 ]; then
    dead=$(tr '\n' '\0' <"$TMPD/dead.txt" | timeout "$TMO" xargs -0 du -sxB1 -c 2>/dev/null | awk -F'\t' '$2=="total"{s+=$1} END{print s+0}')
  fi
  echo "- dead paths (\`nix-store --gc --print-dead\`): $ndead paths, **$(h "$dead")** -> Class A: \`nix-store --gc\` (or \`nix-collect-garbage\` without \`-d\`)"
  # 世代数（旧 nix-env プロファイル / nix profile / home-manager）
  for dir in "/nix/var/nix/profiles/per-user/$USER" "$HOME/.local/state/nix/profiles"; do
    [ -d "$dir" ] || continue
    for kind in profile home-manager channels; do
      n=$(find "$dir" -maxdepth 1 -name "${kind}-*-link" 2>/dev/null | wc -l)
      [ "$n" -gt 0 ] && echo "- generations: \`$(mdpath "$dir")/$kind\` = $n"
    done
  done
  echo "- Old generations are Class B: \`nix-env --delete-generations +N\` / \`home-manager expire-generations '-7 days'\`, then \`nix-store --gc\`. Avoid \`nix-collect-garbage -d\` by default (removes every rollback point)."
  timeout "$TMO" nix-store --gc --print-roots 2>/dev/null | awk '{print $1}' | tr -d '"' | grep -F '/.direnv/' >"$TMPD/direnv.txt"
  nd=$(sort -u "$TMPD/direnv.txt" | wc -l)
  if [ "$nd" -gt 0 ]; then
    echo "- \`.direnv\` GC roots: $nd (they keep dev-shell closures alive; deleting \`.direnv\` of unused projects lets GC reclaim them)"
    sort -u "$TMPD/direnv.txt" | sed -E 's#/\.direnv/.*#/.direnv#' | sort | uniq -c | sort -rn | head -n "$TOP" |
      while read -r c p; do echo "  - \`$(mdpath "$p")\` ($c roots)"; done
  fi
  echo
fi

log "done"
