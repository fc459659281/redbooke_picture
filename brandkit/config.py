"""配置加载。所有可调项都在 config.yaml，代码里不写死。"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml

_PKG_DIR = Path(__file__).resolve().parent
DEFAULT_ROOT = _PKG_DIR.parent


class AttrDict(dict):
    """让 config['ai']['model'] 也能写成 config.ai.model。"""

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:  # pragma: no cover - 配置写错时的报错更清楚
            raise AttributeError(f"配置项不存在: {name}") from exc

    def get_path(self, *keys: str, default: Any = None) -> Any:
        cur: Any = self
        for k in keys:
            if not isinstance(cur, dict) or k not in cur:
                return default
            cur = cur[k]
        return cur


def _wrap(value: Any) -> Any:
    if isinstance(value, dict):
        return AttrDict({k: _wrap(v) for k, v in value.items()})
    if isinstance(value, list):
        return [_wrap(v) for v in value]
    return value


class Config:
    """配置 + 路径解析。root 是项目根目录（含 config.yaml 那层）。"""

    def __init__(self, data: dict, root: Path, source: Path | None = None):
        self._data = _wrap(data)
        self.root = Path(root).resolve()
        self.source = source

    def __getattr__(self, name: str) -> Any:
        try:
            return self._data[name]
        except KeyError as exc:
            raise AttributeError(f"配置项不存在: {name}") from exc

    def __getitem__(self, key: str) -> Any:
        return self._data[key]

    def as_dict(self) -> dict:
        return dict(self._data)

    # --- 路径 ---
    def path(self, *parts: str) -> Path:
        """相对项目根解析路径。"""
        return self.root.joinpath(*parts)

    @property
    def runs_dir(self) -> Path:
        return self.path("runs")

    @property
    def templates_dir(self) -> Path:
        return self.path("templates")

    @property
    def assets_dir(self) -> Path:
        return self.path("assets")

    @property
    def baseline_dir(self) -> Path:
        return self.path("baseline")

    def ensure_dirs(self) -> None:
        for d in (self.runs_dir, self.templates_dir, self.path(self.fonts.dir)):
            d.mkdir(parents=True, exist_ok=True)

    # --- 字体 ---
    def font_css_href(self) -> str:
        """从生成的 card.html 出发的字体 CSS 相对路径。"""
        css = self.path(self.fonts.css)
        try:
            return os.path.relpath(css, self.root).replace("\\", "/")
        except ValueError:  # pragma: no cover - 跨盘符时退化为绝对路径
            return css.as_uri()


def load_config(path: str | Path | None = None) -> Config:
    """加载配置。默认找项目根的 config.yaml。"""
    if path is None:
        root = Path(os.environ.get("BRANDKIT_ROOT", DEFAULT_ROOT))
        path = root / "config.yaml"
    path = Path(path).resolve()
    if not path.exists():
        raise FileNotFoundError(f"找不到配置文件: {path}")
    with open(path, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    return Config(data, root=path.parent, source=path)
