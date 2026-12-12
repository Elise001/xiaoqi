"""测试隔离：每个用例都在自己的临时目录里跑，碰不到真库、真配置、真微信和网络。

IsolatedCase.setUp 做的事：
- 项目模块里所有指向数据文件的 Path 常量（库、配置、日志、缓存目录）按相对路径映射进临时目录；
  ~/.dsh 下的路径映射到临时目录的 .dsh 下。代码文件和代码目录不动。
- 只拿 ROOT/HERE 拼数据路径的模块，连 ROOT/HERE 一起换掉。
- 模块级私有状态（缓存、时间戳、单例）恢复成载入时的样子；长期记忆的后台线程不启动；
  点歌取音源和制作进程换成桩。
- 网络、子进程、wechatauto 一律禁止；环境变量里的真密钥和 XIAOQI_* 开关去掉。
"""

import copy
import gc
import importlib
import io
import json
import os
from contextlib import ExitStack, redirect_stdout
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch

PROJECT = Path(__file__).resolve().parents[1]
DSH_HOME = Path.home() / ".dsh"
if str(PROJECT) not in sys.path:
    sys.path.insert(0, str(PROJECT))


class _NoWeChat(ModuleType):
    """顶替 wechatauto：测试里任何地方想连真微信都拿不到东西。"""

    __path__ = []

    def __getattr__(self, name):
        raise AttributeError("测试禁止使用 wechatauto." + name)


from wechatauto.uia_driver import CHAT_NAME_TAIL, CHAT_WINDOW_CLASSES  # noqa: E402  纯常量，发送校验要用

WECHAT_STUBS = {
    name: _NoWeChat(name)
    for name in (
        "wechatauto",
        "wechatauto.db",
        "wechatauto.media",
        "wechatauto.wx",
        "wechatauto.rhythm",
        "wechatauto.uia_driver",
    )
}
for _stub in WECHAT_STUBS.values():
    sys.modules.pop(_stub.__name__, None)
sys.modules.update(WECHAT_STUBS)
vars(WECHAT_STUBS["wechatauto.uia_driver"]).update(
    CHAT_NAME_TAIL=CHAT_NAME_TAIL, CHAT_WINDOW_CLASSES=CHAT_WINDOW_CLASSES
)

# 运行时才 import 的模块也提前载入，保证 setUp 能把它们的路径一起换掉
for _name in (
    "xiaoqi_bot",
    "xiaoqi_brain",
    "xiaoqi_brain.models",
    "xiaoqi_media_gen",
    "xiaoqi_websearch",
    "xiaoqi_social_graph",
    "xiaoqi_launcher",
    "xiaoqi_guardian",
    "xiaoqi_tieba",
    "xiaoqi_asr",
    "xiaoqi_voice",
    "xiaoqi_voice_generate",
    "xiaoqi_voice_sender",
    "xiaoqi_autosong_v1.xiaoqi_song_hook",
    "xiaoqi_autosong_v1.song_fetch",
    "xiaoqi_singing.xiaoqi_songstudio.song_core",
):
    importlib.import_module(_name)

import xiaoqi_brain as brain  # noqa: E402
import xiaoqi_identity as identity  # noqa: E402
from xiaoqi_autosong_v1 import xiaoqi_song_hook as song_hook  # noqa: E402

# 这些模块运行时用 ROOT/HERE 现拼数据路径（config.json、缓存、曲库），整个根目录换掉
DATA_ROOTS = (
    ("xiaoqi_memory", "ROOT", ""),
    ("xiaoqi_social_graph", "ROOT", ""),
    ("xiaoqi_tools", "ROOT", ""),
    ("xiaoqi_websearch", "ROOT", ""),
    ("xiaoqi_autosong_v1.song_engine", "HERE", "xiaoqi_autosong_v1"),
    ("xiaoqi_autosong_v1.song_fetch", "HERE", "xiaoqi_autosong_v1"),
    ("xiaoqi_autosong_v1.xiaoqi_song_hook", "HERE", "xiaoqi_autosong_v1"),
    ("xiaoqi_status", "SONG_DIR", "xiaoqi_autosong_v1"),
)
SECRET_ENV = ("XIAOQI", "DEEPSEEK", "DASHSCOPE", "OPENAI", "DSH_")
CONFIG = {
    "db_account": "fixture",
    "approved_account_wxid": "fixture_bot",
    "owner_wxid": "owner",
    "chat_model": "deepseek-flash",
}
DEMO_PROFILES = {
    "wxid_demo_owner": {"name": "琴酒", "alias": "老大"},
    "wxid_demo_dahuo": {
        "name": "大火",
        "aliases": ("大🔥", "秩序", "秩序圣火", "立原水树"),
        "old_nick": "立原水树.",
    },
    "wxid_demo_heihuo": {"name": "黑火", "aliases": ("黑🔥", "黑大污")},
    "wxid_demo_yuyu": {"name": "玉玉了", "aliases": ("麻衣",)},
    "wxid_demo_cat": {"name": "猫头嘤", "aliases": ("军师",)},
    "wxid_demo_xiaohuo": {"name": "小火"},
    "wxid_demo_rabbit": {"name": "兔"},
    "wxid_demo_mu": {"name": "沐", "nick_name": "小火龙"},
}


def _forbidden(what):
    def stop(*args, **kwargs):
        raise AssertionError("测试禁止" + what)

    return stop


