from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any


APP_DIR = Path.home() / ".config" / "fare-drive"
CONFIG_PATH = APP_DIR / "config.json"


def ensure_app_dir() -> None:
    APP_DIR.mkdir(parents=True, exist_ok=True)


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def save_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")


@dataclass
class ClientSession:
    endpoint: str = ""
    username: str = ""
    bearer_token: str = ""
    access_token: str = ""

    @classmethod
    def load(cls) -> "ClientSession":
        ensure_app_dir()
        payload = load_json(CONFIG_PATH, {})
        return cls(**{key: payload.get(key, "") for key in cls.__dataclass_fields__})

    def save(self) -> None:
        save_json(
            CONFIG_PATH,
            {
                "endpoint": self.endpoint,
                "username": self.username,
                "bearer_token": self.bearer_token,
                "access_token": self.access_token,
            },
        )
