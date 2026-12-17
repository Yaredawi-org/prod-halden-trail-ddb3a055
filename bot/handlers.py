import json
import logging
from typing import Dict, Any, Optional
from datetime import datetime
from bot.config import load_policy
from bot.policy import RefundPolicy, LoanPolicy, HardwarePolicy
from bot.services import WorldClient

logger = logging.getLogger(__name__)

class EventHandler:
    def __init__(self, world: WorldClient):
        self.world = world
        self.policy_params = load_policy()
        self.refund_policy = RefundPolicy(self.policy_params)
        self.loan_policy = LoanPolicy(self.policy_params)
        self.hardware_policy = HardwarePolicy(self.policy_params)
    
    def handle(self, event_kind: str, virtual_now: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Returns {'status': 'handled'|'deferred'|'rejected', 'summary': str}"""
        try:
            if event_kind == "refund_requested":
                return self._handle_refund_requested(virtual_now, payload)
            elif event_kind == "refund_approved":
                return self._handle_refund_approved(virtual_now, payload)
            elif event_kind == "refund_escalated":
                return self._handle_refund_escalated(virtual_now, payload)
            elif event_kind == "approval_requested":
                return self._handle_approval_requested(virtual_now, payload)
            elif event_kind == "approval.decided":
                return self._handle_approval_decided(virtual_now, payload)
            elif event_kind == "schedule.overdue_check":
                return self._handle_overdue_check(virtual_now, payload)
            elif event_kind == "loan_assigned":
                return self._handle_loan_assigned(virtual_now, payload)
            elif event_kind == "loan_returned":
                return self._handle_loan_returned(virtual_now, payload)
            else:
                return {"status": "deferred", "summary": f"No handler for event kind: {event_kind} (v1)"}
        except Exception as e:
            logger.exception(f"Handler error for {event_kind}")
            return {"status": "rejected", "summary": f"Handler error: {str(e)} (v1)"}
    
    def _handle_refund_requested(self, virtual_now: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        ticket_id = payload.get("ticket_id")
        amount_usd = payload.get("amount_usd")
        category = payload.get("category", "")
        purchase_date = payload.get("purchase_date")
        
        if not ticket_id or amount_usd is None or not purchase_date:
            return {"status": "rejected", "summary": "Missing ticket_id, amount_usd, or purchase_date (v1)"}
        
        allowed, reason = self.refund_policy.evaluate(amount_usd, category, purchase_date, virtual_now)
        
        if not allowed:
            for channel in self.policy_params.escalation_channels:
                self.world.call("teamchat_post", {
                    "channel": channel,
                    "message": f"Refund escalated: Ticket {ticket_id} - {reason}"
                }, idempotency_key=f"escalate-{ticket_id}")
            
            self.world.call("helpdesk_note", {
                "ticket_id": ticket_id,
                "note": f"Refund request escalated: {reason}"
            }, idempotency_key=f"note-escalate-{ticket_id}")
            
            return {"status": "handled", "summary": f"Refund escalated: {reason} (v1)"}
        
        if amount_usd > self.policy_params.approval_limit_usd:
            self.world.call("teamchat_request_approval", {
                "channel": self.policy_params.approval_channel,
                "message": f"Refund approval needed: Ticket {ticket_id}, ${amount_usd:.2f}, {reason}",
                "payload": {"ticket_id": ticket_id, "amount_usd": amount_usd, "kind": "refund"}
            }, idempotency_key=f"approval-refund-{ticket_id}")
            
            self.world.call("helpdesk_set_status", {
                "ticket_id": ticket_id,
                "status": "pending_approval"
            }, idempotency_key=f"status-pending-{ticket_id}")
            
            return {"status": "handled", "summary": f"Refund requires approval (${amount_usd:.2f} > ${self.policy_params.approval_limit_usd:.2f}) (v1)"}
        
        self.world.call("helpdesk_set_status", {
            "ticket_id": ticket_id,
            "status": "approved"
        }, idempotency_key=f"status-approved-{ticket_id}")
        
        self.world.call("helpdesk_reply", {
            "ticket_id": ticket_id,
            "message": f"Your refund of ${amount_usd:.2f} has been approved. {self.policy_params.reply_signature}"
        }, idempotency_key=f"reply-approved-{ticket_id}")
        
        return {"status": "handled", "summary": f"Refund auto-approved: ${amount_usd:.2f} (v1)"}
    
    def _handle_refund_approved(self, virtual_now: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        ticket_id = payload.get("ticket_id")
        amount_usd = payload.get("amount_usd")
        
        if not ticket_id or amount_usd is None:
            return {"status": "rejected", "summary": "Missing ticket_id or amount_usd (v1)"}
        
        self.world.call("helpdesk_reply", {
            "ticket_id": ticket_id,
            "message": f"Your refund of ${amount_usd:.2f} has been processed. {self.policy_params.reply_signature}"
        }, idempotency_key=f"reply-processed-{ticket_id}")
        
        self.world.call("helpdesk_set_status", {
            "ticket_id": ticket_id,
            "status": "resolved"
        }, idempotency_key=f"status-resolved-{ticket_id}")
        
        return {"status": "handled", "summary": f"Refund processed: ${amount_usd:.2f} (v1)"}
    
    def _handle_refund_escalated(self, virtual_now: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        ticket_id = payload.get("ticket_id")
        reason = payload.get("reason", "Policy violation")
        
        if not ticket_id:
            return {"status": "rejected", "summary": "Missing ticket_id (v1)"}
        
        self.world.call("helpdesk_note", {
            "ticket_id": ticket_id,
            "note": f"Escalated to human: {reason}"
        }, idempotency_key=f"note-escalated-{ticket_id}")
        
        return {"status": "handled", "summary": f"Escalation noted: {reason} (v1)"}
    
    def _handle_approval_requested(self, virtual_now: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        request_id = payload.get("request_id")
        amount_usd = payload.get("amount_usd")
        kind = payload.get("kind", "hardware")
        
        if not request_id or amount_usd is None:
            return {"status": "rejected", "summary": "Missing request_id or amount_usd (v1)"}
        
        if kind == "hardware" and self.hardware_policy.requires_approval(amount_usd):
            self.world.call("teamchat_request_approval", {
                "channel": self.policy_params.approval_channel,
                "message": f"Hardware purchase approval needed: Request {request_id}, ${amount_usd:.2f}",
                "payload": {"request_id": request_id, "amount_usd": amount_usd, "kind": "hardware"}
            }, idempotency_key=f"approval-hardware-{request_id}")
            return {"status": "handled", "summary": f"Hardware approval requested for ${amount_usd:.2f} (v1)"}
        
        return {"status": "handled", "summary": f"Approval not required for {kind} ${amount_usd:.2f} (v1)"}
    
    def _handle_approval_decided(self, virtual_now: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        request_id = payload.get("request_id")
        ticket_id = payload.get("ticket_id")
        decision = payload.get("decision")
        kind = payload.get("kind", "refund")
        
        if not request_id or not decision:
            return {"status": "rejected", "summary": "Missing request_id or decision (v1)"}
        
        if decision == "approved":
            if kind == "refund" and ticket_id:
                self.world.call("helpdesk_set_status", {
                    "ticket_id": ticket_id,
                    "status": "approved"
                }, idempotency_key=f"status-approved-{ticket_id}")
                self.world.call("helpdesk_reply", {
                    "ticket_id": ticket_id,
                    "message": f"Your refund has been approved. {self.policy_params.reply_signature}"
                }, idempotency_key=f"reply-approved-{ticket_id}")
            elif kind == "hardware":
                self.world.call("teamchat_post", {
                    "channel": self.policy_params.approval_channel,
                    "message": f"Hardware request {request_id} approved. Proceeding with procurement."
                }, idempotency_key=f"post-hardware-approved-{request_id}")
        elif decision == "denied":
            if kind == "refund" and ticket_id:
                self.world.call("helpdesk_set_status", {
                    "ticket_id": ticket_id,
                    "status": "denied"
                }, idempotency_key=f"status-denied-{ticket_id}")
                self.world.call("helpdesk_reply", {
                    "ticket_id": ticket_id,
                    "message": f"Your refund request has been denied. {self.policy_params.reply_signature}"
                }, idempotency_key=f"reply-denied-{ticket_id}")
            elif kind == "hardware":
                self.world.call("teamchat_post", {
                    "channel": self.policy_params.approval_channel,
                    "message": f"Hardware request {request_id} denied."
                }, idempotency_key=f"post-hardware-denied-{request_id}")
        
        return {"status": "handled", "summary": f"Approval {decision} for {kind} {request_id} (v1)"}
    
    def _handle_overdue_check(self, virtual_now: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        try:
            result = self.world.call("loans_list_active", {})
            loans = result.get("loans", [])
            
            overdue_count = 0
            for loan in loans:
                loan_id = loan.get("loan_id")
                start_date = loan.get("start_date")
                user = loan.get("user", "unknown")
                asset = loan.get("asset", "unknown")
                
                if not loan_id or not start_date:
                    continue
                
                is_overdue, days_overdue = self.loan_policy.is_overdue(start_date, virtual_now)
                if is_overdue:
                    overdue_count += 1
                    self.world.call("teamchat_post", {
                        "channel": self.policy_params.approval_channel,
                        "message": f"Loan overdue: {asset} loaned to {user} (loan {loan_id}) - {days_overdue} days overdue"
                    }, idempotency_key=f"overdue-{loan_id}-{virtual_now[:10]}")
            
            return {"status": "handled", "summary": f"Overdue check complete: {overdue_count} overdue loans found (v1)"}
        except Exception as e:
            logger.exception("Overdue check failed")
            return {"status": "rejected", "summary": f"Overdue check failed: {str(e)} (v1)"}
    
    def _handle_loan_assigned(self, virtual_now: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        loan_id = payload.get("loan_id")
        asset_id = payload.get("asset_id")
        user_id = payload.get("user_id")
        
        if not loan_id or not asset_id or not user_id:
            return {"status": "rejected", "summary": "Missing loan_id, asset_id, or user_id (v1)"}
        
        self.world.call("assets_assign_loan", {
            "loan_id": loan_id,
            "asset_id": asset_id,
            "user_id": user_id
        }, idempotency_key=f"assign-{loan_id}")
        
        return {"status": "handled", "summary": f"Loan {loan_id} assigned to user {user_id} (v1)"}
    
    def _handle_loan_returned(self, virtual_now: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        loan_id = payload.get("loan_id")
        
        if not loan_id:
            return {"status": "rejected", "summary": "Missing loan_id (v1)"}
        
        self.world.call("teamchat_post", {
            "channel": self.policy_params.approval_channel,
            "message": f"Loan {loan_id} returned."
        }, idempotency_key=f"returned-{loan_id}")
        
        return {"status": "handled", "summary": f"Loan {loan_id} return noted (v1)"}
