"""分页与排版决策。

产品页是 2x2 网格。产品数量不是 4 的整数倍时，固定两行会留下空洞——
空洞数量取决于每页放几个，所以分页不是"每页 4 个"这么简单：

    每页 4 个 → 0 个空洞      每页 3 个 → 1 个空洞
    每页 2 个 → 0 个空洞      每页 1 个 → 半个页面空着

所以规则是：**尽量凑 4，余数 1 时拆成 3+2**（宁可一页有 1 个空洞，
也不要出现只有一个产品的页面）。实测对照：

    5 个 → [4,1]×  → [3,2]    6 个 → [4,2]      7 个 → [4,3]
    8 个 → [4,4]              9 个 → [4,3,2]   10 个 → [4,4,2]
    11个 → [4,4,3]           12 个 → [4,4,4]
"""

from __future__ import annotations

MAX_PAGES = 3
PER_PAGE = 4
MAX_PRODUCTS = MAX_PAGES * PER_PAGE  # 12


def distribute(count: int, max_pages: int = MAX_PAGES) -> list[int]:
    """把 count 个产品分到若干页，返回每页的产品数。"""
    per_page = PER_PAGE
    limit = max_pages * per_page
    if count <= 0:
        return []
    if count > limit:
        count = limit

    k, r = divmod(count, per_page)
    if r == 0:
        return [per_page] * k
    if r == 1 and k >= 1:
        # 别把落单的那个单独放一页：从上一页借一个过来，凑成 3+2
        return [per_page] * (k - 1) + [per_page - 1, 2]
    return [per_page] * k + [r]


def split_items(items: list, max_pages: int = MAX_PAGES) -> list[list]:
    """按 distribute 的规则把条目切成页。超出的部分会被丢掉（由调用方报告）。"""
    sizes = distribute(len(items), max_pages)
    pages, cursor = [], 0
    for size in sizes:
        pages.append(list(items[cursor : cursor + size]))
        cursor += size
    return pages


def dropped_items(items: list, max_pages: int = MAX_PAGES) -> list:
    """超出 3 页上限、放不进去的条目。必须报给用户，不能静默丢。"""
    limit = max_pages * PER_PAGE
    return list(items[limit:]) if len(items) > limit else []


def timeline_nodes(nodes: list, min_nodes: int = 3, max_nodes: int = 4) -> tuple[list, list]:
    """时间轴取 3-4 个节点。返回 (采用的节点, 被丢弃的节点)。

    节点多于 4 个时保留**最早和最晚**的（品牌创立与最新进展信息量最大），
    砍中间——比从头截断更能保住叙事完整。
    """
    if len(nodes) <= max_nodes:
        return list(nodes), []
    keep_first = 1
    keep_last = max_nodes - keep_first
    kept = nodes[:keep_first] + nodes[-keep_last:]
    dropped = nodes[keep_first : len(nodes) - keep_last]
    return kept, dropped
