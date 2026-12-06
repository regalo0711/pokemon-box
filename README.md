# Pokemon BOX 価格比較

店舗別の買取価格を収集し、商品名を正規化して価格差を比較するための基盤です。現在は収集先の実装と自動定期実行を含みません。

## 構成

- `src/pokemon_box/models.py`: 価格レコードと比較結果
- `src/pokemon_box/normalize.py`: 商品名のUnicode・空白・大小文字の正規化
- `src/pokemon_box/pricing.py`: 状態別の最高値・中央値とシート出力用データ
- `src/pokemon_box/safety.py`: 空データ、過大件数、重複の停止条件
- `src/pokemon_box/sheets.py`: Sheets APIへの明示的な書き込み
- `collectors/`: 店舗別収集器の追加場所
- `collectors/homura.py`: ホムラのポケカBOX原価格取得（計算処理なし）
- `docs/gas_audit.md`: 稼働中GASと旧版の確認結果
- `docs/sheet_design.md`: 3シートの列・設定・計算仕様案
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
- `price_group`: 商品種別と状態の組み合わせで決まります。出力対象外は `None` です。対象外の状態や状態不明も、内部レコードとして保持できます。
- `status`: `success` / `suspended` / `unavailable` / `error`。成功時だけ正の整数価格を保持し、それ以外は `None` にします。0円の代入は禁止です。
- `fetched_at`: UTCオフセット付き日時。`raw_name` と `raw_condition` は店舗掲載表記を保持します。
- `game_type`: `pokemon` / `one_piece`。`product_type`: `box` / `special_set`。出力対象となる組み合わせは `models.OUTPUT_CONDITIONS` に定義します。

| 商品種別 | 第1価格 | 第2価格 |
| --- | --- | --- |
| ポケカBOX | `sealed`（シュリンクあり） | `unsealed`（シュリンクなし） |
| ポケカスペシャルセット | `unopened`（未開封） | 原則空欄 |
| ワンピースBOX | `unopened`（テープ未カットが明記されている場合） | `tape_cut`（テープカット） |
| ワンピーススペシャルセット | `unopened`（未開封） | 原則空欄 |

ワンピースBOXの第1価格では、単なる「未開封」はテープの状態を断定できないため出力対象外にします。店舗表記の「未開封(テープ未カット)」「テープ未カット」などを保持し、明示された場合だけ採用します。上記以外の状態は価格があっても比較・出力せず、内部データに残します。

商品名はUnicode・空白・大小文字を正規化します。別表記を同一商品に結び付ける場合は、`make_record(product_name=...)` に商品マスタで確定した名称を渡します。状態を商品名から推測・削除する処理はありません。

複数店舗の結果を `validate_batch()` で検証してから `compare_prices()` に渡してください。重複は `(shop_id, game_type, product_type, product_name, condition)` で検出します。比較は出力対象の同じ商品・同じ状態に限り、`unknown` と取得失敗は除外します。シート出力向けの `prepare_comparison()` は局所的な重複を該当店舗・価格区分から除外し、`ComparisonOutput.issues` に記録します。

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

