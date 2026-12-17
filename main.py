import json
import sys
import os
import uuid
from datetime import datetime, timedelta
from typing import Dict, Any, Optional, List


class Policy:
    def __init__(self, params: Dict[str, Any]):
        self.params = params
        self.version = params.get('version', 'v1')
    
    @classmethod
    def load(cls, path: str = 'policy.json') -> 'Policy':
        try:
            with open(path, 'r') as f:
                data = json.load(f)
            return cls(data)
        except FileNotFoundError:
            # Default policy from product mold
            default = {
                "test_mode_only": True,
                "idempotency_required": True,
                "standard_window_days": 14,
                "window_days": 14,
                "late_window_days": 60,
                "defect_window_days": 365,
                "approval_limit_usd": 300.0,
                "fee_usd": 0.0,
                "label_fee_usd": 0.0,
                "incomplete_deduction_pct": 0.0,
                "deduction_pct": 0.0,
                "late_credit_bonus_pct": 0.0,
                "bonus_pct": 0.0,
                "max_history_count": 3,
                "approval_channel": "#it-ops",
                "reply_signature": "\u2014 Automated Refund Bot",
                "loan_max_duration_days": 14,
                "hardware_approval_amount_usd": 300,
                "use_idempotency_key": True,
                "schedule_overdue_check": "daily",
                "virtual_now": "2026-12-15T11:00:00Z",
                "refund_amount_limit_usd": None,
                "refund_product_categories_excluded": [],
                "refund_time_window_days": None,
                "escalation_channels": ["#it-ops"],
                "version": "v1"
            }
            return cls(default)
    
    def get(self, key: str, default=None):
        return self.params.get(key, default)


class WorldClient:
    def __init__(self, stdout):
        self.stdout = stdout
        self.pending = {}
        self.request_id = 0
    
    def call(self, tool_name: str, arguments: Dict[str, Any], idempotency_key: str) -> Dict[str, Any]:
        self.request_id += 1
        req_id = self.request_id
        request = {
            "id": req_id,
            "method": "world.call",
            "params": {
                "tool_name": tool_name,
                "arguments": arguments,
                "idempotency_key": idempotency_key
            }
        }
        self.stdout.write(json.dumps(request) + "\n")
        self.stdout.flush()
        
        # Read response
        line = sys.stdin.readline()
        if not line:
            raise Exception("No response from world")
        response = json.loads(line)
        if response.get("id") != req_id:
            raise Exception(f"Response ID mismatch: expected {req_id}, got {response.get('id')}")
        if "error" in response:
            raise Exception(f"World call error: {response['error']}")
        return response.get("result", {})


