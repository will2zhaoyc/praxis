"""Server-side policy gate, preflight checks and HMAC-signed, payload-bound approval tokens.

Design rule: an LLM/harness can NEVER mint or approve its own token. The token signing key and
admin approval credential live only on the server side (0600 files in the server state dir).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import sys
import time
import uuid
from pathlib import Path
from typing import Any


def canonical_json(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def payload_digest(payload: dict[str, Any]) -> str:
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


class PolicyGate:
    def __init__(self, state_dir: str | Path):
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.secret_path = self.state_dir / ".policy_signing_key"
        self.admin_token_path = self.state_dir / ".admin_token"
        self._secret = self._load_or_create(self.secret_path, secrets.token_bytes(32).hex())
        self._secret_bytes = self._secret.encode("utf-8")
        self.admin_token = self._load_or_create(self.admin_token_path, secrets.token_urlsafe(32))
        self.consumed_jti_path = self.state_dir / "consumed_approval_jti.txt"
        self.requests_path = self.state_dir / "approval_requests.json"

    @staticmethod
    def _load_or_create(path: Path, default: str) -> str:
        if path.exists():
            return path.read_text(encoding="utf-8").strip()
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(default)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        return default

    def preflight(self, spec_capabilities: list[Any]) -> dict[str, Any]:
        checks: list[dict[str, Any]] = []
        py_ok = sys.version_info >= (3, 11)
        checks.append({"name": "python>=3.11", "ok": py_ok, "detail": sys.version.split()[0]})
        adapters_ok = True
        adapter_names: list[str] = []
        for cap in spec_capabilities:
            adapter_names.append(cap.adapter)
            if not cap.adapter:
                adapters_ok = False
        checks.append({"name": "capability_adapters_bound", "ok": adapters_ok, "detail": adapter_names})
        return {
            "ok": all(c["ok"] for c in checks),
            "checks": checks,
            "platform": sys.platform,
            "node_note": "execution runs on the MCP server node; clients do not need matching local paths",
        }

    def request_approval(self, run_id: str, action: str, payload: dict[str, Any]) -> dict[str, Any]:
        req = {
            "request_id": "apr_" + uuid.uuid4().hex[:12],
            "run_id": run_id,
            "action": action,
            "payload_digest": payload_digest(payload),
            "status": "pending",
            "created_at": time.time(),
        }
        records = self._read_requests()
        # Idempotent per (run_id, action, payload_digest)
        for r in records:
            if (
                r["run_id"] == run_id
                and r["action"] == action
                and r["payload_digest"] == req["payload_digest"]
            ):
                return r
        records.append(req)
        self._write_requests(records)
        return req

    def approve(self, request_id: str, admin_token: str, ttl_seconds: int = 600) -> dict[str, Any]:
        if not hmac.compare_digest(admin_token, self.admin_token):
            raise PermissionError("invalid admin token")
        records = self._read_requests()
        for r in records:
            if r["request_id"] == request_id:
                r["status"] = "approved"
                r["approved_at"] = time.time()
                self._write_requests(records)
                token = self._mint(r["run_id"], r["action"], r["payload_digest"], ttl_seconds)
                return {"request_id": request_id, "token": token, "expires_in": ttl_seconds}
        raise KeyError(f"unknown approval request {request_id}")

    def _mint(self, run_id: str, action: str, p_digest: str, ttl_seconds: int) -> str:
        claims = {
            "jti": uuid.uuid4().hex,
            "run_id": run_id,
            "action": action,
            "payload_digest": p_digest,
            "exp": int(time.time()) + ttl_seconds,
        }
        body = base64.urlsafe_b64encode(canonical_json(claims).encode("utf-8")).decode("ascii").rstrip("=")
        sig = hmac.new(self._secret_bytes, body.encode("ascii"), hashlib.sha256).hexdigest()
        return f"{body}.{sig}"

    def verify_token(
        self, token: str, run_id: str, action: str, payload: dict[str, Any], consume: bool = True
    ) -> tuple[bool, str]:
        if not token or token.count(".") != 1:
            return False, "missing or malformed approval token"
        body, sig = token.split(".", 1)
        expected_sig = hmac.new(self._secret_bytes, body.encode("ascii"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected_sig):
            return False, "invalid signature"
        try:
            pad = "=" * (-len(body) % 4)
            claims = json.loads(base64.urlsafe_b64decode(body + pad).decode("utf-8"))
        except Exception:
            return False, "unparseable claims"
        if claims.get("exp", 0) < int(time.time()):
            return False, "token expired"
        if claims.get("run_id") != run_id:
            return False, "token bound to a different run_id"
        if claims.get("action") != action:
            return False, "token bound to a different action"
        if claims.get("payload_digest") != payload_digest(payload):
            return False, "token bound to a different payload (tamper detected)"
        consumed = self._read_consumed()
        if claims["jti"] in consumed:
            return False, "token already consumed (replay blocked)"
        if consume:
            with open(self.consumed_jti_path, "a", encoding="utf-8") as f:
                f.write(claims["jti"] + "\n")
        return True, "approved"

    def _read_consumed(self) -> set[str]:
        if not self.consumed_jti_path.exists():
            return set()
        return {x.strip() for x in self.consumed_jti_path.read_text(encoding="utf-8").splitlines() if x.strip()}

    def _read_requests(self) -> list[dict[str, Any]]:
        if not self.requests_path.exists():
            return []
        try:
            return json.loads(self.requests_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return []

    def _write_requests(self, records: list[dict[str, Any]]) -> None:
        tmp = self.requests_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.requests_path)
