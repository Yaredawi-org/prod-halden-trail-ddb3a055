import sys
import json
import logging
from bot.handlers import EventHandler
from bot.services import WorldClient
from bot.config import load_policy

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s: %(message)s')
logger = logging.getLogger(__name__)

def main():
    load_policy()
    world = WorldClient(sys.stdout)
    handler = EventHandler(world)
    
    logger.info("Halden Trail bot started (v1)")
    
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        
        try:
            request = json.loads(line)
        except json.JSONDecodeError as e:
            logger.error(f"Invalid JSON: {e}")
            continue
        
        req_id = request.get("id")
        method = request.get("method")
        params = request.get("params", {})
        
        if method == "health":
            response = {"id": req_id, "result": {"ok": True}}
            sys.stdout.write(json.dumps(response) + "\n")
            sys.stdout.flush()
        
        elif method == "deliver":
            event_kind = params.get("kind")
            virtual_now = params.get("virtual_now")
            payload = params.get("payload", {})
            
            if not event_kind or not virtual_now:
                response = {
                    "id": req_id,
                    "result": {"status": "rejected", "summary": "Missing kind or virtual_now (v1)"}
                }
            else:
                result = handler.handle(event_kind, virtual_now, payload)
                response = {"id": req_id, "result": result}
            
            sys.stdout.write(json.dumps(response) + "\n")
            sys.stdout.flush()
        
        else:
            logger.warning(f"Unknown method: {method}")
            response = {"id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}
            sys.stdout.write(json.dumps(response) + "\n")
            sys.stdout.flush()

if __name__ == "__main__":
    main()
