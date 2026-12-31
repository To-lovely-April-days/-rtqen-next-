"""资料这块用到的取值。库里存的就是这些首字母大写的字符串，和老库一致。"""
from __future__ import annotations


class KbTier:
    SHARED = "Shared"      # 集团共享库：总部下发，本地只读
    PRIVATE = "Private"    # 本公司私有库
    PUBLIC = "Public"      # 对外公开库：只放审定发布的副本
    ALL = ("Shared", "Private", "Public")   # 列表按这个顺序排


class ParseStatus:
    NOT_PARSED = "NotParsed"     # 传上来了，还没送去读
    QUEUED = "Queued"
    PARSING = "Parsing"
    PARSED = "Parsed"            # 只有这个状态查得到
    FAILED = "Failed"            # parse_error 里写具体原因
    WAITING = "Waiting"          # 知识库暂时连不上：等着，不算失败
    REPARSING = "Reparsing"
    STORED_ONLY = "StoredOnly"   # 三维图、CAD、压缩包、视频：读不出文字，只存档
    ALL = ("NotParsed", "Queued", "Parsing", "Parsed", "Failed", "Waiting", "Reparsing", "StoredOnly")
    BUSY = ("Queued", "Parsing", "Reparsing")


class ReviewStatus:
    APPROVED = "Approved"
    PENDING = "Pending"
    REJECTED = "Rejected"
    ALL = ("Approved", "Pending", "Rejected")


class DocVisibility:
    COMPANY = "Company"          # 按密级和角色，公司里能查的人都能查
    DEPARTMENT = "Department"    # 上传人所在部门的人，加上他的主管
    DEPARTMENTS = "Departments"  # 指定的几个部门（含它们的下级部门），加上上传人和他的主管
    OWNER = "Owner"              # 没分享：只有上传人自己，主管和资料管理员也看不到；不用审
    ALL = ("Company", "Department", "Departments", "Owner")


class ChunkStrategy:
    GENERAL = "General"
    ALL = ("ByHeading", "ByClause", "ByRow", "BySemantic", "General")


class JobStatus:
    QUEUED = "Queued"
    RUNNING = "Running"
    WAITING = "Waiting"
    SUCCEEDED = "Succeeded"
    FAILED = "Failed"
    CANCELLED = "Cancelled"
    ACTIVE = ("Queued", "Running", "Waiting")


class JobKind:
    PARSE = "Parse"
    REPARSE = "Reparse"


class ConfigKeys:
    UPLOAD_MAX_FILE_MB = "upload.max_file_mb"
    UPLOAD_MAX_BATCH = "upload.max_batch"
    UPLOAD_DEFAULT_CLASSIFICATION = "upload.default_classification"
    RERANK_TOP_N = "retrieval.rerank_top_n"
    SCORE_THRESHOLD = "retrieval.score_threshold"


VIRTUAL_PREFIX = "virtual:"   # 这种文件键是业务模块自己维护的条目（故障案例等），没有原件
TRASH_DAYS = 30
