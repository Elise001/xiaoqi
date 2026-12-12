"""从聊天原文（xiaoqi5_memory.sqlite3 的 turns 表）重建长期记忆。

和线上走同一条整理路径：按会话每 12 条交给 DeepSeek 整理成经历 + 事实，写向量和图谱。
用法：.venv\\Scripts\\python.exe -m xiaoqi_brain.rebuild   （会清空 brain.db 重来）
"""

import json
import os
import sys
import time
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT))
os.chdir(PROJECT)
sys.stdout.reconfigure(encoding="utf-8")

from xiaoqi_launcher import runtime_environment  # noqa: E402

os.environ.update(runtime_environment(os.environ))

import xiaoqi_brain  # noqa: E402

MIN_TURNS = 10


def main():
    for suffix in ("", "-wal", "-shm"):
        Path(str(xiaoqi_brain.DB_FILE) + suffix).unlink(missing_ok=True)
    xiaoqi_brain.init()

    # 绑定真实微信库，摘要里才能写出群名片而不是"群友"
    try:
        from wechatauto import WeChatDB

        import xiaoqi_identity as identity
        import xiaoqi_wechat_db as wechat_db

        cfg = json.loads((PROJECT / "config.json").read_text(encoding="utf-8-sig"))
        db = WeChatDB(account=cfg["db_account"])
        identity.bind(db.get_self_info())
        wechat_db.bind(db)
    except Exception as exc:  # noqa: BLE001
        print("未连上微信库，人名用泛称：", type(exc).__name__)

    import xiaoqi_memory as memory

    with memory.connect() as con:
        chats = con.execute(
            "SELECT chat, COUNT(*) FROM turns GROUP BY chat HAVING COUNT(*)>=? ORDER BY 2 DESC",
            (MIN_TURNS,),
        ).fetchall()

    start = time.time()
    for chat, n in chats:
        if "test" in chat:
            continue
        t = time.time()
        written = xiaoqi_brain.digest(chat, force=True)
        print(f"{chat}: {n} 条聊天 → {written} 条记忆，{time.time() - t:.0f} 秒", flush=True)

    s = xiaoqi_brain._STORE
    kinds = dict(s.q("SELECT kind, COUNT(*) FROM memories WHERE status='active' GROUP BY kind"))
    print("\n完成，用时", int(time.time() - start), "秒")
    print("记忆：", kinds)
    print("向量：", s.q("SELECT COUNT(*) FROM vectors")[0][0])
    print("人物/事物：", s.q("SELECT COUNT(*) FROM entities")[0][0])
    print("关系：", s.q("SELECT COUNT(*) FROM relations")[0][0])


if __name__ == "__main__":
    main()
