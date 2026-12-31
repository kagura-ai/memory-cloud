# Account Erasure Runbook

GDPR Art.17 (right to erasure) / APPI 第22条 / 利用停止請求対応のオペレーション手順 (Issue #360, v0.14.1+)。

このリリースで `EmailService` は **stub 実装** (`LoggingEmailService`) のため、ユーザー通知メールは **on-call admin が手動で送信** する。本 runbook はその手順と、関連する compliance 設計の要点をまとめる。

---

## 1. データフローと SLA

GDPR Art.12(3) の「受領後 1 ヶ月以内」応答義務を満たすため、以下のタイミングで対応する。

| 段階 | アクション | SLA |
|---|---|---|
| 受領 | ユーザーが `POST /api/v1/me/account/erasure-request` を実行、もしくは admin が `POST /api/v1/admin/users/{id}/erase` で実行 | 即時 |
| 受領通知メール | `erasure_email_receipt` ログを admin が `support@kagura-ai.com` 経由で手動送信 | 受領後 **1 営業日以内** |
| Cooling-off | 7 日 (self-service のみ。admin 強制は skip) | 7 日 |
| Cooling-off 開始通知 | `erasure_email_cooling_off_started` ログを手動送信 (確認後すぐ) | 確認後 24 時間以内 |
| 削除実行 | `erasure_tasks.sweep_pending_erasures` cron が hourly に scan、`scheduled_for <= NOW()` で実行 | cooling-off 終了後 24 時間以内 |
| 完了通知メール | `erasure_email_complete` ログを手動送信 | 完了後 **24 時間以内** |

合計: 受領 → 完了 = 最大 **9 営業日**、SLA 1 ヶ月に余裕あり。

---

## 2. 削除対象データ (storage 横断)

`AccountErasureService._execute()` は以下の順序でクロスストア削除を行う。`erasure_requests.deleted_data_summary` に各ステップの行数が記録される。

### 2.1 Stripe (Step 1, best-effort)

`workspaces.stripe_customer_id` / `stripe_subscription_id` が populated な所有 workspace ごとに:

1. `stripe.Subscription.cancel(...)` — subscription 即時キャンセル
2. `stripe.Customer.delete(...)` — Stripe 側顧客レコード削除

`BILLING_ENABLED=false` の場合は no-op。失敗は warn ログ + `deleted_data_summary` に未完了として残り、Postgres 削除は続行される。orphan な Stripe 顧客は Stripe ダッシュボードから手動削除可能。

### 2.2 Qdrant (Step 2)

`db.qdrant.delete_user_points(user_id)` が `kagura_memories*` 全 collection (per-model variant 含む) で `Filter(must=[FieldCondition(key="user_id", match=user_id)])` による bulk delete を実行。

> Lance backend (Lite): 同エントリポイントが `LanceStore.delete_user_points` に委譲され、`kagura_memories*` 各テーブルへ `user_id = :sub` の SQL delete を発行する(#1336)。確認は Qdrant collection ではなく Lance テーブルの行数で行う。

> **障害時 (v0.125.0, #2282)**: この削除が失敗すると (どちらの backend でも、接続・timeout・API エラーはすべて `QdrantError`) erasure はここで止まる。これが最初のステップなので Postgres は何も消えておらず `users` 行も残っているため (vector の削除は collection ごとなので、失敗した collection より前の collection の point は削除済みのことがある。再実行が残りを削除する)、request は `failed` にならず `cooling_off` に戻り、`scheduled_for` = 15 分後、`deleted_data_summary.retry` に `{attempts, step: "vector_store", error_class, last_attempt_at}` が入る (ID・例外テキストは入らない)。hourly の cron sweep が期限後に再実行するので実際の間隔は最大 1 時間。4 回目 (最初の実行を含む) も失敗すると `failed` + `failure_reason = "vector_store_unavailable after 4 attempts: …"` (ID はそのまま。新しい request を作るのが再試行)。`QdrantError` 以外の例外 (client 生成時の設定エラー等) は従来どおり即 `failed`。待機中の self-service 行はユーザーがアカウント画面から取り消せる (Postgres はまだ何も消えていない。前述の削除済み point の memory は再 embedding されるまで検索に出ない)。v0.128.0 (#2304) からは、このステップを 1 回以上試した request が取り消されたとき、または 4 回目で `failed` になったとき、サービスが本人の live な embedding 済み (`success`) memory と embedding 実行中 (`processing`) の memory をすべて `pending` に戻す (resource indexer の行も含む。embedding パイプラインが行から indexer の point を作り直す。retry 予算を使い切った stale な `processing` 行は除く)。各バッチ (500 行) は他のトランザクションが持つ行ロックを最大 5 秒待ち、超えると再キューを止めて `erasure_embeddings_requeue_failed` を出す (取り消し・失敗の結果は変わらない)。件数は `deleted_data_summary.retry.embeddings_requeued`、時刻は `requeued_at`。コストは memory 1 件につき embedding 1 回 (+ chunk)。embedding sweep が通常のペース (30 秒ごとに 20 件、`created_at` の古い順) で処理するので、件数が多いと他のメンバーの新しい memory の embedding がその分遅れる。v0.129.0 (#2358) からは、このステップが成功した後 Postgres の commit 前に失敗した request (`workspace_transfer_required`、Postgres ステップ内のエラー) と、以前の試行がある request が再実行で別の理由により `failed` になったとき (待機中に始まった課金契約、このステップの設定エラー等) も、`failed` を書いた後に同じ方法で本人の memory を再キューする (アカウントは残り、point は消えている可能性があるため)。このステップが一度も失敗していなければ `retry.attempts` は 0 (`failure_reason` が失敗の理由)。Postgres の commit 後の失敗は再キューしない (行は pseudonym のもので、point は設計どおり削除済み)。v0.125.0 より前にこのステップで失敗した request、SQL で取り消した行、v0.129.0 より前に commit 前の失敗で `failed` になった行は対象外 (§5.4)。admin 強制削除の行は待機中も本人には取り消せない。恒常的な `QdrantError` (不正な filter 等) も約 3 時間で `failed` になる。

> **共有 workspace の検索と erasure (v0.130.0, #2391/#2397)**: 本人著の通常 point は削除し、残存 memory は `embedding_suppressed_at` を持つ終端状態にする。通常の retry、model switch、chunk gap、Sleep はこれらを再 embedding しない。共有 resource point は別の live row が参照する間は保持し、作者が本人と一致する場合だけ pseudonym に置換する。各削除対象は workspace/tombstone の cascade 前に `vector_erasure_jobs` へ UUID scope と request ID・pseudonym だけを保存する。commit 後の削除に失敗しても request は完了でき、hourly sweep は完了済み・失敗済み request の pending job も再試行する。遅れて書き終えた run は作者を照合し、その scope を再開して raw point を除去する。完了済み scope も hourly sweep で定期検証し、書き込み直後に run が crash して照合できなかった場合も除去する。共有 point の writer と cleanup は advisory lock で直列化する。job は raw sub・email・本文・doc_id を保持しない。同じ sub で再登録された新しい UUID の memory は古い job の対象にならない。

### 2.3 Workspace ownership (Step 3)

所有 workspace ごとに:

- **他に admin/owner がいる場合**: ownership を `user_id` 昇順で alphabetical first の admin に auto-transfer。
- **admin が他に居ないが member がいる場合**: `WorkspaceTransferRequiredError` (HTTP 409)。ユーザーは ownership を譲渡してから再実行する必要がある。
- **sole owner の場合**: そのまま step 4 で workspace ごと削除 (cascade で contexts/memories/edges/...)。

譲渡された workspace の connector write key のうち本人名義のものは、step 4 で新しい owner の名義に移る (#2305)。

> **lock の順序 (v0.134.0, #2418)**: erasure は最初から本人の `users` 行を lock しているので、このステップと step 4 は workspace 行を待たない。順序は全経路で 1 つ: `users` 行 (user_id 順) → identity-link の advisory lock → live な workspace 行 (id 順、`users` 行を持つ間は `NOWAIT`) → soft-delete 済みの workspace 行 → contexts → memories → 子の行。本人が同時に `DELETE /workspaces/W` を実行していると、その処理は W を lock してから本人の `users` 行 (`current_workspace_id`) を更新するため、以前は 40P01 (deadlock) で erasure か workspace 削除のどちらかが失敗していた。いまは本人が所有する live な workspace をすべて、このステップの最初 (メンバーを読む前) と step 4 の最初に `NOWAIT` で lock する (譲渡する workspace は譲渡の直前にもう一度 lock するが、保持済みなので待たない)。v0.139.0 (#2455) から、このステップで sole owner と数えた workspace へのメンバー追加は erasure の commit まで待ち、workspace が消えているので失敗する (それまでは step 4 の lock の前に追加されたメンバーが workspace ごと削除された)。memory の作成なども quota 確認で workspace 行を commit まで lock するので、取れなければ savepoint 内で最大 5 回 (待ちは合計 0.75 秒) 取り直し、それでも取れなければ rollback して request を `cooling_off` に戻す (v0.134.2 からは譲渡と step 4 がまとめて rollback される。下記の注と §5.3, §5.4)。workspace の削除は、workspace 行の次に `current_workspace_id` を消す `users` 行を lock してから workspace 内の行 (external key、ファイル) に触れるので、本人が所有しない workspace の削除とも循環しない。このステップで取れない workspace を飛ばして続けることはしない (共有 workspace が step 4 の sole-owner cascade で消えるのを防ぐ)。ステップ内で 40P01 の犠牲になった場合も同じ扱い。

> **譲渡と step 4 は 1 つのトランザクション (v0.134.2)**: このステップは commit しない。本人が所有する workspace は vector の削除 (step 2) の前ではなく、identity-link の lock を取った後に読み直し、譲渡は step 4 の削除と同じ commit で確定する。step 4 が lock の競合や失敗で rollback されると譲渡も残らない (§5.3)。本人の `users` 行は最初から commit まで lock されたままなので、その間に本人を owner にする譲渡 (`POST /workspaces/{id}/transfer-ownership`、admin の強制譲渡、CLI) は commit を待ち、本人の行が消えた後は従来どおりエラーになる。別の erasure が step 3 で本人に譲渡した workspace も読み直しで見えるので、そのまま次の owner に譲渡される (admin がいなければ `workspace_transfer_required`)。課金契約の確認 (#1940) も読み直した一覧に対してもう一度行う (self-service は `billing_contract_active` で `failed`、admin 強制削除はログに含める)。本人が所有する live な workspace 行 (譲渡したものも、step 4 で削除するものも) はこのステップの最初から step 4 の commit まで lock されたままになる (重い本人で数秒)。その workspace での memory 作成などは erasure 1 回につき 1 度だけその分待つ。

### 2.4 Postgres (Step 4)

FK の依存逆順で削除:

| テーブル | 条件 | 備考 |
|---|---|---|
| `oauth_tokens` | `user_id = :uid` | FK cascade なし |
| `oauth_authorization_codes` | `user_id = :uid` | FK cascade なし |
| `oauth_clients` | `owner_id = :uid` | tokens は cascade で残らず |
| `external_api_keys` | `user_id = :uid` | Fernet 暗号化 3rd-party キー |
| `reranker_key_notices` | `user_id = :uid` | #3393: reranker キーの通知への同意の記録 (キー削除後も残る)。`users` / `workspaces` への FK cascade もあるが、件数を残すため明示的に削除。workspace の削除も、その workspace の行をすべて削除する |
| `api_keys` (`connector_id IS NOT NULL`, `revoked_at IS NULL`) | `user_id = :uid` かつ workspace の owner が本人でない | 削除せず `user_id` を workspace の `owner_user_id` に付け替え (#2305)。connector の write key は workspace のもの。付け替えと同時に secret を新しくする (hash と prefix を置き換え、暗号化コピーは消す): connector が新しい key を保存し `config_version` を上げるので worker は次の poll で取り直し、旧 secret (発行した admin に一度表示されたもの) はその時点で無効になる。以後の rotate は owner 名義で発行される。counts キー = `connector_api_keys_reowned`。メンバー削除・admin のユーザー削除・`delete_admin` CLI も同じ helper (`services/connector_key_ownership.py`) で owner に付け替える (#2352) |
| `api_keys` | `user_id = :uid` | connector key 以外 (revoked の connector key を含む) |
| `api_keys` (`bound_context_id`) | 本人と一緒に削除する workspace の context に紐付いた key (他メンバーの key を含む) | 本人の key の後、context より前に削除。counts キー = `bound_api_keys` (`api_keys` とは別)。admin のユーザー削除も同じく削除し、応答の `deleted.bound_api_keys` に数える |
| `share_keys` | `user_id = :uid` | 本人が作った share key (#2930)。`user_id` に FK はない。counts キー = `share_keys`。admin のユーザー削除・`delete_admin` CLI も削除し、メンバー削除はその workspace の context の share key を revoke する。作成したアカウントが存在しない行は migration `f57_2930_share_key_creators` が削除する |
| `graph_memory` | `user_id = :uid` | orphan, FK cascade なし |
| `usage_stats` | `user_id = :uid` | |
| `user_plans` | `user_id = :uid` | PK = user_id |
| `workspace_members` | `user_id = :uid` | |
| `workspace_invitations` | `invited_by = :uid OR email = :email` | |
| `plan_changes.changed_by` | SHA256 pseudonymize | legal retention 維持 |
| `memories` (context なし) | 次行で削除する workspace の `workspace_id` かつ `context_id IS NULL` | #2445: `memories.workspace_id` に FK がなく workspace の cascade では消えないため、workspace の直前に削除 (admin のユーザー削除・`delete_admin` CLI と同じ条件)。lock は memory の lock 段階で他の memory と一緒に取る。本人著の行の point は step 1 と `vector_erasure_jobs`、他人著の行の point は `sweep_orphan_vectors` が消す (context のある行と同じ) |
| `workspaces` | `owner_user_id = :uid` | step 3 後の sole-owner のみ。cascade で contexts/memories/etc. |
| `memories` (残存行) | `user_id` を SHA256 pseudonymize + `details = NULL`。すべての残存行を `embedding_status = 'failed'` + `embedding_error = 'erased_author: …'` + `embedding_retry_count = 3` + `embedding_attempted_at` (#2363 / #2393) | #1336: 共有/移譲 workspace に残る本人著メモリ (共有 context と connector の write target の行) の scrub。private context の行は残らない (下の `contexts` 行)。details の NULL 化で生成列 (location_lat/lon, trigger_from/until) も自動 NULL。tombstone 行は #2263 から scrub せず削除。embedding キューから外した件数は counts キー `memories_embedding_dequeued` (pseudonymize の前に raw sub で実行。#2393 から `success` 行も含むので残存行の数 = `memories_scrubbed` と同じ) |
| `worker_app_identities.created_by` / `updated_by` | SHA256 pseudonymize | #1358: global 行 (workspace cascade なし)。legal retention 維持、operator sub のリンクのみ切断 |
| `config_overrides.updated_by` | SHA256 pseudonymize | #1365: #1358 と同形の global 行。admin sub のリンク切断 |
| `contexts.created_by` (connector の write target) | `created_by = :uid` かつ `workspace_connectors.context_id` が指す context で、workspace の owner が本人でない (private / shared、soft-delete 済みの context や workspace も含む) | #2422: pseudonymize せず `created_by` を workspace の `owner_user_id` に付け替える (connector の write key と同じ owner)。write target は private でも workspace のもので、identity-link の hand-over (#1784) は linked account に渡さない。次行の pseudonymize より前に実行するので、この行は `authorship_columns_pseudonymized` に数えない。context 内の本人著 memory は削除せず、`memories` (残存行) の scrub を受けて残り、owner が読める (共有 context の本人著 memory と同じ)。counts キー = `connector_contexts_reowned`。admin のユーザー削除は successor の選択を求め、`delete_admin` CLI は workspace の owner に渡す (`services/connector_contexts.py`) |
| `contexts` (本人の private context) + その `memories` | `created_by = :uid` かつ `is_private` で、connector の write target でないもの (live / soft-delete 済み、どの workspace でも) | 上の connector の付け替えと identity-link の hand-over (#1784: 同じ人の linked account が書き込んでいて所有できる live な private context はその account に渡り、context 内の本人著 memory は削除) の後、pseudonymize の前に **context ごと hard-delete** する。memory は context の cascade で消える (他のアカウントが書いた行も含む。private context は作成者と linked account しか開けないため、誰も読めなかった行)。保存された会話ターンもここで消える。`resource_id` を持つ context は REST の削除と同じく resource token を先に revoke する (解放された slug を後で使う context が古い token を受け付けないように。その ID を別の live な context が持つ場合は revoke せず、connector の resource では connector 自身の token (connector と同じ transaction で発行されたもの) を残す。counts キー = `private_context_resource_tokens_revoked`)。context に public-bound された key を先に削除し、file は context の削除前に soft-delete する (`delete_user_rows` と同じ順)。続けて、他人が作った private context (connector の write target を除く) にある本人著の行も削除する (共有だった間や linked account 経由で書いた行。作成者は読めなかった行で、pseudonym の本文として残さない。counts キー = `memories_in_others_private_contexts_deleted`)。commit 後に context の point を削除し (best effort、失敗は `private_context_points_failed` に数え `sweep_orphan_vectors` が残りを消す)、file の storage bytes を解放する。以前は sole-owner でない workspace の private context が pseudonym の作成者で本文ごと残っていた。counts キー = `private_contexts_deleted`、`private_context_memories_deleted`、`private_context_bound_api_keys_deleted` |
| authorship 列族 (残存 workspace 行) | SHA256 pseudonymize | #1365: `workspace_connectors` / `resources` / `resource_tokens` / `workspace_addons` / `file_objects` / `secrets` / `secret_versions` / `recipient_pubkeys` の `created_by` + `recipient_pubkeys.attested_by` + `secret_grants.granted_by` + `contexts.created_by` + `external_api_keys.updated_by`。counts キー = `authorship_columns_pseudonymized` (12 列の合計) |
| `secret_access_log.actor_user_id` / `recipient_identity` | SHA256 pseudonymize (e72 trigger carve-out) | #1365: append-only + HMAC hash chain。**pseudonymize した行の per-row entry_hash 再計算は fail する (意図的・検出可能)**。chain リンク (prev_hash→entry_hash) は無傷で他行の検証は通る。GDPR/APPI 消去義務 > 当該行の content 認証、という受容トレードオフ。`verify_audit_chain` は 64-hex pseudonym 形の mismatch を `erasure_pseudonymized` として分類して walk を継続する (それ以外の mismatch は従来どおり tamper alarm)。残余リスク: raw SQL 権限を持つ攻撃者は identity 列改竄を 64-hex に偽装できるが、その攻撃者クラスは trigger も erasure コードも実行できるため chain の脅威モデル外。carve-out 外の全列は完全に tamper-evident のまま |
| `memories` / `memory_revisions` (他人著で本人が `details` を編集した memory) | `details` の top-level key 単位 (#2244 / #2275) | `memories` 行の lock 後、tombstone 削除の次。本人が値を入れた live な key (後の member が dict ごと書き戻して残った key も含む) を本人の書き込み前の値に戻す (無ければ key を削除)。新しい version と `writer='erasure'` の revision 行 (prior = 上書きした値から本人の key を除いたもの + 除いた key の sha256 一覧 `erased_details_keys` + `restored_from` + key digest ごとの復元 version `details_restored_from` (#2393))。v0.129.0 から revision の prior からは本人の key だけを除き、残りの key はそのまま。除いた key は名前ではなく sha256 だけを `erased_details_keys` に追記する (#2389 から memory id で salt した digest。下記) (後の erasure がそれを「削除」ではなく消去済みの値として扱い、2 つの erasure の実行順で結果が変わらないようにするため。session rollback はこの一覧を読まず、版の再構成は件数だけを `partially_unavailable_fields` に出す (#2389))。本人著の memory の prior は従来どおり `details` ごと削除 + `erased` marker。戻す値が live の値と同じでも version と `erasure` 行は書く (#2393: どの key の値が誰のものかを後の erasure が読むため。件数にも含む)。counts キー = `details_restored` / `details_restored_unavailable` (memory 数) / `details_keys_reverted` (key 数) / `details_keys_ambiguous` (保持した key 数、下記) / `details_keys_ambiguous_reverted` (`reprocess_erasures --revert-ambiguous` で削除した key 数、下記。再処理の audit 行のみ、0 のときは省く) / `revision_details_stripped` (行数) |
| `workspace_ownership_force_transfer_requests` (dual-control の force-transfer request) | `target_user_id` / `initiated_by_user_id` / `decided_by_user_id` = `:uid` | #3176: 行は残す。本人の id を SHA256 pseudonymize し、本人の id の隣のアドレス (`initiated_by_email` / `decided_by_email`) をそのアドレスの pseudonym にする (同じ admin session の値なので書かれた時期を問わない。session にアドレスがなく id が入っている場合は本人の pseudonym)。他の admin の id の隣のアドレスは変えない。本人が initiate してまだ `pending` の request は `cancelled` にする (`decided_at` のみ設定、decider なし。pseudonym になった initiator は four-eyes check で本人と照合できないため承認させない。必要なら別の admin が再 initiate)。initiate は target の `users` 行を key-share lock するので、erasure 中の account を target にした request は erasure の commit を待って拒否される。initiate / approve / cancel は操作する admin の `users` 行も (approve は initiator の行も) workspace と request より先に key-share lock する。erasure 中の admin の操作は erasure の commit を待って拒否され (`401` `WS-OWNER-003`、`operator:` principal は対象外)、approve が request 行を持ったまま initiator の erasure (`invited_by` を書き換えた membership を保持) と待ち合うことはない。行を id 順に lock し、`audit_logs` の直前に実行する (approve は workspace の lock の後に request 行を lock して読むため、並行する erasure の前後どちらでも新しい audit 行に生のアドレスが残らない)。counts キー = `force_transfer_requests_pseudonymized`。修正前の erasure が残した値は `reprocess_erasures` が書き換える (`force-transfer requests  <request id>  N row(s)`、pending の request は同様に cancel、再登録された sub の行は残す。sub の再登録は書き込む transaction 内で request 行の lock の後に再確認する。request にだけ残っていた sub は同じ transaction の audit ステップにも渡す)。`rekey_erasure_pseudonyms` も re-key する |
| `audit_logs` (本人の行 / 本人を名指す他人の行) | SHA256 pseudonymize (§2.5)。本人の行は `ip_address` / `user_agent` も NULL (#2345) | #2287: 同一トランザクション内、`users` 削除の直前。counts キー = `audit_logs_pseudonymized` (本人の行)、`audit_mentions_pseudonymized` (他人の行、#2298) |
| `erasure_requests.initiated_by` (本人が admin として他の subject のために出した request) | `initiated_by = :uid` かつ `user_id <> :uid` (status を問わない) | #3214: 本人の pseudonym にする。`audit_logs` の後、自分の request 行と一緒に 1 文で id 順に lock する (このトランザクションで最後に lock する行)。本人自身の request (self-service を含む、#3222 の次の行) と `operator:` principal は対象外。counts キー = `erasure_request_initiators_pseudonymized`。本人が出した届け出が先に commit していればこの手順で書き換わり、erasure を待った届け出は `401 SYSADMIN-005` で拒否される。実行中の他の subject の request はそのまま進み、完了しても pseudonym のまま。hourly sweep は due な request を `SKIP LOCKED` で claim するので、ちょうど書き換え中の request は次の sweep で実行される。修正前の erasure が残した raw id は `reprocess_erasures` が admin の request で書き換える (`erasure request initiators  <admin の request id>  N row(s)`。`--request` に他の subject の request を指定しても書き換わらない。再登録された sub の行は残す) |
| `erasure_requests` (本人の以前の request: `cancelled`、または Postgres ステップの前に `failed`) | `user_id = :uid` かつ (`status = cancelled` または `status = failed` で `deleted_data_summary` に `postgres` がない)。この erasure 自身の request 行は除く | #3222: `pseudonymized_request_values` と同じ規則で書き換える: `user_id` を本人の pseudonym、self-service の `initiated_by` も pseudonym (admin の id は残す)、`ip_address` / `user_agent` を NULL。`deleted_data_summary` に salt の fingerprint (`pseudonym_salt`) を merge する (この行が pseudonymize 済みである印。re-key の対象になる)。status・時刻・`retry` は変えない。`failure_reason` は構造化された部分だけ残す: 課金契約・workspace 譲渡・lock 競合の理由はそのまま、vector store の理由は prefix と試行回数まで、それ以外の自由テキスト (例外文。アカウントの id を含みうる) は `reason removed at the account's erasure` に置き換える (`failure_kind` は `other`)。上の `initiated_by` の行と同じ 1 文の id 順 lock で、`audit_logs` の後。counts キー = `earlier_erasure_requests_pseudonymized`。Postgres ステップの後で失敗した raw の行 (v0.124.0 より前) と完了済みの raw の note 行は `reprocess_erasures` の repair に任せる (ここで書くと pseudonym を二重に hash する)。まだ開いている request (`pending` / `cooling_off` / `in_progress`) は raw のまま残し、sweep が閉じる (cancel・confirm・sweep は raw id で引くため)。erasure と競合した self-service の届け出 (erasure の完了後に INSERT された `pending`) は token の期限 (1 時間 + 5 分) まで raw のままで、それを `cancelled` にする sweep が同じトランザクションで pseudonymize する (`pseudonymize_reclaimed_requests`。ユーザー行がなく、その subject の erasure が Postgres で走った場合のみ。ログ `erasure_sweep_pending_reclaimed` の `pseudonymized`)。erasure が失敗して rollback すれば何も変わらない。修正前の erasure が残した raw id は `reprocess_erasures` が書き換える (`earlier erasure requests  <完了した request の id>  N row(s)`。`--request` には cancelled の request ではなく完了した request の id か `--all` を指定する。再登録された sub の行は残す) |
| `users` | `user_id = :uid` | 最後 |
| `users.admitted_by_user_id` (他人の行) | `admitted_by_user_id = :uid` | #2803: 本人が招待した account の招待者 link。erasure 自身が `workspaces` ステップの最初に NULL にする (招待された側の行は待たずに NOWAIT で取る。§5.3)。FK `ON DELETE SET NULL` は取りこぼしへの備えとして残る (counts には数えない)。`admitted_via` / `admitted_invite_issuer` / `admitted_beta_invite_id` は保持。admin のユーザー削除・`delete_admin` CLI も同じ |
| `signup_allowlist.added_by_user_id` (本人が追加した行) | `added_by_user_id = :uid` | #2814: 本人が allowlist に追加した行 (admin の手動追加、本人の招待リンクの redeem) の追加者。FK がないので `users` 削除の前に NULL にする。行そのものは残す (名指す相手を引き続き許可する)。他人が追加した行は変えない。counts キー = `signup_allowlist_inviters_cleared`。admin のユーザー削除・`delete_admin` CLI も同じ helper (`clear_allowlist_inviter`、`delete_user_rows` から) で NULL にする |
| `oauth_registration_clients.created_by` / `updated_by` (本人が書いた行) | `created_by = :uid` または `updated_by = :uid` | #3298: 動的クライアント登録の許可エントリを作成・変更した admin。FK がないので `users` 削除の前に、本人を指す列だけ NULL にする。行そのものは残す (クライアントの登録を引き続き許可する)。counts キー = `oauth_registration_clients_cleared`。admin のユーザー削除・`delete_admin` CLI も同じ helper (`clear_registration_client_actor`、`delete_user_rows` から) で NULL にする |

ここまでが 1 つの Postgres トランザクション。どこかで失敗すると全体が rollback され (user 行は残る)、request は marker なしの `failed` (id はそのまま) になり、新しい request で再実行できる。

`details_keys_ambiguous` (v0.129.0, #2275): v0.129.0 より前の erasure は本人が書いた状態を prior から `details` ごと削除していたため、その上の別 member の編集に見える key が本人の値の書き戻しか別 member 自身の値か判別できない。そうした key は戻さずに保持して数だけ数える (別 member の書き込みを推測で消さない)。`reprocess_erasures` の plan / apply は `details keys ambiguous  <request id>  N key(s) kept (stripped history, see runbook)` を表示する (key 名・値・pseudonym は表示しない)。この行は書き込み対象ではないので apply しても何も変わらない。v0.129.0 へ上げたら plan (`--all`、`--apply` なし) を一度走らせて件数を確認し、0 でなければ扱いを決める (follow-up)。

#2389: 件数が 0 でなく、本人の値である可能性を優先して消すと決めた場合は `--revert-ambiguous` を付ける (既定は従来どおり保持)。戻す値は削除済みの状態にあって分からないので、そうした key は「戻す値が以前の erasure で消えている」key と同じく live の `details` から削除する。通常の復元と同じ書き込み (新しい version、`writer='erasure'` の revision 行。その prior からは key を除き、digest を `erased_details_keys` / `details_restored_from` に入れる)。memory 数は `details_restored_unavailable` に、key 数は `details_keys_ambiguous_reverted` に数え (`details_keys_reverted` には含めない)、`details_keys_ambiguous` (保持数) は 0 になる。plan は `would remove ambiguous details keys  <request id>  N key(s)`、apply は `removed ambiguous details keys  <request id>  N key(s)` を表示する (key 名・値は出さない)。もう一度実行しても何もしない。key は live の値から消え、その値を持ち越していたそれより前の revision の prior からも本人の key と同じく除く (digest を `erased_details_keys` に追記し、再処理の `details_stripped` に数える)。版の再構成はその key を表示せず、`partially_unavailable_fields` に数える。live の erasure はこのフラグを使わない。

#2393: 新しい消去 revision は `details_restored_from` に key digest → 復元起点 version を保存する。key ごとの起点を後の erasure と再処理で使うため、別々の version へ戻った key を単一の `restored_from` にまとめて判定しない。key 名・値・生の sub は追加しない。旧 revision に map がない場合は従来の scalar を読む。旧コードは map の意味を理解しないため、アップグレード中は erasure の実行と `reprocess_erasures` を休止し、旧 API / scheduler / CLI worker をすべて停止・更新してから再開する。新形式を書いた後に旧版の erasure / 再処理を実行しない。

#2389: `erased_details_keys` と `details_restored_from` の key digest は `sha256(memory id + NUL + key)` (memory ごとに salt。同じ key 名でも memory が違えば別の値になり、短い key 名の辞書で全 memory の一覧を一度に逆引きできない)。それ以前に書かれた行は salt なしの `sha256(key)` のまま残る (migration・再 hash はしない)。新しいコードは両方の綴りで照合し、書くのは salt 付きだけなので、1 つの一覧に両方が混ざることがある。旧コードは salt 付きの digest を照合できない (消去済みの key を削除と読み、実行順で結果が変わり得る) ので、#2393 と同じくアップグレード中は erasure と `reprocess_erasures` を休止し、新形式を書いた後に旧版へ戻さない。

#2305 より前の erasure (メンバー削除・admin のユーザー削除は #2352 より前) で write key を削除された connector (worker の key が認証されず書けない) は、workspace の owner か admin が `POST /api/v1/workspace-connectors/{connector_id}/rotate-kmc-key` を一度呼べば復旧する: connector に有効な key が 1 本も紐付いていなければ、workspace の owner 名義で新しい key を発行する (worker は次の poll で取り直す)。有効な key が別にある場合は従来どおり `422` で、connector を削除して再登録する。key の名義人が workspace のメンバーでなくなっている connector も、同じ rotate で新しい key が owner 名義になる。lock 待ちが 5 秒を超えると `503` `CONNECTOR-003` (再試行する)。

agent に紐付いた key (`api_keys.agent_id IS NOT NULL`) は connector key と違い owner に移さず、本人の他の key と一緒に削除する (#2373 / #2349。agent key は member/viewer のサービス用 member にだけ発行されるので、owner に移すと agent が owner の権限で動く。削除は権限を広げない、が設計の不変条件)。本人が所有しない workspace では、その削除で有効な key が 1 本もなくなる active な agent を `suspended` にし、本人が登録した agent の `agents.owner_user_id` を workspace の owner にする。counts キー = `agent_api_keys_deleted` / `agents_suspended` / `agents_reowned`、owner には workspace ごとに `departed_member_credentials` の audit 行が 1 行残り (本人の ID は `AUDIT_HMAC_KEY` の HMAC のみ)、メンバー削除・admin のユーザー削除・`delete_admin` CLI も同じ。agent の再開手順は [agent-credential-runbook.md](agent-credential-runbook.md) §4.1。

### 2.5 Audit logs (Step 4 の一部)

`audit_logs` 行は **保持** (legal retention)、ただし本人が actor の行 (`user_id = :uid`) の `user_id` を SHA256 で pseudonymize、`user_email` は本人の email と一致する場合のみ pseudonymize (他人が actor の行に残る actor の email は保持)、`resource` 内の本人の email / sub も置換する (pseudonym で列長 255 を超える値は 255 文字に切り詰め、erasure が失敗しないようにする)。本人の行の `ip_address` / `user_agent` は NULL にする (v0.128.0, #2345。request 行と同じ扱い)。salt は per-deployment 定数 (`_AUDIT_PSEUDO_SALT`) で同一ユーザー由来行の cross-row 相関は維持、original sub/email は不可逆。

他人が actor の行で本人を名指す値 (v0.128.0, #2298) は **完全一致の場合のみ** 同じ pseudonym に置き換える (部分一致の置換はしない): `resource` が `user:<本人の email>` / `user:<本人の sub>` の行 (admin が本人を操作した行) は `resource` だけを `user:<pseudonym>` に、`user_email` が本人の email の行 (本人が admin として他人を操作した行。`user_id` は操作された側) は `user_email` を pseudonym にし、actor である本人の `ip_address` / `user_agent` を NULL にする (#2345)。admin が本人を操作した行の admin の `user_id` / `user_email`・`ip_address` / `user_agent`、どちらの行の `user_id`・`action`・hash はそのまま (説明責任の証跡)。本人の行と他人の行は 1 回の id 順ロックでまとめて取ってから更新する (互いを操作し合った 2 人の erasure が同時に走っても deadlock しない)。v0.130.0 (#2348) から `user_metadata` の `target_user_id` / `new_owner_id` / `previous_owner_id` / `assigned_by` / `promoted_by` / `demoted_by` も、本人の raw sub と完全一致するトップレベルの JSON 文字列だけを本人の pseudonym にする。ほかのキー・別メンバーの値・配列・数値・NULL・ネストした値はそのまま。`user_email` が raw sub または `<sub>@api` と完全一致する旧 fallback も本人の pseudonym にし、その actor の IP / user agent を NULL にする。ただし、その fallback 値を別の現行ユーザーが `users.email` として所有していれば email / IP / user agent は保持する (metadata / resource の完全一致による補修は続ける)。metadata が一致する行も同じ id 順ロックの集合に加え、ロック後に最新の JSON を読んで一致するキーだけを更新する。本人の行・email / resource と重なる行は変更 ID で除外し、plan と apply の件数は二重計上しない。v0.128.0 から `audit_logs.user_id` に index (`ix_audit_logs_user_id`, f17) がある。

v0.125.0 (#2287) から Step 4 の Postgres トランザクション内で実行される (`backend/src/services/erasure_details.py` の `pseudonymize_audit_logs`)。v0.124.x 以前は Postgres の commit 後の別ステップで、そこで失敗すると (`failure_reason` = `after_postgres_commit: audit_logs: <class>`、v0.124.0 より前は marker なしの例外文) 本人の audit 行が sub と email を残したままになる。`reprocess_erasures` がそれを pseudonymize する: `users` 行のない `audit_logs.user_id` のうち pseudonym が request のものと一致する値が本人の sub、email は同じ account の request の `user_email_hash` (salt なし sha256) のいずれかと一致する `user_email` 値。email が見つからなければ `user_email` は残し sub だけ置換する。同じ sub が再登録されて `users` 行がある場合は一致させず、行は保持して (`user_id` はそのまま) `rows kept` と表示する。ただし v0.128.0 からは、その行の `user_email` / `resource` に消去済みの旧 email (現在どの `users` 行も使っていないもの) が完全一致で残っていれば、下記の mention 処理でその値が pseudonym になり、その行の `ip_address` / `user_agent` も NULL になる ([deployment.md](../deployment.md) の "Erasures run before v0.124.0")。`rows kept` 行はその sub が `users` にある限り毎回の実行で繰り返し表示される (想定どおり。対処不要)。`--request <id>` でも同じ account の他の request の email まで復元する。 v0.128.0 から (#2302) v0.125.0 より前の note 行 (raw sub を保存) も、導出した pseudonym で同じ処理を行い、行自体も pseudonymize する (§5.4)。

v0.128.0 からは `reprocess_erasures` が過去の erasure にも上記を適用する (pseudonym ごとに 1 実行 1 回、request のトランザクション内): 本人を名指す他人の行 (#2298) は、request の `user_email_hash` と一致する email をテーブルの `user_email` 値と `user:` resource から探して完全一致で書き換え (表示は `pseudonymized audit mentions  <id>  N row(s)`)、v0.134.0 (#2359) からは、アドレスを本人が保持していた期間に書かれた行だけを書き換える (live の erasure も同じ。migration なし): 本人の `oauth_user_email_synced` 行 (旧/新アドレスの `AUDIT_HMAC_KEY` HMAC。erasure 後も残る) から各アドレスの保持期間を組み立て (開始は live なら `users.created_at`、再実行なら本人の最初の audit 行、終了は erasure の時刻)、旧アドレスの平文はテーブルの値を HMAC して復元する。他の account がそのアドレスを持っていたと分かっている期間 (その account の sync 行、今そのアドレスを持つ `users` 行の作成以降、同じ hash を持つ別の erasure request の終了まで) の行は書き換えない (境界の同時刻は他の account 側)。保持期間内でも他の account と重なる行は raw のまま `audit mentions  <id>  N row(s) kept: another account held, or may have held, the address at the time` (再実行では、その tenure の最初の audit 行より前に最初のアドレスを名指す行もここに数える)、開始・終了・平文が分からない保持期間は `audit addresses  <id>  N address holding(s) not recovered …` と件数だけ表示する (どちらも想定どおりの fail closed。HMAC がどの値とも一致しない旧アドレス = 既に pseudonym 化済み、または鍵が sync 後に変わった場合を含むため、apply 後の 2 回目の実行では件数が増えることがある)。v0.134.0 より前の実行が期間なしで書き換えた行は区別できず、そのまま残る。v0.134.0 へ上げたら `reprocess_erasures --all` (plan → `--all --apply --yes`) を一度走らせること。pseudonym を持つ本人の行の `ip_address` / `user_agent` を NULL にし、`account_erasure` 行の `initiated_by` が本人の sub なら pseudonym にする (#2345、`cleared audit request metadata  <id>  N row(s)`、N は変更した行数)。アドレスの探索は実行ごとに `audit_logs` の `user_email` 値と `user:` resource を 1 回 stream する (plan も同じ)。email・sub・IP・user agent・hash は表示しない。

v0.130.0 (#2348) への更新後は `reprocess_erasures --all` (plan) → `--all --apply --yes` で既存の audit metadata / fallback も修復する。既に `audit_logs.user_id` が pseudonym の行でも、上記の既知キーの JSON 文字列、`user_email` の raw sub / `<sub>@api`、`user:<sub>` resource に残る候補を現在の salt で照合し、request の pseudonym と一致した場合だけ本人の sub として扱う。任意の本文から sub を推測せず、既知の erasure の pseudonym は再ハッシュしない (64 hex の形だけでは判定しない。IdP の raw sub 自体が同じ形の場合がある)。該当 sub が `users` に再登録済みなら本人の行と sub を名指す値を保持し、更新文内でも再確認する。計画には request ID と件数だけを出し、sub / metadata の値は出さない。2 回目の apply は変更 0 件になる (再登録により保持した行はそのまま)。既存の email の探索に加え、metadata は JSON 全体を 500 行ずつ stream して Python で比較する (一致する行の ID だけを保持)。PostgreSQL の JSONB cast や JSON のキー抽出は使わない。旧 JSON に有効な `\\u0000` があっても消去を妨げず、無関係な値を保持するためである。既知キーに NUL または単独 surrogate がある候補は、UTF-8 の auth sub になれないので hash 前に除外する。metadata の全件走査と一致行の個別 UPDATE が増えるため、件数が多い環境では実行時間を確認する。

**v0.125.0 へ上げたら、次の erasure を実行する前に `reprocess_erasures --all` (plan → `--all --apply --yes`) を一度走らせること。** 再登録された sub を v0.125.0 で erasure すると、その時点の email だけで pseudonymize されるため、前回の erasure が v0.124.x 以前に残した audit 行の旧 email は raw のまま pseudonym 側に移り、以後 `reprocess_erasures` から到達できなくなる。

**v0.128.0 へ上げたら (f17 の index 作成後)、`reprocess_erasures --all` (plan → `--all --apply --yes`) をもう一度走らせること。** 過去の erasure が他人の行に残した本人の email / sub と、本人の行・`account_erasure` 行の IP / user agent がこれで消える。変更のない request は何も表示しない。

`ENVIRONMENT=production` では `AUDIT_PSEUDO_SALT` が公開 default (`kagura-erasure-v1`) や `change-me-audit-pseudo-salt` のままだと起動しない (#2225)。default から外すのは必須だが、すでに private な値は変えないこと: pseudonym は書き込み時に一度だけ計算され再計算されないため lookup は壊れないが、変更前と変更後に pseudonymize された同一人物の行は相関しなくなる (salt の存在理由そのもの)。短い private salt も受け入れる (長さチェックなし)。salt を変更した後は `reprocess_erasures` も変更前の erasure の残留 audit 行を pseudonym で見つけられない (一致しないので行はそのまま残る)。salt を変更したら、変更前の salt で保存された pseudonym を §2.5.1 の手順で re-key する。

### 2.5.1 `AUDIT_PSEUDO_SALT` のローテーションと re-key (v0.141.0, #2598)

salt を変えても、変更前に保存された pseudonym (`sha256(旧 salt + sub)`、audit trail 上の email の `sha256(旧 salt + email)`) はそのまま残る。旧 salt を知る者 (公開 default のままだった場合は誰でも) は候補の sub / email を hash して、変更前に消去されたアカウントの行を特定できる。`rekey_erasure_pseudonyms` は保存済みの pseudonym `p` をすべて `sha256(現在の salt + p)` に置き換える。旧 salt は不要で、新しい値は現在の salt なしには導出できない。

v0.141.0 から、request 行を pseudonymize するすべての書き手 (erasure の finalize・Postgres commit 後の失敗 handler・sweep の close、`reprocess_erasures` の repair) が `deleted_data_summary.pseudonym_salt` に salt の fingerprint (`sha256(salt + "erasure-pseudonym-salt")` の先頭 16 桁。salt も ID も表さない) を書く。現在の salt の fingerprint を持つ行は re-key しない。別の fingerprint の行と、fingerprint のない行 (v0.141.0 より前に書かれた行) を re-key して fingerprint を書くので、2 回目の apply は何も変えず、hash を hash し直すことはない。

手順 (この順で):

1. v0.141.0 へ上げる。
2. `reprocess_erasures --all` (plan) で `would repair` / `would pseudonymize note row` / `would pseudonymize erasure request initiators` (#3214) / `would pseudonymize earlier erasure requests` (#3222) が出れば、salt を変える前に `--all --apply --yes` で直す (account id を保存した行は re-key できない。下記)。`rekey_erasure_pseudonyms` の plan に `requests  N  in progress after their Postgres step ...` (Postgres ステップの後で `in_progress` のまま止まった request) か `vector erasure scopes  N  not drained ...` (`vector_erasure_jobs.completed_at IS NULL`) が出れば、salt を変える前に sweep (または `cleanup_erased_vectors --apply`) に終わらせる。
3. salt をまだ変えていない場合: `rekey_erasure_pseudonyms --stamp-current` (plan) → `--stamp-current --apply`。fingerprint のない行に現在の salt の fingerprint を書くだけで、他は何も変えない。
4. erasure を止める (scheduler の sweep、admin 強制削除、`reprocess_erasures`、`cleanup_erased_vectors` を走らせない。どれも自分の process の salt で pseudonym を導出する)。`AUDIT_PSEUDO_SALT` を新しい値 (`openssl rand -hex 32`) にし、API・scheduler・CLI を実行するすべての process を再起動する。
5. `rekey_erasure_pseudonyms` (plan) → `--apply --yes`。
6. もう一度 plan を実行し、`would re-key 0 request(s), 0 row(s)` で `payload patch pending` の行がないことを確認してから erasure を再開する。

すでに salt を変えてしまった場合 (#2598 の想定) は 3 を飛ばして 4 の停止から実行する。plan の `no salt fingerprint: N` が v0.141.0 より前の行の数で、`requests  N  carry no salt fingerprint ...` の行が出る。salt を変えていない行を re-key しても漏れるものはないが、account id から pseudonym を導出する照合 (下記) が効かなくなるので、変えていなければ 3 を使う。

```bash
python -m src.cli.rekey_erasure_pseudonyms                      # plan (既定、読むだけ)
python -m src.cli.rekey_erasure_pseudonyms --apply --yes        # re-key
python -m src.cli.rekey_erasure_pseudonyms --stamp-current      # stamp の plan
python -m src.cli.rekey_erasure_pseudonyms --stamp-current --apply
```

plan の出力例 (件数だけ。pseudonym・ID・email・fingerprint は表示しない):

```
erasure requests that store a pseudonym: <N>
  under the current salt: 0
  under another salt: 0
  no salt fingerprint: <N>
requests  <N>  carry no salt fingerprint (written before v0.141.0): ...
column                                            rows
contexts.created_by                               <n>
memories.user_id                                  <n>
memory_revisions.actor_user_id                    <n>
vector_erasure_jobs.subject_pseudonym             <n>
audit_logs.user_id                                <n>
audit_logs.user_email                             <n>
audit_logs.resource                               <n>
audit_logs.user_metadata                          <n>
erasure_requests.user_id                          <n>
erasure_requests.initiated_by                     <n>
vector payloads: <n> memory(ies) whose points are patched after the commit
known limit: an email pseudonym that only other actors' rows carry is not found and stays under its salt (it cannot be counted)
would re-key <N> request(s), <n> row(s)
dry run — pass --apply to write
```

apply は 1 つの Postgres トランザクション: re-key する request の pseudonym (`user_id`) を、erasure が pseudonym を書くすべての列 (`erasure_requests.user_id` / `initiated_by`、`memories.user_id`、`memory_revisions.actor_user_id`、`vector_erasure_jobs.subject_pseudonym`、`secret_access_log`、`memory_access_events`、`memory_session_rollbacks`、生き残った行の作成者列、`audit_logs` の `user_id` / raw-sub fallback の `user_email` / `user:<p>` resource / `account_erasure` 行の `user_pseudonym:<先頭 16 桁>` / `user_metadata` の本人 ID キー) で値の完全一致により書き換え、本人の audit 行 (`user_id` が本人の pseudonym) にある 64 桁 hex の `user_email` と `user:<64 hex>` の値を本人の email pseudonym として、`user_email` と `user:` resource の完全一致で書き換える。本人の行のそれ以外の `resource` は値の出現箇所を書き換える (erasure が出現箇所を置換したため)。全 request で 1 つの対応表を使うので、2 人が共有する値も 1 回だけ re-key される。行は erasure と同じ順 (context → memory → revision → … → audit → request) に id 順でロックし、re-key は同時に 1 つだけ (transaction advisory lock)。

commit 後に、re-key した本人の memory の vector payload (`user_id`、summary と chunk の point、Qdrant / LanceDB のどちらでも) を新しい値にする (旧い値との compare-and-set)。失敗は memory ID と例外クラスで `erasure_rekey_payload_failed` に出て件数に数え、request は summary に `pseudonym_rekey_payloads` を残す。次の apply がその memory の point をもう一度 patch する (author を現在の salt で hash すると memory の author になる point が旧い値を持つ point なので、旧い salt も旧い値も要らない)。plan は vector store を呼ばない。payload の patch が pending のまま salt をもう一度変えないこと。

制限 (件数だけを表示、値は出さない):

- account id を保存した request 行 (v0.124.0 より前に Postgres ステップの後で失敗した行、v0.125.0 より前の note 行、v0.58.1 より前に完了した行) は re-key できない: 旧 salt なしにその pseudonym を導出できない (`requests  N  store the account id ...`)。salt を変える前に手順 2 で直す。
- 消去済みの本人の `cancelled` / Postgres ステップ前に `failed` の request で、修正 (#3222) 前の erasure が account id のまま残した行も re-key できない。こちらは件数にも出ない (erasure ではなく admin の通常の削除で消えたアカウントの行と見分けがつかない)。salt を変える前に手順 2 の `reprocess_erasures --all --apply --yes` で pseudonymize する。pseudonymize 済みの行は fingerprint を持つので、本人の request と一緒に re-key され、`--stamp-current` の対象にはならない。
- salt を変えた時点で Postgres ステップの後の `in_progress` だった request は、後で sweep が閉じると新しい salt の pseudonym を保存し、本人の行は旧い salt のまま残る (re-key できない)。drain されていない `vector_erasure_jobs` は、salt を変えた後は account id を持つ point と一致しなくなる。どちらも plan が件数を出す (手順 2)。
- 他人の行にだけ残る email pseudonym (本人の行のどれもその address を名指さず、`account_erasure` 行の address でもないもの) と、本人の行でも `user_email` や `user:<値>` ではなく他の `resource` の中にだけ残る email pseudonym は見つからず、旧 salt のまま残る (resource の中の 64 桁 hex は無関係な hash と区別できない)。件数は数えられない (plan の `known limit` 行)。
- 本人の memory 行が (cascade や tombstone の削除で) 消えた後も別の live な memory が共有している point は、本人の memory から point を列挙する payload の patch では見つからない。erasure がその point の `vector_erasure_jobs` scope を記録していれば、hourly sweep の完了済み scope の検証が旧い値を re-key 後の値に置き換える (旧い値を現在の salt で hash すると scope の値になるため)。
- 現在の salt の request が記録した email pseudonym とその request の pseudonym は、re-key する request の行にあっても書き換えない (`kept  N value(s) of a request already under the current salt`)。live なアカウントの ID と同じ値も書き換えない (`kept  N value(s) a live account uses as its id`)。
- erasure が列長 (255) で切り詰めた `resource` の末尾に残る pseudonym の一部は、直前に hex の文字が続いていても、8 桁以上で 1 つの値の 1 つの位置にだけ一致すれば書き換え、それ以外は残る。
- re-key の後、account id から現在の salt で導出した pseudonym は保存値と一致しない (salt を変えただけの場合と同じ、設計どおり): 古い session の書き込みを止める write guard、消去前の snapshot からの context restore、vector erasure の drain の raw author 判定は、re-key した本人の account id をもう認識しない。逆に旧い salt のまま残った値は、それらの経路と `reprocess_erasures` から本人の raw 値として認識される (現在の salt で hash すると保存値になるため)。

### 2.6 Redis (Step 5, best-effort)

- `session:*` (`SessionManager.delete_user_sessions`)
- `co_act:{user_id}:*` (`clear_co_activations`)
- `rate_limit:user:{user_id}:*` + `quota:user:{user_id}:*` (`clear_user_rate_limits`)

`quota:ws:{workspace_id}:*` は user-identifying でないため触らない。embedding cache は xxHash key で user-addressable でないため TTL 自然失効。

### 2.7 Audit row + finalize (Steps 6-8)

- 新規 `audit_logs` 行を `action="account_erasure"` で書き込み (`deleted_data_summary` 全文付き)。`ip_address` / `user_agent` は持たない (admin 強制削除でも。request 行と同じ、v0.128.0, #2345)。`user_metadata.initiated_by` は request 行と同じ規則で、本人の sub と一致するときだけ pseudonym (`is_self_service` では判定しない)。admin の ID はその admin 自身の erasure まではそのまま (その erasure が request 行と `account_erasure` 行の両方を admin の pseudonym にする、#3206 / #3214)
- `erasure_requests.status='complete'`、`completed_at`、`deleted_data_summary` を確定
- 完了通知メール (stub 経由 → 手動送信)

### 2.8 `bm25_idf_drift_log` の取り扱い

`bm25_idf_drift_log.context_id` は `contexts.id ON DELETE CASCADE` のため、Step 4 の workspace 削除で context が消える際に **自動で cascade 削除される**。明示的な追加処理は不要。

#379 で本テーブルは "pseudonymous personal data under GDPR Art.4(5)" と分類されているが、context cascade が削除責務を満たすため erasure scope に含まれている (削除のスコープからの除外ではない)。

---

## 3. バックアップ retention

- **最大バックアップ齢**: deployment のバックアップ設定 (バックアップの保持期間) で決まる。この repo は値を持たない。Privacy Policy に書く値は、その deployment の設定と一致させる
- **保存した会話ターン (`store_turns`, #3091 / #3104)**: ターンは通常の `memories` 行 (`source = 'conversation_turn'`) なので、ほかの memory と同じくバックアップに含まれ、erasure や保持期間による削除の後も、バックアップの保持期間が過ぎるまでバックアップの中に残る。本人の会話 (アシスタントの返答を含む全文) がそのまま入っている点に注意する。復元した場合は下の re-apply に加え、保持期間を過ぎたターン (印・ピン留め・ガードレール・時間メモリ・宣言リンクや supersedes リンクのないもの) は次の日次 `turn_retention_sweep` で再び削除される
- **`erasure_requests` のバックアップ含有**: 必須。`erasure_requests` 行 (pseudonymized) は backup から除外しない
- **復元時 re-apply hook**: バックアップから DB を復元した場合、`erasure_requests.status='complete'` 行を起点に対応データ (Postgres 行 / Qdrant point / Redis key) を再削除する手順を運用に組み込む。具体的なスクリプトは v0.14.x で別 issue として実装予定 (現状: 復元 SOP の手動チェックリストに項目追加)

`erasure_requests` 自体の retention は **5 年** (GDPR Art.5(1)(b) / Art.30 説明責任証拠)。migration コメントと本 runbook で明記。DB 側の自動 purge job は **設定しない** — 5 年経過後の削除は legal review 後に手動で行う。

---

## 4. 第三者プロセッサ通知 (GDPR Art.19)

erasure の対象データを受け取り得る第三者と、erasure 時の対応。どの第三者に届くかは deployment の設定で決まるので、各行に使う条件 (設定と既定値) を書く。設定を既定のままにした deployment で第三者に届くのは OpenAI の embedding だけ (workspace が BYOK キーで Memory Analysis や rerank を使う場合を除く)。**手動 = support@ から運用チケットで連絡 / なし = 個別に削除を依頼できる識別子を送っていないので連絡しない (入力はプロバイダの保持期間で消える)**。`_execute()` が自動で削除を伝える第三者はない。

| プロセッサ | 使う条件 (設定) | 届く個人データ | erasure 時の対応 |
|---|---|---|---|
| OpenAI (embedding) | **既定** (`EMBEDDING_PROVIDER=openai`, `EMBEDDING_MODEL=text-embedding-3-small`)。context の embedding model が OpenAI のモデル (`text-embedding-3-small` / `text-embedding-3-large`) のとき。キーは workspace の BYOK キーか `OPENAI_API_KEY` | memory の summary、recall のクエリ、resource の取り込み本文。content chunk を有効にした context (`content_chunks_enabled`、新しい context の既定は `DEFAULT_CONTENT_CHUNKS_ENABLED=false`) では長い memory の本文も。リクエストに user ID は付けない | なし |
| OpenAI / Anthropic / Google (Gemini) (LLM) | 既定では呼ばない。Memory Analysis: workspace の OpenAI BYOK キー、または `MANAGED_LLM_PROVIDER` (既定は空 = 使わない。`openai` / `anthropic` / `gemini` / `self_hosted`)。judge: `SLEEP_LLM_PROVIDER` (未設定なら `MANAGED_LLM_PROVIDER`、それもなければ `openai`。DB の neural config があればそれが優先) を、`SLEEP_ENABLED=true` (既定 `false`)、`SUPERSEDE_VERIFY_MODE=llm` (既定 `off`)、`USER_FACT_MARK_MODE=llm` (既定 `off`。`user_facts_lane` が on の context だけ、かつ `user_fact_mark` が `off` でない context) が使う | Memory Analysis と Sleep は memory の summary、supersede の判定は 2 件の memory の summary と本文の先頭、user-fact mark は memory の summary (500 文字) と本文の先頭 (600 文字)。user ID は付けない | なし |
| Voyage AI / Cohere (rerank) | 既定では呼ばない。workspace が Voyage / Cohere の BYOK キーを登録し、context が rerank するとき (`use_rerank`。新しい context の既定は `DEFAULT_USE_RERANK=false`、`DEFAULT_RERANKER_PROVIDER=voyage`)。platform のキーはない。`ENABLE_RERANKING=false` か `RESOLVE_STORED_BYOK_KEYS=false` で呼ばなくなる | recall のクエリと候補 memory の summary・context summary (content chunk の context では一致した chunk の本文も。resource から index された document は index された本文 (title・question・sku の行を先頭に) と、その後にユーザーが書いた・編集した context summary だけで、合わせて最大 1,500 文字)。user ID は付けない | なし |
| `SELF_HOSTED_BASE_URL` / `RERANK_BASE_URL` の先 (`self_hosted` の embedding・LLM・rerank) | context の embedding model が self_hosted のモデル (`qwen3-embedding:*` 等) のとき、または LLM / reranker に `self_hosted` を選んだとき | 上の 3 行と同じ | 自前のサーバーなら第三者ではない。外部の OpenAI 互換サービスを指す場合は、その事業者を本表に追加して保持期間を確認する |
| Resend (メール) | `EMAIL_PROVIDER=resend` (既定は `logging` = 第三者に送らない)。`RESEND_API_KEY` / `RESEND_FROM_EMAIL` / `RESEND_DPA_ACCEPTED_AT` が必要 | 宛先アドレス、件名と本文 (表示名、workspace 名、security 通知の IP と user agent、単回リンク)。memory の本文は送らない。erasure 自体も確認・受領・cooling-off 開始・完了のメールを本人のアドレスに送る | なし: メールの本文とログは Resend のプランの保持期間だけ Resend に残る (erasure の完了メールを含む)。それより早く消す必要があるときは Resend に手動で依頼する |
| 外部 billing service (Stripe 等の決済) | `BILLING_SERVICE_TOKEN` (`/internal/*`)、`BILLING_HANDOFF_SIGNING_KEY` + `BILLING_HANDOFF_KEY_ID` (handoff)。既定は空 = 使わない | memory-cloud が渡すのは owner の `users.user_id` と workspace ID (handoff token、`GET /internal/workspaces/{id}/owner`) だけ。customer / subscription / 支払いの情報は billing service と決済代行が持つ。memory-cloud は Stripe を呼ばず、Stripe の ID も持たない (#1096。§2.1 の Stripe ステップは廃止済み) | 手動: 本人の customer / subscription の記録の削除を billing service に依頼する。self-service の erasure は所有 workspace に契約が残っていると止まる (受付時は 409 `BILLING-005`、cooling-off 中に始まった契約は `failed` + `billing_contract_active`) ので、先に解約されている。admin 強制削除が契約を上書きした場合は `erasure_admin_override_billing_contract` (workspace_ids) が出るので、その workspace の解約も依頼する。削除した workspace の `/internal/workspaces/{id}/plan` は 404 を返す |

BYOK キーでの呼び出しは、キーを登録した workspace とプロバイダの契約で処理される (保持期間もその契約による)。「なし」の行も、プロバイダの DPA と保持期間は採用時に確認しておく (設定は [deployment.md](../deployment.md) の "LLM Credentials (BYOK vs platform-managed)"、"Reranking — Issue #1572")。

本表に載せないもの: Postgres / vector store / Redis / S3 互換ストレージ (ファイル) は erasure が直接削除する (§2、"Stored file objects")。コードにエラー収集・APM (Sentry / Datadog 等) の連携はない。`EMAIL_PROVIDER=logging` のメールログ (`erasure_email_*` は `to_email` を含む、§7) を外部のログ集約に送る場合は、その保持期間も確認する。

手動の連絡は §1 の期限 (受領から 1 ヶ月) 内に行う。第三者に送る経路 (provider・設定) を追加したら本表を更新し、その第三者に削除 API があれば自動通知を `_execute()` に組み込む。

---

## 5. Admin 強制削除手順

### 5.1 エンドポイント

`POST /api/v1/admin/users/{user_id}/erase` (system_admin only)

```json
{
  "reason_code": "user_request_via_support",
  "reason_detail": "support@ 経由のメール削除要求 (チケット ZD-1234)"
}
```

### 5.2 reason_code 一覧

| コード | 用途 |
|---|---|
| `user_request_via_support` | support@ 等経由のユーザーからの要求 |
| `legal_order` | 裁判所命令 / 当局からの指示 |
| `inactivity_policy` | 利用停止規約による強制削除 |
| `abuse_violation` | ToS 違反 / abuse 対応 |
| `other` | 上記に該当しない (`reason_detail` に詳細必須) |

### 5.3 戻り値

```json
{
  "request_id": "...",
  "status": "complete",
  "deleted_data_summary": {
    "stripe": {...},
    "qdrant": {"kagura_memories": 42},
    "workspaces": {...},
    "postgres": {"users": 1, "memories": 0, "api_keys": 3, "audit_logs_pseudonymized": 17, "audit_mentions_pseudonymized": 2, ...},
    "redis": {"sessions": 2, "co_act": 0, "rate_limit": 1}
  }
}
```

503 `ERASURE-007` (v0.125.0, #2282): 最初のステップ (vector store の削除) が失敗した。Postgres は何も消えておらず、request は `cooling_off` で残り、`details.scheduled_for` 以降の最初の hourly cron sweep が再実行する (最大 1 時間後)。本人はこの request を取り消せない。その間に同じユーザーへ再度 force-erase すると `ErasureAlreadyInProgressError` (409, `existing_status: "cooling_off"`)。

```json
{
  "error": "ERASURE-007",
  "message": "The vector store is unavailable; the erasure request is kept and will run again on the first hourly sweep after 2026-01-01T00:15:00Z.",
  "details": {
    "request_id": "...",
    "attempt": 1,
    "max_attempts": 4,
    "scheduled_for": "2026-01-01T00:15:00Z",
    "error_class": "QdrantError"
  }
}
```

4 回目の失敗では request は `failed` になり、レスポンスは vector store 自身のエラー (502 `EXT-001`)。

同じ 503 `ERASURE-007` は、workspace の譲渡 (§2.3) か Postgres ステップで他の処理が持つ lock に当たったときにも返る (v0.134.0, #2418)。譲渡と Postgres ステップは 1 つのトランザクションなので両方とも rollback され (v0.134.2 から。譲渡も削除も何も commit されない。v0.134.0 / v0.134.1 では commit 済みの譲渡が残った)、request は vector store の障害と同じく `cooling_off` に戻る。`message` は `Another operation holds rows the erasure needs; ...`、`details.error_class` は `LockNotAvailable` (`NOWAIT` の lock が取れなかった、55P03) か `DeadlockDetected` (40P01)。`deleted_data_summary.retry.step` は `workspaces` か `postgres`。v0.162.0 (#2803) から `workspaces` ステップは最初に、本人が招待したアカウント (`users.admitted_by_user_id`) の `users` 行を同じく待たずに取って本人の id を消す。その行を他の処理 (referral の redeem、そのアカウントのサインインなど) が持っていても `workspaces` で再スケジュールされる。試行回数は vector store の障害と合算で最大 4 回。4 回目も lock に当たると `failed` + `failure_reason = "lock_conflict after 4 attempts: <step>: <error_class> (another operation held the account's rows)"` になり、レスポンスは 409 `RES-002`。

### 5.4 失敗時の手動再試行

- lock の競合 (§2.3、v0.134.0, #2418) も手動再試行不要: vector store の障害と同じく自動で再実行される (`deleted_data_summary.retry.step` が `workspaces` / `postgres`)。4 回とも当たった行 (`failure_reason` が `lock_conflict after 4 attempts: ` で始まる) は、本人の workspace を操作し続けている処理 (workspace の削除・譲渡・メンバー変更など) が終わってから新しい request を作る。Postgres は何も消えておらず、vector の削除が済んでいる場合の再キューは下記と同じ
- vector store の障害 (§2.2) は手動再試行不要 (v0.125.0, #2282): request は `cooling_off` に戻り、cron sweep が 15 分以上後に最大 4 回まで自動で再実行する。`deleted_data_summary.retry.attempts` が失敗した回数。4 回とも失敗した行 (`failure_reason` が `vector_store_unavailable after 4 attempts: ` で始まる) は、障害を解消してから新しい request を作る (下記)
- 取り消された self-service 行、または 4 回とも失敗した行の本人は、一部の collection で point が削除済みのことがある (§2.2)。v0.128.0 (#2304) からはサービスが本人の live な memory を自動で再キューする (`deleted_data_summary.retry.embeddings_requeued`)。v0.129.0 (#2358) からは、vector の削除が成功した後 Postgres の commit 前に失敗した行 (`workspace_transfer_required` 等) と、以前の試行がある行が再実行で別の理由により失敗した場合も同様 (`retry.attempts` が 0 のことがある)。判定は 1 つ: `postgres` がない `failed` 行で、summary に `qdrant` があるか `retry.attempts > 0` のものは `retry.embeddings_requeued` を持つはず。持たない行 (自動の再キューが失敗した: `erasure_embeddings_requeue_failed`、または v0.129.0 より前の行) は手動 SQL を実行する (一部のバッチが commit 済みでも手動 SQL はそのまま実行してよい: `success` 行だけを動かす)。ほかに手動の再キューが要るのは、v0.125.0 より前にこのステップで失敗した行 (`retry` がない) と SQL で取り消した行。本人のアカウントが残る場合は、本人が author の live な memory を手動で再キューして embedding sweep に point を作り直させる (memory 数だけ embedding のコストがかかる。作り直されるのは active な collection の point のみ。サービスと違い `processing` 行は動かさないが、実行中の run が終われば次の手動実行で拾える): `UPDATE memories SET embedding_status = 'pending' WHERE user_id = '<subject-sub>' AND deleted_at IS NULL AND embedding_status = 'success';`
- 上記の手動 SQL は Postgres ステップが commit 済みの erasure (`complete`、または `deleted_data_summary.postgres` を持つ行) には実行しない (pseudonym を `<subject-sub>` に入れない): 本人の残存行は pseudonym のもので point は設計どおり削除済み、v0.129.0 (#2363 / #2393) から本人の残存行は消去前に `success` だった行も含めて意図的に終端状態にしてある (`embedding_error` が `erased_author:` で始まる)
- `embedding_suppressed_at` のある行は workspace API/UI では `erased_memories` として別表示し、失敗・停止 (`unsearchable` / `stalled`) から除外する。エラー文が上書きされても抑止は変わらない。通常の `POST /api/v1/admin/embedding/retry-failed` は除外する。管理者が内容を確認して検索復旧する場合に限り、context/workspace を指定して `include_erased=true` を明示する。scrub 済み pseudonym のまま検索を復旧し、`embedding_erasure_restored_at` が履歴修復時の再抑止を防ぐ。context merge は抑止と復旧の印を引き継ぐ。
- v0.130.0 の commit 後 vector 障害は `vector_erasure_scope_failed` / `vector_erasure_collections_failed` (例外クラスと request ID・件数のみ)。`vector_erasure_jobs.completed_at IS NULL` の件数を確認し、vector store 復旧後に hourly sweep を待つ。`qdrant_after_commit` はその試行の `{completed, pending}` で、永続的な再試行状態は job テーブルにある。過去の `qdrant_after_commit_failed` は次の counts-first CLI で修復する。raw sub を運用記録から探して filter 削除する必要はない。
- `erasure_requests.status='failed'` の行は cron で自動再試行されない
- `failure_reason` を確認し、原因 (例: Qdrant 接続障害) を解消
- 同じユーザーで `POST /api/v1/admin/users/{user_id}/erase` を再実行 → `ErasureAlreadyInProgressError` (409) が返る場合は失敗行を `cancelled` に手動 update してから再実行
- `failure_reason` が `after_postgres_commit: ` で始まる行は再試行できない (Postgres の削除は commit 済みで `users` 行がない)。`reprocess_erasures` の対象 ([deployment.md](../deployment.md) の "Requests that failed after the Postgres step")
- `after_postgres_commit: interrupted: sweep` (v0.125.0, #2286): Postgres の commit 後にプロセスが落ちた (再起動・OOM・タスクの cancel) まま 1 時間経った `in_progress` 行を、cron sweep が `users` 行なしで見つけて `failed` にしたもの。Postgres ステップが同じトランザクションで request 行に書く `deleted_data_summary.postgres` が "実行済み" の印。行は pseudonymize 済み、Redis は sweep が best-effort で削除。v0.130.0 から sweep は UUID scope の durable vector cleanup も再試行する (`qdrant_after_commit` の `{completed, pending}`)。新しいアカウントの UUID・live resource holder は保持する。v0.128.0 から (#2302) sweep は閉じた直後に、その実行が復元した memory (restore 自身の `memory_revisions` 行 = `writer='erasure'`・本人の pseudonym・`memory_scrub_at` 以降) の vector payload を patch し、件数を `deleted_data_summary.postgres.details_payload_*` に書く (patch に失敗した memory は embedding 再キュー)。`details_payload_synced` キーがない行は sweep 自身の patch が中断したか v0.128.0 より前に閉じた行 (または `after_postgres_commit: payloads: <class>` = 実行自身の payload ステップ内で失敗した行。`reprocess_erasures` は `after_postgres_commit:` の行すべてをこの条件で扱う) なので、`reprocess_erasures --request <id>` (plan、`would resync payloads <id> <n> memory(ies)`) → `--apply` で一度だけ patch して件数を記録する (2 回目は何もしない)。`account_erasure` audit 行、完了メールは行われない (本人の email は `users` 行と一緒に削除済みで、request 行には hash しか残らないため、受付時のチケット等で宛先が分かる場合に限り §7 の手順で手動送信できる)。`postgres` がなければ実行されていないので従来どおり `complete` + `{"note": "user_row_already_absent"}` (v0.125.0 からは ID も pseudonymize し、summary に `"pseudonymized": true`)。v0.124.x 以前に中断した行は summary がないためこちらになる
- v0.130.0 (#2362): sweep が request を読んだ後に元の実行が Postgres を commit する競合も防ぐ。外部ストアを削除する前と Postgres ステップ開始時に、対象の `users.id` を `FOR UPDATE` でロックし、request の最新 `postgres` marker を読む。Postgres ステップ開始時の再確認は、v0.134.2 からは譲渡が commit しないので同じトランザクション内のロックの取り直しになる (marker の確認は残る)。Postgres の最後には request 行をロックして再読する (users → 子行 → request の順)。marker があれば元の件数を保存したまま中断として閉じ、raw sub による vector・Redis 削除や追加 audit を実行しない。対象の user 行が消えていた場合も stale として止める。
- 中断行の sub が sweep より前に再登録された場合 (v0.128.0, #2302): sweep は user の有無ではなく `postgres` summary で判断し、同じく `interrupted: sweep` の `failed` で閉じる。新しいアカウントには `_execute` を実行せず (vector point・workspace・Postgres・`users` 行に触れない)、Redis キーも新しいアカウントのものなので削除しない (summary に `redis` キーなし)。ログは `erasure_sweep_subject_reregistered`。閉じた行は新しいアカウントの erasure request を妨げない (409 にならない)
- v0.125.0 より前に sweep が書いた note 行 (`complete` + `{"note": "user_row_already_absent"}`、`pseudonymized` なし、`user_id` が raw sub) は、v0.128.0 から `reprocess_erasures --all` (plan、`would pseudonymize note row <id>`) → `--all --apply --yes` で pseudonymize される (#2302): `user_id` を導出した pseudonym に、`ip_address` / `user_agent` を NULL に、`initiated_by` は本人の sub のときだけ pseudonym に (admin の id は、その admin が消去済みなら admin の request の処理で pseudonym になる、#3214)、summary に `"pseudonymized": true`。status と `completed_at` は変えない。本人の残留 audit 行 (§2.5) と、本人を名指す他人の行・本人の行の IP / user agent (#2298 / #2345) も同じトランザクションでその pseudonym により処理される (初回の `--all --apply` で他人の行の `resource` / `user_email` が書き換わる。その email が `users` 行で使われていれば保持)。v0.124.x 以前に Postgres の commit 後で中断した実行もこの行になるため、その pseudonym で復元された memory (`erasure` の revision 行) があれば commit 後に vector payload を一度 patch する (`would resync payloads <id> <n> memory(ies)`)。sub は表示しない

```sql
UPDATE erasure_requests
SET status = 'cancelled', cancelled_at = NOW()
WHERE id = '<failed-request-id>';
```

---


### v0.130.0 以前の erasure survivor / point の修復

旧版が pseudonym で再 embedding した残存行や、Postgres commit 後の削除失敗を一度修復する。最初に同じ API 環境・salt で件数だけを確認する。CLI は committed erasure の pseudonym と UUID scope に限定し、本文や識別子を表示しない。dry run は DB・vector store に書き込まない (identity fields の read は行う)。

```bash
python -m src.cli.cleanup_erased_vectors
python -m src.cli.cleanup_erased_vectors --apply --yes
```

historical CLI は最初の `memory_scrub_at`（旧 request は `started_at` / `requested_at`）以前の survivor、または消去前に捕捉済みの UUID に限定する。後から pseudonym で作られた通常の resource 行は対象外。作者世代・時刻を確定できない point は `ambiguous` 件数として保留する。

apply は survivor を抑止し、UUID job を commit してから vector cleanup を行う。vector 障害では job を残して sweep が再試行する。再実行は冪等で、`include_erased=true` で明示復旧した行は再抑止しない。復元も捕捉済み UUID と最初の scrub cutoff を尊重し、同じ sub で再登録されても古い UUID は抑止を維持する。再登録後の作者世代を確認できない point は dry-run / apply とも保留する。Postgres の summary marker があれば request の finalize 前（`in_progress`）も対象になる。先に `reprocess_erasures` で旧 request の pseudonym / metadata を修復する。旧版と新版の process が共存する間は erasure と両方の修復 CLI を停止し、古い embedding / Sleep run を drain してから実行する。

## 6. Privacy Policy stopgap (Art.20 portability)

データポータビリティ (GDPR Art.20) は **本リリースでは out of scope**。`erasure_request` 完了前に自分のデータを取り出したいユーザーは:

1. `support@kagura-ai.com` に「データエクスポート要求」として連絡
2. SLA 1 ヶ月以内に admin が手動で Postgres / Qdrant / 関連データを抽出して提供
3. 提供完了後、ユーザーの判断で `/me/account/erasure-request` を発行

Privacy Policy の Art.17 セクションに上記 stopgap を明記すること (#379 の Privacy Policy ドラフトと整合)。Art.20 自動化は v0.14.x の別 issue。

---

## 7. on-call admin 向けメール送信ガイド

`LoggingEmailService` は以下のような構造化ログを出力する:

```json
{"event": "erasure_email_receipt", "to_email": "alice@example.com",
 "request_id": "...", "email_dispatch_required": true,
 "template": "erasure_receipt"}
```

**手順**:

1. ログ集約システムで `email_dispatch_required=true` を grep
2. `template` に応じて以下のテンプレートで `support@kagura-ai.com` から送信

### Template: erasure_receipt (受領後 1 営業日以内)

```
Subject: [Kagura Memory Cloud] アカウント削除リクエストを受け付けました

(本文)
このたびは Kagura Memory Cloud のアカウント削除リクエストをいただき、ありがとうございます。

リクエスト ID: {request_id}
受付日時: {received_at}

このメールは GDPR 第12条に基づく受領通知です。
今後、確認リンクをクリックいただいた後、7 日間の cooling-off 期間を経て削除を実行します。

ご不明な点があれば support@kagura-ai.com までご連絡ください。

Kagura Memory Cloud Operations
```

### Template: erasure_cooling_off_started

```
Subject: [Kagura Memory Cloud] アカウント削除のクーリングオフ期間が開始されました

(本文)
ご確認ありがとうございました。
{scheduled_for} (UTC) にアカウントとすべての関連データの削除を実行します。

それまでの間、削除をキャンセルしたい場合は Web UI から「アカウント削除をキャンセル」を選択するか、support@ までご連絡ください。

Kagura Memory Cloud Operations
```

### Template: erasure_complete (完了後 24 時間以内)

```
Subject: [Kagura Memory Cloud] アカウントの削除が完了しました

(本文)
リクエスト ID {request_id} の削除を完了しました。

GDPR Art.30 に基づく説明責任のため、削除事実を pseudonymize した形で 5 年間保持します。これは個人を特定できない形式のため、お客様の個人データではありません。

ご利用ありがとうございました。

Kagura Memory Cloud Operations
```

---

## 8. 観測

主要ログ event:

- `erasure_request_created` — pending row 作成
- `erasure_request_confirmed` — cooling_off へ遷移
- `erasure_request_cancelled` — ユーザーキャンセル
- `erasure_admin_force_started` — admin 強制削除開始
- `erasure_sweep_executed` — cron sweep 完了 (count 含む)
- `erasure_execute_failed` — 実行失敗 (request_id + error 含む)
- `erasure_retry_scheduled` — vector store の障害 (#2282)、または workspace / Postgres ステップの lock 競合 (#2418、`error_class` が `LockNotAvailable` / `DeadlockDetected`) で request を `cooling_off` に戻した (request_id + attempt + max_attempts + scheduled_for + 例外クラス)
- `erasure_retry_request_moved` — 上記で戻そうとした request が別の処理で状態を変えていた、または後の sweep が再 claim していた (何も書いていない。request_id のみ)。呼び出し元には元のエラーが返る (vector store なら 502、lock 競合なら 409 `RES-002`)
- `erasure_request_cancel_lost` — ユーザーの取り消しが cron sweep の claim と競合し、行がすでに `in_progress` だった (取り消しは 409 `ERASURE-006`、erasure は実行される。request_id + 現在の status)
- `erasure_sweep_retry_scheduled` — cron sweep 中の上記 (request_id + attempt + max_attempts + scheduled_for)。sweep は次の request に進み、実行件数には数えない
- `erasure_failed_after_postgres_commit` — Postgres commit 後の失敗 (request_id + step + 例外クラスのみ)
- `erasure_sweep_user_row_absent` — sweep が `users` 行のない request を閉じた (request_id + `ran_in_postgres`: true なら `interrupted: sweep` の `failed`、false なら `complete` + note。#2286)
- `erasure_sweep_redis_cleanup_failed` — 上記の中断行の Redis 削除に失敗 (request_id + 例外クラス。キーは TTL で消える)
- `erasure_sweep_request_moved` — sweep が閉じようとした request が claim 後に別の処理で状態を変えていた (何も書いていない。request_id のみ)
- `erasure_sweep_close_failed` — 上記の close が DB エラーで失敗 (request_id + 例外クラス。行は `in_progress` のまま、次回 sweep で再試行)
- `erasure_sweep_payload_resync_failed` — close は commit 済みで、その後の payload 再 patch (下記) が失敗した (request_id + 例外クラス。行は終端状態で sweep は再試行しない。§5.4 の `reprocess_erasures --request <id>` で補う。#2302)
- `erasure_sweep_payloads_resynced` — 中断行を閉じた直後に、復元した memory の vector payload を patch した (request_id + memory 数 + `details_payload_*` 件数のみ。#2302)
- `erasure_sweep_subject_reregistered` — 中断行の sub が再登録されていた: 行は `interrupted: sweep` で閉じ、新しいアカウントには触れず Redis も削除していない (request_id のみ。#2302)
- `erasure_finalize_request_missing` — `_finalize` の UPDATE が 0 行 (request 行が実行中に削除された。request_id のみ。#2302)。`_finalize` は実行の claim (`started_at`) で guard しない: Postgres の commit 後にしか呼ばれず、その事実は新しい claim より優先されるため (sweep の `interrupted` close も上書きして `complete` にする)
- `erasure_embeddings_requeued` — vector store の試行後に取り消し / `failed` になった request で、本人の memory を embedding に再キューした (request_id + `memories` 件数。#2304。#2358: Postgres の commit 前の失敗の後も)
- `erasure_embeddings_requeue_failed` — 上記の再キューが失敗した (request_id + 例外クラス。取り消し・失敗の結果は変わらない)。§5.4 の手動 SQL を実行する
- `erasure_embeddings_requeue_unrecorded` — 再キューはしたが件数を request 行に書けなかった (行の status が変わっていた。request_id + `memories`)
- `embedding_points_removed_after_lost_claim` — embedding の run が claim を失った後、自分が書いた point を削除した (memory_id + collection + `reason`: `author_changed` = 実行中に行の author が変わった (erasure で pseudonymize された)、`row_gone` = 実行中に行が削除された。#2363)。`author_changed` で別の run が実行中だった行は `pending` に戻して作り直す (erasure がキューから外した行は戻さない)
- `embedding_points_removal_failed` — 上記の削除が失敗した (memory_id + collection + 例外クラス)。point は孤児として残る: orphan sweep を待つか、memory id で point を手動削除する
- `embedding_unsearchable_backlog` — embedding sweep の backlog 警告。v0.129.0 から `erased` (erasure がキューから外した残存行、#2363) を別に数え、`erased` の行だけでは出ない
- `vector_erasure_scope_failed` / `vector_erasure_collections_failed` — durable cleanup を次の sweep で再試行する。pending job が継続して増える場合は vector store を復旧する。
- `erasure_pseudonyms_rekeyed` / `erasure_pseudonyms_rekey_payloads` — `rekey_erasure_pseudonyms` の apply の件数 (列ごとの行数、payload の patch 件数のみ。#2598, §2.5.1)
- `erasure_rekey_payload_failed` / `erasure_rekey_payload_collections_failed` — re-key 後の vector payload の patch が失敗した (memory_id + 例外クラス)。request は `pseudonym_rekey_payloads` を残し、次の `rekey_erasure_pseudonyms --apply` がもう一度 patch する
- `erasure_email_*` — 手動送信待ちメール

監視 alert (将来):

- `erasure_execute_failed` 発生 → admin に通知
- `erasure_retry_scheduled` が続く → vector store の障害 (`error_class` が lock 系なら本人の workspace を操作し続けている処理)。4 回目で `failed` になる (§5.4)
- `erasure_sweep_user_row_absent` (`ran_in_postgres=true`) 発生 → 中断した erasure。§5.4 を確認
- `erasure_sweep_subject_reregistered` 発生 → 中断した erasure の後に同じ ID で再登録があった。新しいアカウントのセッションは削除していないので通常は対処不要 (本人から問い合わせがあれば状態を確認)
- `erasure_sweep_executed count > 0` が 24h 続く → SLA 違反警告
- `email_dispatch_required=true` の未処理ログ件数 → 1 営業日超過で alert

---

## 9. 関連リソース

- Issue #360 — feat(auth): right-to-erasure endpoint (本 issue)
- Issue #379 — docs(legal): Privacy Policy Internal Observability Metrics section
- `backend/src/services/account_erasure_service.py` — 実装本体
- `backend/alembic/versions/c01_360_erasure_requests.py` — schema migration
- `backend/src/services/email_service.py` — Email service interface + LoggingEmailService stub


## Stored file objects (v0.130.0, #2395)

File binaries are separate from PostgreSQL. Normal context deletion soft-deletes
its files and cancels reservations in the same transaction; it does **not**
cascade-delete file rows (`context_id` uses `ON DELETE SET NULL`). The existing
context restore window remains unchanged. Workspace soft deletion now purges all
its live files, including workspace-scoped uploads, with the same quota accounting.
The 15-minute storage worker also repairs older soft-deleted workspaces in bounded
batches (10 workspaces, at most 500 files each), rechecking deletion under the
workspace row lock and keeping the original deletion timestamp. Revived workspaces
are skipped. This uses the same quota-aware file purge; failures are counted.
The nightly file GC removes soft-deleted binaries after seven days, before removing
the tracking row. #1966's `backfill_deleted_context_files` fixes older soft-deleted
contexts; it cannot find objects whose registry row has already disappeared.

Hard workspace deletion, including sole-owner account erasure and legacy admin
paths, cascades through `file_objects`. Migration `f18_2395_file_cleanup` captures
each removed object key in `storage_object_deletions` **in that transaction**. The
queue has no workspace/account FK, so the cascade cannot erase retry evidence.
A rollback also rolls back the queue entry. The 15-minute storage deletion sweep
removes a marker only after an idempotent object DELETE succeeds, or another file
registry row still owns that key. Storage outages retain the marker for retry.
A reserved upload may still PUT through an issued URL after its row disappears:
cleanup waits until its recorded expiry plus one hour before deleting the object.

Cleanup and inserts/updates share transaction-scoped PostgreSQL advisory key locks
(compatible with PgBouncer transaction pooling). Statements lock multiple keys in
sorted order. GC locks its file row before its key to serialize context restores.
Live, reserved, and soft-deleted registry rows protect a shared object from the
queue/inventory sweeps. A future deletion of the final tracking row enqueues it
again. The queue retains only the exact object key and timestamps until cleanup;
legacy keys can contain filenames, so treat the queue with the same restricted
operator access as the original file registry. Cleanup logs contain counts and
exception classes, never keys or exception text.

For binaries orphaned before this migration, run the inventory command with the
API's database and S3-compatible storage environment:

```bash
python -m src.cli.sweep_orphan_objects               # default read-only plan
python -m src.cli.sweep_orphan_objects --apply --yes # recheck and delete
```

It prints counts only, scans paginated inventory, and considers only keys under a
workspace UUID prefix with no registry row. Objects younger than two days (or the
configured PUT lifetime plus one hour, if longer) and keys with a not-yet-due queue
marker are kept. Apply repeats the registry and object-age checks under the same
key lock; a previous plan does not authorize deleting a newly uploaded object.
Deploy the migration first and drain old API processes and legacy attachment
migration jobs before running inventory: pre-v0.130 legacy migrations can write
bytes before inserting their registry row without this lock. Wait out any older,
longer configured presigned PUT lifetime before inventory. Bucket versioning, if
enabled by the operator, requires a separate lifecycle policy for noncurrent
versions; ordinary S3 DELETE only removes the current object view.

## Rolling back v0.130.0

For a code rollback, keep the additive schema changes in place. A schema downgrade removes durable state: f18 drops the storage cleanup queue and triggers; f19 drops all vector cleanup scopes and the suppression/restoration columns.

If a schema downgrade is unavoidable, pause erasure, indexing and repair workflows first. Preserve every storage cleanup queue row, every vector cleanup scope (pending and completed), and each memory UUID's `embedding_suppressed_at` and `embedding_erasure_restored_at` values. Restore that state before resuming those workflows. Re-applying f19 does not reconstruct it: the backfill recognizes only the previous exact erased-author marker. Completed scopes are needed to detect late writes, and explicit restoration markers prevent historical repair from suppressing an intentional restore.

Older code does not enforce the new suppression policy; keep erasure, indexing and repair workflows paused while it runs.
