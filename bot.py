#!/usr/bin/env python3
"""
Halden Trail Refund & Loan Automation Bot

Implements policy-driven automation for refunds, hardware approvals, and equipment loans.
All mutating operations are idempotent. Policy is hot-reloadable from config file.
"""

import json
import sys
import os
import time
import threading
import hashlib
from datetime import datetime, timedelta
from typing import Dict, Any, Optional, List, Callable
from dataclasses import dataclass, field, asdict
from enum import Enum
from pathlib import Path
import copy


# =============================================================================
# Configuration & Policy
# =============================================================================

CONFIG_PATH = Path(os.environ.get("HALDEN_CONFIG", "policy.json"))
POLICY_RELOAD_INTERVAL = 7 * 24 * 60 * 60  # 1 week in seconds


def load_policy() -> Dict[str, Any]:
    """Load policy from JSON config file."""
    default_policy = {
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
        "escalation_channels": ["#it-ops"]
    }
    
    if CONFIG_PATH.exists():
        try:
            with open(CONFIG_PATH, 'r') as f:
                file_policy = json.load(f)
                default_policy.update(file_policy)
        except Exception as e:
            print(f"Warning: Failed to load policy from {CONFIG_PATH}: {e}", file=sys.stderr)
    
    return default_policy


class Policy:
    """Thread-safe policy container with hot-reload support."""
    
    def __init__(self):
        self._lock = threading.RLock()
        self._policy = load_policy()
        self._last_reload = time.time()
        self._callbacks: List[Callable[[Dict], None]] = []
    
    def get(self) -> Dict[str, Any]:
        with self._lock:
            # Check if reload is needed (once per week)
            if time.time() - self._last_reload > POLICY_RELOAD_INTERVAL:
                self._reload()
            return copy.deepcopy(self._policy)
    
    def _reload(self):
        new_policy = load_policy()
        self._policy = new_policy
        self._last_reload = time.time()
        for cb in self._callbacks:
            try:
                cb(new_policy)
            except Exception as e:
                print(f"Policy callback error: {e}", file=sys.stderr)
    
    def force_reload(self):
        with self._lock:
            self._reload()
    
    def register_callback(self, cb: Callable[[Dict], None]):
        with self._lock:
            self._callbacks.append(cb)
    
    def __getitem__(self, key: str) -> Any:
        return self.get()[key]
    
    def __contains__(self, key: str) -> bool:
        return key in self.get()


policy = Policy()


# =============================================================================
# Idempotency Store
# =============================================================================

class IdempotencyStore:
    """In-memory idempotency key store with TTL."""
    
    def __init__(self, ttl_seconds: int = 86400):
        self._store: Dict[str, Dict[str, Any]] = {}
        self._lock = threading.Lock()
        self._ttl = ttl_seconds
    
    def check_and_store(self, key: str, result: Any) -> tuple[bool, Any]:
        """Returns (is_new, stored_result). If key exists, returns (False, existing_result)."""
        with self._lock:
            now = time.time()
            # Clean expired
            expired = [k for k, v in self._store.items() if now - v['timestamp'] > self._ttl]
            for k in expired:
                del self._store[k]
            
            if key in self._store:
                return False, self._store[key]['result']
            
            self._store[key] = {'result': result, 'timestamp': now}
            return True, result
    
    def get(self, key: str) -> Optional[Any]:
        with self._lock:
            if key in self._store:
                return self._store[key]['result']
            return None


idempotency_store = IdempotencyStore()


# =============================================================================
# Service Client (stdio JSON-RPC)
# =============================================================================

class ServiceClient:
    """Client for calling external services via world.call JSON-RPC."""
    
    def __init__(self, stdout=sys.stdout):
        self._stdout = stdout
        self._pending: Dict[str, threading.Event] = {}
        self._responses: Dict[str, Any] = {}
        self._lock = threading.Lock()
        self._req_counter = 0
    
    def call(self, tool_name: str, arguments: Dict[str, Any], idempotency_key: str) -> Dict[str, Any]:
        """Make a mutating service call with idempotency."""
        # Check idempotency store first
        is_new, stored = idempotency_store.check_and_store(idempotency_key, None)
        if not is_new:
            return stored
        
        req_id = f"req-{self._req_counter}"
        self._req_counter += 1
        
        event = threading.Event()
        with self._lock:
            self._pending[req_id] = event
        
        request = {
            "id": req_id,
            "method": "world.call",
            "params": {
                "tool_name": tool_name,
                "arguments": arguments,
                "idempotency_key": idempotency_key
            }
        }
        
        print(json.dumps(request), flush=True, file=self._stdout)
        
        # Wait for response
        event.wait(timeout=30)
        
        with self._lock:
            response = self._responses.pop(req_id, None)
            self._pending.pop(req_id, None)
        
        if response is None:
            raise TimeoutError(f"Service call {tool_name} timed out")
        
        # Store result in idempotency store
        idempotency_store.check_and_store(idempotency_key, response)
        return response
    
    def handle_response(self, req_id: str, response: Dict[str, Any]):
        """Call this when a world.call response is received."""
        with self._lock:
            if req_id in self._pending:
                self._responses[req_id] = response
                self._pending[req_id].set()


