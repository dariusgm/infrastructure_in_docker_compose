# Backup of the NAS folders to Internxt Drive, with a web page for progress and speed.
# The rclone binary (1.73 has the internxt backend) is copied from the official rclone image,
# so nothing is installed on the host.
FROM docker.io/rclone/rclone:1.73.0 AS rclone

FROM docker.io/library/python:3.14-slim-trixie

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    RCLONE_CONFIG=/config/rclone/rclone.conf \
    NAS_BACKUP_LOG_DIR=/state \
    TZ=Europe/Berlin

COPY --from=rclone /usr/local/bin/rclone /usr/local/bin/rclone

COPY requirements.txt /opt/nas-backup/requirements.txt
RUN pip install --no-cache-dir -r /opt/nas-backup/requirements.txt

# The container runs as root. Docker runs rootless on this host, so files it writes to the
# bind mounts belong to the host user, not to root.
COPY nas_backup.py manifest.py control.py worker.py web.py entrypoint.sh /opt/nas-backup/

# Web page (behind nginx with a login) on port 8092, and the worker that does the transfers.
EXPOSE 8092
ENTRYPOINT ["/opt/nas-backup/entrypoint.sh"]
CMD ["serve"]
