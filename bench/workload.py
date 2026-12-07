"""Benchmark workload: user code that also leans on the standard library."""
import heapq
import json
import re


def dijkstra(graph, src):
    dist = {src: 0}
    pq = [(0, src)]
    while pq:
        d, u = heapq.heappop(pq)
        if d > dist.get(u, 1 << 60):
            continue
        for v, w in graph[u]:
            nd = d + w
            if nd < dist.get(v, 1 << 60):
                dist[v] = nd
                heapq.heappush(pq, (nd, v))
    return dist


def build_graph(n):
    g = {i: [] for i in range(n)}
    for i in range(n):
        for k in (1, 7, 31):
            g[i].append(((i * k + 3) % n, (i * 13 + k) % 17 + 1))
    return g


def word_stats(text):
    counts = {}
    for w in re.findall(r"[a-z]+", text.lower()):
        counts[w] = counts.get(w, 0) + 1
    return sorted(counts.items(), key=lambda kv: -kv[1])[:5]


graph = build_graph(3000)
dist = dijkstra(graph, 0)
doc = json.dumps({"nodes": len(dist), "far": max(dist.values())}) * 200
top = word_stats(doc + " the quick brown fox jumps over the lazy dog " * 500)
print(len(dist), top[0])
