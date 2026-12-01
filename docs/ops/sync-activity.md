# Synchronization activity and authenticated manual requests

This protocol extends the existing [staged feed](staged-feed-sync.md),
[ownership/manual-mode](feed-managed-sync.md) and
[workspace public allowance](../public-usage-budget.md) contracts.
Apply `f53_2810_sync_activity` after `f52_2808_merge_feed_domains`; it adds
only `sync_manual_requests` and `sync_manual_runs`. Existing run/canonical
tables and deployed revisions are unchanged. The API is opt-in through
`SYNC_OBSERVABILITY_ENABLED` (default false), alongside the existing OIDC,
integration and run switches. Probe the authenticated API and its
`contract_version: sync-activity-v1`; a software version alone does not prove
that the operator has enabled the surface.

## Member API

Base: `/api/v1/workspaces/{workspace_id}/sync-installations/{installation_id}/activity`.
All routes require explicit KMC OIDC identity access tokens from the
installation's registered browser client. Sessions, ordinary API keys and
worker tokens are not substitutes. `GET` requires `workspaces:read` plus current
workspace membership, seat and normal Viewer access to the fixed context.
The manual request route requires `integrations:manage` and current Editor
access. These metadata routes remain readable under a capacity hold or after
the paid license/installation/service is disabled; they do not grant content
access or service execution. Revoked membership, context reach, login or
client bindings still prevent inspection. Every response/error is no-store.

| Method / suffix | Input | Result |
| --- | --- | --- |
| `GET` | None | Contract version, installation state/generation, effective management mode/epoch/stop watermark, feed/record counts, authoritative allowance and notification signal |
| `GET /feeds` | None | At most 20 opaque feed observations (ID, kind, config hash/version, canonical revision) with the current generation, schema hash/version and UTC `as_of`; see [conditional updates](staged-feed-sync.md#current-configuration-and-conditional-updates) |
| `GET /feeds/{feed_id}` | None | The same snapshot for one feed of this installation |
| `GET /runs` | `limit` 1–100 (default 50), optional UUID `cursor` | Receipt metadata, next cursor and UTC `as_of`; search state is explicitly `not_evaluated` on a list |
| `GET /runs/{run_id}` | None | One run's admission/state/counts/times, received chunk/record counts, current search evidence and `index_progress` (`{indexed, total}`, as in the worker's run status; see [search reflection pace](staged-feed-sync.md#search-reflection-pace)); for what the evidence costs and how long a client can keep it, see [what a run read costs](#what-a-run-read-costs) |
| `GET /events` | `limit` 1–100 (default 50), optional positive integer `before_id` | Protocol-v1 audit references, next marker, retention window and UTC `as_of` |
| `POST /requests` | `{ "operation_id": "<UUID>" }` | HTTP 201; idempotent authenticated `request_id`, original deadline and installation generation |

Duplicate/unknown selectors and extra JSON fields are refused. A foreign run
cursor cannot select another installation. A syntactically valid missing or
foreign target is uniformly not found. Errors reuse the fixed sync
`{"error":"..."}` envelope, never body text or database exception messages.
Pagination rechecks current authority on every request and again at commit.
Run lists defer the stored diff body and read the change count stored with
the run, which stays when an ended run's diff is cleared; cursor lookups
select only ordering metadata. Counts are null when not yet known, rather
than implying that no records or changes exist. A run that never committed
leaves the list 30 days after its upload window closed (see
[staged feed sync](staged-feed-sync.md), "Retention and rollback").

Reads share the workspace row. The rule: a read holds the workspace row
against anything that takes that row for itself, and against nothing else.
Examples of what takes the row for itself, and so excludes an open read (not a
complete list): an ownership transfer, a role change, an ownership-epoch
change, a member being added or an invitation accepted, workspace deletion,
account erasure or user deletion of the owner, a billing or entitlement
delivery, a memory being saved, the creation of a sleep-enabled context, a
management-grant request, a publication-domain claim, verification or
scheduled check, the synchronization maintenance pass, a feed configuration
write, a schema upgrade, a diff approval, a management control, resume
confirm and reconnect, the owner's setup or unlink, and `POST /requests`.
Examples of what does not: the worker's requests (token issuance, run
creation, chunk upload, prepare, commit, abort, resume candidates, status
reads), other reads (parallel `GET`s from one browser or several members),
writes that only reference the workspace, an administrator's plan change and
edits of the workspace's own settings. A read never delays a worker request,
and a worker request never turns a read into a conflict. A change that needs
the workspace row to itself waits until no read and no worker request holds
it.

When the row is taken for itself the request tries again for under a second
before it answers 409 (`RES-002`), so a short holder such as a memory being
saved in the same workspace does not turn a read into a conflict. A 409 for a
held row carries `Retry-After: 1`: the same request succeeds once the other
transaction ends. The body is the same `{"error":"RES-002"}` for every 409 on
these routes, so the header is what tells a wait from a real conflict (such as
more than 20 feeds). A script in a browser on another origin cannot read the
header; such a caller repeats on the 409 itself. `POST /requests` keeps the
row to itself and answers 409 while a worker request of the workspace runs.

The two feed configuration reads (`/feeds`, `/feeds/{feed_id}`) take no
further lock: they report the schema and the feeds from one snapshot of the
committed state, so during a worker commit they show the feed revisions from
before it. The overview's counts and management mode are each current when
read, one after the other; a worker commit can land between them.

The mode is independent of authentication state and allowance. A null mode
means no effective ownership fence exists; an unenrolled legacy target that
the managed rollout conservatively fences is reported as `feed` with null
persisted epoch/watermark. Pausing or reaching a usage limit does not report
manual editing as unlocked.

## Admission, commit and search evidence

`state` is the source receipt state: `uploading`, `prepared`, `committed`,
`aborted` or `expired`. The response includes declared/received counts,
operation/feed/run IDs and UTC acceptance/commit/expiry times. It never
returns a manifest, external record IDs, source URLs, diff content or bodies.
`origin=manual` means a server-authenticated request is bound; `unattributed`
means no such proof was supplied, not proof that no person initiated the job.
The actual service/human executor is recorded independently in audit events.

Search observation is separate: `not_committed`, `pending`, `failed`,
`superseded`, `complete` or `unchanged`. `superseded` means a later canonical
revision owns that feed. A no-op commit is not automatically searchable:
prior events must have reached their canonical watermark. Completion also
checks actual current rows, embedding/version/source/author/content and
deletions; an advanced cursor or delivered outbox alone is insufficient.
Failure reasons are finite `index_pending` / `index_not_current` codes; raw
indexer failures can contain source text and are never projected here.
This is an observed SQL/index state, not a promise that the whole search
service changed atomically or remains available after the snapshot.

A run read answers one state of the run, although a worker request can commit
while it runs. A commit of the run that lands during the read shows at the
next read (until then the run reads as loaded, for example `prepared` with
`not_committed`). A run whose feed gets a newer commit while its evidence is
read is `superseded`, never `pending` or `failed` on account of that commit.
`index_progress` is `{"indexed": 0, "total": 0}` for a run that is not
`committed`.

### What a run read costs

Only `GET /runs/{run_id}` evaluates search evidence; the list reads report
`not_evaluated`. Once the indexer has passed the run, the completion check
compares every record of the feed with its row, content included, so its cost
grows with the feed's record count, not with the size of the run.

The server keeps the result of that comparison per record, in the process that
answered. A later read of the same feed, from this route or from the worker's
run status, first reads which of the feed's rows were written since (a pass
over the records that reads no content) and compares only those again; the
answer is the same as a full comparison. The first read of a feed in a
process, a read after more than 1,000 of its records changed, a read after
the database restarted or went back to an earlier state, and at least one
read an hour per feed compare every record. Each API process keeps the
results of at most 100,000 records over all feeds; a feed with more records
than that is compared in full on every read, and a feed whose result was
dropped to stay under that total is compared in full at its next read.
Finalizing a stop never uses the kept result: it compares every row.

