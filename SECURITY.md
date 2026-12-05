# Security

## Reporting

Do not open public issues for suspected credentials or vulnerabilities. Report sensitive findings privately to the repository owner.

## Credential handling

- Use environment references for database passwords.
- Never commit `.env` files or literal passwords.
- Use read-only database accounts.
- Rotate any credential that has appeared in source, logs, configuration, or Git history.
- Prefer a managed secret store or workload identity in production.

## Repository secret remediation

If a credential is committed:

1. Revoke or rotate the credential immediately.
2. Rewrite Git history to remove the value.
3. Force-update every affected branch and remove stale pull-request refs.
4. Ask collaborators to re-clone or reset local clones.
5. Verify GitHub secret scanning and repository history.
