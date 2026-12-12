# -*- coding: utf-8 -*-
"""数据库维护与整理清洗工具（只能在机器人停着的时候跑：VACUUM 要独占库）。
功能：
1. 删掉 30 天前就已了结的队列任务（和机器人每天自动清理的是同一条规则：xiaoqi_queue.prune_jobs）。
2. 优化全文检索表（turn_search）。
3. 截断 WAL 日志并写回主库（PRAGMA wal_checkpoint(TRUNCATE)）。
4. 对所有数据库执行 VACUUM，收缩物理存储空间。
"""

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from xiaoqi_common import now_local  # noqa: E402
from xiaoqi_queue import prune_jobs  # noqa: E402

DB_FILES = [
    ROOT / "xiaoqi_v33_queue.sqlite3",
    ROOT / "xiaoqi5_memory.sqlite3",
    ROOT / "xiaoqi_runtime.db",
    ROOT / "xiaoqi_media_tasks.sqlite3",
    ROOT / "xiaoqi_emotion_data" / "emotion.sqlite3",
    ROOT / "xiaoqi_social_graph.sqlite3",
    ROOT / "xiaoqi_learning.sqlite3",
    ROOT / "xiaoqi_brain" / "brain.db",
    ROOT / "xiaoqi_browse.sqlite3",
]


def clean_database(db_path: Path):
    if not db_path.is_file():
        return None

    before_size = db_path.stat().st_size
    wal_path = db_path.with_name(db_path.name + "-wal")
    before_wal = wal_path.stat().st_size if wal_path.is_file() else 0

    conn = sqlite3.connect(str(db_path), timeout=10)
    c = conn.cursor()

    cleaned_details = []

    # 1. 业务数据轻量清理
    name = db_path.name
    if name == "xiaoqi_v33_queue.sqlite3":
        cleaned_details.append(f"pruned jobs: {prune_jobs(conn, now_local())}")

    elif name == "xiaoqi5_memory.sqlite3":
        orphan_fts = c.execute(
            "DELETE FROM turn_search WHERE rowid NOT IN (SELECT id FROM turns)"
        ).rowcount
        cleaned_details.append(f"removed orphan turn index rows: {orphan_fts}")
        # 优化全文索引
        try:
            c.execute("INSERT INTO turn_search(turn_search) VALUES('optimize')")
            cleaned_details.append("fts5 optimized")
        except Exception:
            pass

    elif db_path.name == "brain.db":
        orphan_relations = c.execute(
            "DELETE FROM relations WHERE (memory_id IS NOT NULL AND memory_id NOT IN "
            "(SELECT id FROM memories)) OR src NOT IN (SELECT id FROM entities) "
            "OR dst NOT IN (SELECT id FROM entities)"
        ).rowcount
        orphan_links = c.execute(
            "DELETE FROM memory_entities WHERE memory_id NOT IN (SELECT id FROM memories) "
            "OR entity_id NOT IN (SELECT id FROM entities)"
        ).rowcount
        orphan_vectors = c.execute(
            "DELETE FROM vectors WHERE memory_id NOT IN (SELECT id FROM memories)"
        ).rowcount
        orphan_fts = c.execute(
            "DELETE FROM memories_fts WHERE rowid NOT IN (SELECT id FROM memories)"
        ).rowcount
        orphan_conflicts = c.execute(
            "DELETE FROM conflicts WHERE a_id NOT IN (SELECT id FROM memories) "
            "OR b_id NOT IN (SELECT id FROM memories)"
        ).rowcount
        cleaned_details.append(
            "brain orphans: relations=%d links=%d vectors=%d fts=%d conflicts=%d"
            % (orphan_relations, orphan_links, orphan_vectors, orphan_fts, orphan_conflicts)
        )

    conn.commit()

    # 2. Checkpoint WAL
    try:
        c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except Exception as e:
        cleaned_details.append(f"checkpoint failed: {e}")

    # 3. VACUUM 重整碎片
    try:
        c.execute("VACUUM")
    except Exception as e:
        cleaned_details.append(f"vacuum failed: {e}")

    conn.close()

    after_size = db_path.stat().st_size
    after_wal = wal_path.stat().st_size if wal_path.is_file() else 0

    return {
        "db": db_path.name,
        "before_mb": round((before_size + before_wal) / (1024 * 1024), 2),
        "after_mb": round((after_size + after_wal) / (1024 * 1024), 2),
        "details": cleaned_details,
    }


def main():
    print("=== 开始执行小鲸鱼全库整理与清洗 ===")
    total_before = 0
    total_after = 0
    for db in DB_FILES:
        res = clean_database(db)
        if res:
            total_before += res["before_mb"]
            total_after += res["after_mb"]
            details_str = ", ".join(res["details"]) if res["details"] else "cleaned"
            print(f"[{res['db']}] {res['before_mb']} MB -> {res['after_mb']} MB ({details_str})")

    saved = round(total_before - total_after, 2)
    print(
        f"=== 全库清洗完成！占用总计：{total_before:.2f} MB -> {total_after:.2f} MB (节省空间: {saved:.2f} MB) ==="
    )


if __name__ == "__main__":
    main()