A client can keep a terminal state instead of polling:

- `superseded`, and the `not_committed` of an aborted or expired run, never
  change.
- `complete` and `unchanged` are observations of the current rows. They stay
  true until the feed's next commit, unless a row is changed afterwards (an
  edit after the target was unlocked for manual editing, a failed re-embed).
  A client that only needs to know whether a commit reached search can stop
  at the first one, keep it until the feed's next commit, and read again
  after that commit.
- `pending` and `failed` can still change: a retry that applies the events
  turns `failed` into `complete`.

Allowance is read through the existing authoritative workspace budget reader.
Inspection never charges a call, creates a period or refills a counter.
`disabled` has null measurement fields, `idle` means no active fixed period,
and active/exhausted states carry remaining/reset/sequence data. All aliases
and endpoints continue sharing that one workspace row. Reached levels are
80/90/100 percent; the signal's dedupe key binds workspace, period sequence
and reached level. Public owns recipients, delivery, retries and deduplication;
KMC does not send notifications or introduce another counter/credit balance.

## Manual request provenance

The worker may pass the returned UUID as optional `manual_request_id` in the
existing run manifest. A UUID is an attribution reference, not bearer
authority. The worker still needs its own current paid installation-bound
credential and exact source/schema/configuration rights. No caller-provided
actor header, subject, email or user ID is accepted as human proof.

