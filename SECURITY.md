# Security policy

StockVault handles stock and money records, so security reports are taken seriously.

## Implemented protections

- Passwords hashed with PBKDF2 and unique salts.
- Session, invite and API tokens stored only as hashes.
- Role checks and token scope checks on every protected route.
- Organisation isolation on tenant records.
- Immutable stock movement ledger enforced by database triggers.
- Transactions around receiving, reserving, shipping, transferring and stocktake approval.
- Duplicate payment reference and overpayment checks.
- Login failure throttling.
- Webhook private host blocking, encrypted signing secrets and signed payloads.
- Security headers and request body limits.

## Reporting

Please open a private security advisory on GitHub when available, or contact the maintainer through the repository profile. Do not publish exploit details or real business data in a public issue.

## Operator duties

Use HTTPS, set a long random STOCKVAULT_SECRET, back up the database, restrict host access, and rotate API tokens when staff leave.
