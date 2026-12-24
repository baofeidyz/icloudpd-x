"""领域枚举 —— 全部状态以字符串形式持久化，新增取值只增不改。

这些枚举是领域词汇表：adapters/inventory/jobs/downloads 等模块
都只用这里的名字表达状态，不直接使用上游内部字段。
"""

from enum import StrEnum


class ScanState(StrEnum):
    """扫描生命周期（spec §6）。"""

    CREATED = "CREATED"
    SCANNING = "SCANNING"
    VALIDATING = "VALIDATING"
    COMPLETE = "COMPLETE"
    INCOMPLETE = "INCOMPLETE"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class CoverageState(StrEnum):
    """扫描覆盖状态（spec §6）：COMPLETE_OBSERVED 不代表苹果未暴露的资源已被扫描。"""

    COMPLETE_OBSERVED = "COMPLETE_OBSERVED"
    PARTIAL = "PARTIAL"
    UNKNOWN = "UNKNOWN"


class ResourceRole(StrEnum):
    """媒体组件角色（spec §5）。具体可用集合由上游审计后收窄，unknown 必须保留。"""

    ORIGINAL_IMAGE = "original_image"
    ORIGINAL_VIDEO = "original_video"
    LIVE_MOTION = "live_motion"
    EDITED_IMAGE = "edited_image"
    EDITED_VIDEO = "edited_video"
    # photo_size 设置的预览级版本（optional，永不影响「已验证备份」结论）
    MEDIUM_IMAGE = "medium_image"
    THUMB_IMAGE = "thumb_image"
    UNKNOWN = "unknown"


class MediaType(StrEnum):
    IMAGE = "image"
    VIDEO = "video"
    UNKNOWN = "unknown"


class VerifyLevel(StrEnum):
    """文件校验等级（spec §9）。

    The highest level says "the bytes equal what was downloaded and hashed".
    There is deliberately no level above it: iCloud's fileChecksum is not a hash
    of the delivered bytes (checked against 474 real files in 2026-12), so nothing
    can claim that a local file equals the cloud's content.
    """

    UNVERIFIED = "UNVERIFIED"
    SIZE_MATCH = "SIZE_MATCH"
    TRANSFER_VERIFIED = "TRANSFER_VERIFIED"
    CORRUPT = "CORRUPT"

    @classmethod
    def strength(cls, level: "VerifyLevel") -> int:
        """校验强度序（越大越可信；CORRUPT 不参与强度比较）。"""
        order = {
            cls.UNVERIFIED: 0,
            cls.SIZE_MATCH: 1,
            cls.TRANSFER_VERIFIED: 2,
        }
        return order.get(level, -1)


class LocalFileState(StrEnum):
    ACTIVE = "ACTIVE"
    MISSING = "MISSING"  # DB 记录存在但磁盘文件消失
    QUARANTINED = "QUARANTINED"  # 异常原件隔离保留，不删除


class SyncTaskState(StrEnum):
    """下载任务状态机（spec §8）。"""

    PENDING = "PENDING"
    DOWNLOADING = "DOWNLOADING"
    VERIFYING = "VERIFYING"
    VERIFIED = "VERIFIED"
    RETRY_WAIT = "RETRY_WAIT"
    AUTH_REQUIRED = "AUTH_REQUIRED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class DiffResultType(StrEnum):
    """差异计算结果分类（spec §7）。"""

    MISSING = "MISSING"
    VERIFIED = "VERIFIED"
    SIZE_MISMATCH = "SIZE_MISMATCH"
    CORRUPT = "CORRUPT"
    VERSION_CHANGED = "VERSION_CHANGED"
    UNVERIFIED = "UNVERIFIED"
    AMBIGUOUS = "AMBIGUOUS"
    LOCAL_ONLY = "LOCAL_ONLY"
    REMOTE_REMOVED = "REMOTE_REMOVED"
    UNSUPPORTED = "UNSUPPORTED"


class MatchLevel(StrEnum):
    """迁移候选匹配等级（spec §10），从强到弱。"""

    CONTENT_VERIFIED = "CONTENT_VERIFIED"  # 遗留：仅旧数据库中的候选；iCloud 校验值无法比对内容
    HEURISTIC = "HEURISTIC"  # 文件名+大小(+时间+角色) 辅助匹配
    AMBIGUOUS = "AMBIGUOUS"  # 多个候选或同名同大小无法区分
    UNVERIFIED = "UNVERIFIED"  # 仅文件名等弱证据，不足以证明


class MigrationCandidateState(StrEnum):
    DISCOVERED = "DISCOVERED"
    CONFIRMED = "CONFIRMED"
    REJECTED = "REJECTED"
    APPLIED = "APPLIED"


class AuthState(StrEnum):
    """账户认证状态（API/Adapter 之间共享的词汇）。"""

    NOT_CONFIGURED = "NOT_CONFIGURED"
    PENDING_MFA = "PENDING_MFA"
    AUTHENTICATED = "AUTHENTICATED"
    EXPIRED = "EXPIRED"
    ERROR = "ERROR"


class ErrorCode(StrEnum):
    """错误分类（spec §14：区分传输失败、认证暂停、分页不完整、本地 IO、版本不确定）。"""

    TRANSFER_FAILED = "TRANSFER_FAILED"
    HTTP_ERROR = "HTTP_ERROR"
    RATE_LIMITED = "RATE_LIMITED"
    AUTH_REQUIRED = "AUTH_REQUIRED"
    AUTH_EXPIRED = "AUTH_EXPIRED"
    PAGINATION_INCOMPLETE = "PAGINATION_INCOMPLETE"
    LOCAL_IO = "LOCAL_IO"
    DISK_FULL = "DISK_FULL"
    VERSION_UNCERTAIN = "VERSION_UNCERTAIN"
    VERIFY_FAILED = "VERIFY_FAILED"
    SIZE_MISMATCH = "SIZE_MISMATCH"
    UNSUPPORTED_CONTENT = "UNSUPPORTED_CONTENT"
    UNKNOWN = "UNKNOWN"