The server receipt binds its authenticated user/browser/token, installation
generation, ownership epoch, every configured source version and schema.
It is bound to the login that made it (the OIDC grant behind that access
token), not to the access token itself: it lasts 15 minutes from creation and
never beyond that login (`expires_at` is the earlier of the two). The access
token that made the request lasts at most five minutes; its expiry or rotation
by a refresh does not end the request. Anything that revokes the login ends
the request at once: the client's sign-out through `/oidc/revoke`, reuse of an
already rotated refresh token, a replayed authorization code, a password reset,
account erasure, or the operator revoking the client.
Creation is idempotent per installation/operation and never extends a retry's
deadline; at most four live requests may exist per installation. A request
can bind at most one logical run per configured feed. Separate feeds can
share it, consistent with the existing per-feed commit boundary.

Acceptance and later staging/preparation/commit recheck the original login
(the grant is neither revoked nor expired and still carries
`integrations:manage`), the requester's current Editor permissions, seat and
capacity, ownership/source/schema/generation and finite deadlines. A run whose
request has expired or whose login was revoked no longer counts toward the
four active runs per installation and can no longer be staged, prepared or
committed. It is expired and its staged records are cleared at the next run
creation for that installation or at the next maintenance pass, whichever
comes first, not at its 24-hour expiry.
Revocation, erasure or expiry never turns pending manual work into
an automatic run. A committed retry remains an immutable receipt; it does not
re-execute work. Without the optional field, manifests/digests and old retry
identities retain their old form. Keep the worker as executor and the verified
human as requester; approval of a destructive diff is a separate human act.
Pinned manual resume candidates retain the same original request checks at
preview, diff and confirmation, including the final commit deadline. Their
24-hour candidate lifetime cannot extend the original request's 15 minutes.
When that recheck finds the original requester no longer qualifies (login,
Editor role, seat, plan or capacity), every path answers the same 409
`RES-002`: the worker's run creation, staging, preparation and commit, and
another Editor's approval and resume preview, diff and confirmation. It is
not a refusal of the worker or of that Editor, so no `sync.authority.denied`
event is recorded against them.

## Audit and lifecycle

Synchronization uses the existing erasure-aware `audit_logs` storage, with a
fixed `sync-activity-v1` envelope. The canonical KMC human subject stays only
in its established actor column, alongside issuer/browser references. The
member API returns a salted pseudonym, never raw subjects or email. Service
execution names its actual client/key UUID; operator key actions are explicitly
operator-scoped. Manual source execution refers to the server request rather
than copying human identity into nested service metadata. Account erasure
pseudonymizes the human audit column and sets request user/token FKs to NULL.

Events cover consent creation/revocation/supersession, activation/unlink,
service/key registration/rotation/revocation, token issuance, authenticated
authority denials, feed configuration, admission/preparation/abort/commit,
destructive approval, managed-mode transitions and the record schema upgrade
(`sync.schema.upgraded`, #3055: written only by an upgrade that changed the
schema, so never while `SYNC_SCHEMA_V2_ENABLED` is off; a client of
`/activity/events` treats an action it does not know as opaque). Each carries the available
fixed workspace/installation/resource/context/endpoint/run/feed/operation and
generation references. Mode events additionally carry mode/epoch/drain
watermark/generation. Pre-installation consent and global service key actions
have explicit workspace/service scope; member queries cannot expose another
workspace's activity. Legacy arbitrary audit metadata is not republished.

Success events commit in the same SQL transaction as the mutation and roll
back with it. Denials from already verified authority are recorded in a short,
isolated best-effort transaction after failure; unauthenticated inputs never
become actor claims. Audit unavailability cannot change a refusal into success.
Human denial records lock and verify the exact original account row before
insertion. An erased account or a newly registered account with the same
subject cannot restore the erased account's raw subject to audit history.
The fallback warning is constant and contains no request or exception text.
There are no private/public keys, tokens, authorization codes, payment secrets,
feed record bodies, arbitrary headers or source URLs in this envelope.

Protocol-v1 audit and manual request records have a 90-day retention window.
Run maintenance prunes at most 500 of each once an hour per process (the first
indexer tick after a start included), even with run processing disabled,
without changing unrelated audit producers' retention. The audit lookup goes
through the indexed `user_email` every activity record carries
(`system:sync-audit`), so its cost does not grow with other producers' history.
The pass commits on its own: a failure is rolled back and logged as
`sync_activity_prune_failed`, and the run sweep and queued indexing of the same
tick go on. Expired requests cannot authorize work while awaiting physical
retention cleanup.
Deleting a request nulls its linking FK; the immutable non-sensitive UUID in
the run manifest and canonical source/run receipts remain. Existing raw
staging/candidate/preview lifetimes and general account/workspace erasure are
unchanged. Backups follow the existing restoration/erasure runbook; reconcile
current authority before executing restored work.

Rollout requires schema first and updated application/worker instances before
exposing the API. Disable new requests and quiesce workers before a downgrade;
drain/abort pending manually attributed runs before using an older binary.
Downgrading f53 removes attribution receipts/links, not source data, but the
history loss requires explicit operational approval. Feature disablement does
not erase audit or remove checks from already attributed work. Merge, release,
deployment and feature enablement remain separate operations.
