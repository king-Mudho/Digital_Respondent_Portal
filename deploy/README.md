# Deployment scripts

Mirrors the sibling ABI project's `deploy/` layout and conventions (same VPS, same
lessons about Certbot ownership of the `:443` block -- see that project's
`docs/PRODUCTION_ARCHITECTURE.md` "The 127.0.0.1 lesson", which applies unchanged here).

| File | Purpose |
|---|---|
| `setup-server.sh` | One-time provisioning: Redis, the `agribiz-drp` system user, `/srv/agribiz-drp/` directories. Idempotent. |
| `deploy.sh` | Build and (re)start the app: installs deps, migrates, collects static, builds the frontend, restarts all four systemd services, validates/installs nginx, runs health checks. Run for every deploy after the first. |
| `backup.sh` | `pg_dump` of `drp_prod`, gzip-compressed, rotated; plus an archive of `backend/private_data` only when it changed since the last archive, skipped if it would leave under `DRP_BACKUP_MIN_FREE_GB` free. Run by `drp-backup.timer` every 4 hours and by `deploy.sh` before migrating. |
| `rollback.sh` | Roll back the frontend release and/or backend commit; optional (confirmed, destructive) database restore. |
| `gunicorn.conf.py` | Gunicorn config -- 1 worker, 2 threads, tuned for this VPS now running two full app stacks (see `docs/27_AGENT_EXECUTION_PLAN.md` Phase 10). |
| `env-templates/*.env.production` | `.env` templates with placeholder secrets -- never commit the filled-in files. |

See the repository root `docs/DEPLOYMENT.md` for the full walkthrough (server details, DNS,
SSL, the four systemd units including Celery worker + Beat, troubleshooting).

## Backup & restore

```bash
sudo bash /srv/agribiz-drp/deploy/backup.sh
sudo bash /srv/agribiz-drp/deploy/rollback.sh --restore-db /srv/agribiz-drp/backups/drp-<timestamp>.sql.gz
```

The <=4-hour RPO is met by `systemd/drp-backup.timer` (every 4 hours). Offsite copies to
Google Drive start once `configure-offsite-backup.sh` has been run (needs the PI's Google
sign-in).
