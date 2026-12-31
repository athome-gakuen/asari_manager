# Minecraft の参加申請

1 回の申請で、同じ Minecraft サーバー上のロビー、通常、資材ワールドへの参加を扱います。Java 版と統合版は別アカウントとして審査します。移動や持ち物の管理はゲーム側の役割です。

## 参加者の操作

1. Discord の対象サーバーで `/mc apply edition:bedrock player:Example Player` を実行します。スマホ、Switch、Windows 統合版は Xbox ゲーマータグを空白も含めて入力します。Java 版は `/mc apply edition:java player:Example_01` のようにプロフィール名を入力します。
2. `/mc status` で自分の状態と申請 ID を確認します。`queued` は Bot に保存された段階です。ゲーム連携が有効になったら、同じ版と名前で `/mc apply` を再実行します。`submitting` のままなら、同じ操作で同じ申請 ID を使って再試行できます。
3. `pending` になったら、`/mc help device:mobile` などで接続先を調べ、申請したアカウントで接続します。入場前に表示される本人専用のコードを `/mc verify code:…` に入力します。両方の版が確認待ちなら `request_id` も指定します。コードは他人に渡さないでください。
4. `verified` になったら審査を待ちます。`approved` を確認したら再接続します。ネットワークの利用許可は別に必要です。

`/mc help` の端末は `java`、`windows`、`mobile`、`switch` から選びます。Switch は自宅の同じ Wi-Fi 上にあるスマホで MCCompanion を使う案内です。`/mc online` は人数だけ、`/mc updates` は次の資材ワールド更新とソフトウェア更新の予定だけを表示します。

## 審査担当者の操作

指定サーバーの審査チャンネルで、指定ロールを持つ担当者だけが操作できます。自分の申請は審査できません。担当者自身が参加する場合は別の担当者を設定してください。

| コマンド | 動作 |
| --- | --- |
| `/mc requests` | 未処理の一覧を 8 件ずつ表示。`page` でページを指定 |
| `/mc approve request_id:…` | 本人確認済みの申請を承認。ゲーム側の許可リストへの反映を確認 |
| `/mc deny request_id:…` | `queued`、`pending`、`verified` の申請を却下 |
| `/mc requests view:approved` | 承認済みの一覧と取消用の申請 ID を表示 |
| `/mc revoke request_id:…` | 承認を取り消し、許可リストからの除外を確認 |

返信は実行者にのみ表示します。申請受付と本人確認時には、非公開の審査チャンネルにも申請 ID と状態だけを通知します。通知が失敗しても `/mc requests` から確認できます。申請は各自、版ごとに 1 件までです。名前を訂正するときは却下または取消の後に再申請します。

## 設定

1. 既存の `../discord_ids.yml` の `bots.asari_manager` に次の 3 キーを追記します。値は例です。既存の `SERVER_ID` を利用します。Bot に審査チャンネルの閲覧・投稿権限を与え、`@everyone` から見えないようにします。

   ```yaml
   bots:
     asari_manager:
       # 既存のキーは残す
       MC_REVIEW_CHANNEL_ID: 101
       MC_REVIEW_ROLE_ID: 102
       MC_REVIEWER_ID: 103
   ```

2. `.env` の `MC_HOME_HOST` と `MC_TAILSCALE_HOST` にそれぞれ宅内用と Tailscale 用の DNS 名を指定します。未設定の名前は案内に出ません。Java 版のポートは 25565、統合版は 19132 です。DNS 登録やポート開放は行いません。
3. 受付だけを始める場合は `MC_API_*` をすべて空にします。申請の保存、一覧、本人による状況確認、未送信分の却下、ヘルプが使えます。**ゲームへの入場許可は発行されません。** 本人確認・承認・取消・稼働情報には、下記の仕様で別途用意する非公開のゲーム側 API とプラグインが必要です。
4. ゲーム連携を有効にする場合は、`MC_API_URL` に HTTPS の接続先（例 `https://access.example.org:8443`）、`MC_API_CA`、`MC_API_CERT`、`MC_API_KEY` に順に CA 証明書、Bot 専用クライアント証明書、秘密鍵の PEM ファイルの絶対パスを設定します。秘密鍵は Bot の実行ユーザーだけが読めるようにします。リダイレクトは受け付けません。
5. 依存関係を更新し、最初はテスト用の Discord サーバーで Bot を起動します。起動時に既存のコマンドと一緒に登録します。審査 ID が未設定なら `/mc` は無効です。ID の不足や API の一部だけが設定された場合も `/mc` を登録しません。

