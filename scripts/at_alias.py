"""人物外号表 private/aliases.json 的维护脚本：wxid → [外号, ...]。

这张表是 xiaoqi_social_graph.people() 的补充（写死的熟人在 _KNOWN_PROFILES 里），
@ 人解析、认出"在叫别人"都从那里取。外号直接对 wxid，改了微信昵称也不会认错人。

    python scripts/at_alias.py                     预览群里有备注的成员
    python scripts/at_alias.py --write             把 备注 增量写成这些成员的外号
    python scripts/at_alias.py --add wxid_xxx 外号  手动加一个外号（不连微信）
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import xiaoqi_social_graph as social_graph  # noqa: E402

DEFAULT_CHAT = ""


def _load() -> dict[str, list[str]]:
    try:
        data = json.loads(social_graph.ALIAS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {k: list(v) for k, v in data.items() if isinstance(v, list)}


def _save(table) -> None:
    social_graph.ALIAS_FILE.parent.mkdir(parents=True, exist_ok=True)
    social_graph.ALIAS_FILE.write_text(
        json.dumps(dict(sorted(table.items())), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"已写入 {social_graph.ALIAS_FILE}")


def _add(table, uid, name) -> bool:
    names = table.setdefault(uid, [])
    if name in names:
        return False
    names.append(name)
    return True


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--chat", default=DEFAULT_CHAT, help="群 ID（xxx@chatroom）")
    parser.add_argument("--write", action="store_true", help="把群成员的备注增量写成外号")
    parser.add_argument("--add", nargs=2, metavar=("WXID", "外号"), help="手动加一个外号")
    args = parser.parse_args()
    table = _load()

    if args.add:
        uid, name = (x.strip() for x in args.add)
        if _add(table, uid, name):
            _save(table)
        else:
            print("已经有了")
        return 0

    if not args.chat:
        print("请通过 --chat 指定群 ID（例如 10000000001@chatroom）")
        return 1
    import xiaoqi_identity as identity
    from wechatauto import WeChatDB

    cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    db = WeChatDB(account=cfg.get("db_account"))
    me = db.get_self_info()
    identity.bind(me)
    my_id = str(me.get("username") or "")
    members = db.get_group_members(args.chat) or []
    print(f"群聊 {args.chat} 共有成员 {len(members)} 人：")
    added = 0
    for m in members:
        remark = str(m.get("remark") or "").strip()
        nick = str(m.get("nick_name") or "").strip()
        uid = str(m.get("username") or "").strip()
        if not uid or uid == my_id or not remark or remark == nick:
            continue
        print(f"  • {uid}：备注【{remark}】 昵称【{nick}】")
        if args.write:
            added += _add(table, uid, remark)
    if args.write and added:
        _save(table)
    elif not args.write:
        print("（预览模式，加 --write 增量保存）")
    print(f"外号表里共有 {len(table)} 人")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
