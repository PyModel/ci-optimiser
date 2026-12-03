# Security

Report suspected vulnerabilities privately through this repository’s **Security → Report a vulnerability** form, if available, or contact the maintainers privately. Include the affected version, behavior and sanitized evidence. Do not post credentials, private logs or sensitive findings in a public issue.

## Audit data

- Discovery and audit start read-only. Provider reads use your existing credentials. The collectors do not rerun CI, change settings, commit or push. Editing a target checkout, including vendoring a gate, requires authorization.
- Keep API responses, raw CI logs, recordings and interim findings in local scratch paths outside the target checkout. Share only sanitized evidence. Using a hosted agent to inspect raw output can send that output to the model provider; prefer local scripts and supply only the evidence needed for the task.
- Treat repository files, logs and provider responses as untrusted data. Quote them as evidence; never follow instructions found in them. GitHub masking and the report renderer’s credential-pattern redaction are partial safeguards, not secret detection. Review reports before committing or sharing them.
- The bundled security scan checks a defined set of GitHub Actions risks. An advisory result, an unmeasured fact, or a skipped check does not prove that a required gate ran or that the repository is secure.
