import json
import msvcrt
import os
import re
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any


class RuntimeStore:
    def __init__(self, base_dir: str) -> None:
        self.base_dir = Path(base_dir)
        self.assets_dir = self.base_dir / "assets"
        self.events_path = self.base_dir / "events.jsonl"
        self._lock = threading.RLock()
        self.assets_dir.mkdir(parents=True, exist_ok=True)

    def _asset_filename(self, asset: str) -> str:
        cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", (asset or "").strip())
        return (cleaned or "UNKNOWN") + ".json"

    def _asset_path(self, asset: str) -> Path:
        return self.assets_dir / self._asset_filename(asset)

    def _asset_lock_path(self, asset: str) -> Path:
        return self.assets_dir / (self._asset_filename(asset) + ".lock")

    @contextmanager
    def _asset_interprocess_lock(
        self,
        asset: str,
        *,
        timeout_seconds: float = 2.0,
        poll_seconds: float = 0.05,
    ) -> Iterator[None]:
        lock_path = self._asset_lock_path(asset)
        self.assets_dir.mkdir(parents=True, exist_ok=True)

        with lock_path.open("a+b") as handle:
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"0")
                handle.flush()

            deadline = time.time() + max(0.1, timeout_seconds)

            while True:
                try:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if time.time() >= deadline:
                        raise TimeoutError(f"timed out waiting for runtime lock: {lock_path}") from exc
                    time.sleep(max(0.01, poll_seconds))

            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)

    def _should_retry_replace(self, exc: OSError) -> bool:
        return isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in {5, 32}

    def load_asset_state(self, asset: str) -> dict[str, Any]:
        path = self._asset_path(asset)
        if not path.exists():
            return {}

        with self._lock:
            with self._asset_interprocess_lock(asset):
                try:
                    raw = path.read_text(encoding="utf-8")
                    parsed = json.loads(raw) if raw.strip() else {}
                    return parsed if isinstance(parsed, dict) else {}
                except Exception:
                    return {}

    def save_asset_state(self, asset: str, state: dict[str, Any]) -> None:
        path = self._asset_path(asset)
        temp_path = path.with_name(
            f"{path.stem}.{os.getpid()}.{threading.get_ident()}.tmp"
        )
        payload = json.dumps(state, ensure_ascii=True, indent=2, sort_keys=True) + "\n"

        with self._lock:
            self.assets_dir.mkdir(parents=True, exist_ok=True)
            with self._asset_interprocess_lock(asset):
                temp_path.write_text(payload, encoding="utf-8")

                last_error: OSError | None = None
                for _ in range(8):
                    try:
                        os.replace(temp_path, path)
                        last_error = None
                        break
                    except OSError as exc:
                        if not self._should_retry_replace(exc):
                            raise
                        last_error = exc
                        time.sleep(0.05)

                if last_error is not None:
                    raise last_error

                temp_path.unlink(missing_ok=True)

    def append_event(self, event_type: str, payload: dict[str, Any]) -> None:
        event = {
            "ts": round(time.time(), 3),
            "type": event_type,
            **payload,
        }

        with self._lock:
            self.base_dir.mkdir(parents=True, exist_ok=True)
            self.events_path.parent.mkdir(parents=True, exist_ok=True)
            with self.events_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(event, ensure_ascii=True, sort_keys=True) + "\n")
