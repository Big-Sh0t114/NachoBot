import logging
from typing import List, Tuple, Type, Optional
from pathlib import Path
import json
import re
import toml

from src.plugin_system import BasePlugin, register_plugin, BaseAction, ComponentInfo, ActionActivationType
from src.plugin_system.base.config_types import ConfigField
from src.common.database.database_model import PersonInfo, GroupInfo, Messages, ChatStreams
from src.plugin_system.apis import send_api

logger = logging.getLogger("poke_plugin")


def match_poke_keyword(text: str) -> Optional[str]:
    keywords = [r"戳我"]
    for kw in keywords:
        if re.search(kw, text, re.IGNORECASE):
            return kw
    return None


@register_plugin
class PokePlugin(BasePlugin):
    """QQ戳一戳功能插件，支持群聊和好友戳一戳"""

    plugin_name = "poke_plugin"
    plugin_description = "QQ戳一戳功能插件，支持群聊和好友戳一戳"
    plugin_version = "0.4.2"
    plugin_author = "Neorestim"
    enable_plugin = True
    config_file_name = "config.toml"
    dependencies = []
    python_dependencies = []
    config_section_descriptions = {"plugin": "插件启用配置", "poke": "戳戳功能配置"}
    config_schema = {
        "plugin": {"enabled": ConfigField(type=bool, default=True, description="是否启用插件")},
        "poke": {
            "debug": ConfigField(type=bool, default=True, description="是否开启调试模式（显示请求头和执行情况）"),
            "allow_normal_active_poke": ConfigField(type=bool, default=True, description="允许normal模式下主动戳戳"),
        },
    }

    def _to_bool(self, v):
        if isinstance(v, bool):
            return v
        if isinstance(v, int):
            return v != 0
        if isinstance(v, str):
            return v.strip().lower() in ("true", "1", "yes", "on")
        return bool(v)

    def _to_float(self, v, default=0.0):
        try:
            return float(v)
        except Exception:
            return default

    def _to_int(self, v, default=0):
        try:
            return int(v)
        except Exception:
            return default

    def __init__(self, *args, **kwargs):
        logger.info("[TRACE] PokePlugin.__init__ called")
        super().__init__(*args, **kwargs)
        config_path = Path(__file__).parent / self.config_file_name
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                self.plugin_config = toml.load(f)
            logger.info("config.toml已加载")
        except Exception as e:
            logger.error(f"[TRACE] 读取config.toml失败: {e}，使用空配置。")
            self.plugin_config = {}
        poke_cfg = self.plugin_config.get("poke", {})
        self.poke_debug = self._to_bool(poke_cfg.get("debug", True))
        self.allow_normal_active_poke = self._to_bool(poke_cfg.get("allow_normal_active_poke", True))

    def get_plugin_components(self) -> List[Tuple[ComponentInfo, Type]]:
        return [
            (ActivePokeAction.get_action_info(), ActivePokeAction),
        ]


