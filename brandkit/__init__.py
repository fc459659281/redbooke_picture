"""小红书品牌卡片工作台 — 品牌卡片生成引擎。

引擎是纯函数式的：给定「内容 + 图片」产出「card.html + PNG」，
不依赖任何 UI。工作台只是它的壳。
"""

__version__ = "0.1.0"

from .config import Config, load_config

__all__ = ["Config", "load_config", "__version__"]
