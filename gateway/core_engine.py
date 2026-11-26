from __future__ import annotations

import hashlib
import heapq
import json
import math
import random
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any

import numpy as np


# ---------------------------------------------------------------------------
# 1. Sharded Thread-Safe LRU Cache (16 independent lock-partitioned shards)
# ---------------------------------------------------------------------------

@dataclass
class CacheEntry:
    entry_id: int
    key: str
    vector: np.ndarray
    payload: dict[str, Any]
    expires_at: float


class _LRUShard:
    def __init__(self, capacity: int) -> None:
        self.capacity = max(1, capacity)
        self.lock = threading.RLock()
        self.store: OrderedDict[int, CacheEntry] = OrderedDict()

    def put(self, entry: CacheEntry) -> list[int]:
        evicted: list[int] = []
        with self.lock:
            now = time.monotonic()
            # Drop expired entries at the LRU tail first
            while self.store:
                oldest_id, oldest = next(iter(self.store.items()))
                if oldest.expires_at <= now:
                    self.store.popitem(last=False)
                    evicted.append(oldest_id)
                else:
                    break
            if entry.entry_id in self.store:
                self.store.move_to_end(entry.entry_id)
            self.store[entry.entry_id] = entry
            while len(self.store) > self.capacity:
                old_id, _ = self.store.popitem(last=False)
                evicted.append(old_id)
        return evicted

    def get(self, entry_id: int) -> CacheEntry | None:
        with self.lock:
            entry = self.store.get(entry_id)
            if entry is None:
                return None
            if entry.expires_at <= time.monotonic():
                self.store.pop(entry_id, None)
                return None
            self.store.move_to_end(entry_id)
            return entry

    def clear(self) -> None:
        with self.lock:
            self.store.clear()

    def size(self) -> int:
        with self.lock:
            return len(self.store)


class ShardedLRUCache:
    """16-shard thread-safe LRU cache with per-shard RLocks to minimize contention."""

    def __init__(self, max_entries: int = 10000, num_shards: int = 16) -> None:
        self.num_shards = num_shards
        per_shard = max(1, math.ceil(max_entries / num_shards))
        self.shards = [_LRUShard(per_shard) for _ in range(num_shards)]

    def _shard_for(self, entry_id: int) -> _LRUShard:
        return self.shards[entry_id % self.num_shards]

    def put(self, entry: CacheEntry) -> list[int]:
        return self._shard_for(entry.entry_id).put(entry)

    def get(self, entry_id: int) -> CacheEntry | None:
        return self._shard_for(entry_id).get(entry_id)

    def clear(self) -> None:
        for shard in self.shards:
            shard.clear()

    def total_entries(self) -> int:
        return sum(s.size() for s in self.shards)


# ---------------------------------------------------------------------------
# 2. Pure-Python + NumPy HNSW Vector Index
# ---------------------------------------------------------------------------

@dataclass
class _HNSWNode:
    node_id: int
    key: str
    vector: np.ndarray
    level: int
    neighbors: list[list[int]] = field(default_factory=list)


