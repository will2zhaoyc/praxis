"""Shared semantic (preference) and episodic (correction/feedback) memory across harnesses."""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any


class MemoryStore:
    """Thread-safe preference + episodic store. Shared by all MCP transports and HTTP bridge."""

    def __init__(self, state_dir: str | Path, seed_preferences_path: str | Path | None = None):
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.prefs_path = self.state_dir / "preferences.json"
        self.episodes_path = self.state_dir / "episodes.jsonl"
        if not self.prefs_path.exists():
            seed: dict[str, Any] = {}
            if seed_preferences_path and Path(seed_preferences_path).exists():
                seed = json.loads(Path(seed_preferences_path).read_text(encoding="utf-8"))
            self._write_json(self.prefs_path, seed)

    def _write_json(self, path: Path, data: Any) -> None:
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)

    def get_preferences(self, refs: list[str], scope: str = "personal") -> list[dict[str, str]]:
        with self._lock:
            data = json.loads(self.prefs_path.read_text(encoding="utf-8"))
        now = time.time()
        out: list[dict[str, str]] = []
        for ref in refs:
            # More specific scope overrides generic scope for the same key.
            for candidate_scope in ("global", scope):
                item = (data.get(candidate_scope) or {}).get(ref)
                exp = (item or {}).get("expires_at") or float("inf")
                if item and exp > now:
                    # Replace same key from less specific scope
                    out = [x for x in out if x["key"] != ref]
                    out.append({"key": ref, "rule": item["rule"], "source": item.get("source", "user")})
        # Re-order to match original ref order deterministically
        order = {ref: i for i, ref in enumerate(refs)}
        out.sort(key=lambda x: order.get(x["key"], 999))
        return out

    def upsert_preference(
        self, key: str, rule: str, scope: str = "personal", source: str = "user", ttl_days: float | None = None
    ) -> dict[str, Any]:
        with self._lock:
            data = json.loads(self.prefs_path.read_text(encoding="utf-8"))
            data.setdefault(scope, {})[key] = {
                "rule": rule,
                "source": source,
                "updated_at": time.time(),
                "expires_at": (time.time() + ttl_days * 86400) if ttl_days else None,
            }
            self._write_json(self.prefs_path, data)
        return {"key": key, "scope": scope, "rule": rule}

    def add_episode(
        self, workflow_id: str, context: str, correction: str, model_output: str = "", source_harness: str = "unknown"
    ) -> dict[str, Any]:
        rec = {
            "id": "ep_" + uuid.uuid4().hex[:10],
            "workflow_id": workflow_id,
            "context": context[:2000],
            "correction": correction[:2000],
            "model_output": model_output[:2000],
            "source_harness": source_harness,
            "created_at": time.time(),
        }
        with self._lock:
            with open(self.episodes_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return rec

    def recall_episodes(self, workflow_id: str, query_text: str = "", limit: int = 3) -> list[str]:
        with self._lock:
            if not self.episodes_path.exists():
                return []
            lines = self.episodes_path.read_text(encoding="utf-8").splitlines()
        episodes = []
        for line in lines:
            try:
                r = json.loads(line)
                if r.get("workflow_id") == workflow_id:
                    episodes.append(r)
            except json.JSONDecodeError:
                continue

        def score(ep: dict[str, Any]) -> tuple[float, float]:
            q_tokens = set(query_text.lower().split()) if query_text else set()
            text = (ep["context"] + " " + ep["correction"]).lower()
            overlap = sum(1 for t in q_tokens if len(t) >= 2 and t in text)
            return (overlap, ep["created_at"])

        ranked = sorted(episodes, key=score, reverse=True)[:limit]
        return [f"过往纠正（来自 {ep.get('source_harness', 'unknown')}）：{ep['correction']}" for ep in ranked]
