# Pokemon BOX 価格比較

店舗別の原価格を収集し、商品名と状態を照合して比較する基盤です。ホムラ・買取北斎・トレカマサイ・トレカラウンジの4店舗のポケカBOX取得を手動実行できます（メゾン・番長・だるま長野はSNSのみの掲載で、取得方式と価格区分の確認待ちのため OFF）。自動定期実行はありません。

## 完成基準（2026-12-12、既存4店舗の基礎開発完了）

以下を現在の完成状態とし、今後の変更の回帰テストの基準にします。詳細は [完成基準と回帰確認](docs/baseline_2026-12-12.md) を参照してください。

| 項目 | 基準値 |
| --- | --- |
| 最新main | `68ce3e4` |
| 有効価格（publish-all #34） | ホムラ 105、北斎 61、マサイ 85、ラウンジ 133、合計 384 |
| 商品マスタ | 99商品（商品IDの重複なし） |
| 単体テスト | 216件すべて成功 |
| 正式シート | 3枚構成（BOX価格比較・商品マスタ・設定・ログ） |
| BOX価格比較 | 124列、F～Q列は幅150px、条件付き書式29件、発売日が新しい順（yyyy/mm/dd表示） |
| 取得ON | ホムラ・北斎・マサイ・ラウンジ（メゾン・番長・だるま長野はOFF） |

運用準備（成果物の確認方法、リポジトリの非公開化、定期実行案）は [運用準備](docs/operations_plan_2026-12-12.md)、SNS系3店舗の価格表確認資料は [SNS系3店舗の確認資料](docs/sns_stores_review_2026-12-12.md) にまとめています。

起動用GAS（トークン登録・試運転・本番起動・停止）と再販モードの使い方は [起動用GAS・再販モード 運用手順書](docs/launch_and_resale_operations.md) にまとめています。

## 構成

- `src/pokemon_box/models.py`: 価格レコードと比較結果
- `src/pokemon_box/normalize.py`: 商品名のUnicode・空白・大小文字の正規化
- `src/pokemon_box/pricing.py`: 状態別の最高値・中央値とシート出力用データ
- `src/pokemon_box/safety.py`: 空データ、過大件数、重複の停止条件
- `src/pokemon_box/sheets.py`: Sheets APIへの明示的な書き込み
- `src/pokemon_box/sheet_schema.py`: 日本語見出しと内部フィールド名の対応
- `src/pokemon_box/shops.py`: 店舗の登録表（店舗ID・表示名・取得モジュール・保留理由・列の順番）
- `src/pokemon_box/export.py`: 全店舗共通の商品マスタ照合、原価格更新、状態別集計と表示順の反映
- `src/pokemon_box/homura_export.py`: 旧来のホムラ用呼び出しと旧レイアウト移行の互換層
- `src/pokemon_box/pipeline.py`: ONの店舗を順に取得し、店舗ごとに障害を分離して1回で反映
- `src/pokemon_box/migration.py`: ホムラ単独レイアウトから7店舗レイアウトへの検証付き移行
- `src/pokemon_box/memory_sheets.py`: ドライラン・テスト用のメモリ上のシート
- `src/pokemon_box/sheet_logging.py`: 店舗別設定、件数急減の判定、実行ログ
- `src/pokemon_box/settings_layout.py`: 「設定・ログ」のGitHub管理範囲を見出しから特定（旧レイアウト：A〜J店舗表・K店舗表示順・M1:U1・実行ログ／新レイアウト：F1:K12店舗表・L店舗表示順・AG1:AJ12店舗詳細・M1:U1・A58以下の「実行日時」から実行ログ）。新レイアウトではそれ以外のセル（当店買取設定 A1:K57 など）を読まず・書かず・バックアップせず、配置が曖昧なら書き込まずに停止
- `src/pokemon_box/release_dates.py`: 確認済み発売日のSheets日付値への変換
- `collectors/`: 店舗別収集器の追加場所
- `collectors/common.py`: 共通の取得結果・例外・1秒間隔の再試行付き取得・価格解析・CLI
- `collectors/homura.py`: ホムラのポケカBOX原価格取得（公開API、計算処理なし）
- `collectors/masai.py`: トレカマサイのポケカBOX原価格取得（公開HTML＋埋め込みデータ）
- `collectors/lounge.py`: トレカラウンジ郵送買取のポケカBOX原価格取得（公開HTMLの埋め込みデータ）
- `collectors/hokusai.py`: 買取北斎のポケカBOX原価格取得（公開価格表。2価格は左＝シュリンクあり・右＝シュリンクなし、1価格はシュリンクあり。ユーザー承認の運用ルール）
- `src/pokemon_box/sns_intake.py`: SNS投稿本文の半自動取込（本番未使用）
- `docs/store_research_2026-12-10.md`: 7店舗の取得経路・利用条件・状態判定の調査記録
- `docs/gas_audit.md`: 稼働中GASと旧版の確認結果
- `docs/sheet_design.md`: 3シートの現在の列構成
- `docs/release_research_2026-12-06.json`: 商品マスタ63件の発売日調査と出典
- `config/settings.example.json`: 設定例。実際の設定は `settings.json` に置き、Gitへ登録しません
- `tests/`: 標準ライブラリによる基本テスト
- `.github/workflows/sheets-test.yml`: 読み取り専用の接続試験と任意の手動原価格更新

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

