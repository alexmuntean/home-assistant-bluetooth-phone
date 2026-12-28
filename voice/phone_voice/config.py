import copy
import re
import tomllib
from pathlib import Path

DEFAULT_PATH = Path("~/.config/phone-voice/config.toml").expanduser()
EXAMPLE = Path(__file__).parent.parent / "config.example.toml"


class ConfigError(Exception):
    pass


def load(path: Path = DEFAULT_PATH, profile: str = "") -> dict:
    """The example file holds the defaults; the user's file overrides them, and a profile, such as another company, overrides that."""
    config = tomllib.loads(EXAMPLE.read_text())
    if path.exists():
        config = merge(config, tomllib.loads(path.read_text()))
    elif path != DEFAULT_PATH:
        raise ConfigError(f"{path} does not exist")
    if profile:
        file = path.parent / "profiles" / f"{profile}.toml"
        if not re.fullmatch(r"[a-z0-9_-]{1,40}", profile) or not file.exists():
            raise ConfigError(f"unknown profile: {profile[:40]}")
        config = merge(config, tomllib.loads(file.read_text()))
    return config


def merge(base: dict, changes: dict) -> dict:
    result = copy.deepcopy(base)
    for name, value in changes.items():
        if name not in base:
            raise ConfigError(f"unknown setting: {name}")
        if isinstance(base[name], dict) != isinstance(value, dict):
            raise ConfigError(f"wrong type for setting: {name}")
        result[name] = merge(base[name], value) if isinstance(value, dict) else value
    return result


def key(config: dict) -> str:
    path = Path(config["key_file"]).expanduser()
    if not path.exists() or not (value := path.read_text().strip()):
        raise ConfigError(f"no OpenAI key in {path}")
    if path.stat().st_mode & 0o077:
        raise ConfigError(f"{path} can be read by other users; run: chmod 600 '{path}'")
    return value
