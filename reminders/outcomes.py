from dataclasses import dataclass
from enum import Enum
import re


class DeliveryOutcome(str, Enum):
    SENT = "sent"
    FAILED = "failed"
    DELIVERY_UNKNOWN = "delivery_unknown"


@dataclass(frozen=True)
class DeliveryResult:
    outcome: DeliveryOutcome
    reason_code: str = ""

    def __post_init__(self):
        if not isinstance(self.outcome, DeliveryOutcome):
            raise ValueError("invalid_delivery_outcome")

        if not re.fullmatch(r"[a-z0-9_]{0,64}", self.reason_code):
            raise ValueError("invalid_reason_code")

        if (
            self.outcome != DeliveryOutcome.SENT
            and not self.reason_code
        ):
            raise ValueError("failure_reason_required")