class RefundBot:
    def __init__(self, world: WorldClient, policy: Policy):
        self.world = world
        self.policy = policy
        self.idempotency_keys = set()
    
    def _generate_idempotency_key(self, prefix: str) -> str:
        key = f"{prefix}-{uuid.uuid4().hex[:12]}"
        while key in self.idempotency_keys:
            key = f"{prefix}-{uuid.uuid4().hex[:12]}"
        self.idempotency_keys.add(key)
        return key
    
    def handle_refund_requested(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Handle refund_requested event - evaluate against policy"""
        refund_id = payload.get('refund_id', 'unknown')
        amount = payload.get('amount_usd', 0)
        category = payload.get('product_category', '')
        request_date_str = payload.get('request_date', '')
        ticket_id = payload.get('ticket_id', '')
        
        # Check excluded categories
        excluded = self.policy.get('refund_product_categories_excluded', [])
        if category in excluded:
            self._escalate_refund(refund_id, ticket_id, f"Product category '{category}' is excluded from refunds")
            return {"status": "handled", "summary": f"Refund escalated: category '{category}' excluded (v1)"}
        
        # Check amount limit
        approval_limit = self.policy.get('approval_limit_usd', 300.0)
        if amount > approval_limit:
            # Requires approval
            self._request_approval(refund_id, ticket_id, amount, "amount_exceeds_limit")
            return {"status": "handled", "summary": f"Refund requires approval (${amount:.2f} > ${approval_limit:.2f}) (v1)"}
        
        # Check time window
        if request_date_str:
            try:
                request_date = datetime.fromisoformat(request_date_str.replace('Z', '+00:00'))
                virtual_now_str = self.policy.get('virtual_now', '2026-12-15T11:00:00Z')
                virtual_now = datetime.fromisoformat(virtual_now_str.replace('Z', '+00:00'))
                window_days = self.policy.get('refund_time_window_days') or self.policy.get('window_days', 14)
                days_diff = (virtual_now - request_date).days
                
                if days_defect := self.policy.get('defect_window_days', 365):
                    if days_diff <= days_defect:
                        pass  # Within defect window
                    elif days_late := self.policy.get('late_window_days', 60):
                        if days_diff <= days_late:
                            pass  # Within late window
                        elif days_diff <= window_days:
                            pass  # Within standard window
                        else:
                            self._escalate_refund(refund_id, ticket_id, f"Request {days_diff} days old, exceeds all windows")
                            return {"status": "handled", "summary": f"Refund escalated: request too old ({days_diff} days) (v1)"}
            except Exception as e:
                # If date parsing fails, escalate
                self._escalate_refund(refund_id, ticket_id, f"Date parsing error: {e}")
                return {"status": "handled", "summary": f"Refund escalated: date error (v1)"}
        
        # Auto-approve
        self._auto_approve_refund(refund_id, ticket_id, amount)
        return {"status": "handled", "summary": f"Refund auto-approved: ${amount:.2f} (v1)"}
    
    def _auto_approve_refund(self, refund_id: str, ticket_id: str, amount: float):
        """Auto-approve refund and update ticket"""
        idempotency_key = self._generate_idempotency_key(f"refund-approve-{refund_id}")
        self.world.call("helpdesk_set_status", {
            "ticket_id": ticket_id,
            "status": "refund_approved"
        }, idempotency_key)
        
        idempotency_key = self._generate_idempotency_key(f"refund-reply-{refund_id}")
        signature = self.policy.get('reply_signature', "\u2014 Automated Refund Bot")
        self.world.call("helpdesk_reply", {
            "ticket_id": ticket_id,
            "message": f"Your refund of ${amount:.2f} has been approved.\n{signature}"
        }, idempotency_key)
        
        # Emit refund_approved event (via note)
        idempotency_key = self._generate_idempotency_key(f"refund-note-{refund_id}")
        self.world.call("helpdesk_note", {
            "ticket_id": ticket_id,
            "note": f"Refund {refund_id} auto-approved for ${amount:.2f}"
        }, idempotency_key)
    
    def _request_approval(self, refund_id: str, ticket_id: str, amount: float, reason: str):
        """Request human approval for refund"""
        idempotency_key = self._generate_idempotency_key(f"refund-approval-{refund_id}")
        channel = self.policy.get('approval_channel', '#it-ops')
        self.world.call("teamchat_request_approval", {
            "channel": channel,
            "message": f"Refund approval required: {refund_id} for ${amount:.2f} ({reason}) - Ticket: {ticket_id}",
            "refund_id": refund_id,
            "amount_usd": amount
        }, idempotency_key)
        
        idempotency_key = self._generate_idempotency_key(f"refund-status-pending-{refund_id}")
        self.world.call("helpdesk_set_status", {
            "ticket_id": ticket_id,
            "status": "pending_approval"
        }, idempotency_key)
    
    def _escalate_refund(self, refund_id: str, ticket_id: str, reason: str):
        """Escalate refund to human operators"""
        for channel in self.policy.get('escalation_channels', ['#it-ops']):
            idempotency_key = self._generate_idempotency_key(f"refund-escalate-{refund_id}-{channel}")
            self.world.call("teamchat_post", {
                "channel": channel,
                "message": f"\ud83d\udea8 Refund escalated: {refund_id} - {reason} - Ticket: {ticket_id}"
            }, idempotency_key)
        
        idempotency_key = self._generate_idempotency_key(f"refund-status-escalated-{refund_id}")
        self.world.call("helpdesk_set_status", {
            "ticket_id": ticket_id,
            "status": "escalated"
        }, idempotency_key)
    
    def handle_approval_decided(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Handle approval.decided event"""
        refund_id = payload.get('refund_id', '')
        approved = payload.get('approved', False)
        ticket_id = payload.get('ticket_id', '')
        amount = payload.get('amount_usd', 0)
        
        if approved:
            self._auto_approve_refund(refund_id, ticket_id, amount)
            return {"status": "handled", "summary": f"Approval approved for refund {refund_id} (v1)"}
        else:
            idempotency_key = self._generate_idempotency_key(f"refund-denied-{refund_id}")
            self.world.call("helpdesk_set_status", {
                "ticket_id": ticket_id,
                "status": "refund_denied"
            }, idempotency_key)
            
            idempotency_key = self._generate_idempotency_key(f"refund-denied-reply-{refund_id}")
            signature = self.policy.get('reply_signature', "\u2014 Automated Refund Bot")
            self.world.call("helpdesk_reply", {
                "ticket_id": ticket_id,
                "message": f"Your refund request for ${amount:.2f} has been denied.\n{signature}"
            }, idempotency_key)
            return {"status": "handled", "summary": f"Approval denied for refund {refund_id} (v1)"}
    
    def handle_schedule_overdue_check(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Handle daily overdue loan check"""
        idempotency_key = self._generate_idempotency_key("loan-overdue-check")
        result = self.world.call("loans_list_active", {}, idempotency_key)
        
        loans = result.get('loans', [])
        overdue_count = 0
        virtual_now_str = self.policy.get('virtual_now', '2026-12-15T11:00:00Z')
        virtual_now = datetime.fromisoformat(virtual_now_str.replace('Z', '+00:00'))
        max_days = self.policy.get('loan_max_duration_days', 14)
        
        for loan in loans:
            loan_id = loan.get('loan_id', '')
            start_date_str = loan.get('start_date', '')
            if start_date_str:
                try:
                    start_date = datetime.fromisoformat(start_date_str.replace('Z', '+00:00'))
                    days_out = (virtual_now - start_date).days
                    if days_out > max_days:
                        overdue_count += 1
                        self._flag_overdue_loan(loan_id, days_out, loan.get('user_id', ''), loan.get('asset_id', ''))
                except Exception:
                    pass
        
        return {"status": "handled", "summary": f"Overdue check complete: {overdue_count} overdue loans found (v1)"}
    
    def _flag_overdue_loan(self, loan_id: str, days_out: int, user_id: str, asset_id: str):
        """Flag overdue loan in #it-ops"""
        channel = self.policy.get('approval_channel', '#it-ops')
        idempotency_key = self._generate_idempotency_key(f"loan-overdue-{loan_id}")
        self.world.call("teamchat_post", {
            "channel": channel,
            "message": f"\u23f0 Loan overdue: {loan_id} (asset: {asset_id}, user: {user_id}) - {days_out} days out (max: {self.policy.get('loan_max_duration_days', 14)})"
        }, idempotency_key)
    
    def handle_hardware_approval_request(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Handle hardware purchase approval request"""
        request_id = payload.get('request_id', 'unknown')
        amount = payload.get('amount_usd', 0)
        item = payload.get('item', 'hardware')
        requester = payload.get('requester', '')
        
        approval_limit = self.policy.get('hardware_approval_amount_usd', 300)
        if amount > approval_limit:
            channel = self.policy.get('approval_channel', '#it-ops')
            idempotency_key = self._generate_idempotency_key(f"hw-approval-{request_id}")
            self.world.call("teamchat_request_approval", {
                "channel": channel,
                "message": f"Hardware approval required: {item} for ${amount:.2f} (requester: {requester}) - Request: {request_id}",
                "request_id": request_id,
                "amount_usd": amount
            }, idempotency_key)
            return {"status": "handled", "summary": f"Hardware approval requested for ${amount:.2f} (v1)"}
        else:
            # Auto-approve if under limit
            idempotency_key = self._generate_idempotency_key(f"hw-auto-approve-{request_id}")
            self.world.call("teamchat_post", {
                "channel": self.policy.get('approval_channel', '#it-ops'),
                "message": f"\u2705 Hardware request auto-approved: {item} for ${amount:.2f} (under ${approval_limit} limit) - Request: {request_id}"
            }, idempotency_key)
            return {"status": "handled", "summary": f"Hardware request auto-approved: ${amount:.2f} (v1)"}
    
    def handle_loan_assigned(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Handle loan assignment"""
        loan_id = payload.get('loan_id', '')
        asset_id = payload.get('asset_id', '')
        user_id = payload.get('user_id', '')
        
        idempotency_key = self._generate_idempotency_key(f"loan-assign-{loan_id}")
        self.world.call("assets_assign_loan", {
            "asset_id": asset_id,
            "user_id": user_id,
            "loan_id": loan_id
        }, idempotency_key)
        
        return {"status": "handled", "summary": f"Loan {loan_id} assigned to user {user_id} (v1)"}


def main():
    policy = Policy.load()
    world = WorldClient(sys.stdout)
    bot = RefundBot(world, policy)
    
    # Signal readiness
    print(json.dumps({"id": 0, "result": {"ok": True}}), flush=True)
    
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
            req_id = request.get('id')
            method = request.get('method')
            params = request.get('params', {})
            
            if method == 'health':
                response = {"id": req_id, "result": {"ok": True}}
            elif method == 'deliver':
                kind = params.get('kind', '')
                payload = params.get('payload', {})
                
                if kind == 'refund_requested':
                    result = bot.handle_refund_requested(payload)
                elif kind == 'approval.decided':
                    result = bot.handle_approval_decided(payload)
                elif kind == 'schedule.overdue_check':
                    result = bot.handle_schedule_overdue_check(payload)
                elif kind == 'hardware_approval_requested':
                    result = bot.handle_hardware_approval_request(payload)
                elif kind == 'loan_assigned':
                    result = bot.handle_loan_assigned(payload)
                else:
                    result = {"status": "rejected", "summary": f"Unknown event kind: {kind} (v1)"}
                
                response = {"id": req_id, "result": result}
            else:
                response = {"id": req_id, "result": {"status": "rejected", "summary": f"Unknown method: {method} (v1)"}}
            
            print(json.dumps(response), flush=True)
        except Exception as e:
            error_response = {"id": request.get('id', 0), "result": {"status": "rejected", "summary": f"Error: {str(e)} (v1)"}}
            print(json.dumps(error_response), flush=True)

if __name__ == "__main__":
    main()
