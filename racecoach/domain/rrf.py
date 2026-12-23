"""用倒数排名融合（RRF）合并有序的原文列表，不比较不同检索器的原始分值。"""


def fuse_rankings(*rankings: list[dict], limit: int = 8) -> list[dict]:
    """同一片段在每榜只计一次，跨榜累加。并列时按首次出现顺序，优先第一榜。"""
    scores = {}
    originals = {}
    for ranking in rankings:
        seen = set()
        for hit in ranking:
            key = hit["id"]
            if key in seen:
                continue
            seen.add(key)
            originals.setdefault(key, hit)
            # 排名从 1 开始。固定平滑常数降低个别高排名对总分的影响。
            scores[key] = scores.get(key, 0.0) + 1 / (60 + len(seen))
    return [originals[key] for key in sorted(scores, key=scores.get, reverse=True)[:limit]]
