def drain(job):
    """把分批的步驟全部做完,結果加總。"""
    total, steps = job
    out = {"done": 0, "count": 0, "freed": 0, "failed": []}
    for r in steps:
        for k, v in r.items():
            out[k] = v if k == "left" else out[k] + v
    assert out["done"] == total
    return out
