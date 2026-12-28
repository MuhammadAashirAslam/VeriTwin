# Security Policy

## Supported Versions

VeriTwin currently maintains security fixes for the latest minor release line:

| Version | Supported |
| :--- | :--- |
| `0.1.x` | Yes |
| `< 0.1.0` | No |

## Reporting a Vulnerability

Please **do not** report security vulnerabilities in public GitHub issues,
discussions, or pull requests.

Report suspected vulnerabilities privately using one of the following channels:

1. **GitHub Security Advisories (preferred):**
   [Open a private advisory](https://github.com/MuhammadAashirAslam/VeriTwin/security/advisories/new)
   on the VeriTwin repository.
2. **Maintainer Email:**
   Email `aashiraslam716@gmail.com` with the subject `[VeriTwin Security] <summary>`.

Please include:
- A clear description of the vulnerability and potential impact.
- Steps to reproduce (or a minimal proof of concept).
- Affected version(s), Python version, and operating system.
- Any suggested fix or mitigation, if known.

We aim to acknowledge reports within **72 hours**, provide an initial triage
assessment within **7 days**, and coordinate remediation and disclosure once a
fix is ready.

## Security Model & Hardening Notes

VeriTwin is designed as a **local-first testing and simulation sandbox** for AI
agents. It intentionally mirrors SaaS APIs locally using SQLite and synthetic
fixtures. Do not store real customer data, production credentials, or live
payment secrets inside VeriTwin databases or scenario files.

Key security controls built into VeriTwin:

- **Localhost Default Binding:** `veritwin up` and `veritwin ui` bind to
  `127.0.0.1:8787` by default so the server, control plane, and Web Inspector
  are not exposed to external network interfaces unless explicitly configured.
- **Secret Header Redaction in `EventJournal`:** Sensitive request headers
  (`authorization`, `proxy-authorization`, and `cookie`) are redacted before
  envelopes are stored in memory, returned from `GET /_veritwin/events`,
  broadcast over `WS /_veritwin/ws/events`, or exported to ATIF v2.0 logs.
- **Path-Traversal Guards on `/ui`:** Static asset serving under
  `/ui/{asset_path:path}` resolves paths against the bundled `ui_dist` root and
  enforces `Path.is_relative_to(dist_root)`. Traversal attempts are rejected
  with HTTP `404`.
- **Safe Fork PR Triage (`.github/workflows/pr-triage.yml`):** Automated PR
  labeling and Conventional Commit title checks run under `pull_request_target`
  with minimal permissions (`pull-requests: write`, `contents: read`) and never
  check out or execute untrusted fork code. All inspection is performed strictly
  via the GitHub REST API (`pulls.listFiles`).
- **Offline Zero-CDN Web Inspector:** The bundled React inspector UI serves all
  assets locally with zero external font or CDN requests.
- **Chaos & Prompt-Injection Isolation:** Prompt-injection rules mutate only
  local synthetic twin responses inside your test sandbox. Even so, treat
  captured traces and scenario YAML files from untrusted sources as untrusted
  data—avoid executing arbitrary `agent.command` definitions from unverified
  scenarios.