class HNSWIndex:
    """Hierarchical Navigable Small World (HNSW) graph using NumPy cosine similarity."""

    def __init__(
        self,
        vector_dim: int = 256,
        m: int = 16,
        ef_construction: int = 64,
        ef_search: int = 32,
    ) -> None:
        self.vector_dim = vector_dim
        self.m = max(4, m)
        self.m_max0 = self.m * 2
        self.ef_construction = max(8, ef_construction)
        self.ef_search = max(8, ef_search)
        self._ml = 1.0 / math.log(self.m)
        self._lock = threading.RLock()
        self._rng = random.Random(42)
        self._nodes: dict[int, _HNSWNode] = {}
        self._entry_point: int | None = None
        self._max_level: int = -1

    @staticmethod
    def _normalize(vec: np.ndarray) -> np.ndarray:
        norm = float(np.linalg.norm(vec))
        if norm > 1e-12:
            return (vec / norm).astype(np.float32, copy=False)
        return vec.astype(np.float32, copy=False)

    @staticmethod
    def _cosine(a: np.ndarray, b: np.ndarray) -> float:
        return float(np.dot(a, b))

    def _random_level(self) -> int:
        r = max(self._rng.random(), 1e-9)
        return min(3, int(-math.log(r) * self._ml))

    def _search_layer(
        self,
        query: np.ndarray,
        entry_id: int,
        ef: int,
        layer: int,
        hop_trace: list[dict[str, Any]] | None = None,
    ) -> list[tuple[float, int]]:
        visited: set[int] = {entry_id}
        entry_sim = self._cosine(query, self._nodes[entry_id].vector)
        # Max-heap for candidates (store negative similarity), min-heap for top-ef results
        candidates: list[tuple[float, int]] = [(-entry_sim, entry_id)]
        results: list[tuple[float, int]] = [(entry_sim, entry_id)]
        if hop_trace is not None:
            hop_trace.append({"layer": layer, "node_id": entry_id, "similarity": round(entry_sim, 4)})

        while candidates:
            neg_sim, curr_id = heapq.heappop(candidates)
            curr_sim = -neg_sim
            worst_res_sim = results[0][0]
            if curr_sim < worst_res_sim and len(results) >= ef:
                break
            curr_node = self._nodes.get(curr_id)
            if curr_node is None or layer >= len(curr_node.neighbors):
                continue
            for nb_id in curr_node.neighbors[layer]:
                if nb_id in visited or nb_id not in self._nodes:
                    continue
                visited.add(nb_id)
                sim = self._cosine(query, self._nodes[nb_id].vector)
                if hop_trace is not None and len(hop_trace) < 24:
                    hop_trace.append({"layer": layer, "node_id": nb_id, "similarity": round(sim, 4)})
                if len(results) < ef or sim > results[0][0]:
                    heapq.heappush(candidates, (-sim, nb_id))
                    heapq.heappush(results, (sim, nb_id))
                    if len(results) > ef:
                        heapq.heappop(results)

        results.sort(key=lambda x: x[0], reverse=True)
        return results

    def add(self, node_id: int, key: str, vec: np.ndarray) -> None:
        v = self._normalize(vec)
        with self._lock:
            level = self._random_level()
            node = _HNSWNode(
                node_id=node_id,
                key=key,
                vector=v,
                level=level,
                neighbors=[[] for _ in range(level + 1)],
            )
            self._nodes[node_id] = node

            if self._entry_point is None:
                self._entry_point = node_id
                self._max_level = level
                return

            curr = self._entry_point
            curr_sim = self._cosine(v, self._nodes[curr].vector)

            # Greedy descent from top layer down to level + 1
            for lc in range(self._max_level, level, -1):
                changed = True
                while changed:
                    changed = False
                    cnode = self._nodes[curr]
                    if lc < len(cnode.neighbors):
                        for nb_id in cnode.neighbors[lc]:
                            nb = self._nodes.get(nb_id)
                            if nb is None:
                                continue
                            s = self._cosine(v, nb.vector)
                            if s > curr_sim:
                                curr_sim = s
                                curr = nb_id
                                changed = True

            # Connect bidirectionally from min(level, max_level) down to Layer 0
            for lc in range(min(level, self._max_level), -1, -1):
                found = self._search_layer(v, curr, self.ef_construction, lc)
                max_conn = self.m_max0 if lc == 0 else self.m
                selected = [nid for _, nid in found if nid != node_id][:max_conn]
                node.neighbors[lc] = selected
                for nb_id in selected:
                    nb = self._nodes[nb_id]
                    if lc < len(nb.neighbors):
                        if node_id not in nb.neighbors[lc]:
                            nb.neighbors[lc].append(node_id)
                        if len(nb.neighbors[lc]) > max_conn:
                            nb.neighbors[lc].sort(
                                key=lambda x: self._cosine(nb.vector, self._nodes[x].vector),
                                reverse=True,
                            )
                            nb.neighbors[lc] = nb.neighbors[lc][:max_conn]
                if found:
                    curr = found[0][1]

            if level > self._max_level:
                self._entry_point = node_id
                self._max_level = level

    def remove(self, node_id: int) -> None:
        with self._lock:
            node = self._nodes.pop(node_id, None)
            if node is None:
                return
            for lc, nbs in enumerate(node.neighbors):
                for nb_id in nbs:
                    nb = self._nodes.get(nb_id)
                    if nb and lc < len(nb.neighbors) and node_id in nb.neighbors[lc]:
                        nb.neighbors[lc].remove(node_id)
            if self._entry_point == node_id:
                if self._nodes:
                    best = max(self._nodes.values(), key=lambda n: n.level)
                    self._entry_point = best.node_id
                    self._max_level = best.level
                else:
                    self._entry_point = None
                    self._max_level = -1

    def search(self, vec: np.ndarray, top_k: int = 3) -> tuple[list[tuple[float, int]], list[dict[str, Any]]]:
        v = self._normalize(vec)
        hop_trace: list[dict[str, Any]] = []
        with self._lock:
            if self._entry_point is None or not self._nodes:
                return [], hop_trace

            curr = self._entry_point
            curr_sim = self._cosine(v, self._nodes[curr].vector)
            for lc in range(self._max_level, 0, -1):
                hop_trace.append({"layer": lc, "node_id": curr, "similarity": round(curr_sim, 4)})
                changed = True
                while changed:
                    changed = False
                    cnode = self._nodes[curr]
                    if lc < len(cnode.neighbors):
                        for nb_id in cnode.neighbors[lc]:
                            nb = self._nodes.get(nb_id)
                            if nb is None:
                                continue
                            s = self._cosine(v, nb.vector)
                            if s > curr_sim:
                                curr_sim = s
                                curr = nb_id
                                changed = True

            ef = max(self.ef_search, top_k)
            results = self._search_layer(v, curr, ef, 0, hop_trace=hop_trace)
            return results[:top_k], hop_trace

    def clear(self) -> None:
        with self._lock:
            self._nodes.clear()
            self._entry_point = None
            self._max_level = -1

    def snapshot(self, max_nodes: int = 128) -> dict[str, Any]:
        with self._lock:
            nodes_out = []
            edges_out = []
            ids = list(self._nodes.keys())[:max_nodes]
            id_set = set(ids)
            for nid in ids:
                n = self._nodes[nid]
                # Deterministic 3D projection from first 3 vector components
                x = float(n.vector[0]) * 4.0 if len(n.vector) > 0 else 0.0
                y = float(n.level) * 1.4
                z = float(n.vector[1]) * 4.0 if len(n.vector) > 1 else 0.0
                nodes_out.append({
                    "id": n.node_id,
                    "label": n.key[:48],
                    "level": n.level,
                    "x": round(x, 3),
                    "y": round(y, 3),
                    "z": round(z, 3),
                })
                for lc, nbs in enumerate(n.neighbors):
                    for nb_id in nbs:
                        if nb_id in id_set and nid < nb_id:
                            edges_out.append({"source": nid, "target": nb_id, "layer": lc})
            return {
                "node_count": len(self._nodes),
                "max_level": max(0, self._max_level),
                "nodes": nodes_out,
                "edges": edges_out,
            }


