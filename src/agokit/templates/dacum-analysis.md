---
description: DACUMを応用した業務分析
name: dacum-analysis
---

DACUMを応用した業務分析
業務に詳しい人と原資料から職務、責務、実行できる単位のタスクを抽出する。既存の組織図を分担の前提にしない。責務ごとに必要能力と達成基準をタスクに関連付ける。根拠と未確認点を区別し、漏れを担当者と確認する。
UTF-8 JSONで analysis、version、job と duties（id、name）、tasks（id、duty、name、skills、criteria、basis、dependencies）を記す。skillsは必要能力、dependenciesは先行タスクIDの配列。他の値は文字列。依存なしは空配列。詳細ステップは手順設計で扱う。チャートは必要時だけ責務ごとにタスクを表示し、表示順と実行順を混同しない。