def _is_source(path):
    if path.suffix in (".py", ".md"):
        return True
    return path.is_dir() and (any(path.glob("*.py")) or any(path.glob("*/*.py")))


def _project_modules():
    for module in list(sys.modules.values()):
        file = getattr(module, "__file__", None)
        if not file:
            continue
        path = Path(file).resolve()
        if path.is_relative_to(PROJECT) and not path.is_relative_to(PROJECT / "tests"):
            yield module


def _module_state():
    """载入时的模块级私有状态：空容器（各种缓存）和标量（时间戳、开关、单例）。
    每个用例开始前都恢复成这个样子，不用逐个点名，模块改了内部也跟得上。"""
    state = []
    for module in _project_modules():
        for name, value in vars(module).items():
            if not name.startswith("_") or name.startswith("__"):
                continue
            if isinstance(value, (dict, list, set)) and not value:
                state.append((module, name, value))
            elif value is None or isinstance(value, (bool, int, float, str)):
                state.append((module, name, value))
    return state


STATE = _module_state()


class FakeModel:
    def __init__(self):
        self.calls = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    def create(self, **options):
        self.calls.append(options)
        return SimpleNamespace(
            choices=[
                SimpleNamespace(message=SimpleNamespace(content="我叫小鲸鱼", tool_calls=None))
            ]
        )


class IsolatedCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="xiaoqi-test-")
        self.root = Path(self.temp.name)
        self.stack = ExitStack()
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(gc.collect)  # 模块里没显式关的 sqlite 连接，回收后临时目录才删得掉
        self.addCleanup(self.stack.close)
        self.addCleanup(self._close_brain)
        enter = self.stack.enter_context

        for module in _project_modules():
            for name, value in list(vars(module).items()):
                if isinstance(value, Path):
                    target = self.redirect(value)
                    if target is not None:
                        enter(patch.object(module, name, target))
        for module_name, name, sub in DATA_ROOTS:
            target = self.root / sub
            target.mkdir(exist_ok=True)
            enter(patch.object(sys.modules[module_name], name, target))
        for module, name, value in STATE:
            enter(patch.object(module, name, copy.copy(value)))

        enter(patch.dict(sys.modules, WECHAT_STUBS))
        env = {k: v for k, v in os.environ.items() if not k.startswith(SECRET_ENV)}
        env["DSH_WORLD_DIR"] = str(self.root / ".dsh" / "worlds" / "default")
        enter(patch.dict(os.environ, env, clear=True))
        enter(patch("socket.create_connection", _forbidden("联网")))
        enter(patch("socket.getaddrinfo", _forbidden("联网")))
        enter(patch.object(socket.socket, "connect", _forbidden("联网")))
        enter(patch.object(subprocess, "Popen", _forbidden("启动子进程")))

        # 解密后的微信联系人库在系统临时目录里，测试不读
        enter(
            patch.object(
                sys.modules["xiaoqi_social_graph"],
                "_KNOWN_PROFILES",
                copy.deepcopy(DEMO_PROFILES),
            )
        )
        enter(
            patch.object(
                sys.modules["xiaoqi_social_graph"], "_load_chatroom_cards", lambda *a, **k: {}
            )
        )
        # 长期记忆：设置回默认、不起后台整理线程（线程会在补丁撤掉后接着跑）
        enter(patch.object(brain, "_SETTINGS", dict(brain.DEFAULTS)))
        enter(patch.object(brain, "_start_worker", lambda: None))
        enter(patch.object(sys.modules["xiaoqi_heart"], "start", lambda: None))
        brain.models._embed_cached.cache_clear()
        enter(patch.object(song_hook, "_fetch", lambda *a: {"ok": False, "error": "测试里不联网"}))
        enter(patch.object(song_hook, "_generate", _forbidden("制作歌曲")))
        # 测试用的 config.json（ROOT 和 CONFIG 都已指到临时目录）
        (self.root / "config.json").write_text(json.dumps(CONFIG), encoding="utf-8")
        memory = sys.modules["xiaoqi_memory"]
        for name, key in (("OWNER_ID", "owner_wxid"), ("SELF_ID", "approved_account_wxid")):
            if hasattr(memory, name):  # 旧版 memory 在 import 时读了真 config.json
                enter(patch.object(memory, name, CONFIG[key]))
        enter(redirect_stdout(io.StringIO()))
        identity.bind({"nick_name": "小鲸鱼"})

    def redirect(self, path):
        """真实数据路径 → 临时目录里的同名路径；代码和项目外的路径返回 None。"""
        if path.is_relative_to(PROJECT) and not _is_source(path):
            target = self.root / path.relative_to(PROJECT)
        elif path.is_relative_to(DSH_HOME):
            target = self.root / ".dsh" / path.relative_to(DSH_HOME)
        else:
            return None
        if target.is_relative_to(self.root / ".dsh"):
            return target  # 不建 DSH 目录：桥接发现目录不存在就什么都不写
        if path.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        elif path.parent.is_dir():
            target.parent.mkdir(parents=True, exist_ok=True)
        return target

    def _close_brain(self):
        if brain._STORE is not None:
            brain._STORE.close()

    def allow(self, ids):
        sys.modules["xiaoqi_settings"].ALLOW_FILE.write_text(
            json.dumps({"enabled": True, "allowed_chat_ids": ids}), encoding="utf-8"
        )
