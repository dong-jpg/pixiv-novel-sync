"""Candidate snapshot contracts and their deterministic persistence format."""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Any

from .invocation import InvocationValidationError
from .invocation_snapshot import PlannedCandidateSnapshot, planned_snapshot_from_payload
from .models import AIAgentConfig

CONTEXT_WINDOW_MIN = 256
_HASH_PATTERN = re.compile(r"[0-9a-f]{64}\Z")


class ModelRouteError(RuntimeError):
    """Model routing configuration or execution failed."""


class ModelRouteConflictError(ModelRouteError):
    """A saved candidate snapshot no longer matches current configuration."""


@dataclass(frozen=True, slots=True)
class ModelCandidate:
    provider_id: int
    provider_name: str
    model_key: str
    provider_model_id: int | None
    pool_id: int | None
    pool_name: str | None
    pool_version: int | None
    pool_position: int | None
    provider_config_hash: str
    capabilities: tuple[str, ...] = ()
    context_window: int | None = None
    fallback_depth: int = 0
    candidate_index: int = 0


@dataclass(frozen=True, slots=True)
class CandidateSnapshot:
    candidates: tuple[ModelCandidate, ...]
    snapshot_hash: str
    agent_config_hash: str
    binding_version: int


def canonical_hash(payload: Mapping[str, Any]) -> str:
    serialized = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()

def agent_configuration_hash(agent: AIAgentConfig | Mapping[str, Any]) -> str:
    def value(name: str, default: Any = None) -> Any:
        if isinstance(agent, Mapping):
            return agent.get(name, default)
        return getattr(agent, name, default)

    provider_id = value("provider_id")
    model_pool_id = value("model_pool_id")
    payload = {
        "id": int(value("id")),
        "name": value("name"),
        "task_type": value("task_type"),
        "provider_id": int(provider_id) if provider_id is not None else None,
        "model": value("model"),
        "temperature": float(value("temperature", 0.8)),
        "top_p": float(value("top_p", 0.9)),
        "max_tokens": int(value("max_tokens", 4_000)),
        "context_window": int(value("context_window", 16_000)),
        "enabled": bool(value("enabled", True)),
        "binding_type": value("binding_type", "fixed"),
        "model_pool_id": (
            int(model_pool_id) if model_pool_id is not None else None
        ),
        "required_capabilities": list(value("required_capabilities", ()) or ()),
        "binding_version": int(value("binding_version", 1)),
    }
    return canonical_hash(payload)

def calculate_snapshot_hash(
    candidates: tuple[ModelCandidate, ...],
    agent_config_hash: str,
    binding_version: int,
) -> str:
    return canonical_hash(
        {
            "agent_config_hash": agent_config_hash,
            "binding_version": binding_version,
            "candidates": [asdict(candidate) for candidate in candidates],
        }
    )

def _snapshot_integer(
    value: Any,
    label: str,
    *,
    minimum: int = 0,
    optional: bool = False,
) -> int | None:
    if value is None and optional:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ModelRouteConflictError(f"候选快照中的 {label} 无效")
    return value