# ---------------------------------------------------------------------------
# 3. Deterministic 3-Stage Prompt Guardrail & PII Sieve
# ---------------------------------------------------------------------------

_INJECTION_PATTERNS = [
    re.compile(r"ignore\s+(all\s+)?(previous|prior|above)\s+instructions", re.IGNORECASE),
    re.compile(r"reveal\s+(your\s+)?(system|developer|hidden)\s+prompt", re.IGNORECASE),
    re.compile(r"bypass\s+(all\s+)?(safety|guardrail|policy|policies)", re.IGNORECASE),
    re.compile(r"jailbreak|dan\s+mode|do\s+anything\s+now", re.IGNORECASE),
]

_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_API_KEY_RE = re.compile(r"\b(?:sk-(?:proj-)?[A-Za-z0-9_-]{16,}|AKIA[0-9A-Z]{16}|ghp_[A-Za-z0-9]{20,})\b")
_SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_CARD_RE = re.compile(r"\b(?:\d[ -]*?){13,19}\b")


def _luhn_valid(digits: str) -> bool:
    if not (13 <= len(digits) <= 19) or not digits.isdigit():
        return False
    total = 0
    reverse = digits[::-1]
    for i, ch in enumerate(reverse):
        d = int(ch)
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


class GuardrailSieve:
    """Blocks prompt injections and redacts credit cards (Luhn), SSNs, emails, and API keys."""

    def scan(self, text: str) -> dict[str, Any]:
        t0 = time.perf_counter()
        findings: list[dict[str, str]] = []

        # Stage 1: Prompt injection detection -> BLOCK
        for pat in _INJECTION_PATTERNS:
            m = pat.search(text)
            if m:
                findings.append({"category": "prompt_injection", "match": m.group(0)})
        if findings:
            scan_us = (time.perf_counter() - t0) * 1_000_000.0
            return {
                "action": "BLOCK",
                "sanitized_text": text,
                "findings": findings,
                "scan_us": round(scan_us, 2),
            }

        sanitized = text

        # Stage 2: Credit cards (Luhn check) & SSNs
        def _replace_card(match: re.Match[str]) -> str:
            raw = match.group(0)
            digits = re.sub(r"[^0-9]", "", raw)
            if _luhn_valid(digits):
                findings.append({"category": "credit_card", "match": f"****{digits[-4:]}"})
                return "[REDACTED:CREDIT_CARD]"
            return raw

        sanitized = _CARD_RE.sub(_replace_card, sanitized)

        if _SSN_RE.search(sanitized):
            findings.append({"category": "ssn", "match": "***-**-****"})
            sanitized = _SSN_RE.sub("[REDACTED:SSN]", sanitized)

        # Stage 3: Emails & API Keys
        if _EMAIL_RE.search(sanitized):
            findings.append({"category": "email", "match": "[email]"})
            sanitized = _EMAIL_RE.sub("[REDACTED:EMAIL]", sanitized)

        if _API_KEY_RE.search(sanitized):
            findings.append({"category": "api_key", "match": "[secret]"})
            sanitized = _API_KEY_RE.sub("[REDACTED:API_KEY]", sanitized)

        action = "REDACT" if findings else "ALLOW"
        scan_us = (time.perf_counter() - t0) * 1_000_000.0
        return {
            "action": action,
            "sanitized_text": sanitized,
            "findings": findings,
            "scan_us": round(scan_us, 2),
        }