公開商品APIのポケカBOXカテゴリ128（シュリンクあり）と129（シュリンクなし）を読みます。表示価格を値引き・ROI・端数処理せずに `PriceRecord.price` に格納します。カテゴリの一方が失敗しても他方の正常レコードは返し、途中まで取得したカテゴリの検証済みレコードも保持します。失敗した範囲と理由は `CollectionResult.failures` に記録します。商品単位で価格形式が不正なら、その商品だけ `error` とし、ほかの正常価格を破棄しません。明示的な未掲載・0円表示は `price=None, status=unavailable` とし、0円の買取価格にはしません。1秒以上の間隔、最大3回の再試行、最大20ページです。サイトの利用規約・応答は実行前に再確認してください。

```sh
PYTHONPATH=src:. python3 -m collectors.homura --format json --output work/homura.json
PYTHONPATH=src:. python3 -m collectors.homura --format csv --output work/homura.csv
```

これは読み取り専用の手動実行です。macOSのPythonでCA証明書が見つからない場合は、システムの証明書を指定して実行します（TLS検証を無効化しません）。

```sh
SSL_CERT_FILE=/etc/ssl/cert.pem PYTHONPATH=src:. python3 -m collectors.homura --format json --output work/homura.json
```

最新の実測件数・旧GASとの処理分担は [GAS確認結果](docs/gas_audit.md)、比較・設定・商品マスタの構造は [シート設計](docs/sheet_design.md) を参照してください。

## 店舗の追加・停止・修正

| 作業 | 手順 |
| --- | --- |
| 一時停止 | 「設定・ログ」の店舗行で取得ON/OFFを `OFF`。列と過去価格は残り、その店舗の列は更新されない |
| 取得先の変更 | その店舗の `collectors/<店舗>.py` とテスト・フィクスチャだけを修正。共通処理とシート出力は変更不要 |
| 保留店舗の実装 | `collectors/<店舗>.py` に `collect_with_report()` を実装し、`shops.py` の `collector` に `"collectors.<店舗>:<クラス>"` を設定。列と設定行は登録済み |
| 新店舗の追加 | `shops.py` の `SHOPS` に1行追加（表示名は見出しに使うため変更しない）。比較シートに2価格列と管理列、設定・ログに店舗行が必要なため、`store_mode=migrate` の移行を拡張してから使う |

取得モジュールは店舗固有の取得・解析だけを担当し、`CollectionResult`（`PriceRecord`、状態別件数、取得日時、失敗した範囲）を返します。シートへは書き込みません。状態はサイトに明記された場合だけ「シュリンクあり／なし」とし、それ以外は掲載表記のまま保持して比較から外します。

```sh
PYTHONPATH=src:. python3 -m collectors.masai --format json --output work/masai.json
PYTHONPATH=src:. python3 -m collectors.lounge --format csv --output work/lounge.csv
```

### 複数店舗の反映手順（GitHub Actionsの手動実行）

