# 招待コード(インフルエンサー施策の効果測定)

インフルエンサーごとに、リンクのクリック数・登録数・有料転換数・売上を計測する仕組み。

## 全体の流れ

```
?ref=DAIN01 のリンク
  └─ 画面: コードを端末に30日保存(localStorage)し、URLから消す → POST /referral/click(クリック数)
新規登録
  ├─ メール: 登録画面の「招待コード(任意)」→ POST /auth/code/signup に referral_code を付けて送る
  │          (コードはアカウント作成前に検証。使えなければ400で、アカウントは作らない)
  └─ Apple/Google/GitHub/Microsoft: ログイン直後に保存分を POST /referral/apply
             (登録から24時間以内のアカウントだけ。既存ユーザーが後から特典を取るのを防ぐ)
紐づけ: users.referral_code に保存。1人1回、変更不可(UPDATE ... WHERE referral_code IS NULL)
特典: 不正の疑いがなければ entitlements.trial_plan / trial_until を設定(例: Proを7日間)
有料転換・売上: Stripe の invoice.paid / RevenueCat の購入・更新通知 → referral_payments
```

## DBの変更(マイグレーション)

SQLiteで、`db.init_db()` が起動時に自動で適用する(既存データは消さない。何度実行しても同じ結果)。

### 追加するテーブル

| テーブル | 内容 |
|---|---|
| `referral_codes` | コード(大文字で保存)、インフルエンサー名、本人の登録メール、特典のプランと日数、有効期限、無効化日時 |
| `referral_clicks` | `?ref=` 付きリンクが開かれた記録。IPは秘密値を混ぜたハッシュだけを保存 |
| `referral_payments` | 招待経由のユーザーの支払い。`event_id` が一意で、Webhookの再送でも二重に数えない |

### 既存テーブルに追加する列(すべてNULL可。既存行はNULLのまま)

| テーブル | 列 | 内容 |
|---|---|---|
| `users` | `referral_code` | 紐づいた招待コード |
| `users` | `referred_at` | 紐づけた日時 |
| `users` | `referral_ip_hash` / `referral_device_id` | 大量登録の検知に使う |
| `users` | `referral_flag` | 不正の疑い(`owner_ip` / `ip_burst` / `device_burst`)。NULLなら問題なし |
| `entitlements` | `trial_plan` / `trial_until` | 招待特典の期間限定プラン |

## API

| メソッド・パス | 認証 | 内容 |
|---|---|---|
| `GET /referral/config` | 不要 | iPhoneアプリで招待コードを使えるか |
| `POST /referral/click` | 不要 | クリックを記録(使えないコードは記録しない) |
| `GET /referral/validate?code=` | 不要 | コードが使えるかと特典の内容。使えなければ理由つきの400 |
| `POST /referral/apply` | 必要 | 登録直後のアカウントにコードを紐づける |
| `POST /auth/code/signup` | 不要 | 既存。`referral_code` / `device_id` / `platform` を任意で受け取る |
| `GET /admin/referrals` | 管理者 | コードごとの集計 |
| `POST /admin/referrals` | 管理者 | コードの発行 |
| `POST /admin/referrals/{code}/disable` / `enable` | 管理者 | 無効化・再有効化 |
| `GET /admin/referrals.csv` | 管理者 | 集計のCSV(Excelで開けるようBOM付き) |

エラーのメッセージ(すべて400):形式が違う/存在しない/無効化済み/有効期限切れ/自分のコード。
登録済みは409、登録から24時間を過ぎたアカウントは403。

## 不正対策

| 状況 | 扱い |
|---|---|
| コードの持ち主(`owner_email`)と同じメールのアカウント | 拒否(400) |
| 持ち主が直近30日にログインしたIPからの登録 | 登録数に数えるが「要注意(owner_ip)」とし、特典なし |
| 同じIPから24時間に3件以上(`REFERRAL_BURST_LIMIT`) | 「要注意(ip_burst)」、特典なし |
| 同じ端末IDから24時間に3件以上 | 「要注意(device_burst)」、特典なし |
| リンクのクリック・コードの確認の連打 | 1つのIPから1分30回まで(`REFERRAL_IP_RATE_LIMIT_PER_MINUTE`) |

## 特典の扱い

- 課金していない(free)間だけ、`trial_plan` を実際のプランとして扱う。期限を過ぎると自動でfreeに戻る。
- Stripe/Appleで課金を始めたら、課金のプランが優先される(特典は表示されなくなる)。
- 体験中は、画面右上のプラン表示に「体験中」と出し、購入ボタンは無料の人と同じものを出す。

## 集計のルール

- 有料転換数:招待経由のユーザーのうち、本番の支払いが1回以上あった人数(更新を重ねて数えない)。
- 売上:本番の支払いの合計(通貨ごと)。Stripeのテストモードと、Appleのサンドボックスは除く。
- 返金は差し引かない(必要になったら `charge.refunded` / RevenueCat の `CANCELLATION` で対応する)。

## 設定(環境変数)

| 名前 | 既定 | 内容 |
|---|---|---|
| `REFERRAL_ALLOW_IN_IOS_APP` | `1` | `0` にすると、iPhoneアプリでは招待コード欄を出さず、特典も付けない(計測は続ける)。アプリの作り直しは不要 |
| `REFERRAL_APPLY_WINDOW_HOURS` | `24` | Apple/Google等で登録したあと、何時間以内なら紐づけられるか |
| `REFERRAL_BURST_LIMIT` | `3` | 同じIP・端末から24時間に何件で「要注意」にするか |
| `REFERRAL_IP_RATE_LIMIT_PER_MINUTE` | `30` | クリック記録・コード確認の、1IPあたりの上限 |

### 本番で必要な外部の設定

- **Stripe**:Webhookのエンドポイントで、`invoice.paid` イベントの送信を有効にする(売上の計測に必要)。
- **RevenueCat**:追加の設定は不要(購入・更新の通知に金額が含まれている)。

## 既存ユーザーへの影響

- 既存のアカウントには何も付かない(招待コードの列はNULLのまま)。プラン・利用量は変わらない。
- 既存ユーザーが後から招待コードを使うことはできない(メール登録は新規作成時だけ、他の方式は登録から24時間以内だけ)。
- 新規登録画面に「招待コード(任意)」の欄が1つ増える。空欄なら従来どおり。
- `/me` の応答に `trial_until`(体験中でなければnull)が増える。

## 注意:App Store の審査(ガイドライン 3.1.1)

Appleは、アプリ内課金以外の方法(プロモーションコード等)で機能を解放することを認めていない。
iPhoneアプリで招待コードの特典(Pro無料)を付けると、審査で却下される可能性がある。
却下されたら、Renderの環境変数 `REFERRAL_ALLOW_IN_IOS_APP=0` で、アプリを作り直さずに止められる。

## ロールバック手順

1. 該当のコミットを `git revert` して push する(Renderが再デプロイする)。
2. DBは戻さなくてよい。追加したテーブルと列は、古いコードからは使われないだけで、動作に影響しない。
3. 体験中のユーザーは、古いコードでは `trial_plan` を見ないため、その時点で free に戻る。
   体験を最後まで提供したい場合は、revert の代わりに `REFERRAL_ALLOW_IN_IOS_APP=0` や、
   管理画面でのコードの無効化で、新しい付与だけを止める。
4. 完全に消す場合だけ、SQLiteで `DROP TABLE referral_codes; DROP TABLE referral_clicks; DROP TABLE referral_payments;`
   を実行する(列はSQLiteの制約上残してよい)。実行前に `data/app.db` をバックアップする。
