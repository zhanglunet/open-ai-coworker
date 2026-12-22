"""Open AI Coworker：开源自托管的 AI 同事（组织身份/入职审批/权限/团队记忆/审计）。"""

from .audit import AuditLog
from .drafts import DraftQueue, FeishuAdapter
from .memory import MemoryStore
from .onboarding import InvalidTransition, Onboarding
from .permissions import Decision, PermissionPolicy
from .profile import CoworkerProfile

__version__ = "0.1.0"

__all__ = [
    "AuditLog",
    "CoworkerProfile",
    "Decision",
    "DraftQueue",
    "FeishuAdapter",
    "InvalidTransition",
    "MemoryStore",
    "Onboarding",
    "PermissionPolicy",
    "__version__",
]
