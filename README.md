# Pokemon BOX 価格比較

店舗別の買取価格を収集し、商品名を正規化して価格差を比較するための基盤です。現在は収集先の実装と自動定期実行を含みません。

## 構成

- `src/pokemon_box/models.py`: 価格レコードと比較結果
- `src/pokemon_box/normalize.py`: 商品名のUnicode・空白・大小文字の正規化
- `src/pokemon_box/pricing.py`: 同一名称の最低・最高価格比較
- `src/pokemon_box/safety.py`: 空データ、過大件数、重複の停止条件
- `src/pokemon_box/sheets.py`: Sheets APIへの明示的な書き込み
- `collectors/`: 店舗別収集器の追加場所
- `config/settings.example.json`: 設定例。実際の設定は `settings.json` に置き、Gitへ登録しません
- `tests/`: 標準ライブラリによる基本テスト
- `.github/workflows/sheets-test.yml`: 既存の手動接続テスト（維持）

## 開発とテスト

Python 3.11以降を使用します。外部パッケージは不要です。

```sh
PYTHONPATH=src python3 -m unittest discover -s tests -v
```

`PriceRecord` は店舗名、商品名、円単位の価格、商品URL、タイムゾーン付き取得日時を保持します。店舗別の `collect()` は `list[PriceRecord]` を返します。複数店舗の結果を `validate_batch()` で検証してから `compare_prices()` に渡してください。

Sheetsへの書き込みは `SheetsClient.update_values()` を明示的に呼び出した時だけ発生します。新しい比較用スプレッドシートのIDを設定し、認証トークンを安全な実行環境から渡してください。既存の本番シートのIDを使わないでください。

## スプレッドシート設計

新規ブックは `BOX価格比較`、`商品マスタ`、`設定・ログ` の3シートです。商品マスタは商品IDと正規化名の対応、比較シートは店舗別価格と比較結果、設定・ログは収集条件と実行履歴を置く想定です。まだデータ収集器と定期実行は接続していません。
