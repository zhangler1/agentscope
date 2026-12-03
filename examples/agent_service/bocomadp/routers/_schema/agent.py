# -*- coding: utf-8 -*-
"""Request / response schemas for the BocomADP agent router (expert team)."""
import warnings
from datetime import datetime

from pydantic import BaseModel, Field

from agentscope.agent import ContextConfig, ReActConfig
from agentscope.app.storage import InviteConfig
from agentscope.app._service import AgentView


class CreateAgentRequest(BaseModel):
    """Request body for creating a new agent."""

    name: str = Field(description="Display name of the agent.")
    description: str = Field(
        default="",
        description=(
            "智能体简介（一句话说明它能做什么）。随 AgentData 存进 "
            "``agents.payload``；不传则空串。"
        ),
    )
    system_prompt: str = Field(
        default="你是一个乐于助人的AI助手。",
        description="Base system prompt fed to the agent.",
    )
    context_config: ContextConfig = Field(
        default_factory=ContextConfig,
        description="Context-window management configuration.",
    )
    react_config: ReActConfig = Field(
        default_factory=ReActConfig,
        description="ReAct loop configuration.",
    )
    invite_config: InviteConfig = Field(
        default_factory=InviteConfig,
        description=(
            "Invite-pool settings for this agent. See "
            ":class:`InviteConfig` — enforces the "
            "``invitable ⇒ non-empty description`` invariant."
        ),
    )
    parent_agent_id: str | None = Field(
        default=None,
        description=(
            "When set, this new agent is created as a member of the "
            "expert team led by the referenced agent. The leader's "
            "team_config.member_ids is updated to include the new agent "
            "automatically. Leave None to create a plain agent."
        ),
    )
    is_team: bool = Field(
        default=False,
        description=(
            "When True (and ``parent_agent_id`` is None), the new agent is "
            "created as an expert-team leader with an empty ``team_config`` "
            "so it is already classified as a team in listings even before "
            "any member references it. Ignored when ``parent_agent_id`` is "
            "set (a member cannot also be a leader)."
        ),
    )


class CreateAgentResponse(BaseModel):
    """Response body after creating an agent."""

    agent_id: str = Field(description="Server-assigned agent identifier.")


class CopyAgentRequest(BaseModel):
    """Request body for copying an agent（只复制本体，不搬技能）。"""

    name: str | None = Field(
        default=None,
        description=(
            "新智能体名；缺省为 '<源名> 副本'。不允许与库里任何智能体重名。"
        ),
    )


class UpdateAgentRequest(BaseModel):
    """Request body for partially updating an agent.

    Omit any field to keep its current value.
    """

    name: str | None = Field(default=None, description="New display name.")
    description: str | None = Field(
        default=None,
        description=(
            "New description. Omit to keep the current value; pass an "
            "empty string to clear it."
        ),
    )
    system_prompt: str | None = Field(
        default=None,
        description="New system prompt.",
    )
    context_config: ContextConfig | None = Field(
        default=None,
        description="New context configuration.",
    )
    react_config: ReActConfig | None = Field(
        default=None,
        description="New ReAct loop configuration.",
    )
    invite_config: InviteConfig | None = Field(
        default=None,
        description=(
            "New invite-pool settings. Pass the full :class:`InviteConfig` "
            "object to update; omit to leave both invitable-related "
            "fields unchanged."
        ),
    )

    login_name: str | None = Field(
        default=None,
        max_length=255,
        description=(
            "创建人登录名——仅用于给存量老智能体补录创建人。"
            "只在该智能体当前没有创建人（列表里 login_name 为空）时"
            "写入；已有创建人则忽略（不覆盖、不报错）。"
            "普通编辑不要传这两个字段：编辑不读请求头里的身份，"
            "避免管理员编辑他人智能体时把创建人改成自己。"
        ),
    )
    user_name: str | None = Field(
        default=None,
        max_length=255,
        description=(
            "创建人中文姓名——同 login_name：只补空、不覆盖，"
            "仅供存量老智能体补录创建人。"
        ),
    )