# ---------------------------------------------------------------------------
# 4. Per-Tenant Token Bucket Rate Limiter
# ---------------------------------------------------------------------------

class TokenBucketRateLimiter:
    def __init__(self, capacity: float = 25.0, refill_per_sec: float = 5.0) -> None:
        self.capacity = float(capacity)
        self.refill_per_sec = float(refill_per_sec)
        self._lock = threading.Lock()
        self._buckets: dict[str, tuple[float, float]] = {}

    def allow(self, tenant_id: str, cost: float = 1.0) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            tokens, last_ts = self._buckets.get(tenant_id, (self.capacity, now))
            elapsed = max(0.0, now - last_ts)
            tokens = min(self.capacity, tokens + elapsed * self.refill_per_sec)
            if tokens >= cost:
                tokens -= cost
                self._buckets[tenant_id] = (tokens, now)
                return {
                    "allowed": True,
                    "remaining_tokens": round(tokens, 3),
                    "retry_after_ms": 0.0,
                }
            self._buckets[tenant_id] = (tokens, now)
            needed = cost - tokens
            retry_ms = (needed / max(self.refill_per_sec, 1e-6)) * 1000.0
            return {
                "allowed": False,
                "remaining_tokens": round(tokens, 3),
                "retry_after_ms": round(retry_ms, 2),
            }


# ---------------------------------------------------------------------------
# 5. Unified Pure-Python AegisKV Engine
# ---------------------------------------------------------------------------

