# nas-backup

Copies NAS folders to Internxt Drive with rclone. The tool is Python; rclone 1.73 comes from the
official image. The host needs only Docker.

- Copy only: files deleted on the NAS stay on Internxt. Old versions are not removed automatically.
- `--size-only`: Internxt has no checksums and cannot set modification times, so this is the only
  way to skip files that are already uploaded. Changed files with the same size are not detected.
- Runs one folder after another. A lock file stops two runs at the same time.

## Files

| File | Purpose |
| --- | --- |
| `Dockerfile` | Image `infrastructure-nas-backup:1`: Python 3.14 slim, rclone 1.73.0 from `rclone/rclone`. |
| `nas_backup.py` | The tool: `check`, `plan`, `run`, `loop`. Standard library only. |
| `test_nas_backup.py` | Unit tests. No rclone or network needed. |

## Build and test

```bash
cd nas-backup
docker build -t infrastructure-nas-backup:1 .
docker run --rm -v "$PWD":/src:ro -w /src --entrypoint python3 infrastructure-nas-backup:1 -m unittest -v test_nas_backup
```

## Setup (once)

1. Create the rclone remote inside the container. The config is saved in `${DATA_DIR}/nas-backup/rclone`
   on the host. rclone stores the password obscured, not encrypted, so keep that directory private
   (`chmod 700`):
   ```bash
   mkdir -p "${DATA_DIR}/nas-backup/rclone" "${DATA_DIR}/nas-backup/state"
   docker run --rm -it \
     -v "${DATA_DIR}/nas-backup/rclone:/config/rclone" \
     --entrypoint rclone infrastructure-nas-backup:1 config
   ```
   Create a remote named `internxt` of type `internxt`, and enter the login. Use the same name
   for `NAS_BACKUP_REMOTE` below (default `internxt`).
2. Check the login and what would be uploaded. Nothing is sent by `plan`:
   ```bash
   docker run --rm \
     -v "${DATA_DIR}/nas-backup/rclone:/config/rclone" \
     -v "${DATA_DIR}/nas-backup/state:/state" \
     -e NAS_BACKUP_SOURCES="/mnt/immich-originals/1:/mnt/immich-originals/2:/mnt/immich-originals/3" \
     -v /mnt/immich-originals/1:/mnt/immich-originals/1:ro \
     -v /mnt/immich-originals/2:/mnt/immich-originals/2:ro \
     -v /mnt/immich-originals/3:/mnt/immich-originals/3:ro \
     infrastructure-nas-backup:1 check
   ```
   Replace `check` with `plan` for the dry run. The same mounts work for `run` and `loop`.
3. Real backup: use `run` for one pass, or `loop` (the image default) for a backup every day.
   Logs go to `${DATA_DIR}/nas-backup/state`, one file per folder and run.

## Compose (to do)

The service is not in `compose.yaml` yet. It needs the NAS mounts from above, the config
directory, the state directory and the environment, and goes in once the first test upload has
worked.

## Login renewal

The Internxt token in `rclone.conf` expires. The sidecar keeps it valid:

- Once a day, while no pass runs (also when the worker is stopped), it runs `rclone config reconnect`
  with the stored login and checks it with `rclone about`.
- When Internxt answers 401 during a pass, the pass runs the same renewal, starts a new rclone session
  and continues with the file that failed. A second 401 right after a renewal stops the pass.
- Three failed renewals in a row (daily or in a pass) set the error shown on the page. A successful
  renewal clears it. To investigate, run `rclone config reconnect internxt:` in the container by hand
  (see "Setup").

## Settings (environment variables)

