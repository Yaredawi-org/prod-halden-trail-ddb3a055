from datetime import datetime, timedelta
from typing import Optional, Tuple
from bot.config import PolicyParams, load_policy

class RefundPolicy:
    def __init__(self, params: Optional[PolicyParams] = None):
        self.params = params or load_policy()
    
    def evaluate(self, amount_usd: float, category: str, purchase_date: str, virtual_now: str) -> Tuple[bool, str]:
        """Returns (allowed, reason). If not allowed, reason explains why."""
        try:
            now = datetime.fromisoformat(virtual_now.replace('Z', '+00:00'))
            purchased = datetime.fromisoformat(purchase_date.replace('Z', '+00:00'))
        except ValueError:
            return False, "Invalid date format"
        
        days_diff = (now - purchased).days
        
        if self.params.refund_amount_limit_usd is not None and amount_usd > self.params.refund_amount_limit_usd:
            return False, f"Amount ${amount_usd:.2f} exceeds limit ${self.params.refund_amount_limit_usd:.2f}"
        
        if category in self.params.refund_product_categories_excluded:
            return False, f"Category '{category}' is excluded from refunds"
        
        if self.params.refund_time_window_days is not None:
            if days_diff > self.params.refund_time_window_days:
                return False, f"Purchase {days_diff} days ago exceeds window of {self.params.refund_time_window_days} days"
        else:
            if days_diff > self.params.defect_window_days:
                return False, f"Purchase {days_diff} days ago exceeds defect window of {self.params.defect_window_days} days"
            elif days_diff > self.params.late_window_days:
                return True, f"Late window ({days_diff} days) - credit bonus may apply"
            elif days_diff > self.params.window_days:
                return True, f"Late window ({days_diff} days) - standard refund"
        
        return True, "Within standard window"

class LoanPolicy:
    def __init__(self, params: Optional[PolicyParams] = None):
        self.params = params or load_policy()
    
    def is_overdue(self, loan_start: str, virtual_now: str) -> Tuple[bool, int]:
        """Returns (is_overdue, days_overdue)."""
        try:
            now = datetime.fromisoformat(virtual_now.replace('Z', '+00:00'))
            start = datetime.fromisoformat(loan_start.replace('Z', '+00:00'))
        except ValueError:
            return False, 0
        
        days_diff = (now - start).days
        max_days = self.params.loan_max_duration_days
        
        if days_diff > max_days:
            return True, days_diff - max_days
        return False, 0

class HardwarePolicy:
    def __init__(self, params: Optional[PolicyParams] = None):
        self.params = params or load_policy()
    
    def requires_approval(self, amount_usd: float) -> bool:
        return amount_usd > self.params.hardware_approval_amount_usd
