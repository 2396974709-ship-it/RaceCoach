"""验证融合公式、去重和并列顺序，不依赖本机模型。"""

from racecoach.domain.rrf import fuse_rankings


def test_rrf():
    """跨榜共同命中优先，同榜重复不加分，并列时关键词优先。"""
    a, b, c, d = (dict(id=k) for k in "abcd")
    assert fuse_rankings([a, a, b, d], [c, d, b]) == [b, d, a, c]
    assert fuse_rankings([], [c, c, d], limit=1) == [c]
    assert fuse_rankings([], []) == []
    assert fuse_rankings([a, b], [b, c, a]) == [b, a, c]