class ActivePokeAction(BaseAction):
    async def napcat_get_group_member_id_by_name(self, target_name, group_id):
        """
        通过数据库获取群成员列表，模糊匹配昵称或备注，返回user_id。
        """
        try:
            group = GroupInfo.get_or_none(GroupInfo.group_id == str(group_id))
            if group and group.member_list:
                member_list = json.loads(group.member_list)
                if isinstance(member_list, list):
                    for member in member_list:
                        nickname = member.get("nickname", "")
                        card = member.get("card", "")
                        remark = member.get(
                            "remark", ""
                        )  # Note: database model might not have remark in JSON, but lets check
                        if target_name in nickname or target_name in card or target_name in remark:
                            return member.get("user_id")
            return None
        except Exception as e:
            logger.error(f"[napcat_get_group_member_id_by_name] 数据库查找群成员失败: {e}")
            return None

    action_name = "active_poke"  # 主动戳一戳
    action_description = "主动戳一戳群聊或好友"
    focus_activation_type = ActionActivationType.ALWAYS
    action_parameters = {"poke_keywords": "私聊留空即可，只戳当前会话对方。群聊填目标发送的原文或 QQ 号。"}
    action_require = [
        "当你想要戳一戳某人时可选择调用",
        "当你想要和某人友好互动时可选择调用",
        "当你想要提醒某人时可选择调用",
        "当你不知道如何回复某人信息时调用",
        "群聊中 poke_keywords 的内容应该全字匹配。",
        "比如，当你收到一条消息是“Restim：笨蛋小九揉揉揉揉”时，你想戳Restim，就在poke_keywords里输入“笨蛋小九揉揉揉揉”。错误的输入会导致active执行失败，所以需要严格按照格式来。",
    ]
    associated_types = ["text"]

    def __init__(
        self,
        action_data: Optional[dict] = None,
        reasoning: str = "",
        cycle_timers: Optional[dict] = None,
        thinking_id: str = "",
        chat_stream=None,
        log_prefix: str = "",
        shutting_down: bool = False,
        plugin_config: Optional[dict] = None,
        **kwargs,
    ):
        if action_data is None:
            action_data = {}
        if cycle_timers is None:
            cycle_timers = {}
        super().__init__(
            action_data=action_data,
            reasoning=reasoning,
            cycle_timers=cycle_timers,
            thinking_id=thinking_id,
            chat_stream=chat_stream,
            log_prefix=log_prefix,
            shutting_down=shutting_down,
            plugin_config=plugin_config,
            **kwargs,
        )
        self.plugin_config = plugin_config or getattr(self, "plugin_config", {}) or {}
        # 动态设置 normal_activation_type
        allow_normal = True
        if hasattr(self, "plugin_config") and self.plugin_config:
            allow_normal = self.plugin_config.get("poke", {}).get("allow_normal_active_poke", True)
        self.normal_activation_type = ActionActivationType.ALWAYS if allow_normal else ActionActivationType.NEVER
        # 读取配置
        # 读取配置
        self.poke_debug = self.plugin_config.get("poke", {}).get("debug", True)

    async def napcat_get_user_id_by_name(self, target_name):
        """
        通过数据库获取用户ID，模糊匹配昵称或备注，返回user_id。
        """
        try:
            # 优先匹配 PersonInfo
            persons = (
                PersonInfo.select()
                .where((PersonInfo.nickname.contains(target_name)) | (PersonInfo.person_name.contains(target_name)))
                .limit(5)
            )

            for person in persons:
                return person.user_id

            return None
        except Exception as e:
            logger.error(f"[napcat_get_user_id_by_name] 数据库查找用户失败: {e}")
            return None

    async def napcat_get_group_id_by_name(self, target_name):
        """
        通过数据库获取群列表，模糊匹配群名，返回group_id。
        """
        try:
            groups = GroupInfo.select().where(GroupInfo.group_name.contains(target_name)).limit(5)
            for group in groups:
                return group.group_id
            return None
        except Exception as e:
            logger.error(f"[napcat_get_group_id_by_name] 数据库查找群失败: {e}")
            return None

    # napcat_get_friend_id_by_name 实际上和 napcat_get_user_id_by_name 逻辑重复，且都移除了 HTTP 调用
    # 这里可以直接复用或者删除，为保持兼容性暂时保留并指向 napcat_get_user_id_by_name
    async def napcat_get_friend_id_by_name(self, target_name):
        return await self.napcat_get_user_id_by_name(target_name)

    async def get_ids(self):
        """私聊只使用会话对端。群聊在当前群内解析目标。"""
        group = self.chat_stream.group_info
        if group is None:
            # 系统事件没有发送者。仅将路由用于投递，不回填 self.user_id。
            if self.is_group:
                return None, None
            return getattr(self.chat_stream.user_info, "user_id", None), None

        group_id = str(group.group_id or "").strip()
        if not re.fullmatch(r"[1-9][0-9]{0,19}", group_id):
            return None, None
        keywords = str(self.action_data.get("poke_keywords") or "").strip()
        if not keywords:
            return self.user_id, group_id
        if keywords.isdigit():
            return keywords, group_id

        user_id = await self.napcat_get_user_id_from_group_history_by_msg(keywords, group_id)
        if not user_id:
            user_id = await self.napcat_get_group_member_id_by_name(keywords, group_id)
        return user_id or self.user_id, group_id

    async def napcat_get_user_id_from_group_history_by_msg(self, poke_keywords, group_id):
        """
        通过数据库群历史消息，遍历消息上下文，匹配poke_keywords于raw_message，提取发送者user_id。
        """
        try:
            # 查询最近20条消息
            msgs = (
                Messages.select()
                .where(
                    Messages.chat_info_group_id == str(group_id), Messages.processed_plain_text.contains(poke_keywords)
                )
                .order_by(Messages.time.desc())
                .limit(20)
            )

            for msg in msgs:
                if msg.user_id:
                    return msg.user_id
            return None
        except Exception as e:
            logger.error(f"[napcat_get_user_id_from_group_history_by_msg] 数据库查找群历史消息失败: {e}")
            return None

    async def napcat_get_user_id_from_group_history(self, target_name, group_id):
        """
        通过数据库群历史消息，遍历消息上下文，匹配target_name，提取对应user_id。
        """
        try:
            # 查询最近20条消息
            msgs = (
                Messages.select()
                .where(Messages.chat_info_group_id == str(group_id))
                .order_by(Messages.time.desc())
                .limit(20)
            )

            for msg in msgs:
                # 模糊匹配昵称或内容
                if (
                    target_name in (msg.user_nickname or "")
                    or target_name in (msg.user_cardname or "")
                    or target_name in (msg.processed_plain_text or "")
                ):
                    return msg.user_id
            return None
        except Exception as e:
            logger.error(f"[napcat_get_user_id_from_group_history] 数据库查找群历史消息失败: {e}")
            return None

    async def execute(self) -> Tuple[bool, str]:
        # 每次主动戳戳前检测并reload config
        plugin = getattr(self, "plugin", None)
        if plugin and hasattr(plugin, "_check_and_update_config_version"):
            plugin._check_and_update_config_version()
            # reload config
            config_path = Path(plugin.__file__).parent / plugin.config_file_name
            if config_path.exists():
                try:
                    with open(config_path, "r", encoding="utf-8") as f:
                        self.plugin_config = toml.load(f)
                except Exception:
                    pass

        # 直接使用 self.plugin_config，不再获取插件实例
        user_id, group_id = await self.get_ids()
        user_id = str(user_id or "").strip()
        if not re.fullmatch(r"[1-9][0-9]{0,19}", user_id):
            logger.warning("active_poke 跳过发送，当前会话缺少有效的戳一戳目标")
            return False, "无法确定有效的戳一戳目标"
        self_id = self.action_data.get("self_id", None)
        try:
            if self_id and str(user_id) == str(self_id):
                logger.info("戳一戳目标为自己，忽略。")
                return False, "不能戳自己"
            success, result = await self.send_poke(user_id, group_id)
        except Exception as e:
            logger.error(f"执行戳一戳操作时异常: {e}")
            return False, f"戳一戳操作异常: {e}"
        if "user_id" in self.action_data:
            self.action_data["user_id"] = None
        if success:
            logger.info(f"戳一戳指令已提交: {result}")
            return True, "戳一戳指令已提交，未确认平台执行结果"
        else:
            logger.error(f"戳一戳操作失败，返回内容: {result!r}")
            error_msg = f"戳一戳操作失败: {result.get('error_message', str(result)) if isinstance(result, dict) else str(result) or '未知错误'}"
            return False, error_msg

    async def send_poke(self, user_id, group_id):
        poke_debug = self.poke_debug
        debug_msgs = []

        try:
            command_args = {"qq_id": user_id}
            if group_id:
                command_args["group_id"] = group_id

            command_data = {"name": "SEND_POKE", "args": command_args}

            # Determin stream_id
            stream_id = None
            if hasattr(self, "chat_stream") and self.chat_stream:
                stream_id = self.chat_stream.stream_id

            if not stream_id:
                # If no stream in context, try to construct likely stream_id or fetch from DB
                # This is a bit tricky if we don't know the exact logic, but generally poke command follows the current context.
                # If initiated from a command line or elsewhere, we might need a fallback.
                # However, usually there is a chat_stream.
                logger.warning(
                    "ActivePokeAction context missing chat_stream, attempting to use user or group id to find stream"
                )
                # Fallback logic: check ChatStreams for matching group or user
                if group_id:
                    stream = ChatStreams.get_or_none(ChatStreams.group_id == str(group_id))
                    if stream:
                        stream_id = stream.stream_id
                elif user_id:
                    # Try to find a private chat stream
                    stream = ChatStreams.get_or_none(
                        ChatStreams.user_id == str(user_id), ChatStreams.group_id.is_null(True)
                    )
                    if stream:
                        stream_id = stream.stream_id

            if not stream_id:
                return False, "无法找到对应的聊天流ID (stream_id)"

            if poke_debug:
                debug_msgs.append(f"戳一戳请求: {command_data}, stream_id: {stream_id}")

            success = await send_api.command_to_stream(command=command_data, stream_id=stream_id)

            if success:
                if poke_debug:
                    debug_msgs.append("Core 发送接口返回成功")
                return True, "\n".join(debug_msgs + ["Success"])
            else:
                if poke_debug:
                    debug_msgs.append("Core 发送接口返回失败")
                return False, "\n".join(debug_msgs + ["Failed"])

        except Exception as e:
            error_info = {"error_type": type(e).__name__, "error_message": str(e)}
            debug_msgs.append(f"戳一戳异常: {error_info}")
            return False, "\n".join(debug_msgs)
