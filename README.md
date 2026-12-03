# tainakanchu-skills

Codex CLI や Claude Code で使える [Agent Skills](https://agentskills.io/) のコレクションです。

| スキル | できること |
| --- | --- |
| [`experimental-web-design`](experimental-web-design/SKILL.md) | 草率季や旧 PC Music に着想を得た、原色・はみ出し・奇妙な動き・意図的な使いづらさのある Web サイトを設計、実装、講評する |
| [`photo-curator`](photo-curator/SKILL.md) | 大量の写真や動画を選別して HTML ギャラリーにする。実行には `uv`、`exiftool`、`ffmpeg` が必要 |
| [`windows-disk-cleanup`](windows-disk-cleanup/SKILL.md) | Windows や WSL2 のディスク使用量を調べ、整理できる候補を洗い出す |

## Claude Code のプラグインマーケットプレイスからインストール

このリポジトリは Claude Code の[プラグインマーケットプレイス](https://code.claude.com/docs/en/plugins/create-marketplace)としても使えます（[`.claude-plugin/marketplace.json`](.claude-plugin/marketplace.json)）。スキルごとに 1 つのプラグインになっているので、必要なものだけ入れられます。

```sh
claude plugin marketplace add tainakanchu/tainakanchu-skills
claude plugin install experimental-web-design@tainakanchu-skills
```

Claude Code のセッション内では `/plugin marketplace add tainakanchu/tainakanchu-skills` のあと `/plugin` から選んでも入れられます。プラグインとして入れたスキルは `/experimental-web-design:experimental-web-design` のように、プラグイン名つきで呼び出します。

プラグインには `version` を付けていないため、コミットごとに新しい版として扱われます。更新は `claude plugin marketplace update tainakanchu-skills` のあと `/reload-plugins` で反映されます。

## GitHub CLI でインストール

`gh skill` は [GitHub CLI 2.90.0 以降](https://blog.github.com/changelog/2026-04-16-manage-agent-skills-with-github-cli/)に含まれています。`gh skill --help` が表示されなければ、[GitHub CLI を更新](https://cli.github.com/)してください。未ログインなら `gh auth login` を実行します。

このリポジトリではスキルをルート直下に置いているので、[リポジトリ内の `SKILL.md` のパス](https://cli.github.com/manual/gh_skill_install)を指定します。別のスキルを入れる場合は、一覧にあるディレクトリ名に置き換えてください。

### Codex CLI

どのプロジェクトからでも使えるように入れるには、`--scope user` を指定します。

```sh
gh skill install tainakanchu/tainakanchu-skills experimental-web-design/SKILL.md --agent codex --scope user
gh skill list --agent codex --scope user
```

特定のプロジェクトでだけ使う場合は、対象の Git リポジトリ内で実行します。

```sh
gh skill install tainakanchu/tainakanchu-skills experimental-web-design/SKILL.md --agent codex --scope project
```

Codex の入力欄で `$experimental-web-design` を指定して使えます。たとえば「`$experimental-web-design` を使って、原色と意図的な使いづらさのあるZINEフェアのサイトを作って」。

### Claude Code

```sh
gh skill install tainakanchu/tainakanchu-skills experimental-web-design/SKILL.md --agent claude-code --scope user
gh skill list --agent claude-code --scope user
```

Claude Code では `/experimental-web-design` で呼び出せます。プロジェクト単位で入れる場合は、対象の Git リポジトリ内で `--scope project` を指定します。

### バージョンを固定する

[GitHub Releases](https://github.com/tainakanchu/tainakanchu-skills/releases) のタグはリポジトリ全体の版です。版を省略すると、`gh skill install` は最新のタグ付きReleaseを参照します。特定の版を再現するには `--pin` を指定します。

```sh
gh skill install tainakanchu/tainakanchu-skills experimental-web-design/SKILL.md --agent codex --scope user --pin v0.1.0
```

### 更新

GitHub CLI でインストールしたスキルの更新を確認できます。プロジェクト単位で入れた場合は、そのリポジトリ内で実行します。

```sh
gh skill update experimental-web-design --dry-run
gh skill update experimental-web-design
```

## 手動でインストール

`gh skill` が使えない環境では、Git で取得し、`SKILL.md`、`references/`、`scripts/` を含むスキルのディレクトリごとコピーできます。以下は Codex CLI のユーザー単位に初めて入れる例です。

```sh
git clone https://github.com/tainakanchu/tainakanchu-skills.git
mkdir -p "$HOME/.agents/skills"
cp -R tainakanchu-skills/experimental-web-design "$HOME/.agents/skills/"
```

| エージェント | ユーザー単位 | プロジェクト単位 |
| --- | --- | --- |
| Codex CLI | `~/.agents/skills/` | `.agents/skills/` |
| Claude Code | `~/.claude/skills/` | `.claude/skills/` |

プロジェクト単位のパスは、対象リポジトリのルートからの相対パスです。

## リリースを公開する

公開したいコミットに `vX.Y.Z` 形式の Git タグを付けて push すると、[GitHub Actions](.github/workflows/release.yml) が3つのスキルを含む GitHub Release を作り、リリースノートを自動生成します。

たとえば次の版を `v0.1.1` にする場合は、公開したい変更を `master` に反映してから実行します。

```sh
git switch master
git pull --ff-only origin master
git tag -a v0.1.1 -m "v0.1.1"
git push origin v0.1.1
```

実行結果は [Actions](https://github.com/tainakanchu/tainakanchu-skills/actions/workflows/release.yml) で、公開した版は [Releases](https://github.com/tainakanchu/tainakanchu-skills/releases) で確認できます。