申請と操作履歴は Bot の `mc_data/applications.sqlite3` に保存します。Discord ID、プレイヤー名を含むため、このディレクトリを非公開の永続領域として保護し、バックアップしてください。確認コード、ゲーム UUID、XUID は Bot の DB に保存しません。Bot は同じ DB に対して 1 プロセスで運用します。

## ゲーム側 API の要件

このリポジトリに含まれるのは Bot 側のクライアントです。接続は相互 TLS で認証し、ゲーム側でもサーバー ID・操作者・審査権限・申請の所有者と状態を検査します。Bot にゲームコンソール、RCON、ゲーム DB の操作権限は不要です。

| HTTP | 内容 | 成功時の `state` |
| --- | --- | --- |
| `POST /v1/applications` | 申請を同一 ID で登録 | `pending` |
| `POST /v1/applications/{request_id}/verify` | 本人のコードを照合 | `verified` |
| `POST /v1/applications/{request_id}/approve` | 許可リストへ反映 | `approved` |
| `POST /v1/applications/{request_id}/deny` | 未承認の申請を却下 | `denied` |
| `POST /v1/applications/{request_id}/revoke` | リストから除外し、接続中なら退出 | `revoked` |

- POST の本文は JSON です。`request_id`（UUID）、`guild_id`、`discord_id`（申請者）、`edition`、`player`、`actor_id`（実行者）、`channel_id` を文字列で送信します。本人確認時のみ `code` を追加します。Java は認証済み UUID、統合版は Floodgate UUID と XUID に申請を結び付けてください。確認コードは最長 10 分、1 回限りで、ログに残しません。Bot は本人確認を 1 人あたり 1 分 5 回に制限します。API 側でも試行を制限します。
- 成功時は HTTP 200 または 201 の `application/json` で、先頭の 5 項目を同じ値で返し、`state` を追加します。承認と取消では実際に反映された後に限り `"synced": true` を返します。タイムアウトは 6 秒、応答は最大 16 KiB です。
- 同じ申請 ID と操作の再送で二重反映が起きないようにします。認証済みの同じ実行者が完了済みの結果を再取得できるようにし、確認コードの再利用や失効した許可の復活は防ぎます。HTTP 400、403、404、409、422、429 はその試行で変更を行わなかった場合に限ります。応答が不明なら、Bot は成功を確定しません。`/mc status` の申請欄は最後の保存状態を示します。ゲーム側の状態を確認し、同じ操作を再試行してください。
- `GET /v1/status?guild_id=…` は `state`（`online`、`offline`、`maintenance`）、人数 `online`、上限 `max_players`、次回予定 `resource_reset_at` と `update_at`（Unix 秒、未定なら `null`）を返します。更新の実行はゲーム側が担当します。

## 検査と切り戻し

`python -m unittest discover -s tests` で実際の Discord やゲームに接続せずに検査できます。導入時はテスト用のアカウントで未承認入場の拒否、本人確認、承認、再参加、取消後の拒否まで確認します。

停止する場合は未確定の操作をゲーム側と照合し、必要な許可を先に取り消します。審査用の 3 キーを外して Bot を再起動すると `/mc` の登録が外れます。DB と履歴は保管します。Bot の停止だけではゲーム側の承認は取り消されません。
