"""Diagnostic: compare raw websocket market-data messages to the REST book (prints no secrets)."""
import asyncio, json, sys, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from paper.config import load_env
load_env()
import requests
from websockets.asyncio.client import connect
from paper.ws import _auth_headers

slug = sys.argv[1]
async def main():
    async with connect("wss://api.polymarket.us/v1/ws/markets", additional_headers=_auth_headers()) as ws:
        await ws.send(json.dumps({"subscribe": {"requestId": "d1", "subscriptionType": "SUBSCRIPTION_TYPE_MARKET_DATA", "marketSlugs": [slug], "responsesDebounced": True}}))
        end = time.time() + 40
        while time.time() < end:
            raw = await asyncio.wait_for(ws.recv(), 30)
            m = json.loads(raw)
            md = m.get("marketData")
            if not md:
                print("other msg keys", list(m.keys())); continue
            rb = requests.get(f"https://gateway.polymarket.us/v1/markets/{slug}/book", timeout=10).json()["marketData"]
            top = lambda d, k: [(l["px"]["value"], l["qty"]) for l in (d.get(k) or [])[:3]]
            print(time.strftime("%H:%M:%S"), "keys", sorted(k for k in m if k != "marketData"), "md keys", sorted(md.keys()))
            print("  WS  nb", len(md.get("bids") or []), "no", len(md.get("offers") or []), top(md, "bids"), top(md, "offers"), md.get("transactTime"))
            print("  REST nb", len(rb.get("bids") or []), "no", len(rb.get("offers") or []), top(rb, "bids"), top(rb, "offers"), rb.get("transactTime"))
asyncio.run(main())
