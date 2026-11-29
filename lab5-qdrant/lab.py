import argparse
import http.client
import json
import math
import random
import re
import statistics
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

COLLECTION = "/collections/incidents"
INCIDENTS = {
    "memory": ("memory oom killed allocation heap ram swap leak exhausted process",
               "Check memory usage and limits, locate leaks, adjust resources."),
    "disk": ("disk space filesystem inode volume storage full write mount quota",
             "Check disk and inode usage, remove unnecessary files or expand storage."),
    "network": ("network timeout packet connection unreachable latency route socket retransmit firewall",
                "Check connectivity, routing, firewall rules and packet loss."),
    "database": ("database postgres query locks deadlock transaction replication pool slow index",
                 "Inspect active queries, locks, connection pool and replication lag."),
    "dns": ("dns resolver hostname domain lookup nxdomain nameserver resolution cache record",
            "Verify DNS records and resolver configuration."),
    "tls": ("tls ssl certificate expired handshake trust chain x509 https validity",
            "Check certificate expiration and chain, renew certificate if required."),
    "container": ("container docker image registry pull crashloop restart pod kubernetes deployment",
                  "Inspect container logs, events, image availability and configuration."),
    "cpu": ("cpu load saturation throttle cores scheduler utilization runnable intensive steal",
            "Inspect CPU-intensive processes and resource limits."),
}
COMMON = "service error alert production node request failure detected degraded application".split()
VOCAB = sorted(set(COMMON) | {word for words, _ in INCIDENTS.values() for word in words.split()})

def vectorize(text):
    counts = Counter(re.findall(r"[a-z0-9]+", text.lower()))
    vector = [counts[word] for word in VOCAB]
    if not any(vector):
        raise ValueError("No known words. Use English incident keywords.")
    return vector

class Qdrant:
    def __init__(self, url):
        parsed = urlsplit(url)
        if parsed.scheme != "http" or not parsed.hostname or parsed.path not in ("", "/"):
            raise ValueError("Use a URL such as http://127.0.0.1:6333")
        self.connection = http.client.HTTPConnection(parsed.hostname, parsed.port or 80, timeout=10)

    def request(self, method, path, body=None, allow_missing=False):
        try:
            self.connection.request(method, path, None if body is None else json.dumps(body),
                                    {"Content-Type": "application/json"})
            response = self.connection.getresponse()
            raw = response.read()
            if allow_missing and response.status == 404:
                return None
            if response.status >= 400:
                raise RuntimeError(f"HTTP {response.status}: {raw.decode(errors='replace')}")
            data = json.loads(raw)
            if data.get("status") != "ok":
                raise RuntimeError(str(data))
            return data
        except Exception:
            self.connection.close()
            raise

    def close(self):
        self.connection.close()

def make_description(rng, category):
    words, _ = INCIDENTS[category]
    return " ".join(rng.sample(words.split(), 5) + rng.sample(COMMON, 2))

def seed(url, count):
    rng = random.Random(42)
    client = Qdrant(url)
    try:
        if client.request("GET", COLLECTION, allow_missing=True) is None:
            client.request("PUT", COLLECTION, {
                "vectors": {"size": len(VOCAB), "distance": "Cosine"},
                "optimizers_config": {"indexing_threshold": 1000},
            })
        categories = list(INCIDENTS)
        for start in range(0, count, 256):
            points = []
            for i in range(start, min(start + 256, count)):
                category = categories[i % len(categories)]
                description = make_description(rng, category)
                points.append({
                    "id": i + 1,
                    "vector": vectorize(description),
                    "payload": {
                        "category": category,
                        "description": description,
                        "solution": INCIDENTS[category][1],
                    },
                })
            client.request("PUT", COLLECTION + "/points?wait=true", {"points": points})
        total = client.request("POST", COLLECTION + "/points/count", {"exact": True})["result"]["count"]
        print(json.dumps({"collection": "incidents", "upserted": count,
                          "points_count": total, "vector_size": len(VOCAB)}, indent=2))
    finally:
        client.close()

def query(client, vector, limit=5):
    return client.request("POST", COLLECTION + "/points/query", {
        "query": vector, "limit": limit, "with_payload": True,
    })["result"]["points"]

def search(url, text, limit):
    client = Qdrant(url)
    try:
        result = query(client, vectorize(text), limit)
        print(json.dumps(result, indent=2, ensure_ascii=False))
    finally:
        client.close()

def percentile(values, p):
    return round(values[math.ceil(len(values) * p / 100) - 1], 3) if values else None

def load(url, duration, workers):
    client = Qdrant(url)
    try:
        if not client.request("POST", COLLECTION + "/points/count", {"exact": True})["result"]["count"]:
            raise RuntimeError("Collection is empty. Run seed first.")
    finally:
        client.close()

    rng = random.Random(123)
    categories = list(INCIDENTS)
    queries = [(category, vectorize(make_description(rng, category)))
               for category in categories for _ in range(32)]
    started = time.perf_counter()
    deadline = started + duration

    def worker(worker_id):
        client = Qdrant(url)
        rng = random.Random(worker_id)
        latencies, errors, hits = [], 0, 0
        first_error = None
        try:
            while time.perf_counter() < deadline:
                category, vector = rng.choice(queries)
                t0 = time.perf_counter()
                try:
                    points = query(client, vector)
                    if not points:
                        raise RuntimeError("Empty search result")
                    latencies.append((time.perf_counter() - t0) * 1000)
                    hits += any(point["payload"]["category"] == category for point in points)
                except (OSError, http.client.HTTPException, RuntimeError, ValueError) as exc:
                    errors += 1
                    if first_error is None:
                        first_error = str(exc)
        finally:
            client.close()
        return latencies, errors, hits, first_error

    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(worker, range(workers)))
    elapsed = time.perf_counter() - started
    latencies = sorted(value for values, _, _, _ in results for value in values)
    successful = len(latencies)
    errors = sum(item[1] for item in results)
    hits = sum(item[2] for item in results)
    total = successful + errors
    print(json.dumps({
        "workers": workers,
        "elapsed_seconds": round(elapsed, 2),
        "requests": total,
        "successful": successful,
        "errors": errors,
        "error_percent": round(errors / total * 100, 2) if total else None,
        "requests_per_second": round(total / elapsed, 2),
        "successful_rps": round(successful / elapsed, 2),
        "mean_ms": round(statistics.mean(latencies), 3) if latencies else None,
        "p50_ms": percentile(latencies, 50),
        "p95_ms": percentile(latencies, 95),
        "p99_ms": percentile(latencies, 99),
        "category_hit_at_5_percent": round(hits / successful * 100, 2) if successful else None,
        "first_error": next((item[3] for item in results if item[3]), None),
    }, indent=2))

def positive(value):
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("Must be positive")
    return number

def main():
    parser = argparse.ArgumentParser(description="Qdrant incident search")
    parser.add_argument("--url", default="http://127.0.0.1:6333")
    sub = parser.add_subparsers(dest="command", required=True)
    seed_parser = sub.add_parser("seed")
    seed_parser.add_argument("--count", type=positive, default=20000)
    search_parser = sub.add_parser("search")
    search_parser.add_argument("text")
    search_parser.add_argument("--limit", type=positive, default=5)
    load_parser = sub.add_parser("load")
    load_parser.add_argument("--duration", type=positive, default=60)
    load_parser.add_argument("--workers", type=positive, default=10)
    args = parser.parse_args()
    if args.command == "seed":
        seed(args.url, args.count)
    elif args.command == "search":
        search(args.url, args.text, args.limit)
    else:
        load(args.url, args.duration, args.workers)

if __name__ == "__main__":
    main()
