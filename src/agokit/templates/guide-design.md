## 設立前の組織設計

1. 秘書は目的・予算・分業・指揮系統・相談と委任・成果の受渡先を設計する。担当ごとに入力、必要能力、権限、出力の整合を確認し、誰が判断するかを含め承認を得る。委任時も同じ観点を渡す。必要な観点だけ agokit design knowledge --index で探す。業務分析は agokit guide dacum と design validate を使う。複雑な場合は organization-designer に相談する。
2. 最初の業務に必要な手順だけ標準資産で組み立て、guide workflow で経路を検証する。後続の実装手順の完成を概要設計の開始条件にしない。合意済みの承認や保留を飛ばさない。
3. 独立審査を選んだ場合は workflows/initial_roles.yaml を確認。専用の organization-reviewer と提出用秘書は同じ runtime の別配置にする。設計者も分ける。隔離環境で得た必要な証拠を添え、design review-organization に --designer、--expected-version、--expected-sha256 を渡す。held は原因を照合し、owner_pending で同じ版のオーナー承認を得る。

KAS は制限の指定がない限り harness.tools を省略し、@builtin（全組み込み、MCP除外）で始める。役割だけで制限を推測しない。既存の明示設定を守り、利用実績と振り返りに基づく削減案は承認後に反映する。