def candidate_snapshot_from_payload(
    payload: Mapping[str, Any],
    snapshot_hash: str,
) -> CandidateSnapshot | PlannedCandidateSnapshot:
    """从持久化且不含密钥的 JSON 重建强类型候选快照。"""

    if isinstance(payload, Mapping) and "version" in payload:
        try:
            return planned_snapshot_from_payload(payload, snapshot_hash)
        except InvocationValidationError as exc:
            raise ModelRouteConflictError(str(exc)) from exc

    try:
        if not isinstance(payload, Mapping):
            raise ModelRouteConflictError("候选快照内容无效")
        if set(payload) != {
            "agent_config_hash",
            "binding_version",
            "candidates",
        }:
            raise ModelRouteConflictError("候选快照字段无效")
        agent_config_hash = payload.get("agent_config_hash")
        if (
            not isinstance(agent_config_hash, str)
            or _HASH_PATTERN.fullmatch(agent_config_hash) is None
        ):
            raise ModelRouteConflictError("候选快照中的 Agent 摘要无效")
        binding_version = _snapshot_integer(
            payload.get("binding_version"),
            "binding_version",
            minimum=1,
        )
        raw_candidates = payload.get("candidates")
        if not isinstance(raw_candidates, list):
            raise ModelRouteConflictError("候选快照中的 candidates 无效")

        candidates: list[ModelCandidate] = []
        candidate_fields = {
            "provider_id",
            "provider_name",
            "model_key",
            "provider_model_id",
            "pool_id",
            "pool_name",
            "pool_version",
            "pool_position",
            "provider_config_hash",
            "capabilities",
            "context_window",
            "fallback_depth",
            "candidate_index",
        }
        for raw_candidate in raw_candidates:
            if not isinstance(raw_candidate, Mapping) or set(raw_candidate) != candidate_fields:
                raise ModelRouteConflictError("候选快照中的候选字段无效")
            provider_name = raw_candidate.get("provider_name")
            model_key = raw_candidate.get("model_key")
            pool_name = raw_candidate.get("pool_name")
            provider_config_hash = raw_candidate.get("provider_config_hash")
            capabilities = raw_candidate.get("capabilities")
            if not isinstance(provider_name, str) or not provider_name:
                raise ModelRouteConflictError("候选快照中的 Provider 名称无效")
            if not isinstance(model_key, str) or not model_key:
                raise ModelRouteConflictError("候选快照中的 model_key 无效")
            if pool_name is not None and not isinstance(pool_name, str):
                raise ModelRouteConflictError("候选快照中的模型池名称无效")
            if (
                not isinstance(provider_config_hash, str)
                or _HASH_PATTERN.fullmatch(provider_config_hash) is None
            ):
                raise ModelRouteConflictError("候选快照中的 Provider 摘要无效")
            if not isinstance(capabilities, (list, tuple)) or not all(
                isinstance(item, str) for item in capabilities
            ):
                raise ModelRouteConflictError("候选快照中的能力列表无效")
            context_window = _snapshot_integer(
                raw_candidate.get("context_window"),
                "context_window",
                minimum=CONTEXT_WINDOW_MIN,
                optional=True,
            )
            candidates.append(
                ModelCandidate(
                    provider_id=int(
                        _snapshot_integer(
                            raw_candidate.get("provider_id"),
                            "provider_id",
                            minimum=1,
                        )
                    ),
                    provider_name=provider_name,
                    model_key=model_key,
                    provider_model_id=_snapshot_integer(
                        raw_candidate.get("provider_model_id"),
                        "provider_model_id",
                        minimum=1,
                        optional=True,
                    ),
                    pool_id=_snapshot_integer(
                        raw_candidate.get("pool_id"),
                        "pool_id",
                        minimum=1,
                        optional=True,
                    ),
                    pool_name=pool_name,
                    pool_version=_snapshot_integer(
                        raw_candidate.get("pool_version"),
                        "pool_version",
                        minimum=1,
                        optional=True,
                    ),
                    pool_position=_snapshot_integer(
                        raw_candidate.get("pool_position"),
                        "pool_position",
                        minimum=1,
                        optional=True,
                    ),
                    provider_config_hash=provider_config_hash,
                    capabilities=tuple(capabilities),
                    context_window=context_window,
                    fallback_depth=int(
                        _snapshot_integer(
                            raw_candidate.get("fallback_depth"),
                            "fallback_depth",
                        )
                    ),
                    candidate_index=int(
                        _snapshot_integer(
                            raw_candidate.get("candidate_index"),
                            "candidate_index",
                        )
                    ),
                )
            )
        if not isinstance(snapshot_hash, str) or _HASH_PATTERN.fullmatch(snapshot_hash) is None:
            raise ModelRouteConflictError("候选快照摘要无效")
        snapshot = CandidateSnapshot(
            candidates=tuple(candidates),
            snapshot_hash=snapshot_hash,
            agent_config_hash=agent_config_hash,
            binding_version=int(binding_version),
        )
        if calculate_snapshot_hash(
            snapshot.candidates,
            snapshot.agent_config_hash,
            snapshot.binding_version,
        ) != snapshot_hash:
            raise ModelRouteConflictError("候选快照校验失败，请重新开始任务")
        return snapshot
    except ModelRouteConflictError:
        raise
    except (TypeError, ValueError, OverflowError) as exc:
        raise ModelRouteConflictError("候选快照内容无效") from exc
