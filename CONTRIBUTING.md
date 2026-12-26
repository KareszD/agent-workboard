# Contributing

We welcome small, reviewable improvements that make the human-agent loop easier
to operate. Keep one task scoped to a coherent user benefit.

1. Fork and clone the repository.
2. Run with Python 3.11+ (the application has no required third-party Python
   packages). Follow the quickstart in [README.md](README.md).
3. Use a disposable database for development, never a live workboard. Do not copy
   real task dumps, production URLs, access tokens or user information into tests.
4. Run `python -m unittest discover -s tests -v` before proposing changes.
5. For UI changes, verify desktop and a narrow mobile viewport; for API or CLI
   changes, exercise the actual client-to-server path and verify denied cases.
6. Describe the user-visible result, compatibility changes, test evidence,
   limitations and any migration/rollback considerations in the pull request.

## Project principles

- Server-side transactions are the authority for claims, leases, dependencies
  and file locks; never rely only on a disabled button.
- Humans control approvals, agent access and permissions. A claim is a
  coordination promise, never a guarantee of tool privileges or sandbox safety.
- Prefer compact machine-readable results, stable contracts and actionable
  failures over instructions for agents to scrape changing HTML.
- Preserve history and handle interruption without silently marking work done.
- Keep setup reproducible, defaults private, user state durable and code portable.
- Add a dependency only when its ongoing maintenance cost is justified.

Contributions are licensed under the [MIT License](LICENSE).
