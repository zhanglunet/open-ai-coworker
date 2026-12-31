"""Open AI Coworker：开源、公网自托管的 AI 同事（组织身份/入职审批/权限/团队记忆/审计）。"""

from .approvals import Approvals
from .audit import AuditLog
from .coworker import CoworkerStore
from .drafts import DraftQueue, send_draft
from .feishu import FeishuAdapter, FeishuConfigError, FeishuError
from .im import IMAdapter, InboundMessage
from .inbox import Inbox
from .memory import AliasResolver, MemoryStore, entry_urn
from .model import ModelClient, ModelConfigError, ModelError
from .onboarding import InvalidTransition, Onboarding
from .people import PeopleStore
from .permissions import Decision, PermissionPolicy, authorize_group_action
from .profile import CoworkerProfile
from .proposals import MemoryProposals
from .requirements import RequirementStore
from .schedules import ScheduleStore
from .tasknet import (
    DeploymentConfig,
    DirectTransport,
    OutboundPollTransport,
    Receipt,
    Task,
    TasknetClient,
    TasknetConfigError,
    TasknetError,
    TaskStateStore,
    TaskTransport,
    transport_from_config,
)

__version__ = "0.11.0"

__all__ = [
    "AliasResolver",
    "Approvals",
    "AuditLog",
    "CoworkerProfile",
    "CoworkerStore",
    "Decision",
    "DeploymentConfig",
    "DirectTransport",
    "DraftQueue",
    "FeishuAdapter",
    "FeishuConfigError",
    "FeishuError",
    "IMAdapter",
    "InboundMessage",
    "Inbox",
    "InvalidTransition",
    "MemoryProposals",
    "MemoryStore",
    "ModelClient",
    "ModelConfigError",
    "ModelError",
    "Onboarding",
    "OutboundPollTransport",
    "PeopleStore",
    "PermissionPolicy",
    "Receipt",
    "RequirementStore",
    "ScheduleStore",
    "Task",
    "TaskStateStore",
    "TaskTransport",
    "TasknetClient",
    "TasknetConfigError",
    "TasknetError",
    "authorize_group_action",
    "entry_urn",
    "send_draft",
    "transport_from_config",
    "__version__",
]