class PublishInfoView(BaseModel):
    """发布档案（用户点发布时填的表单原值）。

    挂在 ``TeamAgentView.publish_info`` 下，**包成对象**而不是摊平成
    顶层字段：``data.description`` 是"智能体简介"（智能体本体的
    AgentData 字段），本模型的 ``description`` 是"发布说明"（发布弹窗
    填的那栏）——两者同名不同义，放进各自的容器里就不会撞车。
    """

    department: str = Field(
        default="",
        description="所属部门（发布弹窗填写的原值；未发布过为空串）。",
    )
    system_name: str = Field(
        default="",
        description="所属系统（发布弹窗填写的原值；未发布过为空串）。",
    )
    tag: str = Field(
        default="",
        description="业务条线（发布时选择，即市场标签；未发布过为空串）。",
    )
    description: str = Field(
        default="",
        description="发布说明（发布弹窗填写的用途介绍）；未发布过为空串。",
    )


class TeamAgentView(AgentView):
    """Agent view re-deriving the expert-team fields.

    ``is_team`` / ``parent_agent_id`` / ``is_self_built`` used to live on
    the framework :class:`AgentView`; they were moved out of ``src/`` into
    the ``expert_team_relations`` table. This subclass re-exposes them so
    the wire contract of the list / update endpoints is unchanged.
    """

    is_team: bool = False
    parent_agent_id: str | None = None
    # None at top-level (not a member query); True/False only when the
    # list was queried with ``parent_agent_id`` — mirrors the historical
    # framework ``AgentView`` contract.
    is_self_built: bool | None = None
    # 发布/审批状态（列表接口批量附带，与 GET /agent/owned 的
    # OwnedAgentView.publish_status 同口径）。
    publish_status: str = Field(
        default="not_submitted",
        description=(
            "发布/审批状态：not_submitted（未发布/待发布）/ pending"
            "（待审核）/ approved（已通过，= 已在市场）/ rejected"
            "（已驳回）。已在市场的智能体（含平台内置手动上架）恒为"
            " approved。"
        ),
    )
    delete_status: str = Field(
        default="",
        description=(
            "删除审批状态：**仅当删除申请在途时为 `pending`**；"
            "未申请过删除、申请已被驳回、无记录等情况一律为空串。"
            "它不改变 ``publish_status``——删除申请在途时智能体仍在"
            "市场，``publish_status`` 仍是 approved。前端列表按本字段"
            "判断「删除审批中」。"
        ),
    )
    publish_info: PublishInfoView = Field(
        default_factory=PublishInfoView,
        description=(
            "发布档案（用户点发布时填的表单原值）：department / "
            "system_name / tag / description，供前端回显发布弹窗"
            "（已驳回重新发布时省得重填）。无档案（not_submitted）时"
            "四项皆为空串。**包成对象**是为了和 data.description"
            "（智能体简介）区分开，两者同名的 description 含义不同。"
        ),
    )
    review_reason: str | None = Field(
        default=None,
        description=(
            "审批结论（审批人写的那段话，已办结就有值）：publish_status"
            "=rejected 时是**驳回理由**、=approved 时是**审批意见**"
            "（通过时没写意见则为空串）；pending / not_submitted 为 "
            "null。**前端按 publish_status 决定这栏显示什么文案**。"
        ),
    )
    reviewer: str = Field(
        default="",
        description=(
            "审批人 user_id。未提交过发布（not_submitted）或审批记录"
            "已随下架清除时为空串。"
        ),
    )
    reviewed_at: datetime | None = Field(
        default=None,
        description="审批时间（ISO 8601）；未审批为 null。",
    )
    concurrency_limit: int = Field(
        default=1,
        description=(
            "当前生效的同时对话并发路数（GET /agent/ 列表批量附带）。"
            "未通过发布审批 / 已过审但无显式配置 / 审批状态不可用，均为 1；"
            "已过审则按 PUT /agents/chat-concurrency 的配置值原样展示"
            "（显式配 0 = 不限，也展示 0）。"
        ),
    )
    login_name: str = Field(
        default="",
        description=(
            "创建人登录名（创建时取 login_name 请求头，或用 PATCH body "
            "的 login_name 补录空值；落在 agents_extend.payload 顶层键）；"
            "老数据没传过为空串。"
        ),
    )
    user_name: str = Field(
        default="",
        description=(
            "创建人中文姓名（创建时取 user_name 请求头，或用 PATCH body "
            "的 user_name 补录空值；落在 agents_extend.payload 顶层键）；"
            "老数据没传过为空串。"
        ),
    )
    update_time: datetime | None = Field(
        default=None,
        description=(
            "最后更新时间，与 ``updated_at`` 同值（复用框架 "
            "agents.updated_at，PATCH 时自动写），不新增表列。"
        ),
    )


