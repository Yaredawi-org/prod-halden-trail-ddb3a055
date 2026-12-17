import json
import uuid
import logging
from typing import Dict, Any, Optional
from bot.config import load_policy

logger = logging.getLogger(__name__)

class WorldClient:
    def __init__(self, stdout):
        self.stdout = stdout
        self.pending: Dict[str, Any] = {}
        self.request_id = 0
    
    def _next_id(self) -> str:
        self.request_id += 1
        return f"req-{self.request_id}"
    
    def call(self, tool_name: str, arguments: Dict[str, Any], idempotency_key: Optional[str] = None) -> Dict[str, Any]:
        """Call a world tool and wait for response."""
        if idempotency_key is None:
            idempotency_key = str(uuid.uuid4())
        
        cid = self._next_id()
        request = {
            "id": cid,
            "method": "world.call",
            "params": {
                "tool_name": tool_name,
                "arguments": arguments,
                "idempotency_key": idempotency_key
            }
        }
        
        self.stdout.write(json.dumps(request) + "\n")
        self.stdout.flush()
        
        response_line = sys.stdin.readline()
        if not response_line:
            raise RuntimeError(f"No response from world.call for {tool_name}")
        
        response = json.loads(response_line.strip())
        if "error" in response:
            raise RuntimeError(f"World call error: {response['error']}")
        
        return response.get("result", {})

import sys