| Variable | Default | Meaning |
| --- | --- | --- |
| `NAS_BACKUP_SOURCES` | (required) | NAS folders, separated by `:`. Each folder name must be unique. |
| `NAS_BACKUP_REMOTE` | `internxt` | rclone remote name. |
| `NAS_BACKUP_DEST` | `nas-backup` | Folder on Internxt; each source goes into `<dest>/<folder name>`. |
| `NAS_BACKUP_BWLIMIT` | `550k` | Upload limit. 5 Mbit/s is about 625 KiB/s. Schedules work too, e.g. `08:00,550k 23:00,off`. |
| `NAS_BACKUP_TRANSFERS` | `1` | Parallel uploads. Keep at 1 on a slow line. |
| `NAS_BACKUP_CHECKERS` | `1` | Parallel comparisons. One at a time while the Internxt rate limit is an issue. |
| `NAS_BACKUP_RETRIES` | `5` | Extra attempts per file on other errors, waiting 2, 4, 8 ... up to 60 seconds. A rate limit from Internxt is not counted here: the pass waits instead (1, 2, 4, 8 minutes, then 8 minutes, each with up to 1 minute of jitter). |
| `NAS_BACKUP_MANIFEST_PUSH_SECONDS` | `3600` | Longest time between two pushes of the manifest to Internxt during a folder. The push runs after a batch. A crash then leaves a manifest at most this old on Internxt. 0 pushes after every batch. |
| `NAS_BACKUP_EXCLUDES` | Synology thumbnails and recycle bins, `.DS_Store`, `Thumbs.db`, `*.tmp` | Comma-separated rclone patterns. |
| `NAS_BACKUP_INTERVAL_SECONDS` | `86400` | Pause between backups in `loop`. |
| `NAS_BACKUP_LOG_DIR` | `/state` in the image | Log files and the lock file. |
| `RCLONE_CONFIG` | `/config/rclone/rclone.conf` in the image | rclone config file. |

## Open points

- The time: 3 TB at 5 Mbit/s takes about 55 days at full speed, so expect two months or more.
- Upload limit per file: Internxt documents 5 GB per file for its CLI and WebDAV. Check whether the
  rclone backend has the same limit before the first run; files over the limit fail and are logged.
- Re-runs: a February 2026 rclone forum report describes the Internxt backend not seeing existing
  files in subdirectories after a first sync. Test a second run on a small folder before using it
  for the full NAS.
- Two-factor login: if the account uses 2FA, check that `check` works before relying on it.

## Web page and sidecar (`web.py`, `worker.py`)

The container runs two processes: `worker.py` does the transfers, `web.py` serves the page on
port 8092. `entrypoint.sh` starts both. Other arguments run the command line tool, e.g.
`docker run ... infrastructure-nas-backup:1 plan`.

The page shows, per folder, how many files the manifest lists against the files found on the
NAS. It also shows the current speed (from the schedule or a temporary override), the schedule
(Berlin time, editable), and Start and Stop. A speed of 0 pauses the running upload; Stop ends
the pass. Batches that are not finished are uploaded again on the next pass.

The page has no login. Put it behind nginx with the same `htpasswd` as `buchindex-web`. Add this
to `buchindex-web/nginx.conf` (a server block like the others) and publish the port on the
`buchindex-web` service:

```nginx
server {
    listen 8088;
    auth_basic "nas-backup";
    auth_basic_user_file /etc/nginx/htpasswd;
    location / {
        proxy_pass http://nas-backup:8092;
        proxy_set_header Host $host;
    }
}
```

```yaml
# buchindex-web: ports
      - "${HOST_IP}:8088:8088"

# new service (no published ports; only nginx reaches it on the default network)
  nas-backup:
    build: ./nas-backup
    image: infrastructure-nas-backup:1
    pull_policy: build
    restart: unless-stopped
    logging: *logging
    environment:
      NAS_BACKUP_SOURCES: "darius=/mnt/immich-originals/1:ela=/mnt/immich-originals/2:jaron=/mnt/immich-originals/3"
      NAS_BACKUP_REMOTE: internxt
      NAS_BACKUP_BWLIMIT: "07:00,80k 23:00,off"
      NAS_BACKUP_INTERVAL_SECONDS: "604800"
    volumes:
      - ${DATA_DIR}/nas-backup/rclone:/config/rclone
      - ${DATA_DIR}/nas-backup/state:/state
      - /mnt/immich-originals/1:/mnt/immich-originals/1:ro
      - /mnt/immich-originals/2:/mnt/immich-originals/2:ro
      - /mnt/immich-originals/3:/mnt/immich-originals/3:ro
    expose:
      - "8092"
```

The page is then at `http://<HOST_IP>:8088/`. Use `rclone config` in the container once more if
the remote was not created on the host yet (see "Setup").

Speed and schedule: the schedule is stored in `${DATA_DIR}/nas-backup/state/control.json` once it
is saved on the page; "Reset schedule" falls back to `NAS_BACKUP_BWLIMIT`. A temporary override
expires by itself. Changes apply within a few seconds, also to a transfer that is running.