1. `store_mode=dry-run`: 正式シートを1回だけ読み取り（値・数式・列構成・条件付き書式・入力規則）、メモリ上のコピーで移行、マサイ・ラウンジをコピー上だけONにした取得・反映、復旧と再移行までを試す。正式シートへの書き込みなし。結果は成果物 `dry-run-report` に保存
2. `store_mode=migrate`: (1) 3シートのバックアップを作成し、ファイルを読み戻して検証（失敗なら終了）、(2) 成果物 `sheets-backup`（90日保存、実行ID・コミットを記録）としてアップロード（失敗なら終了）、(3) バックアップ後にシートが変わっていないことを確認してから移行。比較シートは既存28列を見出しで特定し、96列を追加して指定の列順（A商品名、B・C最高値、D～Q 7店舗×2、R・S中央値、T商品種別、U発売日、V更新日時、W～DT非表示）へ列ごと移動する。最高値の強調と全店舗の黄・赤の条件付き書式は新しい位置で作り直す。設定・ログに2列（件数急減警告・エラー詳細）と店舗行を追加し、実行ログは店舗行の下へ行ごと移動。既存の全セルが同じ見出しの下に残ることを読み戻して確認。2回目以降は何もしない。新店舗は `OFF` で追加
3. 「設定・ログ」で反映する店舗をONにし、`store_mode=publish-all` で反映

### 移行の復旧（GitHub Actionsの手動実行・要承認）

1. `store_mode=restore-dry-run`、`backup_run_id` に移行を実行したrunのIDを指定。バックアップの改ざん・欠損を検証し、削除する列・行と、バックアップ後に変わったセル（`changes`：反映された価格、人の編集、新しいマスタ行・ログ）を一覧表示する。書き込みなし
2. `store_mode=restore`: `changes` が1件でもあれば停止する。一覧を確認して破棄してよい場合だけ `discard_changes` をONにする。開始前に現在の状態を `pre-restore.json` として成果物へ保存し、移行で挿入した列・行を削除、値・数式・条件付き書式・非表示・固定・入力規則をバックアップから戻し、全項目を読み戻して一致を確認する
3. 途中で失敗した場合も同じ手順で再実行できる。復旧後は `store_mode=migrate` で再移行できる

`publish_homura` はホムラだけを反映します。移行前のシートでは見出し不一致で書き込み前に停止します。

### 安全上限による除外（2026-12-11）

掲載価格が1,000万円以上のものは、取得失敗ではなく「安全上限による除外」（取得状態 `over_limit`）として扱います。

- 掲載原価格はそのまま `raw/<店舗>.csv` と `excluded.csv` に保存します。
- 比較対象・最高値・中央値には入れません。`errors.csv` にも入れません。
- 店舗の取得状態は warning にしません。実行ログには種別「安全上限除外」（info）で記録します。
- 価格の形式が読めないものだけを「取得失敗（価格の形式不正）」として `errors.csv` に記録します。

### 取得原データの保存（成果物 `collected-data`、90日保存）

`store_mode=dry-run` と `publish-all` では、取得直後・商品マスタとの照合／集計／シート書き込みの前に、各店舗が掲載したままの商品名・価格を保存します。照合後のデータは別ファイルです。途中で失敗しても、取得できた分は保存されます（成果物のアップロードは失敗時も実行）。CSVはUTF-8 BOM付きでExcel・スプレッドシートでそのまま開けます。認証情報・スプレッドシートIDは含みません。リポジトリへはコミットしません。

| ファイル | 内容 |
|---|---|
| `raw/<店舗ID>.csv` | 取得時点の原データ（全掲載。対象BOX・スペシャルセット・カートン・パック・その他を分類、除外理由つき） |
| `raw/collected.json` | 上記の共通データ形式（店舗別の件数・取得失敗も含む） |
| `excluded.csv` | 比較対象外（BOX以外・対象外の状態） |
| `errors.csv` | 取得エラー（価格を採用できない商品、取得範囲の失敗、店舗の取得失敗） |
| `matched/matched.csv` | 照合後データ（商品ID、照合結果、比較対象か、除外理由） |
| `matched/unmatched.csv` | 未照合・新規・曖昧・重複 |
| `summary.json` | 実行サマリー（`breakdown` に店舗別の件数内訳） |

