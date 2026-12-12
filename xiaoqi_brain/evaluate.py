"""检索评估：recall@1 / recall@3 / MRR / 延迟，以及线上门槛下的注入率、正确率、误注入率。

eval.json 每题 {session, query, expect}；expect 为空串的是反例题（真实闲聊，什么都不该想起）。
- recall@k、MRR：只算正例，min_score=0、k=3，看排序本身。
- 线上门槛（k 和 min_score 用 settings.json 的值，和 get_memory_injection 一样）：
  注入率 = 正例里带了记忆的比例；正确率 = 正例里带的记忆含期望那条的比例；
  误注入率 = （正例带了但全不对的 + 反例带了任何记忆的）/ 全部题数。

python -m xiaoqi_brain.evaluate          用 eval.json 跑一遍
python -m xiaoqi_brain.evaluate --make   从现有记忆抽 30 条，让模型换个说法出题（反例题保留），写进 eval.json
"""

from __future__ import annotations

import json
import random
import sys
import time
from pathlib import Path

from . import _query_text, _ready, models
from .store import text_sim

EVAL_FILE = Path(__file__).resolve().parent / "eval.json"

ASK_PROMPT = """下面是聊天机器人大肥鱼记得的一条事：
「{text}」
假装你是群友，写一句会让她想起这件事的随口问话（不超过25字）。别照抄原句里的词，换个说法问。
输出 JSON：{{"q": "..."}}"""


def _cases() -> list[dict]:
    return json.loads(EVAL_FILE.read_text(encoding="utf-8")) if EVAL_FILE.exists() else []


def make(n: int = 30) -> list[dict]:
    store, _, _ = _ready()
    rows = store.q(
        "SELECT id,kind,text,source,visibility FROM memories WHERE status='active' AND kind IN ('fact','episode')"
    )
    random.seed(7)
    picked = random.sample(list(rows), min(n, len(rows)))
    cases = []
    for r in picked:
        data = models.ask_json(models.SYSTEM, ASK_PROMPT.format(text=r["text"]))
        q = str((data or {}).get("q") or "").strip()
        if q:
            cases.append({"session": r["source"], "query": q, "expect": r["text"]})
    cases += [c for c in _cases() if not c["expect"]]
    EVAL_FILE.write_text(json.dumps(cases, ensure_ascii=False, indent=1), encoding="utf-8")
    return cases


def _hit(memory: dict, expect: str) -> bool:
    return text_sim(memory["text"], expect) >= 0.6


def run(k: int = 3) -> dict:
    store, engine, _ = _ready()
    cases = _cases()
    positives = [c for c in cases if c["expect"]]
    hits1 = hits3 = 0
    rr, lat, misses = 0.0, [], []
    for c in positives:
        t = time.perf_counter()
        # 和线上一样先去掉叫她名字的部分（get_memory_injection 也是这么喂给 recall 的）
        got = engine.recall(_query_text(c["query"]), c["session"], k=k, min_score=0.0, touch=False)
        lat.append((time.perf_counter() - t) * 1000)
        rank = next((i for i, m in enumerate(got, 1) if _hit(m, c["expect"])), 0)
        hits1 += rank == 1
        hits3 += 0 < rank <= 3
        rr += 1 / rank if rank else 0
        if rank != 1:
            misses.append({**c, "rank": rank, "got": got[0]["text"] if got else ""})
    injected = correct = wrong = neg_injected = 0
    for c in cases:
        got = engine.recall(_query_text(c["query"]), c["session"], touch=False)
        if not got:
            continue
        if not c["expect"]:
            neg_injected += 1
            misses.append({**c, "rank": 0, "got": got[0]["text"]})
        elif any(_hit(m, c["expect"]) for m in got):
            injected += 1
            correct += 1
        else:
            injected += 1
            wrong += 1
    n, total = max(1, len(positives)), max(1, len(cases))
    lat.sort()
    out = {
        "cases": len(positives),
        "negatives": len(cases) - len(positives),
        "recall@1": round(hits1 / n, 3),
        "recall@3": round(hits3 / n, 3),
        "mrr": round(rr / n, 3),
        "gate_inject": round(injected / n, 3),
        "gate_correct": round(correct / n, 3),
        "gate_wrong": round((wrong + neg_injected) / total, 3),
        "negatives_injected": neg_injected,
        "p50_ms": round(lat[len(lat) // 2], 1) if lat else 0,
        "at": time.time(),
        "misses": misses[:20],
    }
    store.set_kv("eval:last", json.dumps(out, ensure_ascii=False))
    return out


if __name__ == "__main__":
    import os

    from xiaoqi_launcher import runtime_environment

    # 命令行跑和面板、机器人一样读 private/secrets.json；没有向量时语义分全是 0，测出来的数不作数
    for _k, _v in runtime_environment(os.environ).items():
        os.environ.setdefault(_k, _v)
    if models.embed("测试") is None:
        sys.exit(
            "向量不可用（没有 DASHSCOPE_API_KEY 或调用失败），不评测，免得把没有语义分的结果写进 eval:last"
        )
    if "--make" in sys.argv:
        print("出题", len(make()), "条")
    print(json.dumps({k: v for k, v in run().items() if k != "misses"}, ensure_ascii=False))
