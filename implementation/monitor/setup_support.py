"""Read this installation's non-secret settings for setup/verification commands."""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path


def apply_install_settings(root: Path) -> dict:
    path = root / "install-settings.json"
    if not path.exists():
        return {}
    settings = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(settings, dict):
        raise ValueError("Installation settings must be a JSON object.")
    mappings = {"archive_root": "LOCAL_CONTENT_MONITOR_ARCHIVE_DIR",
                "state_dir": "LOCAL_CONTENT_MONITOR_STATE_DIR",
                "node_path": "LOCAL_MONITOR_NODE_PATH",
                "expected_bot_id": "LOCAL_MONITOR_GROK_BOT_ID",
                "device_id": "LOCAL_CONTENT_MONITOR_DEVICE_ID"}
    for key, environment in mappings.items():
        value = settings.get(key)
        if value:
            os.environ.setdefault(environment, str(value))
    if settings.get("auto_refresh_ths"):
        os.environ.setdefault("LOCAL_MONITOR_THS_BROWSER_REFRESH", "1")
    return settings


def private_write(path: Path, text: str) -> None:
    """Restrict an empty temporary file before writing any private content."""
    from platform_support import prepare_private_output
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, name = tempfile.mkstemp(prefix=".setup-", dir=path.parent)
    temporary = Path(name)
    try:
        prepare_private_output(temporary, fd=fd)
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as stream:
            fd = -1
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        if fd != -1:
            os.close(fd)
        temporary.unlink(missing_ok=True)
