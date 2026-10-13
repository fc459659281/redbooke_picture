"""渲染层：Jinja2 出 HTML，Playwright 出 PNG 与实测数据。"""

from .shot import capture, measure_overflow, measure_slots
from .template import render_card

__all__ = ["capture", "render_card", "measure_slots", "measure_overflow"]
