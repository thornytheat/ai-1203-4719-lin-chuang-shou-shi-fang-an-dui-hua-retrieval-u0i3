from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .evidence_brief_builder import CalibrationPolicy
from .eligibility_retriever import RetrievalPolicy


@dataclass(frozen=True)
class RuntimeConfig:
    data_dir: Path
    config_dir: Path
    code_version: str
    max_history_turns: int
    time_bucket_minutes: int
    retrieval_policy: RetrievalPolicy
    calibration_policy: CalibrationPolicy
    config_hash: str

    @property
    def db_path(self) -> Path:
        return self.data_dir / "clinical_trial_rag.sqlite3"

    def to_summary(self) -> dict[str, Any]:
        return {
            "data_dir": str(self.data_dir),
            "config_dir": str(self.config_dir),
            "code_version": self.code_version,
            "config_hash": self.config_hash,
            "retrieval_policy_version": self.retrieval_policy.policy_version,
            "calibration_policy_version": self.calibration_policy.policy_version,
            "max_history_turns": self.max_history_turns,
            "time_bucket_minutes": self.time_bucket_minutes,
        }


def _load_json_or_empty(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    with path.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in config file: {path}")
    return data


def compute_config_hash(
    retrieval_dict: dict[str, Any],
    calibration_dict: dict[str, Any],
) -> str:
    canonical = json.dumps(
        {"retrieval": retrieval_dict, "calibration": calibration_dict},
        sort_keys=True,
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()[:16]


def load_runtime_config(
    data_dir: str | Path | None = None,
    config_dir: str | Path | None = None,
    code_version: str | None = None,
    retrieval_overrides: dict[str, Any] | None = None,
    calibration_overrides: dict[str, Any] | None = None,
) -> RuntimeConfig:
    resolved_data_dir = Path(data_dir or os.environ.get("CTRAG_DATA_DIR", "./data")).resolve()
    resolved_config_dir = Path(config_dir or os.environ.get("CTRAG_CONFIG_DIR", "./configs")).resolve()
    resolved_code_version = code_version or os.environ.get("CTRAG_CODE_VERSION", "2026.12.01")

    ret_raw = _load_json_or_empty(resolved_config_dir / "retrieval_policy.json")
    cal_raw = _load_json_or_empty(resolved_config_dir / "calibration_policy.json")
    if retrieval_overrides:
        ret_raw.update(retrieval_overrides)
    if calibration_overrides:
        cal_raw.update(calibration_overrides)

    retrieval_policy = RetrievalPolicy(
        policy_version=str(ret_raw.get("policy_version", "ret-2026.12-v1")),
        bm25_k1=float(ret_raw.get("bm25_k1", 1.35)),
        bm25_b=float(ret_raw.get("bm25_b", 0.72)),
        top_k=int(ret_raw.get("top_k", 5)),
        min_score=float(ret_raw.get("min_score", 0.12)),
        cjk_bigram_weight=float(ret_raw.get("cjk_bigram_weight", 0.85)),
        exact_symbol_boost=float(ret_raw.get("exact_symbol_boost", 1.4)),
        empty_query_status=str(ret_raw.get("empty_query_status", "EMPTY_HIT_NO_AUTHORIZED_CLAUSE")),
        all_denied_status=str(ret_raw.get("all_denied_status", "ALL_CANDIDATES_BLINDED_DENIED")),
    )
    raw_terms = cal_raw.get("unblinding_intent_terms")
    calibration_policy = CalibrationPolicy(
        policy_version=str(cal_raw.get("policy_version", "cal-2026.12-v1")),
        default_temperature=float(cal_raw.get("default_temperature", 1.65)),
        min_temperature=float(cal_raw.get("min_temperature", 0.5)),
        max_temperature=float(cal_raw.get("max_temperature", 6.0)),
        min_calibrated_confidence=float(cal_raw.get("min_calibrated_confidence", 0.52)),
        ood_energy_threshold=float(cal_raw.get("ood_energy_threshold", -0.35)),
        ood_lexical_overlap_floor=float(cal_raw.get("ood_lexical_overlap_floor", 0.08)),
        ece_num_bins=int(cal_raw.get("ece_num_bins", 10)),
        unblinding_intent_terms=(
            tuple(str(term) for term in raw_terms)
            if isinstance(raw_terms, list) and raw_terms
            else CalibrationPolicy().unblinding_intent_terms
        ),
        refusal_code_ood=str(cal_raw.get("refusal_code_ood", "REFUSED_OOD_QUERY")),
        refusal_code_unblinding=str(cal_raw.get("refusal_code_unblinding", "REFUSED_BLINDED_PRIVILEGE_PROBE")),
        refusal_code_low_conf=str(cal_raw.get("refusal_code_low_conf", "REFUSED_LOW_CALIBRATED_CONFIDENCE")),
        baseline_calibration_version_id=str(cal_raw.get("baseline_calibration_version_id", "CAL-BASELINE-v1")),
        min_calibration_samples=int(cal_raw.get("min_calibration_samples", 2)),
        min_site_review_samples=int(cal_raw.get("min_site_review_samples", 5)),
        min_form_review_samples=int(cal_raw.get("min_form_review_samples", 3)),
        max_form_misjudgment_rate=float(cal_raw.get("max_form_misjudgment_rate", 0.5)),
        refusal_code_deferred_calibration=str(
            cal_raw.get("refusal_code_deferred_calibration", "REFUSED_DEFERRED_LOCAL_CALIBRATION")
        ),
        refusal_code_revoked_calibration=str(
            cal_raw.get("refusal_code_revoked_calibration", "REFUSED_CALIBRATION_VERSION_REVOKED")
        ),
    )

    config_hash = compute_config_hash(ret_raw, cal_raw)
    return RuntimeConfig(
        data_dir=resolved_data_dir,
        config_dir=resolved_config_dir,
        code_version=resolved_code_version,
        max_history_turns=int(ret_raw.get("max_history_turns", 6)),
        time_bucket_minutes=int(ret_raw.get("time_bucket_minutes", 60)),
        retrieval_policy=retrieval_policy,
        calibration_policy=calibration_policy,
        config_hash=config_hash,
    )