service_client = ServiceClient()


# =============================================================================
# Event Handlers
# =============================================================================

class EventHandler:
    """Base class for event handlers."""
    
    def __init__(self, client: ServiceClient):
        self.client = client
    
    def handle(self, event: Dict[str, Any], virtual_now: datetime) -> Dict[str, Any]:
        raise NotImplementedError


class RefundRequestedHandler(EventHandler):
    """Handle refund_requested events - evaluate against policy (R1)."""
    
    def handle(self, event: Dict[str, Any], virtual_now: datetime) -> Dict[str, Any]:
        payload = event.get('payload', {})
        ticket_id = payload.get('ticket_id')
        amount = payload.get('amount_usd', 0)
        category = payload.get('product_category', '')
        purchase_date_str = payload.get('purchase_date')
        reason = payload.get('reason', '')
        
        if not ticket_id:
            return {'status': 'rejected', 'summary': 'Missing ticket_id'}
        
        pol = policy.get()
        
        # Check amount limit
        if pol.get('refund_amount_limit_usd') and amount > pol['refund_amount_limit_usd']:
            return self._escalate(ticket_id, f"Amount ${amount} exceeds limit ${pol['refund_amount_limit_usd']}")
        
        # Check excluded categories
        if category in pol.get('refund_product_categories_excluded', []):
            return self._escalate(ticket_id, f"Category '{category}' is excluded from refunds")
        
        # Check time window
        if purchase_date_str:
            try:
                purchase_date = datetime.fromisoformat(purchase_date_str.replace('Z', '+00:00'))
                days_since = (virtual_now - purchase_date).days
                
                window = pol.get('refund_time_window_days') or pol.get('window_days', 14)
                if days_since > window:
                    # Check late window
                    late_window = pol.get('late_window_days', 60)
                    if days_since <= late_window:
                        # Late refund - may need approval
                        if amount > pol.get('approval_limit_usd', 300):
                            return self._escalate(ticket_id, f"Late refund ${amount} > ${pol['approval_limit_usd']} needs approval")
                    else:
                        defect_window = pol.get('defect_window_days', 365)
                        if days_since <= defect_window and reason == 'defect':
                            pass  # Defect within defect window allowed
                        else:
                            return self._escalate(ticket_id, f"Purchase {days_since} days ago exceeds all windows")
            except Exception as e:
                return self._escalate(ticket_id, f"Date parse error: {e}")
        
        # Calculate refund amount with deductions/fees
        refund_amount = amount
        refund_amount -= pol.get('fee_usd', 0)
        refund_amount -= pol.get('label_fee_usd', 0)
        refund_amount *= (1 - pol.get('deduction_pct', 0) / 100)
        refund_amount *= (1 - pol.get('incomplete_deduction_pct', 0) / 100)
        refund_amount *= (1 + pol.get('bonus_pct', 0) / 100)
        refund_amount *= (1 + pol.get('late_credit_bonus_pct', 0) / 100)
        
        # Auto-approve if within limits
        if amount <= pol.get('approval_limit_usd', 300):
            return self._process_refund(ticket_id, refund_amount, payload)
        else:
            return self._escalate(ticket_id, f"Amount ${amount} requires approval")
    
    def _escalate(self, ticket_id: str, reason: str) -> Dict[str, Any]:
        """Escalate to human via helpdesk_note and teamchat."""
        pol = policy.get()
        idempotency_key = f"escalate-{ticket_id}-{hashlib.md5(reason.encode()).hexdigest()[:8]}"
        
        # Add note to ticket
        self.client.call(
            "helpdesk_note",
            {"ticket_id": ticket_id, "note": f"REFUND ESCALATED: {reason}", "public": False},
            idempotency_key
        )
        
        # Post to escalation channels
        for channel in pol.get('escalation_channels', ['#it-ops']):
            self.client.call(
                "teamchat_post",
                {"channel": channel, "text": f"🚨 Refund escalation for ticket {ticket_id}: {reason}"},
                f"{idempotency_key}-{channel}"
            )
        
        return {'status': 'deferred', 'summary': f'Escalated: {reason}'}
    
    def _process_refund(self, ticket_id: str, amount: float, payload: Dict) -> Dict[str, Any]:
        """Process approved refund."""
        pol = policy.get()
        idempotency_key = f"refund-process-{ticket_id}"
        
        # Update ticket status
        self.client.call(
            "helpdesk_set_status",
            {"ticket_id": ticket_id, "status": "refunded"},
            f"{idempotency_key}-status"
        )
        
        # Send reply to customer
        reply = f"Your refund of ${amount:.2f} has been approved and processed. {pol.get('reply_signature', '')}"
        self.client.call(
            "helpdesk_reply",
            {"ticket_id": ticket_id, "message": reply},
            f"{idempotency_key}-reply"
        )
        
        return {'status': 'handled', 'summary': f'Refund of ${amount:.2f} processed'}


