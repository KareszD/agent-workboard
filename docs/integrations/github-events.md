# Signed Git CI evidence (operator opt-in prototype)

This optional adapter accepts GitHub-compatible signed webhook deliveries and
normalizes CI run, check run and pull request status for explicit commit links.
No GitHub account, webhook, token, external API or provider is connected by
installing it. Without a local operator configuration file the endpoint is
disabled. It never fetches a URL, accesses a repository/worktree, launches a
job, merges a PR or marks a task Done. A signed individual check succeeding
does **not** establish overall CI is green.

Primary protocol references:
- https://docs.github.com/en/webhooks/using-webhooks/validating-webhook-deliveries
- https://docs.github.com/en/webhooks/webhook-events-and-payloads

## Local configuration

The **server operator**, not a browser/runner or unrelated member, can create a
file named github-webhooks.json in the board SQLite database's trusted data
directory. Do not put it in Git or a publicly served web directory. Protect it
with owner-only permissions (POSIX mode 0600 and correct server UID, on Windows
restrict NTFS ACL to the server's service account). The reader rejects symlinks,
oversized and invalid files, and insecure POSIX file mode/owner. The database
never stores webhook secrets. The file is never returned by an API. Sample with
placeholder, not a usable secret:

    {"schema":1,"projects":{"demo":[{"alias":"demo-repo","repository_id":123456789,"full_name":"YourOrg/YourRepo","secret":"REPLACE_WITH_64_LOWERCASE_HEX_CHARACTERS"}]}}

Generate each distinct secret locally with a cryptographically secure random
generator (32 bytes, encoded as 64 lower-case hex characters). Configure that
same textual secret in the corresponding repository webhook; do not paste it
into task text, chat, source or a URL. Duplicate secrets/aliases are rejected.
Map exact repository ID and full name. A repository rename or alias change needs
explicit operator update. File configuration supports bounded multiple aliases.

For the standard self-hosted board only, the intended route is
POST /api/v1/github/webhook/{project}/{alias} with JSON content, original
bytes, X-Hub-Signature-256 (HMAC SHA-256), exact single
X-GitHub-Event, and X-GitHub-Delivery id. No bearer, cookies, browser Origin,
content encoding, transfer encoding, Expect, trailer or ambiguous security
headers, query parameters, arbitrary host or URL. Header format is checked
before consuming a body; at most eight admitted webhook bodies use the shared
server capacity with an absolute 30-second body deadline and no mutation lock
while reading. Current exact config is reloaded under final maintenance gate
after reception; removed/rotated old credentials fail closed. HMAC verification
is constant time and precedes JSON parse. Malformed,
unauthenticated or mismapped events are rejected. Only ping, workflow_run
completed, check_run completed, and selected pull_request actions are
recorded. Other valid signed actions are acknowledged as ignored.

The existing private gateway must be separately reviewed before enabling this
path: preserve exact raw request bytes/headers and forward **only** the exact
opted-in webhook route with no authorization bypass of any existing APIs,
respect all updater admission/freeze checks and historical media isolation.
No public exposure or real webhook setup has been attempted by this prototype.

## Evidence and task links

A valid signed delivery records only bounded numeric ids, full commit SHA,
safe branch label when available, status/conclusion, signed event timestamp
and received timestamp. No payload, signature, secret, body text, arbitrary
URL, sender identity or file path is persisted. Delivery ids and original body
digests deduplicate replays; duplicate body with a different delivery header
does not create another record. A stored delivery id with conflicting content
is rejected. History is bounded; saturation fails closed, not automatic
eviction. Out-of-order events remain history and are not overwritten on arrival.

Scoped read:
- GET /api/v1/projects/{project}/oversight/git lists configured aliases (not
  credentials or full names), bounded signed records, and provider live status
  unknown. A ping proves authenticated delivery only, not CI or current
  connection health.
- PATCH /api/v1/projects/{project}/oversight/git/{task_id} (owner/admin) links
  exact repository_alias, commit_sha (full object id), optional pr_number.
  The immutable link binds repository ID, not just alias; rebinding an alias
  cannot silently attach older CI from a different repository.
- GET /api/v1/projects/{project}/oversight/git/{task_id} shows exact link and
  matching authenticated event records, sorted by source event time. No
  unrelated commit or PR number is represented as task CI. No write operation
  changes the task workflow, owner review, lease, or automatic provider state.

Source is explicitly github_compatible_signed_delivery: it is authenticated
using the local webhook secret, not an independent online GitHub API read or
provider attestation. The operator owns trust in the secret and its
distribution. A branch label is inert metadata, not a local worktree path. Sensitive
credential/lease-shaped branch metadata is omitted, and the selected HMAC
secret cannot be stored as a commit SHA.
Existing checkpoint/lease branches and evidence remain the source of the task's
actual work. Agent-reported evidence and authenticated event records stay
separate. Show both truthfully in the future UI; use actual CI requirements
and explicit owner acceptance, never infer overall passing status from one event.

## Integration gates

The separate additive schema (workboard_git_deliveries,
workboard_git_task_links) must be migrated and rolled back with the managed
updater in the final integrated release. The minimal HTTP route uses the
existing serialized maintenance gate and denies frozen mutations. New webhook
records create an existing board event to wake bounded waiters without a model
call; they do not themselves claim work or launch a workflow. Merge after
oversight only, preserve member auth, review gates, sharing rules, and private
media fences. The exact branch has passed synthetic HMAC/replay/scope/maintenance
tests only; actual remote GitHub delivery, private gateway ingress, owner
configuration UX, cross-provider Git integrations and full CI approval policy
remain future integration/review tasks.
