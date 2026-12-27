# Pair a local machine safely

A human member can request a short-lived, one-time machine pairing code from
Workboard. A paired machine receives its own project-scoped Agent credential,
not the human's browser credential or an administrator's bearer.

## 1. Redeem once on the selected machine

Use the board address you trust. Choose a **new**, absolute token-file path in
a private user-owned directory outside every Git checkout. On Windows, a
private folder under your own local application-data directory is appropriate;
on Unix the parent directory must be owned by you and mode 0700.

```text
python boardctl.py --url https://your-board.example pairing redeem --save-token /absolute/private/runner.token
```

The command asks for the pairing code through hidden terminal input. An
operator-controlled secret source may instead provide one code through
stdin by adding `--code-stdin`. Never place the code on a command line,
in a prompt, or in your shell history. Do not copy it into an environment
configuration or repository.

The returned machine bearer is **not printed**. Windows saves it with
current-user DPAPI encryption; Unix uses an owner-only file (0600) in the
private directory. The file is bound to the exact board URL and project.
Keep it on the machine that redeemed it. DPAPI files cannot simply be
copied to another user's Windows account. The command does not enroll,
approve, enable or launch a worker.

If the command reports an uncertain redemption, inspect the human member's
credentials in the board before creating another code. A lost response can
mean a child credential was issued; revoke that orphaned credential. A code
is single-use and expires quickly. The CLI will not retry it automatically.

## 2. Use the protected file

Set the same board URL whenever using the file:

```text
python boardctl.py --url https://your-board.example --token-file /absolute/private/runner.token me
```

Alternatively provide the **path**, not the token, in BOARD_TOKEN_FILE and
the trusted URL in BOARD_URL. The project is inferred from the protected
file unless you explicitly supply its matching ID. Do not set BOARD_TOKEN
at the same time. The ordinary environment-token workflow still works for
legacy and separately provisioned credentials.

Register this exact paired runner explicitly, using another private state
file:

```text
python boardctl.py --url https://your-board.example --token-file /absolute/private/runner.token runner register --state /absolute/private/runner.json --participate
```

The paired machine label and kind are inferred; explicit label/kind overrides
must match the approved pairing. A T3 machine also needs its trusted
`--t3`, `--base-dir`, `--workflow` and `--configured` settings exactly as
described in the T3 setup guide. The machine is pending until approved by
the appropriate board owner. Presence/readiness is not a launch or approval.

## 3. Shared machine consent

A paired machine is private to its member by default. The owning human can
configure a broader sharing policy if desired; the local machine must then
acknowledge that exact generation of the policy before shared use.

Read the machine's status:

```text
python boardctl.py --url https://your-board.example --token-file /absolute/private/runner.token runner status --state /absolute/private/runner.json
```

Review the current `runner.sharing` policy and its generation. For example,
after reviewing generation 3:

```text
python boardctl.py --url https://your-board.example --token-file /absolute/private/runner.token runner sharing-consent --state /absolute/private/runner.json --generation 3 --allow
```

The command presents the exact mode, member allowlist, unattributed-task
option and generation in the **local terminal**. Type ALLOW only if you
agree. It refuses noninteractive approval. To withdraw consent use
`--deny` instead; no additional confirmation is required. Denial updates
local state before attempting the server mutation. A changed policy
invalidates the previous generation. Presence heartbeat and ordinary
registration never grant sharing consent.

Pausing admission or withdrawing shared permission prevents new shared work.
Existing exact fenced leases are not silently revoked; the owner and local
operator can arrange safe handoff. Explicit T3 stop is a separate action.

To remove the machine permanently, revoke its child credential in Workboard.
Revoking the parent credential or member grant also invalidates the child.
Deleting a local token file alone does not revoke the server credential.
