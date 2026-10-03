# picks.json スキーマ

Claude が目視審査の結果として書き、`build_gallery.py` が読むファイル。置き場所は `<work>/picks.json`。
**寛容なパーサ**なので、必須は `picks[].id` だけ。他はすべて省略可（省略時はそれなりに表示される）。

```json
{
  "title": "2025 秋 京都旅行",
  "summary": "3日間・412枚から24枚を選定。初日の東山の路地と、2日目の嵐山の朝霧が見どころ。",
  "scenes": {
    "S003": { "title": "清水坂の夕暮れ", "note": "人波が引いた後の石畳。" },
    "S007": { "title": "嵐山・朝霧" }
  },
  "picks": [
    {
      "id": "a1b2c3d4e5f6",
      "rank": 1,
      "title": "朝霧の渡月橋",
      "comment": "橋が画面下 1/3 を横切り、霧の層が奥行きを作る。人物が小さく入りスケール感が出た。",
      "composition_tags": ["三分割", "レイヤー", "スケール感"],
      "scores": { "composition": 9, "light": 9, "moment": 7, "overall": 9 },
      "highlight": true
    }
  ],
  "videos": [
    { "id": "f0e1d2c3b4a5", "title": "鴨川の夕方", "comment": "川沿いの環境音が良い 20 秒。" }
  ]
}
```

## フィールド

| フィールド | 型 | 説明 |
|---|---|---|
| `title` | string | ギャラリーのタイトル（`--title` で上書き可）。 |
| `summary` | string | 冒頭の紹介文。改行可。2〜4 文で、旅程/テーマ/見どころを。 |
| `scenes` | object | `scenes.json` の scene id → `{title, note}`。タイムラインの見出しになる。書かなかったシーンは地名（geocode 済みなら）か「シーン」と表示。 |
| `picks[].id` | string | **必須**。`catalog.json` / `shortlist.json` の 12 桁 id。コンタクトシートのラベル（`"#12"`）も受け付けるが、id 推奨。 |
| `picks[].rank` | number | 表示順（1 = ベスト）。省略時は配列順。 |
| `picks[].title` | string | 短い題（〜15 字目安）。 |
| `picks[].comment` | string | なぜ良いか。構図・光・瞬間のどれが効いているかを具体的に 1〜2 文。 |
| `picks[].composition_tags` | string[] | 例: 三分割, 日の丸, リーディングライン, 対称, フレーミング, 余白, レイヤー, 斜線, パターン, シルエット, 逆光, ボケ, 低い視点, 俯瞰。 |
| `picks[].scores` | object | 1〜10。キーは `composition` / `light` / `moment` / `overall`（他のキーも可、そのまま表示）。 |
| `picks[].highlight` | bool | ヒーロー枠に出す（3〜5 枚推奨）。無ければ上位 3 枚を自動採用。 |
| `videos[]` | object or string | 掲載する動画。`{id, title?, comment?}` または id 文字列。`"V3"` ラベルも可。書かなければ動画セクションは出ない。 |

## 注意

- 未知の id は警告してスキップ（ビルドは止まらない）。
- 同じ id を 2 回書いても 1 回だけ掲載。
- 文字列はすべて HTML エスケープされる（textContent で描画）ので、記号や `<` を気にせず書いてよい。Markdown は解釈されない。
