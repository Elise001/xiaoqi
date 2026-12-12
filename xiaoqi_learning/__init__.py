"""自己学东西：公开知识笔记、空闲学习、热梗、表情收藏与挑选、聊天工具调用。

core         学习库（xiaoqi_learning.sqlite3）、设置、视觉识别额度、问模型要 JSON、token 记账
knowledge    学习笔记（长期记忆读走）、空闲学习、热梗库
memes        回话前按这句话字面找梗（【这句里的梗】）
expressions  表情看图、筛选收藏、按语境挑图、发送记录
tools        聊天工具定义和工具调用循环

其他模块一律 `import xiaoqi_learning as learning` 后用下面这些名字。
"""

from .core import (
    DB,
    SETTINGS,
    ask_json,
    connect,
    persona,
    record_usage,
    reserve_review,
    settings,
)
from .expressions import (
    EXPRESSIONS,
    TAG,
    choose_expressions,
    count_expressions,
    delete_expression,
    describe_image,
    ensure_requested_expression,
    expression_context,
    expression_sent,
    find_expressions,
    list_expressions,
    note_expression,
    pick_expression,
    resolve_expression,
    review_expression,
    save_image_as_expression,
    settle_expression,
    split_expression,
    sticker_request,
)
from .knowledge import (
    add_note,
    delete_meme,
    learn_single_meme,
    list_memes,
    search_web,
    study,
    study_trending_memes,
)
from .memes import meme_context
from .tools import TOOLS, chat_reply

__all__ = [
    "DB",
    "SETTINGS",
    "ask_json",
    "connect",
    "persona",
    "record_usage",
    "reserve_review",
    "settings",
    "EXPRESSIONS",
    "TAG",
    "choose_expressions",
    "count_expressions",
    "delete_expression",
    "describe_image",
    "ensure_requested_expression",
    "expression_context",
    "expression_sent",
    "find_expressions",
    "list_expressions",
    "note_expression",
    "pick_expression",
    "resolve_expression",
    "review_expression",
    "save_image_as_expression",
    "settle_expression",
    "split_expression",
    "sticker_request",
    "add_note",
    "delete_meme",
    "learn_single_meme",
    "list_memes",
    "search_web",
    "study",
    "study_trending_memes",
    "meme_context",
    "TOOLS",
    "chat_reply",
]
