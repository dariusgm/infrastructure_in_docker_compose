# paperless (paperless-ngx)

Host `.82`, checkout `~/infrastructure_in_docker_compose` (deploy dir), web UI `http://192.168.178.82:8083`.
Full runbook: `paperless/README.md` on the host repo, section 7 (Updates).

## Where the version lives
- `compose.yaml`, service `paperless`: `image: ghcr.io/paperless-ngx/paperless-ngx:<tag>`
- Also check the exporter (`paperless-app-exporter`), it talks to the API and is version-independent.
- Other paperless images (`paperless-db`, `paperless-broker`, `paperless-gotenberg`,
  `paperless-tika`) are separate updates. Do not bundle them with the app update.

## Versions
- Do not record versions in this file. The pinned version is the `image:` line in `compose.yaml`
  (service `paperless`). Read it from there.
- Latest release: `gh api repos/paperless-ngx/paperless-ngx/releases/latest --jq .tag_name`.
- Release notes for each version between the pinned tag and the target:
  `gh api repos/paperless-ngx/paperless-ngx/releases/tags/<tag> --jq .body`. Check for dependency
  removals (e.g. ImageMagick), data migrations, and new required settings such as
  `PAPERLESS_ALLOWED_HOSTS`.

## Extra checks for paperless
- Migrations run on start. Watch `docker compose logs -f paperless` until the web server is up.
- Status page: Administration > System status, database, broker and consumer all OK.
- Consume folder: `findmnt /mnt/paperless-consume` must show the NAS mount. If the NAS is off, the
  consumer runs but imports nothing. That is not an update failure.
- Search: run a search for a document you know. If results are empty after the update, run
  `docker compose exec paperless document_index reindex`.
- One test upload (text PDF plus one scanned image), check OCR, delete it again.

## Rollback
Database and files are restored from the pre-update snapshot, per `backup/README.md` (Paperless
section). Restore into a stopped stack, set the old tag, deploy, verify.
