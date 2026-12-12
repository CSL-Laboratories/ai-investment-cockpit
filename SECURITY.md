# Security Policy

Please do not report a suspected vulnerability in a public issue, pull request, or
discussion. Report it privately using one of the two methods below.

## Reporting a Vulnerability

1. **GitHub Private Vulnerability Reporting:** Open this repository's **Security** tab
   and choose **Report a vulnerability** (once enabled by the repository Owner).
2. **Security Mailbox:** Email `contact@csl-laboratories.com` (canonical RFC 9116 record:
   `https://csl-laboratories.com/.well-known/security.txt`).

Include what you can of:

- the commit tested (`git rev-parse HEAD`);
- the operating system and Python build (`python -VV`);
- minimal reproduction steps or a failing test;
- impact and required attacker preconditions.

Acknowledgement and coordinated-disclosure response windows follow the Owner-confirmed
CSL Laboratories SLA documented in `CSL-Laboratories/recursion/SECURITY.md`.

Please do not test against live brokerage accounts or other people's machines, and do
not include real API keys, brokerage credentials, or OS keyring entries in a report.

## Scope

In scope: `ai-investment-cockpit` code and checkers enforcing the paper-first safety
invariants (`Mode.read_only` boot floor, single `OrderGateway` path, deterministic risk
checks, keyring secret custody, paper-only broker host allowlist, and untrusted MCP
output hardening).

Out of scope: third-party brokerage or market-data provider services (report directly to
the provider) and issues belonging to `CSL-Laboratories/recursion` (report via that
repository's security policy or `contact@csl-laboratories.com`).
