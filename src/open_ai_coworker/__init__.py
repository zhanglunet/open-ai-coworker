"""Open AI Coworker：开源、公网自托管的 AI 同事（组织身份/入职审批/权限/团队记忆/审计）。"""

from .approvals import Approvals
from .audit import AuditLog
from .coworker import CoworkerStore
from .drafts import DraftQueue, send_draft
from .feishu import FeishuAdapter, FeishuConfigError, FeishuError
from .im import IMAdapter, InboundMessage
from .inbox import Inbox
from .memory import MemoryStore
from .model import ModelClient, ModelConfigError, ModelError
from .onboarding import InvalidTransition, Onboarding
from .people import PeopleStore
from .permissions import Decision, PermissionPolicy, authorize_group_action
from .profile import CoworkerProfile

__version__ = "0.3.0"

__all__ = [
    "Approvals",
    "AuditLog",
    "CoworkerProfile",
    "CoworkerStore",
    "Decision",
    "DraftQueue",
    "FeishuAdapter",
    "FeishuConfigError",
    "FeishuError",
    "IMAdapter",
    "InboundMessage",
    "Inbox",
    "InvalidTransition",
    "MemoryStore",
    "ModelClient",
    "ModelConfigError",
    "ModelError",
    "Onboarding",
    "PeopleStore",
    "PermissionPolicy",
    "authorize_group_action",
    "send_draft",
    "__version__",
]
