"""Small local load check against a running StockVault server."""
import concurrent.futures, json, os, time, urllib.request

BASE = os.environ.get("STOCKVAULT_URL", "http://127.0.0.1:8000")

def hit(_):
    started = time.time()
    with urllib.request.urlopen(BASE + "/api/health", timeout=10) as response:
        body = json.loads(response.read())
    return response.status, body["status"], time.time() - started

if __name__ == "__main__":
    with concurrent.futures.ThreadPoolExecutor(max_workers=20) as pool:
        results = list(pool.map(hit, range(200)))
    times = sorted(r[2] for r in results)
    print({"requests": len(results), "ok": sum(1 for r in results if r[0] == 200), "p50_ms": round(times[len(times)//2] * 1000, 2), "p95_ms": round(times[int(len(times)*0.95)] * 1000, 2)})
