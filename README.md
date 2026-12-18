# auto-search-and-sale

潜在顧客の企業をインターネットから集めてリストを作り、条件で絞った企業に、LLM で企業ごとに書いた営業メールを、さくらのレンタルサーバーの送信制限を守って送るプログラムです。

## 処理の流れ

| # | コマンド | 内容 |
|---|---|---|
| 1 | `collect` | Claude（web_search ツール）が `config.yaml` の検索テーマに合う企業の公式サイトを探す → 各サイトのトップ・会社概要・お問い合わせページを自前でクロール → 公開されているメールアドレス、取得したページの URL、「広告メールお断り」等の表示の有無を記録 → Claude がページ本文から業種・所在地・事業概要・自社との適合度（0-100）を抽出 |
|   | `import-urls` | 展示会の出展社一覧など、手元の URL リストから同じ処理で取り込む |
| 2 | `select <campaign>` | キャンペーン条件（業種・地域・キーワード・適合度・直近に送った企業の除外など）で送信先を選ぶ |
| 3 | `compose <campaign>` | Claude が企業ごとに件名と本文を作成。署名・送信者情報・配信停止の案内はプログラムが必ず付ける |
|   | `drafts` / `approve` / `reject` | 文面を確認し、承認したものだけを送信対象にする（`require_approval: true` の場合） |
| 4 | `send` | 承認済みのメールを 1 通ずつ送る。送信間隔（既定 120 秒）、1 時間・1 日あたりの上限、送信する曜日と時間帯を守る |
| 5 | `check-replies` | IMAP で受信箱を確認し、返信・「配信停止」の依頼・バウンスを反映する（配信停止とバウンスのアドレスには以後送らない） |
|   | `daemon` | 1・2・3・5 と 4 の送信を定期的に実行する |

データは `data/leads.db`（SQLite）に、ログは `data/app.log` に保存されます。

## セットアップ

```bash
cp .env.example .env        # ANTHROPIC_API_KEY、SMTP_*、IMAP_* を設定
vi config.yaml              # 送信者情報、検索テーマ、キャンペーン、送信制限
```

- LLM は Claude API を使います（既定モデルは `claude-opus-5-5`）。`LLM_MODEL_LIGHT` に `claude-sonnet-5-5` などを指定すると、企業情報の抽出だけ安いモデルで行います。
- web 検索は Claude の web_search ツールを使います。Claude Console の組織設定で web 検索を有効にしてください。
- さくらの SMTP ホスト名は、コントロールパネルのメール設定に表示されます（例: `xxxx.sakura.ne.jp`、587/STARTTLS または 465/SSL）。

### ローカル実行

```bash
pip install -r requirements.txt
python main.py collect --theme manufacturing --per-theme 5
python main.py companies --min-score 50
python main.py select manufacturing_llm --preview      # DB に登録せずに確認
python main.py select manufacturing_llm
python main.py compose manufacturing_llm
python main.py drafts manufacturing_llm                # 文面を確認（--export drafts.csv で CSV に出力）
python main.py test-mail --to 自分のアドレス --target-id 1
python main.py approve manufacturing_llm --all         # または --ids 1 2 3
python main.py send --dry-run
python main.py send
python main.py check-replies
python main.py stats
```

### Docker

```bash
docker compose build
docker compose run --rm app python main.py collect      # 単発で実行
docker compose up -d                                     # daemon として常駐
docker compose logs -f
```

`daemon` は毎日 `scheduler.collect_time` に収集し、`auto_campaigns` に指定したキャンペーンの選定と文面作成を行います。`require_approval: true` のキャンペーンでは、`approve` するまで送信されません。

## 送信制限について

さくらのレンタルサーバーには送信数の制限があり、プランや時期によって数値が異なります。コントロールパネルやサポートページで現在の上限を確認し、`config.yaml` の `sending` をそれより十分に小さい値にしてください。既定値は 120 秒間隔、1 時間あたり 25 通、1 日あたり 100 通、平日 9:30〜17:30 です。送信数はプロセスを再起動しても DB の送信履歴で数え直します。SMTP エラーが続いた場合は送信を止めます。

## 法令上の注意（特定電子メール法）

広告や宣伝のメールは原則として事前の同意が必要です。例外として、自社のメールアドレスを公表している団体や営業者には送れますが、その公表と同時に「広告メールお断り」などの表示がある場合は送れません。このプログラムでは次のようにしています。

- メールアドレスは企業サイト上で実際に公表されているものだけを使い、取得したページの URL を `emails.source_url` に残します（LLM が挙げたアドレスは使いません）
- 「営業メールお断り」等の表示を見つけた企業は `opt_out_notice=1` にして、送信先から外します（文言による検出なので漏れがありえます。気づいたら `suppress @ドメイン` で除外してください）
- 本文には送信者の名称・住所・連絡先と、配信停止の方法を必ず付けます。`List-Unsubscribe` ヘッダも付けます
- 配信停止の返信やバウンスを `check-replies` で反映し、以後は送りません
- 採用・個人情報・IR などの窓口アドレスは使いません。担当者個人のアドレスも既定では使いません（`allow_personal_address`）

最終的な判断は自社で行ってください。最初の数回は `require_approval: true` のまま、文面を確認してから送ることを勧めます。

## 主なファイル

```
main.py               CLI
app/config.py         環境変数・config.yaml の読み込み
app/db.py             SQLite スキーマ、配信停止リスト
app/llm.py            Claude API の呼び出し（構造化出力、web_search）
app/crawler.py        サイトのクロール、メールアドレス抽出、「お断り」表示の検出
app/collect.py        1) 収集
app/select_targets.py 2) 送信先の選定
app/compose.py        3) 文面作成と送信者情報（署名）の付与
app/sender.py         4) SMTP 送信と送信制限
app/replies.py        返信・配信停止・バウンスの処理
app/scheduler.py      daemon
```
