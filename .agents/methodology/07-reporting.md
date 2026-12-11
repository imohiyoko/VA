# 段階: 報告

`python3 scripts/va.py report --run <run>` がすべて生成する。LLM は関与しない。

## run ディレクトリ `operator/targets/<target>/runs/<YYYYMMDD>-<sha7>/`

| ファイル | 内容 |
|---|---|
| `meta.json` | 対象コミット、VA バージョン、モデル、モード、ツールの状態、件数、コスト |
| `queue.json` | 各段階のタスク（再開可能。途中で止まっても `exec` を再実行すれば続きから） |
| `results/*.json` | 各 LLM タスクの検証済み出力（`_meta` にモデル・試行回数・コスト） |
| `failures/*.json` | 2回失敗したタスク |
| `candidates.json` | トリアージ前の候補（fingerprint 付き） |
| `findings.json` | 確定結果 |
| `report.md` | 人が読むレポート |
| `changes.md` | 前回からの変更の概略 |

## findings.json の項目

`fingerprint`, `category`, `title`, `severity`, `status`, `confidence`, `location{path,line}`, `attacker`,
`evidence`, `rationale`, `fix`, `source`(llm/crosscheck/semgrep/gitleaks/osv-scanner), `fp_reason`, `first_seen`,
`triage_model`, `carried_over`(今回の review で出ていない継続分。diff モードで再確認していないもの、または変更のないファイルで再報告されなかったもの), `symbol`(報告行を含む関数。推定),
`previous_fingerprint`(前回の別 fingerprint の指摘と同じ事実として結び付けたとき), `not_reproduced`(変更のないファイルで再レビューに出なかった継続分)

## report.md の構成

Summary → **Malicious-intent check**（悪意の有無。確認したファイル数・索引が疑ったファイル・該当 finding。ゼロ件でも必ず出す）
→ **Privilege-escalation check**（権限らしいリテラルの数、突き合わせた一覧の数、`privilege-escalation` / `authz-list-gap` の finding。ゼロ件でも出す）
→ New findings → Continuing findings → Resolved → プロンプトインジェクションの疑い → Not covered。Malicious-intent check と Privilege-escalation check に載る finding は New / Continuing の表にも載る。
`privilege-escalation` / `authz-list-gap` の詳細には、手での再現手順（付与の前に 403、付与の後に 200）の雛形が付く（`09-privilege-escalation.md`）。

## fingerprint

`sha256(category + ":" + path + ":" + 空白を除いた該当行)` の先頭16桁。行番号を含めないので、行がずれても同じ ID になる。
該当行が変わると ID も変わる（＝コードが変わったので再評価する）。

## 新規・継続・解消

- 新規: 前回の findings に無く、前回の指摘とも結び付かない
- 継続: 前回にもある。diff モードで今回レビューしなかったファイルのものは `carried_over` として引き継ぐ
- 結び付け: LLM は同じ事実でも行を 1〜2 行ずらしたり、隣のカテゴリを選んだりする。fingerprint は該当行とカテゴリから作るので、
  そのままでは「解消 1 件・新規 1 件」に見える。前回の指摘が今回無いとき、同じファイルで次のどれかに当たる今回の指摘があれば、
  同じ事実とみなす: 同じカテゴリで行が ±3 以内／カテゴリ違いで行が ±1 以内、または ±3 以内かつ同じ関数／
  同じ関数・同じカテゴリで ±30 行以内かタイトルが似ている（類似度 0.15 以上）／±15 行以内で同じカテゴリかつタイトルが似ている（0.25 以上）。
  そうして見つけた指摘は、同じ事実として継続に入れる
  （`previous_fingerprint` に前の ID、`first_seen` は前のものを引き継ぐ）。表には `(was <前の ID>)` と出る
- 解消: 前回あって今回無く、結び付く指摘も無く、かつ次のどれか。ファイルが変わった（または消えた）うえで今回レビューした、
  ツール由来の指摘、crosscheck 由来でそのファイルの一覧を今回すべて判定し終えた（上限超え・失敗があれば引き継ぐ）
- 変更の無いファイルを再レビューして出なかっただけの LLM の指摘は、直った証拠にならないので解消にしない。
  `not_reproduced` を付けて継続に残す。直したのにコードを変えずに済んだ場合や受け入れたリスクは、人が `suppressed` で閉じる

## 人による判定（state.json）

`operator/targets/<target>/state.json` の `suppressed` に `{"<fingerprint>": "false_positive|accepted_risk|wont_fix|fixed"}` を書くと、
次回から再報告されない。誤検知の理由は `learnings.md` に1行書いておくと retrospective が学習に使う。