Sheetsへの書き込みは手動ワークフローで `publish_homura` を選んだ時、または `SheetsClient` の更新メソッドを明示的に呼び出した時だけ発生します。正式な運用先は [Github自動データ取得](https://docs.google.com/spreadsheets/d/11ctNs_ylylXJIkwLJsj_rXFtebwcXHwgdPty6GH7-nE/edit) です。GitHub Actionsでは `vars.SPREADSHEET_ID` からIDを渡し、PythonコードにIDを固定しません。別ファイル「Pokemon BOX 価格比較」はバックアップとして保持します。既存の本番BOX自動化GASには書き込みません。

## ホムラの原価格取得

公開商品APIのポケカBOXカテゴリ128（シュリンクあり）と129（シュリンクなし）を読みます。表示価格を値引き・ROI・端数処理せずに `PriceRecord.price` に格納します。両カテゴリを最後まで取得できなければ結果を破棄してエラーにします。未掲載・0円表示は `price=None, status=unavailable` とし、0円の買取価格にはしません。1秒以上の間隔、最大3回の再試行、最大20ページです。サイトの利用規約・応答は実行前に再確認してください。

```sh
PYTHONPATH=src:. python3 -m collectors.homura --format json --output work/homura.json
PYTHONPATH=src:. python3 -m collectors.homura --format csv --output work/homura.csv
```

これは読み取り専用の手動実行です。macOSのPythonでCA証明書が見つからない場合は、システムの証明書を指定して実行します（TLS検証を無効化しません）。

```sh
SSL_CERT_FILE=/etc/ssl/cert.pem PYTHONPATH=src:. python3 -m collectors.homura --format json --output work/homura.json
```

最新の実測件数・旧GASとの処理分担は [GAS確認結果](docs/gas_audit.md)、比較・設定・商品マスタの構造は [シート設計案](docs/sheet_design.md) を参照してください。

## 変更内容別のメンテナンス

| 変更したい内容 | 管理場所 |
| --- | --- |
| ROI、値引き額・率、基準価格、丸め、手数料・経費 | 将来の「設定・ログ」シート。Python修正・Push・クラウド再実行は不要な設計 |
| 商品ごとの手動価格・買取除外 | 将来の「BOX価格比較」シートの手動列 |
| 商品名の別名・商品種別・対応する商品ID | 将来の「商品マスタ」シート |
| ホムラのAPI形式・カテゴリ変更 | `collectors/homura.py` とテスト |
| 共通データ形式・比較の安全条件 | `src/pokemon_box/models.py`、`pricing.py`、`safety.py` とテスト |

現在はシート関数・設定読み込み・Pythonからの差分更新を未接続です。原価格の確認結果を既存の本番BOX自動化シートへ書き込まないでください。

## スプレッドシート設計

正式な運用先では `BOX価格比較`、`商品マスタ`、`設定・ログ` の3シートを使用します。GitHub Actions の手動ワークフローは通常、3シートの存在と比較シートの見出しを読み取るだけで、結果をログに表示します。`publish_homura` を明示的に選んだ場合だけ、ホムラのポケカBOX全件を取得して `BOX価格比較` に原価格を出力し、読み戻して検証します。定期実行はありません。

初回出力では見出しだけの旧形式を新しい列構成へ移行します。A～D列は安定した商品識別子と商品情報、AB～AM列はホムラの第1・第2価格、取得日時、取得状態、取得元、掲載名、掲載状態です。E～AA列は手動入力・将来の数式用として出力処理から変更しません。未掲載は空欄と `unavailable` で表し、0円にはしません。商品が今回の全件取得から消えた場合、その行の価格を空欄にして `unavailable` にします。商品マスタへの自動結合や店頭買取価格の計算は行いません。取得0件・重複・既存の異なるスキーマは書き込み前に停止します。

`prepare_comparison()` は商品種別を含む1商品1行の出力候補を返し、各店舗に `first_price` / `second_price` の2列、各区分に状態・最高値・中央値を用意します。未掲載・取得失敗・出力対象外の価格は空欄で、0円を補いません。`box_comparison_rows()` はポケカBOX用の互換関数です。

同一店舗・同一区分に複数レコードがある場合は、そのセルのみ空欄にし `multiple_records` を記録します。同一区分で店舗間の状態が異なる場合は、その区分の価格セルと集計値を空欄にし `condition_mismatch` を記録します。ほかの商品・区分の出力は続けます。取得失敗と対象外状態も `ComparisonOutput.issues` に記録します。今回のホムラ出力はポケカBOXの原価格専用で、店頭買取価格の計算は行いません。

シートの原価格更新は `.github/workflows/sheets-test.yml` の手動入力 `publish_homura` で実行します。接続だけを確かめる場合は入力をOFFのまま実行し、GitHub Actionsのログを確認します。
