MINORS_POLICY_MESSAGE = (
    "This prompt might violate our policies about generating harmful content related to minors."
)
PROMINENT_PEOPLE_POLICY_MESSAGE = (
    "This prompt might violate our policies about generating prominent people."
)


class MinorsPolicyError(RuntimeError):
    pass


class ProminentPeoplePolicyError(RuntimeError):
    pass


def has_minors_policy_error(text: str) -> bool:
    normalized = " ".join(text.lower().split())
    return any(marker in normalized for marker in (
        MINORS_POLICY_MESSAGE.lower(),
        "此提示可能违反了我们关于生成未成年人相关有害内容的政策",
        "此提示可能違反了我們關於生成未成年人相關有害內容的政策",
        "此提示可能違反了我們關於產生未成年人相關有害內容的政策",
    ))


def has_prominent_people_policy_error(text: str) -> bool:
    normalized = " ".join(text.lower().split())
    return any(marker in normalized for marker in (
        PROMINENT_PEOPLE_POLICY_MESSAGE.lower(),
        "此提示可能违反了我们关于生成知名人士相关内容的政策",
        "此提示可能違反了我們關於生成知名人士相關內容的政策",
        "此提示可能違反了我們關於產生知名人士相關內容的政策",
    ))


def content_policy_message(category: str | None, *texts: str) -> str | None:
    """Normalize explicit policy reasons, including already-stored failures."""
    if category == "minors_policy" or any(has_minors_policy_error(t) for t in texts):
        return MINORS_POLICY_MESSAGE
    if category == "prominent_people_policy" or any(has_prominent_people_policy_error(t) for t in texts):
        return PROMINENT_PEOPLE_POLICY_MESSAGE
    return None


UNUSUAL_ACTIVITY_MARKERS = (
    "public_error_unusual_activity",
    "we noticed some unusual activity",
    "we detected unusual activity",
    "我们发现了一些异常活动",
    "我們發現了一些異常活動",
)

MODEL_QUOTA_REASON_PREFIX = "PUBLIC_ERROR_PER_MODEL_DAILY_QUOTA_REACHED"

MODEL_DAILY_QUOTA_MARKERS = (
    "public_error_per_model_daily_quota_reached",
    "daily limit for this model",
    "daily limit reached",
    "daily quota reached",
    "reached your daily limit",
    "reached the daily limit",
    "model's daily limit",
    "每日上限",
    "每日配额",
    "今日配额已用完",
    "今日额度已用完",
)

CONTENT_SAFETY_REASONS = frozenset(
    {
        "PUBLIC_ERROR_UNSAFE_GENERATION",
        "PUBLIC_ERROR_UNSAFE_CONTENT",
        "PUBLIC_ERROR_UNSAFE_FACE",
        "PUBLIC_ERROR_UNSAFE_IDENTITY",
    }
)


class FlowContentPolicyError(RuntimeError):
    """Flow explicitly refused a generation under its content safety policy (non-retryable)."""

    def __init__(self, message: str, *, reason: str = "") -> None:
        super().__init__(message)
        self.reason = reason


def image_quota_pool(model: str, image_size: str | None = None) -> str:
    """Return Flow's shared daily-limit pool key for an image model + size tier (#2023/#2037).

    Measured upstream:
      - Nano Banana 2.1 and Nano Banana 2 Lite share one daily limit pool.
      - Nano Banana 3 has separate 1K and 2K daily limit pools.
      - Nano Banana Pro has its own pool.
    """
    key = (model or "").strip().lower()
    if key in {"gemini-nano-banana-2.1", "nano2", "gemini-3.1-flash-lite-image", "nano2-lite"}:
        return "nano2_shared"
    if key in {"gemini-nano-banana-3", "nano3"}:
        tier = (image_size or "2K").strip().upper()
        return "nano3_1k" if tier == "1K" else "nano3_2k"
    if key in {"gemini-3-pro-image", "nano-pro"}:
        return "nano_pro"
    return key or "default"


def model_quota_reason(reasons: tuple[str, ...] | list[str]) -> str | None:
    for r in reasons:
        if isinstance(r, str) and r.upper().startswith(MODEL_QUOTA_REASON_PREFIX):
            return r
    return None


def has_model_daily_quota_error(text: str) -> bool:
    normalized = " ".join((text or "").lower().split())
    return any(marker in normalized for marker in MODEL_DAILY_QUOTA_MARKERS)


class FlowModelQuotaReachedError(RuntimeError):
    """Flow refused a submit because this model's daily limit is used up (0 Veo credits charged)."""

    def __init__(
        self,
        message: str,
        *,
        model: str = "",
        image_size: str | None = None,
        reason: str = "",
    ) -> None:
        super().__init__(message)
        self.model = model
        self.image_size = image_size
        self.pool = image_quota_pool(model, image_size)
        self.reason = reason or MODEL_QUOTA_REASON_PREFIX
        self.charged = "no"


def unusual_activity_count(text: str) -> int:
    text = " ".join(text.lower().split())
    return sum(text.count(marker) for marker in UNUSUAL_ACTIVITY_MARKERS)


_MINORS_MARKERS = (
    MINORS_POLICY_MESSAGE.lower(),
    "此提示可能违反了我们关于生成未成年人相关有害内容的政策",
    "此提示可能違反了我們關於生成未成年人相關有害內容的政策",
    "此提示可能違反了我們關於產生未成年人相關有害內容的政策",
)
_PROMINENT_MARKERS = (
    PROMINENT_PEOPLE_POLICY_MESSAGE.lower(),
    "此提示可能违反了我们关于生成知名人士相关内容的政策",
    "此提示可能違反了我們關於生成知名人士相關內容的政策",
    "此提示可能違反了我們關於產生知名人士相關內容的政策",
)


def minors_policy_count(text: str) -> int:
    """Occurrences on a page; a reused project keeps older refusal cards."""
    normalized = " ".join(text.lower().split())
    return sum(normalized.count(marker) for marker in _MINORS_MARKERS)


def prominent_people_policy_count(text: str) -> int:
    normalized = " ".join(text.lower().split())
    return sum(normalized.count(marker) for marker in _PROMINENT_MARKERS)
