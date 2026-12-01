import uuid

from django.db import models
from django.db.models import Q


class AIBudget(models.Model):
    # One shared lifetime budget for this prototype; no automatic reset.
    name = models.CharField(max_length=32, primary_key=True, default="prototype")
    max_requests = models.PositiveBigIntegerField(default=0)
    reserved_requests = models.PositiveBigIntegerField(default=0)


class AIRequest(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    state = models.CharField(max_length=16, default="reserved")
    reason_code = models.CharField(max_length=64, blank=True)
    input_tokens = models.PositiveBigIntegerField(null=True, blank=True)
    output_tokens = models.PositiveBigIntegerField(null=True, blank=True)
    total_tokens = models.PositiveBigIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(state="reserved", finished_at__isnull=True)
                    | Q(state="finished", finished_at__isnull=False)
                ),
                name="ai_request_state_timestamp",
            ),
            models.CheckConstraint(
                condition=(
                    Q(input_tokens__isnull=True, output_tokens__isnull=True, total_tokens__isnull=True)
                    | Q(input_tokens__isnull=False, output_tokens__isnull=False, total_tokens__isnull=False)
                ),
                name="ai_request_complete_usage",
            ),
        ]
