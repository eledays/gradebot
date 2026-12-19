"""Public database API. All stores share one transactional SQLite connection."""

from .storage.birthdays import BirthdayStore
from .storage.groups import GroupStore
from .storage.mcp import McpStore
from .storage.members import MemberStore
from .storage.models import ConfiguredSheet as ConfiguredSheet
from .storage.models import DuplicateTitleError as DuplicateTitleError
from .storage.models import ExtensionWorkbook as ExtensionWorkbook
from .storage.models import RemovedSheet as RemovedSheet
from .storage.models import WorkbookDraft as WorkbookDraft
from .storage.models import WorkbookRemoval as WorkbookRemoval
from .storage.models import WorkbookTab as WorkbookTab
from .storage.models import normalized_title as normalized_title
from .storage.notifications import NotificationStore
from .storage.transition import TransitionStore
from .storage.workbooks import WorkbookStore


class Database(GroupStore, MemberStore, WorkbookStore, BirthdayStore, NotificationStore, McpStore, TransitionStore):
    """Application database with all feature operations on one connection."""