class ApprovalDecidedHandler(EventHandler):
    """Handle approval.decided events - process approved/denied refunds."""
    
    def handle(self, event: Dict[str, Any], virtual_now: datetime) -> Dict[str, Any]:
        payload = event.get('payload', {})
        ticket_id = payload.get('ticket_id')
        decision = payload.get('decision')  # 'approved' or 'denied'
        approver = payload.get('approver', 'unknown')
        
        if not ticket_id or not decision:
            return {'status': 'rejected', 'summary': 'Missing ticket_id or decision'}
        
        pol = policy.get()
        idempotency_key = f"approval-{ticket_id}-{decision}"
        
        if decision == 'approved':
            # Get original refund amount from payload or use default
            amount = payload.get('amount_usd', 0)
            
            self.client.call(
                "helpdesk_set_status",
                {"ticket_id": ticket_id, "status": "refunded"},
                f"{idempotency_key}-status"
            )
            
            reply = f"Your refund of ${amount:.2f} has been approved by {approver} and processed. {pol.get('reply_signature', '')}"
            self.client.call(
                "helpdesk_reply",
                {"ticket_id": ticket_id, "message": reply},
                f"{idempotency_key}-reply"
            )
            
            return {'status': 'handled', 'summary': f'Approved refund processed'}
        
        else:  # denied
            self.client.call(
                "helpdesk_set_status",
                {"ticket_id": ticket_id, "status": "closed"},
                f"{idempotency_key}-status"
            )
            
            reply = f"Your refund request has been reviewed and denied by {approver}. {pol.get('reply_signature', '')}"
            self.client.call(
                "helpdesk_reply",
                {"ticket_id": ticket_id, "message": reply},
                f"{idempotency_key}-reply"
            )
            
            return {'status': 'handled', 'summary': 'Refund denied'}


class HardwareApprovalHandler(EventHandler):
    """Handle hardware purchase requests > $300 (R2)."""
    
    def handle(self, event: Dict[str, Any], virtual_now: datetime) -> Dict[str, Any]:
        payload = event.get('payload', {})
        ticket_id = payload.get('ticket_id')
        amount = payload.get('amount_usd', 0)
        item = payload.get('item', 'hardware')
        
        if not ticket_id:
            return {'status': 'rejected', 'summary': 'Missing ticket_id'}
        
        pol = policy.get()
        limit = pol.get('hardware_approval_amount_usd', 300)
        
        if amount <= limit:
            return {'status': 'handled', 'summary': f'Amount ${amount} within limit, no approval needed'}
        
        idempotency_key = f"hw-approval-{ticket_id}"
        channel = pol.get('approval_channel', '#it-ops')
        
        # Request approval in teamchat
        self.client.call(
            "teamchat_request_approval",
            {
                "channel": channel,
                "text": f"🖥 Hardware approval needed: {item} (${amount:.2f}) for ticket {ticket_id}",
                "ticket_id": ticket_id
            },
            idempotency_key
        )
        
        # Add note to ticket
        self.client.call(
            "helpdesk_note",
            {"ticket_id": ticket_id, "note": f"Hardware purchase ${amount:.2f} pending approval in {channel}", "public": False},
            f"{idempotency_key}-note"
        )
        
        return {'status': 'deferred', 'summary': f'Hardware approval requested in {channel}'}


class LoanAssignedHandler(EventHandler):
    """Handle loan_assigned events - track loan duration (R3)."""
    
    def handle(self, event: Dict[str, Any], virtual_now: datetime) -> Dict[str, Any]:
        payload = event.get('payload', {})
        loan_id = payload.get('loan_id')
        user_id = payload.get('user_id')
        asset_id = payload.get('asset_id')
        due_date_str = payload.get('due_date')
        
        if not loan_id:
            return {'status': 'rejected', 'summary': 'Missing loan_id'}
        
        # Loan tracking is handled by overdue check
        return {'status': 'handled', 'summary': f'Loan {loan_id} assigned to {user_id}'}


