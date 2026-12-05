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

`PriceRecord` は `shop_id`, `raw_name`, `product_name`, `game_type`, `product_type`, `raw_condition`, `condition`, `price_group`, `price`, `fetched_at`, `source_url`, `status` を保持します。店舗別の `collect()` は `list[PriceRecord]` を返します。1店舗・1商品・1状態につき1レコードです。2価格が掲載される場合は状態ごとに別レコードにします。

- `condition`: `sealed`（シュリンクあり）、`unsealed`（シュリンクなし）、`unopened`（未開封）、`tape_cut`（テープカット）、`opened`（開封済み）、`unknown`（不明）。不明な表記は推測せず `unknown` にします。
- `price_group`: `sealed` / `unopened` は `first`、`unsealed` / `tape_cut` / `opened` は `second`、`unknown` は空欄です。
- `status`: `success` / `suspended` / `unavailable` / `error`。成功時だけ正の整数価格を保持し、それ以外は `None` にします。0円の代入は禁止です。
- `fetched_at`: UTCオフセット付き日時。`raw_name` と `raw_condition` は店舗掲載表記を保持します。
- `game_type`: `pokemon` と将来用の `one_piece`。`product_type`: `box` と `special_set`。許容状態は `models.ALLOWED_CONDITIONS` に定義し、現在 `special_set` の `tape_cut` を禁止しています。新しい種別・状態は掲載例を確認してから追加します。

商品名はUnicode・空白・大小文字を正規化します。別表記を同一商品に結び付ける場合は、`make_record(product_name=...)` に商品マスタで確定した名称を渡します。状態を商品名から推測・削除する処理はありません。

複数店舗の結果を `validate_batch()` で検証してから `compare_prices()` に渡してください。重複は `(shop_id, game_type, product_type, product_name, condition)` で検出します。比較は同じ商品・同じ状態に限り、`unknown` と取得失敗は除外します。

```python
from datetime import datetime, timezone
from pokemon_box.models import make_record

record = make_record(
    shop_id="shop_a", raw_name="ポケモンカード BOX A",
    product_name="ポケモンカード box a", game_type="pokemon",
    product_type="box", raw_condition="シュリンクあり",
    price=12000, fetched_at=datetime.now(timezone.utc),
    source_url="https://example.com/item/a",
)
# condition=sealed, price_group=first, status=success
```

Sheetsへの書き込みは `SheetsClient.update_values()` を明示的に呼び出した時だけ発生します。新しい比較用スプレッドシートのIDを設定し、認証トークンを安全な実行環境から渡してください。既存の本番シートのIDを使わないでください。

## スプレッドシート設計

新規ブックは `BOX価格比較`、`商品マスタ`、`設定・ログ` の3シートです。`box_comparison_rows()` はポケモンカードBOXだけを1商品1行へ整形し、`box_comparison_headers()` は各店舗に `first_price` / `second_price` の2列を割り当てます。さらに各区分の状態・最高値・中央値を持ちます。未掲載価格は空欄です。区分内に異なる状態が混ざる場合は状態欄を `mixed` として集計値を空欄にし、1店舗の同一区分に複数状態がある場合は出力を停止します。状態別の正確な比較は `compare_prices()` を使用します。

現在のGoogle Sheetsは基礎見出しのみです。今回の実装は出力データの設計までで、シートへの書き込み処理や店舗収集器、定期実行はまだ接続していません。