`summary.json` の `breakdown` は、店舗ごとの総取得件数を重複なく5つに分けます。各掲載はどれか1つだけに数え、内訳の合計が総取得件数と一致すれば `整合: true` です。

| 区分 | 定義 |
|---|---|
| 総取得件数 | 店舗の一覧から取得した全掲載（パック・スペシャルセット等を含む） |
| 対象外商品 | BOX以外の商品種別、または比較しない商品状態 |
| 取得失敗 | 比較対象のうち、価格の形式が不正で読めなかったもの |
| 安全上限除外 | 比較対象のうち、掲載価格が1,000万円以上のもの |
| 照合成功 | 残りのうち商品マスタに照合できたもの（未掲載・買取停止を含む） |
| 未照合 | 残りのうち商品マスタに照合できなかったもの |

`excluded.csv` は対象外商品と安全上限除外の両方を、`matched/unmatched.csv` は安全上限除外・取得失敗の行も含めて照合できなかった行を載せるため、ファイルの行数をそのまま足すと重複します。件数の照合には `breakdown` を使ってください。店舗全体・取得範囲の失敗は掲載がないため内訳には入らず、`errors.csv` に記録します。

ローカルで確認する場合（読み取りのみ）は各店舗モジュールを `python3 -m collectors.lounge --format csv` のように実行できます。

### ラウンジの比較ルール（2026-12-11 承認）

通常掲載の「未開封」BOXは第1価格（有・未開封）、明示的な「※シュリンクなし」は第2価格（無・カット）で比較します。掲載状態は「未開封」のまま保存し、シュリンクありとは記録しません（`models.SHOP_CONDITION_RULES`。他店舗には適用されません）。スペシャルBOX・デッキ・セット・カートン・パックは分類して原データに残し、比較しません。ラウンジは旧裏面など多数の商品を掲載しているため、商品マスタにない商品は「未照合」として報告し、新規追加しません（他店舗が同じ回に追加した商品には合流します）。

## 変更内容別のメンテナンス

| 変更したい内容 | 管理場所 |
| --- | --- |
| ROI、値引き額・率、基準価格、丸め、手数料・経費 | 現在は未実装。将来の別工程で決める |
| 商品ごとの手動価格・買取除外 | 現在は未実装 |
| 商品名の短縮表示名・公式正式名称・別名・発売日・出典URL・対応する商品ID | 「商品マスタ」シート。A列は表示名、L列は公式正式名称。既存の商品ID・調査結果は原価格更新で変更しない |
| BOX価格比較の表示順 | 「設定・ログ」シートのK1セル。発売日が新しい順（初期値）／古い順、商品名順、第1価格の最高値が高い順から選択 |
| 取得ON/OFF、件数急減閾値、取得結果 | 「設定・ログ」シート |
| 各店舗の取得先・形式の変更 | `collectors/<店舗>.py` とテスト（例: ホムラは `collectors/homura.py`） |
| 店舗の登録・列順・保留理由 | `src/pokemon_box/shops.py` |
| 店舗間の商品名照合 | 商品マスタの「別名・表記揺れ」に店舗の掲載名を追加。自動照合の規則は `normalize.match_key` |
| 共通データ形式・比較の安全条件 | `src/pokemon_box/models.py`、`pricing.py`、`safety.py` とテスト |

店頭買取価格の計算とシート関数は未接続です。既存の本番BOX自動化GASは変更しません。

## スプレッドシート設計

正式な運用先では `BOX価格比較`、`商品マスタ`、`設定・ログ` の3シートを使用します。GitHub Actions の手動ワークフローは通常、3シートの存在と比較シートの見出しを読み取るだけで、結果をログに表示します。`publish_homura` を明示的に選んだ場合だけ、ホムラのポケカBOX全件を取得して `BOX価格比較` に原価格を出力し、読み戻して検証します。定期実行はありません。

比較シートは表示用A～V列と非表示の管理列に分けています（移行後。移行前はA～J列とK～AB列）。A列は商品マスタの短縮表示名、C列は国内初回発売日、D～G列は状態別の最高値・中央値、H～U列は7店舗の原価格（ホムラ・北斎・メゾン・番長・だるま長野・マサイ・ラウンジの順に各2列）、V列は更新日時です。見出しは「有・未開封」「無・カット」と表示し、内部の `first` / `second` 区分と商品種別別の状態判定は維持します。内部の商品ID、正規化名、最終取得成功日時、今回の取得試行日時、取得状態、異常理由、出典、掲載名、掲載状態は右側に保持します。

