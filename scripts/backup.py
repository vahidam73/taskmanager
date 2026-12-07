"""Run from the Compose project directory during a maintenance window."""
import argparse
from datetime import datetime, timedelta, timezone
from pathlib import Path
import subprocess


def compose(*args, **kwargs):
    return subprocess.run(["docker", "compose", *args], check=True, **kwargs)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    args.directory.mkdir(parents=True, exist_ok=True)
    running = compose("ps", "--status", "running", "--services", capture_output=True, text=True)
    if "backend" in running.stdout.splitlines():
        parser.exit(1, "Stop the backend before taking a consistent database and attachment backup.\n")
    now = datetime.now(timezone.utc)
    retention = compose(
        "exec", "-T", "db", "psql", "-XAt", "-U", "bale", "-d", "bale", "-c",
        "SELECT backup_retention_days FROM system_state WHERE id = 1",
        capture_output=True, text=True,
    )
    cutoff = now - timedelta(days=int(retention.stdout.strip()))
    final = args.directory / now.strftime("bale-%Y%m%dT%H%M%SZ")
    temporary = final.with_suffix(".partial")
    temporary.mkdir(mode=0o700)
    with (temporary / "database.dump").open("xb") as dump:
        compose("exec", "-T", "db", "pg_dump", "-Fc", "-U", "bale", "-d", "bale", stdout=dump)
    with (temporary / "attachments.tar.gz").open("xb") as files:
        compose("run", "--rm", "--no-deps", "-T", "backend", "tar", "-czf", "-", "-C", "/data/files", ".", stdout=files)
    temporary.rename(final)
    for backup in args.directory.glob("bale-*"):
        if backup.is_symlink() or not backup.is_dir():
            continue
        try:
            created = datetime.strptime(backup.name, "bale-%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if created < cutoff:
            members = [backup / "database.dump", backup / "attachments.tar.gz"]
            if set(backup.iterdir()) == set(members) and all(file.is_file() and not file.is_symlink() for file in members):
                for file in members:
                    file.unlink()
                backup.rmdir()
    print(final)


if __name__ == "__main__":
    main()
