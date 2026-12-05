"""Store original file locations outside the portable workspace."""
from __future__ import annotations

import datetime
import json
import os
import re
import tempfile
import uuid
from pathlib import Path

import config
import layout
import locks


def absolute_input(value: str) -> Path:
    """Keep the submitted location, even if it is a link to another file."""
    return Path(os.path.abspath(Path(value).expanduser()))


def _write_json(path: Path, data: dict) -> None:
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                     prefix=".origins-", delete=False) as f:
        temp = Path(f.name)
        try:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
            f.close()
            os.replace(temp, path)
        finally:
            f.close()
            temp.unlink(missing_ok=True)


def _config_data(home: Path) -> dict:
    path = config.config_path(home)
    if not path.exists():
        return {}
    data = _read_json(path)
    if not isinstance(data, dict):
        raise ValueError("工作台配置应为 JSON 对象。")
    return data


def _workspace_id(data: dict) -> str | None:
    key = data.get("workspace_id")
    if key is not None and (not isinstance(key, str) or not re.fullmatch("[0-9a-f]{32}", key)):
        raise ValueError("工作台配置中的 workspace_id 无效。")
    return key


def _private_path(workspace_id: str) -> Path:
    return Path.home() / ".personal-media-workspace" / "origins" / workspace_id / "media-origins.json"


def _read_json(path: Path):
    def unique_object(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError("JSON 对象含重复字段。")
            obj[key] = value
        return obj

    with path.open(encoding="utf-8") as stream:
        return json.load(stream, object_pairs_hook=unique_object)


def _valid_record(row: dict) -> bool:
    if not isinstance(row, dict):
        return False
    origin_id = row.get("origin_id")
    revision = row.get("revision")
    original = row.get("original_path")
    managed = row.get("managed_path")
    digest = row.get("content_sha256")
    recorded_at = row.get("recorded_at")
    if (not isinstance(origin_id, str) or not re.fullmatch(r"[0-9a-f]{32}", origin_id)
            or type(revision) is not int or revision <= 0
            or not isinstance(original, str) or "\0" in original or not Path(original).is_absolute()
            or not isinstance(managed, str) or not isinstance(digest, str)
            or not re.fullmatch(r"[0-9a-f]{64}", digest)
            or row.get("storage") not in ("copy", "hardlink")
            or not isinstance(recorded_at, str)):
        return False
    match = layout.MEDIA_RE.fullmatch(managed)
    if not match or match[1] != row.get("asset_id") or int(match[2]) != revision:
        return False
    try:
        return datetime.datetime.fromisoformat(recorded_at).tzinfo is not None
    except ValueError:
        return False


def _read_records(path: Path, key: str) -> dict:
    if not path.exists():
        return {"version": 1, "workspace_id": key, "records": []}
    data = _read_json(path)
    if (not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1
            or data.get("workspace_id") != key or not isinstance(data.get("records"), list)):
        raise ValueError("本机素材来源记录格式无效。")
    ids = set()
    for number, row in enumerate(data["records"], 1):
        if not _valid_record(row):
            raise ValueError(f"本机素材来源记录第 {number} 条格式无效。")
        if row["origin_id"] in ids:
            raise ValueError(f"本机素材来源记录第 {number} 条的 origin_id 重复。")
        ids.add(row["origin_id"])
    return data


def record(home: Path, asset_id: str, original_path: Path, media: dict) -> str:
    """Save the private record before the manifest can point to it."""
    with locks.root_lock(home):
        settings = _config_data(home)
        key = _workspace_id(settings)
        if key is None:
            if not config.config_path(home).is_file():
                config.init_config(home)
                settings = _config_data(home)
            key = uuid.uuid4().hex
            settings["workspace_id"] = key
            _write_json(config.config_path(home), settings)
    path = _private_path(key)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    value = {
        "asset_id": asset_id,
        "revision": media["revision"],
        "original_path": str(original_path),
        "managed_path": media["path"],
        "storage": media["storage"],
        "content_sha256": media["content_sha256"],
    }
    with locks.file_lock(path.with_suffix(".lock")):
        data = _read_records(path, key)
        previous = next((row for row in reversed(data["records"])
                         if row.get("asset_id") == asset_id
                         and row.get("revision") == media["revision"]), None)
        if (previous and isinstance(previous.get("origin_id"), str)
                and all(previous.get(k) == v for k, v in value.items())):
            return previous["origin_id"]
        origin_id = uuid.uuid4().hex
        row = {
            "origin_id": origin_id,
            **value,
            "recorded_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        }
        if not _valid_record(row):
            raise ValueError("待保存的素材来源记录格式无效。")
        data["records"].append(row)
        _write_json(path, data)
    return origin_id


def _records_by_id(key: str | None) -> dict:
    records = _read_records(_private_path(key), key)["records"] if key else []
    return {row["origin_id"]: row for row in records}


def _matching_record(by_id: dict, asset_id: str, version: dict) -> dict | None:
    media = version.get("media") or {}
    origin_id = media.get("origin_id")
    row = by_id.get(origin_id) if isinstance(origin_id, str) else None
    if (row and row["asset_id"] == asset_id and row["revision"] == version.get("revision")
            and row["managed_path"] == media.get("path") and row["storage"] == media.get("storage")
            and row["content_sha256"] == media.get("content_sha256")):
        return row
    return None


def lookup(home: Path, material: dict) -> dict:
    key = _workspace_id(_config_data(home))
    by_id = _records_by_id(key)
    asset_id = material["asset_id"]
    return {"workspace_id": key, "asset_id": asset_id,
            **{name: _matching_record(by_id, asset_id, material.get(name) or {})
               for name in ("current", "pending")}}


def current_filenames(home: Path, materials: list[dict]) -> dict[str, str]:
    """Return only the filename of each matching, visible media revision."""
    try:
        settings = _config_data(home)
        policy = settings.get("policy", {})
        if not isinstance(policy, dict) or policy.get("show_original_filename", True) is not True:
            return {}
        by_id = _records_by_id(_workspace_id(settings))
    except (OSError, ValueError):
        return {}
    names = {}
    for item in materials:
        asset_id = item["asset_id"]
        row = _matching_record(by_id, asset_id, item["current"])
        if row:
            names[asset_id] = Path(row["original_path"]).name
    return names
