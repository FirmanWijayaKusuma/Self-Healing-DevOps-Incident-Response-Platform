# infra/secrets

Local secret files for Docker Compose. **Everything in this folder except this README is git-ignored**
(`.gitignore`: `infra/secrets/*`, `!infra/secrets/README.md`). Never commit a file from here, and never paste its
content into an issue, a chat or a log.

## `alertmanager-ingest-token`

The API token Alertmanager (Compose profile `demo`) sends to core-api as `Authorization: Bearer <token>` on
`POST /api/v1/alerts/alertmanager`. It must belong to a user with role **INGEST**: that role may create incidents
and nothing else (it cannot read incidents or approve anything). The file is mounted read-only at
`/etc/alertmanager/secrets/ingest-token` and read by Alertmanager on every notification
(`http_config.authorization.credentials_file`), so the token never appears in `alertmanager.yml`, in
`docker compose config` or in the environment.

Create it without printing the token. PowerShell, from the repository root, with core-api's database running
(`docker compose -f infra/docker-compose.yml --profile demo up -d postgres redis`):

```powershell
$t = (docker compose -f infra/docker-compose.yml --profile demo run --rm core-api create-token --user alertmanager --name alertmanager --expires-days 90 2>$null)[0]
Set-Content -NoNewline -Path infra/secrets/alertmanager-ingest-token -Value $t
Remove-Variable t
```

- `create-token` prints the token on its first output line only; `[0]` keeps that line, and `2>$null` drops the
  log output. Nothing is written to the console.
- The user `alertmanager` is created with its role on first use. If it does not exist yet, add `--role INGEST`
  to the first command. For an existing user `--role` may be left out (a token never changes the role).
- `-NoNewline`: the file holds exactly the token. Alertmanager trims surrounding whitespace anyway.
- bash: `docker compose -f infra/docker-compose.yml --profile demo run --rm core-api create-token --user
  alertmanager --name alertmanager --expires-days 90 2>/dev/null | head -n 1 | tr -d '\n' >
  infra/secrets/alertmanager-ingest-token`.
- Linux: Alertmanager runs as `nobody` (uid 65534) and must be able to read the file. The default mode 0644 works;
  with `chmod 600`, also `chown 65534` it.

If `Set-Content` fails with "access denied" or similar, Docker Desktop has already created a directory with that
name: see the table below. Check that the file is there without showing it: `(Get-Item infra/secrets/alertmanager-ingest-token).Length`
(47 for a token). If the token was ever shown (terminal, screen share, screenshot), revoke it with
`revoke-token --prefix <first 8 characters>` (see `list-tokens`), create a new one as above and restart
Alertmanager: `docker compose -f infra/docker-compose.yml --profile demo restart alertmanager`.

### When the file is missing or the token is wrong

| Symptom | Cause | Fix |
|---------|-------|-----|
| Docker Desktop: `alertmanager` keeps restarting (`docker compose ... ps`); its log says `infra/secrets/alertmanager-ingest-token is missing, empty, unreadable or a directory` | The file did not exist at `up`, so Docker Desktop created an empty **directory** with that name (it does this for every missing bind source). The start-up check refuses to run without a token file | Remove the empty directory (`Remove-Item infra/secrets/alertmanager-ingest-token`; it holds nothing), create the file as above, then `docker compose -f infra/docker-compose.yml --profile demo up -d alertmanager` |
| Docker Engine on Linux: `up` fails with `bind source path does not exist: ...infra/secrets/alertmanager-ingest-token` | The file does not exist; the mount has `create_host_path: false` | Create the file as above, then run `up` again |
| The same restart loop with an existing file | The file is empty, or (Linux) not readable by uid 65534 | Create the token again, or fix the mode / owner |
| Alerts fire in Prometheus (http://localhost:9090/alerts) and Alertmanager (http://localhost:9093), but no incident appears; `docker compose ... logs alertmanager` shows `Notify for alerts failed` with `unexpected status code 401` | Wrong content, or the token is revoked or expired | Create a new token as above and `restart alertmanager` |
| The same, with `unexpected status code 403` | The token's user is not INGEST (or ADMIN) | Use a token of an INGEST user (`--user alertmanager`) |

Alertmanager keeps the alerts and retries; once the token works, the next notification (at most
`group_interval`, 30 s) creates the incidents. core-api deduplicates per alert episode, so retries never create
duplicates.
