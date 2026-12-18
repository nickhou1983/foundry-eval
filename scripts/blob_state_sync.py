"""SFI-compliant keyless Entra ID Blob snapshot sync for Container Apps evaluation state."""

import argparse
from contextlib import closing
import io
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import sys
import tarfile
import tempfile
import time


PERSISTED_ENTRIES = ("queue.sqlite3", "capture.jsonl", "tasks")


def _state_fingerprint(state: Path):
    items = []
    for name in PERSISTED_ENTRIES:
        target = state / name
        if not target.exists():
            continue
        if target.is_file():
            st = target.stat()
            items.append((name, st.st_size, int(st.st_mtime_ns)))
        elif target.is_dir():
            for child in sorted(target.rglob("*")):
                if child.is_file():
                    st = child.stat()
                    items.append((str(child.relative_to(state)), st.st_size, int(st.st_mtime_ns)))
    return tuple(items)


def build_snapshot_bytes(state: Path) -> bytes:
    with tempfile.TemporaryDirectory() as tmp_dir:
        stage = Path(tmp_dir) / "stage"
        stage.mkdir(mode=0o700)
        db_src = state / "queue.sqlite3"
        if db_src.is_file():
            db_dst = stage / "queue.sqlite3"
            with closing(sqlite3.connect(db_src, timeout=10)) as src_conn, closing(sqlite3.connect(db_dst)) as dst_conn:
                src_conn.backup(dst_conn)
            db_dst.chmod(0o600)
        capture_src = state / "capture.jsonl"
        if capture_src.is_file():
            shutil.copy2(capture_src, stage / "capture.jsonl")
        tasks_src = state / "tasks"
        if tasks_src.is_dir():
            shutil.copytree(tasks_src, stage / "tasks")
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as archive:
            for child in sorted(stage.iterdir()):
                archive.add(child, arcname=child.name)
        return buf.getvalue()


def extract_snapshot_bytes(state: Path, data: bytes) -> None:
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    state.chmod(0o700)
    allowed_prefixes = set(PERSISTED_ENTRIES)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        for member in archive.getmembers():
            parts = Path(member.name).parts
            if (not parts
                    or Path(member.name).is_absolute()
                    or ".." in parts
                    or parts[0] not in allowed_prefixes
                    or member.issym()
                    or member.islnk()):
                raise ValueError(f"Refusing unsafe archive member: {member.name}")
        archive.extractall(path=state, filter="data")
    if (state / "queue.sqlite3").is_file():
        (state / "queue.sqlite3").chmod(0o600)
    if (state / "capture.jsonl").is_file():
        (state / "capture.jsonl").chmod(0o600)


def _blob_client(blob_url: str):
    from azure.identity import DefaultAzureCredential
    from azure.storage.blob import BlobClient

    credential = DefaultAzureCredential()
    return credential, BlobClient.from_blob_url(blob_url, credential=credential)


def restore(state: Path, blob_url: str) -> bool:
    from azure.core.exceptions import AzureError, ResourceNotFoundError

    credential, client = _blob_client(blob_url)
    with credential, client:
        try:
            payload = client.download_blob(timeout=20).readall()
        except ResourceNotFoundError:
            print("blob-sync: no prior state snapshot found; starting clean.", flush=True)
            return False
        except AzureError as error:
            print(
                f"blob-sync: remote blob restore unavailable ({type(error).__name__}); "
                "continuing with local replica volume state.",
                flush=True,
            )
            return False
    extract_snapshot_bytes(state, payload)
    print(f"blob-sync: restored state snapshot ({len(payload)} bytes) -> {state}", flush=True)
    return True


def push_once(state: Path, blob_url: str) -> int:
    payload = build_snapshot_bytes(state)
    credential, client = _blob_client(blob_url)
    with credential, client:
        client.upload_blob(payload, overwrite=True, timeout=20)
    return len(payload)


def daemon(state: Path, blob_url: str, interval: float) -> int:
    stopping = False
    warned_error_type = None

    def _handle_stop(signum, _frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    last_fp = _state_fingerprint(state)
    while not stopping:
        time.sleep(max(1.0, interval))
        current_fp = _state_fingerprint(state)
        if current_fp and current_fp != last_fp:
            try:
                size = push_once(state, blob_url)
                last_fp = current_fp
                warned_error_type = None
                print(f"blob-sync: uploaded snapshot ({size} bytes)", flush=True)
            except Exception as error:
                err_name = type(error).__name__
                if err_name != warned_error_type:
                    warned_error_type = err_name
                    print(
                        f"blob-sync notice: remote snapshot skipped ({err_name}); "
                        "relying on local replica volume state.",
                        file=sys.stderr,
                        flush=True,
                    )

    final_fp = _state_fingerprint(state)
    if final_fp and final_fp != last_fp:
        try:
            size = push_once(state, blob_url)
            print(f"blob-sync: final shutdown snapshot uploaded ({size} bytes)", flush=True)
        except Exception as error:
            print(f"blob-sync shutdown notice: {type(error).__name__}", file=sys.stderr, flush=True)
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("restore", "push", "daemon"):
        cmd = sub.add_parser(name)
        cmd.add_argument("--state", type=Path, required=True)
        cmd.add_argument("--blob-url", default=os.environ.get("FOUNDRY_EVAL_STATE_BLOB_URL", ""))
        if name == "daemon":
            cmd.add_argument("--interval", type=float, default=20.0)
    args = parser.parse_args(argv)
    blob_url = (args.blob_url or "").strip()
    if not blob_url:
        print("blob-sync: FOUNDRY_EVAL_STATE_BLOB_URL not set; skipping.", flush=True)
        return 0
    state = args.state.resolve()
    if args.command == "restore":
        restore(state, blob_url)
    elif args.command == "push":
        push_once(state, blob_url)
    elif args.command == "daemon":
        return daemon(state, blob_url, args.interval)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