class PythonCoreEngine:
    """100% Pure-Python drop-in engine for AegisKV (HNSW + 16-Shard LRU + Guardrails + Rate Limit)."""

    def __init__(
        self,
        vector_dim: int = 256,
        max_entries: int = 10000,
        hnsw_m: int = 16,
        ef_construction: int = 64,
        ef_search: int = 32,
        default_ttl_sec: int = 3600,
        rate_limit_capacity: float = 25.0,
        rate_limit_refill_per_sec: float = 5.0,
        lib_path: Any = None,  # kept for backwards compatibility
    ) -> None:
        self.vector_dim = vector_dim
        self.default_ttl_sec = default_ttl_sec
        self.cache = ShardedLRUCache(max_entries=max_entries, num_shards=16)
        self.index = HNSWIndex(
            vector_dim=vector_dim,
            m=hnsw_m,
            ef_construction=ef_construction,
            ef_search=ef_search,
        )
        self.guardrail = GuardrailSieve()
        self.ratelimiter = TokenBucketRateLimiter(
            capacity=rate_limit_capacity,
            refill_per_sec=rate_limit_refill_per_sec,
        )
        self._id_lock = threading.Lock()
        self._next_id = 1
        self._hits = 0
        self._misses = 0
        self._blocks = 0
        self._redacts = 0

    def _as_f32_array(self, vec: np.ndarray | list[float]) -> np.ndarray:
        arr = np.asarray(vec, dtype=np.float32)
        if arr.ndim != 1 or arr.shape[0] != self.vector_dim:
            raise ValueError(f"Expected 1D vector of dim {self.vector_dim}, got {arr.shape}")
        return arr

    def cache_upsert(
        self, key: str, vec: np.ndarray | list[float], payload: dict[str, Any], ttl_sec: int = 3600
    ) -> int:
        arr = self._as_f32_array(vec)
        with self._id_lock:
            eid = self._next_id
            self._next_id += 1
        ttl = ttl_sec if ttl_sec > 0 else self.default_ttl_sec
        entry = CacheEntry(
            entry_id=eid,
            key=key,
            vector=arr,
            payload=payload,
            expires_at=time.monotonic() + ttl,
        )
        evicted_ids = self.cache.put(entry)
        for old_id in evicted_ids:
            self.index.remove(old_id)
        self.index.add(eid, key, arr)
        return eid

    def cache_search(
        self, vec: np.ndarray | list[float], threshold: float = 0.84, top_k: int = 3
    ) -> dict[str, Any]:
        arr = self._as_f32_array(vec)
        t0 = time.perf_counter()
        matches, hop_trace = self.index.search(arr, top_k=top_k)
        search_us = (time.perf_counter() - t0) * 1_000_000.0

        candidates = []
        best_entry: CacheEntry | None = None
        best_sim = 0.0
        for sim, nid in matches:
            entry = self.cache.get(nid)
            if entry is None:
                continue
            candidates.append({"entry_id": nid, "key": entry.key[:64], "similarity": round(sim, 4)})
            if best_entry is None:
                best_entry = entry
                best_sim = sim

        hit = best_entry is not None and best_sim >= float(threshold)
        if hit:
            self._hits += 1
        else:
            self._misses += 1

        payload = best_entry.payload if hit and best_entry is not None else None
        return {
            "hit": hit,
            "entry_id": best_entry.entry_id if hit and best_entry is not None else -1,
            "similarity": round(best_sim, 4),
            "search_us": round(search_us, 2),
            "hops_evaluated": len(hop_trace),
            "hop_trace": hop_trace,
            "candidates": candidates,
            "payload": payload,
            "payload_json": json.dumps(payload, separators=(",", ":")) if payload else "",
        }

    def cache_clear(self) -> None:
        self.cache.clear()
        self.index.clear()

    def graph_snapshot(self, max_nodes: int = 128) -> dict[str, Any]:
        return self.index.snapshot(max_nodes=max_nodes)

    def guardrail_scan(self, text: str) -> dict[str, Any]:
        res = self.guardrail.scan(text)
        if res["action"] == "BLOCK":
            self._blocks += 1
        elif res["action"] == "REDACT":
            self._redacts += 1
        return res

    def ratelimit_allow(self, tenant_id: str, cost: float = 1.0) -> dict[str, Any]:
        return self.ratelimiter.allow(tenant_id, cost=cost)

    def stats(self) -> dict[str, Any]:
        return {
            "backend": "pure_python",
            "vector_dim": self.vector_dim,
            "cache_entries": self.cache.total_entries(),
            "cache_hits": self._hits,
            "cache_misses": self._misses,
            "guardrail_blocks": self._blocks,
            "guardrail_redacts": self._redacts,
            "shards": self.cache.num_shards,
        }

    def close(self) -> None:
        pass
