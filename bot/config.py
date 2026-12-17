import json
import os
from dataclasses import dataclass, field
from typing import List, Optional
from pathlib import Path

@dataclass
class PolicyParams:
    test_mode_only: bool = True
    idempotency_required: bool = True
    standard_window_days: int = 14
    window_days: int = 14
    late_window_days: int = 60
    defect_window_days: int = 365
    approval_limit_usd: float = 300.0
    fee_usd: float = 0.0
    label_fee_usd: float = 0.0
    incomplete_deduction_pct: float = 0.0
    deduction_pct: float = 0.0
    late_credit_bonus_pct: float = 0.0
    bonus_pct: float = 0.0
    max_history_count: int = 3
    approval_channel: str = "#it-ops"
    reply_signature: str = "\u2014 Automated Refund Bot"
    loan_max_duration_days: int = 14
    hardware_approval_amount_usd: float = 300.0
    use_idempotency_key: bool = True
    schedule_overdue_check: str = "daily"
    virtual_now: str = "2026-12-15T11:00:00Z"
    refund_amount_limit_usd: Optional[float] = None
    refund_product_categories_excluded: List[str] = field(default_factory=list)
    refund_time_window_days: Optional[int] = None
    escalation_channels: List[str] = field(default_factory=lambda: ["#it-ops"])

DEFAULT_POLICY = PolicyParams()

_policy_cache: Optional[PolicyParams] = None
_policy_mtime: float = 0.0

CONFIG_PATH = Path(os.getenv("HALDEN_CONFIG", "/etc/halden/policy.json"))

def load_policy() -> PolicyParams:
    global _policy_cache, _policy_mtime
    try:
        if CONFIG_PATH.exists():
            mtime = CONFIG_PATH.stat().st_mtime
            if _policy_cache is None or mtime > _policy_mtime:
                with open(CONFIG_PATH) as f:
                    data = json.load(f)
                _policy_cache = PolicyParams(**data)
                _policy_mtime = mtime
                logging.info(f"Loaded policy from {CONFIG_PATH}")
        elif _policy_cache is None:
            _policy_cache = DEFAULT_POLICY
    except Exception as e:
        logging.warning(f"Failed to load policy from {CONFIG_PATH}: {e}. Using defaults.")
        if _policy_cache is None:
            _policy_cache = DEFAULT_POLICY
    return _policy_cache

import logging