class ScheduleOverdueCheckHandler(EventHandler):
    """Daily overdue check for equipment loans (R3)."""
    
    def handle(self, event: Dict[str, Any], virtual_now: datetime) -> Dict[str, Any]:
        pol = policy.get()
        max_days = pol.get('loan_max_duration_days', 14)
        channel = pol.get('approval_channel', '#it-ops')
        
        # List active loans
        idempotency_key = f"overdue-check-{virtual_now.date().isoformat()}"
        
        try:
            response = self.client.call(
                "loans_list_active",
                {},
                idempotency_key
            )
            
            loans = response.get('loans', [])
            overdue_count = 0
            
            for loan in loans:
                due_date_str = loan.get('due_date')
                if due_date_str:
                    try:
                        due_date = datetime.fromisoformat(due_date_str.replace('Z', '+00:00'))
                        days_overdue = (virtual_now - due_date).days
                        
                        if days_overdue > 0:
                            overdue_count += 1
                            loan_id = loan.get('loan_id', 'unknown')
                            user_id = loan.get('user_id', 'unknown')
                            asset_id = loan.get('asset_id', 'unknown')
                            
                            self.client.call(
                                "teamchat_post",
                                {"channel": channel, "text": f"⚠️ Loan OVERDUE: {loan_id} (asset {asset_id}) assigned to {user_id} - {days_overdue} days past due"},
                                f"overdue-{loan_id}-{virtual_now.date().isoformat()}"
                            )
                    except Exception as e:
                        print(f"Error parsing due date for loan {loan.get('loan_id')}: {e}", file=sys.stderr)
            
            return {'status': 'handled', 'summary': f'Overdue check complete: {overdue_count} overdue loans found'}
        
        except Exception as e:
            return {'status': 'rejected', 'summary': f'Overdue check failed: {e}'}


# Event handler registry
HANDLERS: Dict[str, EventHandler] = {}

def register_handlers(client: ServiceClient):
    global HANDLERS
    HANDLERS = {
        'refund_requested': RefundRequestedHandler(client),
        'approval.decided': ApprovalDecidedHandler(client),
        'hardware_approval_requested': HardwareApprovalHandler(client),
        'loan_assigned': LoanAssignedHandler(client),
        'schedule.overdue_check': ScheduleOverdueCheckHandler(client),
    }


# =============================================================================
# JSON-RPC Server
# =============================================================================

class JSONRPCServer:
    def __init__(self):
        self.client = ServiceClient()
        register_handlers(self.client)
    
    def handle_request(self, request: Dict[str, Any]) -> Dict[str, Any]:
        req_id = request.get('id')
        method = request.get('method')
        params = request.get('params', {})
        
        if method == 'health':
            return {'id': req_id, 'result': {'ok': True}}
        
        elif method == 'deliver':
            kind = params.get('kind')
            virtual_now_str = params.get('virtual_now')
            payload = params.get('payload', {})
            
            if not kind or not virtual_now_str:
                return {'id': req_id, 'result': {'status': 'rejected', 'summary': 'Missing kind or virtual_now'}}
            
            try:
                virtual_now = datetime.fromisoformat(virtual_now_str.replace('Z', '+00:00'))
            except Exception as e:
                return {'id': req_id, 'result': {'status': 'rejected', 'summary': f'Invalid virtual_now: {e}'}}
            
            event = {'kind': kind, 'payload': payload}
            
            handler = HANDLERS.get(kind)
            if not handler:
                return {'id': req_id, 'result': {'status': 'rejected', 'summary': f'No handler for event kind: {kind}'}}
            
            try:
                result = handler.handle(event, virtual_now)
                return {'id': req_id, 'result': result}
            except Exception as e:
                return {'id': req_id, 'result': {'status': 'rejected', 'summary': f'Handler error: {e}'}}
        
        else:
            return {'id': req_id, 'error': {'code': -32601, 'message': f'Method not found: {method}'}}
    
    def run(self):
        """Main loop reading from stdin."""
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            
            try:
                request = json.loads(line)
            except json.JSONDecodeError as e:
                print(json.dumps({'error': {'code': -32700, 'message': f'Parse error: {e}'}}), flush=True)
                continue
            
            # Handle world.call responses
            if request.get('method') == 'world.call' and 'id' in request:
                # This is a response to our world.call
                service_client.handle_response(request['id'], request.get('result', {}))
                continue
            
            response = self.handle_request(request)
            print(json.dumps(response), flush=True)


if __name__ == '__main__':
    server = JSONRPCServer()
    server.run()
