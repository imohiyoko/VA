---
id: llm-app
tags: [llm]
langs: [any]
categories: [llm-prompt-injection, llm-excessive-agency, llm-data-leak]
---
- 外部由来のテキスト（Web ページ、メール、ファイル、ユーザー入力）を LLM に渡し、その出力でツール実行・コード実行・DB 更新をしているか
- LLM の出力を検証せずに HTML 描画・SQL・シェルに渡しているか
- システムプロンプトや他ユーザーのデータが、プロンプト経由で取り出せる構成か
- LLM に与えたツールの権限が必要以上に広いか（ファイル削除、任意 URL 取得、送信）
- エージェントへの指示ファイル（AGENTS.md、CLAUDE.md、スキル、エージェント定義、ルール）が、外部由来の内容（Issue・PR の本文、Web、取り込んだファイル）を信頼してそのまま従わせる・実行させる手順になっているか → `llm-prompt-injection`
- 指示ファイルやエージェント定義が、必要以上のツール権限（任意のシェル、push・マージ、本番操作、秘密の読み取り）を与える、または人の確認を省かせるか → `llm-excessive-agency`
- 指示ファイルが秘密の値を含む、または秘密・利用者データを外部やログ・コミットに出させる手順か → `llm-data-leak`
