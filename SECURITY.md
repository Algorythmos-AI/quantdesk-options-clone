# Security

quantdesk-research holds no credential, reaches no network host and places no order. Its inputs are read-only copies
of production backups; its outputs are reports of numbers and codes.

Report a vulnerability privately to the repository owner (`skalaliya`) through GitHub's private vulnerability
reporting, not in an issue or pull request. Include no key, account number or symbol in the report.

Supported: the `integration` and `main` branches.

Controls: hash-locked requirements; gitleaks in pre-commit and CI; Trivy and an SBOM on every image; the image runs as
a non-root user; the replay loader verifies every input file's sha256 and refuses unlisted files, non-SIP and non-OPRA
feeds, naive timestamps and out-of-session data.
