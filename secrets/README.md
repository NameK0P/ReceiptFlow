# secrets（コミットしない）

ここに実値を置く。**このフォルダの中身は git に入らない**（`secrets/*` を除外、この README だけ追跡）。

| ファイル | 中身 | 取得方法 |
|---|---|---|
| `line_token.txt` | LINE チャネルアクセストークン（長期） | LINE Developers > Messaging API 設定 > チャネルアクセストークン（長期） |
| `line_secret.txt` | チャネルシークレット | 同 > チャネル基本設定 |
| `line_user_id.txt` | 自分の userId（`U` で始まる 33 文字） | 同 > チャネル基本設定の「あなたのユーザーID」 |
| `sheet_id.txt` | スプレッドシートの ID | URL の `/d/<ここ>/edit` |
| `webhook_token.txt` | Webhook URL に付ける合言葉（自分で決める長い文字列） | 自分で生成 |
| `google_sa.json` | Google サービスアカウント鍵 | Google Cloud Console > IAM > サービスアカウント > 鍵（JSON） |

## 注意

- 値はチャット・ログ・コミットに貼らない。
- 期限切れ・再発行をしたら、Modal のシークレットも更新する。
- このフォルダごとバックアップする場合は、暗号化した場所に置く。