class CopyAgentResponse(TeamAgentView):
    """Response body for ``POST /agent/{agent_id}/copy``.

    与 ``GET /agent/`` 的列表元素、``PATCH /agent/{id}`` 的响应**同构**
    （都是 :class:`TeamAgentView`）：``id`` / ``created_at`` / ``updated_at``
    / ``user_id`` / ``source`` / ``data`` / ``editable`` / ``is_team`` /
    ``parent_agent_id`` / ``is_self_built`` —— 前端可以把它直接当成一个
    智能体对象插进列表，不需要再调一次 ``GET``。

    只复制本体、不搬技能（技能按会话存储在 workspace 里，不属于智能体
    配置），因此也没有任何"复制过程信息"需要返回："复制成功"由 HTTP 201
    表达。

    - ``editable`` 恒为 ``True``（复制品归属调用者，与 ``PATCH`` 的响应
      口径一致——那两处都是在权限校验之后构造的视图）；
    - 新建的复制品 ``is_team=False`` / ``parent_agent_id=None`` /
      ``is_self_built=None``（团队关系不复制）；
    - ``skills`` 是**源智能体所属模板行**声明的技能清单
      （``agent_template.skills``），只透出、不安装。
    """

    agent_id: str = Field(
        description=(
            "新智能体 id；与 :attr:`id` 同值，保留以兼容“只取 agent_id”"
            "的旧调用方。"
        ),
    )
    skills: list[str] = Field(
        default_factory=list,
        description=(
            "**源**智能体在 ``agent_template`` 名单里声明的 ``skills``"
            "（期望安装的技能清单，元素形如 ``namespace:name``，如 "
            "``global:rollback-check-sql``）。"
            "取值与 ``GET /agent/template/agents`` 的模板行同源；"
            "源不在模板名单内（或存储层不可用）时为空列表。"
            "本端点只**返回清单**，不代为安装（技能仍由调用方按清单"
            "逐个调 ``POST /workspace/skill/download/{namespace}:{name}``）。"
        ),
    )


class ListAgentsResponse(BaseModel):
    """Response body for listing agents."""

    agents: list[TeamAgentView] = Field(description="Agent records.")
    total: int = Field(description="Total number of agents.")


