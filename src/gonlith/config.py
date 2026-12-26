# Gonlith 설정 로더: 패키지 기본값 위에 데이터 폴더의 config.toml을 덮어 읽고 데이터 폴더 위치를 정한다
import json
import os
import tomllib
from importlib.resources import files
from pathlib import Path

from platformdirs import user_data_path

HOME_ENV = "GONLITH_HOME"
SPACE_ENV = "GONLITH_SPACE"
APP_NAME = "gonlith"
DEFAULTS_RESOURCE = "defaults.toml"
USER_CONFIG_FILE = "config.toml"
WEIGHTS_FILE = "weights.bin"
FILE_BUSY_ERRORS = (PermissionError,) if os.name == "nt" else ()


def data_home():
    configured = os.environ.get(HOME_ENV)
    return Path(configured).expanduser() if configured else user_data_path(APP_NAME)


def semantic_model_dir(home, settings):
    return Path(home) / settings["semantic"]["models_dir"] / settings["semantic"]["model"]


def semantic_removal_marker(home, settings):
    folder = semantic_model_dir(home, settings)
    return folder.with_name(f"{folder.name}.removed")


def semantic_installed(home, settings):
    weights = semantic_model_dir(home, settings) / WEIGHTS_FILE
    return weights.is_file() and not semantic_removal_marker(home, settings).exists()


def load_preferences(home, settings):
    options = settings["web"]
    chosen = {"locale": options["default_locale"], "theme": options["default_theme"]}
    try:
        saved = json.loads((Path(home) / options["preferences_file"]).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return chosen
    if isinstance(saved, dict):
        chosen.update({key: value for key, value in saved.items() if value in options["preference_choices"].get(key, ())})
    return chosen


def save_preferences(home, settings, changes):
    choices = settings["web"]["preference_choices"]
    if not isinstance(changes, dict) or not changes or any(value not in choices.get(key, ()) for key, value in changes.items()):
        raise ValueError("unknown preference")
    chosen = load_preferences(home, settings) | changes
    path = Path(home) / settings["web"]["preferences_file"]
    partial = path.with_suffix(".tmp")
    partial.write_text(json.dumps(chosen), encoding="utf-8")
    partial.replace(path)
    return chosen


def _deep_merge(base, overrides):
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _deep_merge(base[key], value)
        else:
            base[key] = value
    return base


def default_settings():
    return tomllib.loads(files("gonlith").joinpath(DEFAULTS_RESOURCE).read_text(encoding="utf-8"))


def load_settings(home):
    settings = default_settings()
    user_file = Path(home) / USER_CONFIG_FILE
    if user_file.is_file():
        _deep_merge(settings, tomllib.loads(user_file.read_text(encoding="utf-8")))
    return settings