正常取得した状態だけを `success` として最新の最高値・中央値に使用します。取得に失敗した範囲は、前回価格があれば価格と最終成功日時を保持し、なければ空欄のまま、どちらも `error`（赤色系）とします。正常に取得した一覧に掲載がなかった商品は、前回価格があれば保持して `stale`（未更新・黄色系）、なければ `unlisted`（未掲載・空欄・色なし）とします。今回の試行日時と異常理由は非表示列で確認できます。保持した価格は比較に加えません。明示的な未掲載・買取停止は価格を空欄にし、`unavailable` / `suspended` として取得失敗と区別します。取得結果が不完全なだけで未掲載とは断定しません。取得0件や件数急減は範囲別に警告・エラーをログへ記録し、ほかの正常価格は更新します。商品IDの不整合、シート構造の不一致、認証・保存の重大異常では、破損が及ぶ範囲の書き込みを止めます。

`prepare_comparison()` は商品種別を含む1商品1行の出力候補を返し、各店舗に `first_price` / `second_price` の2列、各区分に状態・最高値・中央値を用意します。未掲載・取得失敗・出力対象外の価格は空欄で、0円を補いません。`box_comparison_rows()` はポケカBOX用の互換関数です。

同一店舗・同一区分に複数レコードがある場合は、そのセルのみ空欄にし `multiple_records` を記録します。同一区分で店舗間の状態が異なる場合は、その区分の価格セルと集計値を空欄にし `condition_mismatch` を記録します。ほかの商品・区分の出力は続けます。取得失敗と対象外状態も `ComparisonOutput.issues` に記録します。今回のホムラ出力はポケカBOXの原価格専用で、店頭買取価格の計算は行いません。

件数急減閾値は「設定・ログ」の各店舗行の「件数急減閾値」列で変更します。前回件数に対する減少率が閾値を**超えた**場合、店舗・ゲーム・商品区分・状態ごとに前回件数、今回件数、減少率を警告ログへ記録します。閾値 `0.3` は30%超の減少を意味し、更新停止条件ではありません。取得失敗したカテゴリの前回件数は次回の比較基準として保持します。実行ログは「実行日時」見出し行を探して位置を決めるため、店舗行が増えても上書きしません。見出し行の下984行（見出しの位置によらず同じ件数）までの最新件数を保持し、満杯時は古い行から約100行分を空けて継続します。現在のワークフローは手動実行のみで、定期実行は有効化していません。

シートの原価格更新は `.github/workflows/sheets-test.yml` の手動入力 `publish_homura` で実行します。接続だけを確かめる場合は入力をOFFのまま実行し、GitHub Actionsのログを確認します。

表示順は「設定・ログ」のK1セルで選択します。変更は、GitHub Actionsの同じ手動ワークフローで `sort_only`（取得なし並べ替えのみ）を選ぶか、次回 `publish_homura` を選んだ更新時に反映されます。設定セルを変えただけでは即時には並べ替わりません。発売日が未入力の新商品は発売日順では末尾へ置き、同じ発売日の商品は表示名と商品IDで順序を固定します。新しい商品もまず「要確認」としてマスタに追加し、別名が曖昧な既存商品へ自動統合しません。定期実行はありません。

## 2026年12月10日の本番確認

現行 `main` (`6529ad1`) で単体テスト61件が成功し、[GitHub Actionsの全件取得・出力・読み戻し試験](https://github.com/regalo0711/pokemon-box/actions/runs/48496341771)も成功しました。ホムラはシュリンクあり58件、なし41件、計99価格です。比較シートと商品マスタは各66商品となり、従来の63商品は商品ID・マスタ情報を保持しました。今回初めて掲載されたインフェルノX、ニンジャスピナー、蒼空ストリームの3商品は発売日を推測せず「要確認」で追加され、発売日順では末尾に表示されます。表示順の既定値は「発売日が新しい順」です。詳細は[検証記録](docs/verification_2026-12-10.md)を参照してください。