class OwnedAgentView(BaseModel):
    """一条"我名下拥有"的智能体视图（``GET /agent/owned``）。

    与 ``GET /agent/``（可见性视图：自己的 + 别人共享给我的 + 隐藏
    自建成员）不同，本视图是**纯归属清单**：只含 ``user_id=调用者``
    且 ``source='user'`` 的记录——共享进来的别人的智能体不出现，
    ``source='team'`` 的派生 worker 不出现，**专家团自建成员也不
    返回**（成员独属其团，明细走 ``GET /agent/?parent_agent_id=``）。
    """

    id: str = Field(description="智能体 id。")
    name: str = Field(description="智能体名称。")
    description: str = Field(
        default="",
        description=(
            "智能体简介（AgentData.description）；历史脏数据缺字段时兜底空串。"
        ),
    )
    system_prompt: str = Field(
        default="",
        description=(
            "智能体提示词（AgentData.system_prompt，创建/编辑时填的"
            "那份）；历史脏数据缺字段时兜底空串。"
        ),
    )
    is_team: bool = Field(default=False, description="是否专家团团长。")
    parent_agent_id: str | None = Field(
        default=None,
        description="作为自建成员挂在其名下的团长 id；非团队成员为 null。",
    )
    is_self_built: bool | None = Field(
        default=None,
        description="是否某团长的自建成员；非成员场景为 null。",
    )
    created_at: datetime | None = Field(default=None, description="创建时间。")
    updated_at: datetime | None = Field(default=None, description="最后更新时间。")
    publish_status: str = Field(
        default="not_submitted",
        description=(
            "发布/审批状态：not_submitted（从未提交）/ pending（审核中）"
            "/ approved（已上架市场）/ rejected（已拒绝）。已在市场的"
            "智能体（含平台内置手动上架）恒为 approved。"
        ),
    )
    delete_status: str = Field(
        default="",
        description=(
            "删除审批状态：**仅当删除申请在途时为 `pending`**；"
            "未申请过删除、申请已被驳回、无记录等情况一律为空串。"
            "与 GET /agent/ 的同名字段同口径。"
        ),
    )
    publish_info: PublishInfoView = Field(
        default_factory=PublishInfoView,
        description=(
            "发布档案（用户点发布时填的表单原值）：department / "
            "system_name / tag / description，供前端回显发布弹窗"
            "（已驳回重新发布时省得重填）。无档案（not_submitted）时"
            "四项皆为空串。与 GET /agent/ 的同名字段同口径。"
        ),
    )
    reviewer: str = Field(
        default="",
        description=(
            "审批人 user_id；未提交过发布、或审批记录已随下架清除时为"
            "空串。与 GET /agent/ 的同名字段同口径。"
        ),
    )
    reviewed_at: datetime | None = Field(
        default=None,
        description="审批时间（ISO 8601）；未审批为 null。",
    )
    review_reason: str | None = Field(
        default=None,
        description=(
            "审批结论（审批人写的那段话，已办结就有值）：publish_status"
            "=rejected 时是**驳回理由**、=approved 时是**审批意见**"
            "（通过时没写意见则为空串）；pending / not_submitted 为 "
            "null。**前端按 publish_status 决定这栏显示什么文案**。"
        ),
    )


class ListOwnedAgentsResponse(BaseModel):
    """Response body for ``GET /agent/owned``."""

    agents: list[OwnedAgentView] = Field(description="本人名下智能体列表。")
    total: int = Field(description="总数（分页前）。")


class AgentSchemaResponse(BaseModel):
    """**Deprecated.** JSON Schema fragments used by the frontend to
    render the agent create / edit forms.

    Superseded by :class:`AgentSchemaV2Response`, which returns the full
    :class:`AgentData` JSON Schema in a single ``schema`` field so newly
    added agent fields (like the ``invite_config`` sub-model) reach the
    frontend automatically without the router having to know about them.

    The frontend previously split :class:`AgentData` into three
    hand-picked sections (``identity``, ``context_config``,
    ``react_config``) here, which required a router edit every time a
    new user-editable field landed on :class:`AgentData`. Kept for
    backwards compatibility with pre-v2 API consumers.
    """

    identity: dict = Field(
        description=(
            "Schema for the agent's identity fields (``name``, "
            "``system_prompt``)."
        ),
    )
    context_config: dict = Field(
        description="Schema for ``ContextConfig``.",
    )
    react_config: dict = Field(
        description="Schema for ``ReActConfig``.",
    )


# The ``schema`` field name below is intentional — the wire contract for
# ``GET /agent/schema/v2`` is ``{"schema": ...}`` so the response is
# self-documenting. Pydantic v2's :meth:`BaseModel.schema` is a
# deprecated legacy classmethod (superseded by ``model_json_schema``);
# a like-named instance field triggers a cosmetic "shadows an attribute
# in parent BaseModel" warning that is irrelevant here because we never
# call the legacy classmethod. Suppress it locally instead of adding an
# alias that would obscure the wire contract at every call site.
with warnings.catch_warnings():
    warnings.filterwarnings(
        "ignore",
        message=r'Field name "schema" in "AgentSchemaV2Response"',
    )

    class AgentSchemaV2Response(BaseModel):
        """Response for ``GET /agent/schema/v2``.

        Wraps the full :class:`AgentData` JSON Schema in a single
        ``schema`` field so the frontend can render every user-editable
        property without the router having to enumerate them.
        """

        schema: dict = Field(
            description=(
                "Full :class:`AgentData` JSON Schema. All user-editable "
                "fields appear as top-level entries in ``properties`` — "
                "the frontend derives its section grouping from this "
                "single schema."
            ),
        )
