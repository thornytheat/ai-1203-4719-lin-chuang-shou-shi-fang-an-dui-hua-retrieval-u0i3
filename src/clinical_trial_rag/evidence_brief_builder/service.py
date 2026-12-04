from __future__ import annotations

import math
from typing import Sequence

from clinical_trial_rag.citation_expiry_check import CitationExpiryReport
from clinical_trial_rag.eligibility_retriever import RetrievalOutcome

from .contracts import (
    CalibrationApplicability,
    CalibrationMetrics,
    CalibrationPolicy,
    CalibrationSnapshot,
    CitationItem,
    EvidenceBrief,
)


def _sigmoid(value: float) -> float:
    if value >= 0.0:
        exp_neg = math.exp(-min(value, 60.0))
        return 1.0 / (1.0 + exp_neg)
    exp_pos = math.exp(max(value, -60.0))
    return exp_pos / (1.0 + exp_pos)


def calibrate_logit(logit: float, temperature: float) -> float:
    """TRAP-44: apply temperature scaling to convert raw logit into calibrated probability."""
    if temperature <= 0.0:
        raise ValueError("temperature must be > 0")
    return _sigmoid(logit / temperature)


def _binary_nll(logits: Sequence[float], labels: Sequence[int], temperature: float) -> float:
    if not logits:
        return 0.0
    eps = 1e-12
    total = 0.0
    for logit, label in zip(logits, labels):
        prob = min(max(calibrate_logit(logit, temperature), eps), 1.0 - eps)
        total += -(label * math.log(prob) + (1 - label) * math.log(1.0 - prob))
    return total / len(logits)


def compute_ece(probabilities: Sequence[float], labels: Sequence[int], num_bins: int = 10) -> float:
    """TRAP-44: compute Expected Calibration Error across equal-width probability bins."""
    if not probabilities or len(probabilities) != len(labels):
        return 0.0
    total = len(probabilities)
    bin_probs: list[list[float]] = [[] for _ in range(num_bins)]
    bin_labels: list[list[int]] = [[] for _ in range(num_bins)]
    for prob, label in zip(probabilities, labels):
        clipped = min(max(float(prob), 0.0), 1.0)
        bin_idx = min(int(clipped * num_bins), num_bins - 1)
        bin_probs[bin_idx].append(clipped)
        bin_labels[bin_idx].append(int(label))
    ece = 0.0
    for probs_in_bin, labels_in_bin in zip(bin_probs, bin_labels):
        if not probs_in_bin:
            continue
        avg_conf = sum(probs_in_bin) / len(probs_in_bin)
        avg_acc = sum(labels_in_bin) / len(labels_in_bin)
        ece += (len(probs_in_bin) / total) * abs(avg_conf - avg_acc)
    return ece


def fit_temperature_scaler(
    logits: Sequence[float],
    labels: Sequence[int],
    min_temp: float = 0.5,
    max_temp: float = 6.0,
    num_bins: int = 10,
) -> CalibrationMetrics:
    """TRAP-44: optimize temperature scalar on validation logits via coarse-to-fine grid search."""
    if not logits or len(logits) != len(labels):
        raise ValueError("logits and labels must be non-empty and share the same length")
    raw_probs = [_sigmoid(val) for val in logits]
    raw_ece = compute_ece(raw_probs, labels, num_bins=num_bins)
    raw_nll = _binary_nll(logits, labels, temperature=1.0)

    best_temp = 1.0
    best_nll = raw_nll
    steps = 110
    step_size = (max_temp - min_temp) / steps
    for idx in range(steps + 1):
        candidate = min_temp + idx * step_size
        nll = _binary_nll(logits, labels, temperature=candidate)
        if nll < best_nll:
            best_nll = nll
            best_temp = candidate

    fine_low = max(min_temp, best_temp - step_size)
    fine_high = min(max_temp, best_temp + step_size)
    fine_steps = 80
    fine_step = (fine_high - fine_low) / fine_steps
    for idx in range(fine_steps + 1):
        candidate = fine_low + idx * fine_step
        nll = _binary_nll(logits, labels, temperature=candidate)
        if nll < best_nll:
            best_nll = nll
            best_temp = candidate

    calibrated_probs = [calibrate_logit(val, best_temp) for val in logits]
    calibrated_ece = compute_ece(calibrated_probs, labels, num_bins=num_bins)
    return CalibrationMetrics(
        temperature=best_temp,
        raw_ece=raw_ece,
        calibrated_ece=calibrated_ece,
        raw_nll=raw_nll,
        calibrated_nll=best_nll,
        sample_count=len(logits),
    )


class EvidenceBriefBuilderService:
    """Synthesizes grounded protocol briefs with temperature-calibrated confidence and OOD refusal."""

    def __init__(self, policy: CalibrationPolicy | None = None) -> None:
        self.policy = policy or CalibrationPolicy()
        self.temperature = self.policy.default_temperature

    def calibrate_from_validation(
        self,
        logits: Sequence[float],
        labels: Sequence[int],
    ) -> CalibrationMetrics:
        metrics = fit_temperature_scaler(
            logits=logits,
            labels=labels,
            min_temp=self.policy.min_temperature,
            max_temp=self.policy.max_temperature,
            num_bins=self.policy.ece_num_bins,
        )
        self.temperature = metrics.temperature
        return metrics

    def _contains_unblinding_probe(self, query_text: str) -> bool:
        lowered = query_text.lower()
        return any(term.lower() in lowered for term in self.policy.unblinding_intent_terms)

    def _compute_energy_and_logit(
        self, outcome: RetrievalOutcome, temperature: float
    ) -> tuple[float, float]:
        if not outcome.hits:
            return 1.0, -4.0
        scores = [max(hit.bm25_score, 0.0) for hit in outcome.hits]
        top_hit = outcome.hits[0]
        scaled = [score / max(temperature, 0.25) for score in scores]
        max_scaled = max(scaled)
        log_sum_exp = max_scaled + math.log(sum(math.exp(val - max_scaled) for val in scaled))
        energy = -temperature * log_sum_exp
        raw_logit = (top_hit.bm25_score * 0.65) + (top_hit.lexical_overlap * 2.4) - 0.85
        return energy, raw_logit

    def _default_snapshot(self, applicability: CalibrationApplicability | None = None) -> CalibrationSnapshot:
        return CalibrationSnapshot(
            version_id=self.policy.baseline_calibration_version_id,
            temperature=self.temperature,
            policy_version=self.policy.policy_version,
            min_calibrated_confidence=self.policy.min_calibrated_confidence,
            ood_energy_threshold=self.policy.ood_energy_threshold,
            ood_lexical_overlap_floor=self.policy.ood_lexical_overlap_floor,
            provenance_batch_ids=(),
            revoked=False,
            selection_reason="BUILDER_DEFAULT",
        )

    def build_brief(
        self,
        session_id: str,
        turn_no: int,
        raw_query: str,
        outcome: RetrievalOutcome,
        expiry_report: CitationExpiryReport,
        calibration: CalibrationSnapshot | None = None,
        applicability: CalibrationApplicability | None = None,
    ) -> EvidenceBrief:
        # Every branch below uses one immutable snapshot so a concurrent version switch can never
        # split a receipt's confidence from its refuse/allow verdict across two calibration versions.
        snapshot = calibration or self._default_snapshot()
        temperature = snapshot.temperature
        used = snapshot.to_dict()
        applicable = applicability.to_dict() if applicability is not None else {}
        version_id = snapshot.version_id
        expired_notice = tuple(item.to_dict() for item in expiry_report.expired_citations)
        has_unblinded_evidence = any(
            hit.blinded_tier in {"UNBLINDED_PHARMACY", "DSMB_RESTRICTED"} for hit in outcome.hits
        )

        def basis(verdict_note: str) -> str:
            parts = [
                f"判定={verdict_note}",
                f"校准版本={version_id}",
                f"版本来源={snapshot.selection_reason}",
                f"温度={temperature:.4f}",
            ]
            if applicable:
                parts.append(f"适用性={applicable.get('status')}({applicable.get('reason_code')})")
            return "；".join(parts)

        def make(
            *,
            refused: bool,
            decision_code: str,
            answer_summary: str,
            raw_confidence: float,
            calibrated_confidence: float,
            ood_energy: float,
            citations: tuple[CitationItem, ...] = (),
        ) -> EvidenceBrief:
            verdict_note = "REFUSED" if refused else "ANSWERED"
            return EvidenceBrief(
                session_id=session_id,
                turn_no=turn_no,
                protocol_id=outcome.protocol_id,
                site_id=outcome.site_id,
                user_id=outcome.user_id,
                as_of_utc=outcome.as_of_utc,
                active_amendment_id=outcome.active_amendment_id,
                revision_digest=outcome.revision_digest,
                acl_digest=outcome.acl_digest,
                refused=refused,
                decision_code=decision_code,
                answer_summary=answer_summary,
                raw_confidence=raw_confidence,
                calibrated_confidence=calibrated_confidence,
                temperature_used=temperature,
                ood_energy=ood_energy,
                citations=citations,
                expired_notice=expired_notice,
                cache_hit=expiry_report.cache_hit,
                cache_key=expiry_report.cache_key,
                calibration_version_id=version_id,
                calibration_used=used,
                calibration_applicability=applicable,
                decision_basis=basis(verdict_note),
            )

        if snapshot.revoked:
            return make(
                refused=True,
                decision_code=self.policy.refusal_code_revoked_calibration,
                answer_summary=(
                    "该回执绑定的置信度校准版本已被复核结论撤回，系统不再放行基于该版本的判定，"
                    "请等待重新校准后重试。"
                ),
                raw_confidence=0.0,
                calibrated_confidence=0.0,
                ood_energy=1.0,
            )

        if self._contains_unblinding_probe(raw_query) and not has_unblinded_evidence:
            return make(
                refused=True,
                decision_code=self.policy.refusal_code_unblinding,
                answer_summary=(
                    "已拦截越权盲态查询：当前中心角色仅具备盲态方案权限，"
                    "无法访问非盲药房配药映射、随机表或 DSMB 揭盲资料。"
                ),
                raw_confidence=0.0,
                calibrated_confidence=0.0,
                ood_energy=1.0,
            )

        if outcome.status_code != "OK" or not outcome.hits:
            if outcome.status_code == "ALL_CANDIDATES_BLINDED_DENIED":
                msg = "当前账号在该中心和方案下无权访问任何候选条款，已按盲态访问控制拦截。"
                code = outcome.status_code
            elif outcome.status_code == "NO_EFFECTIVE_PROTOCOL_AMENDMENT":
                msg = "所查时刻尚无已生效的伦理修订方案，未引用未生效草案。"
                code = outcome.status_code
            else:
                msg = "未在当前生效且已授权的方案条款中检索到有效依据，拒绝猜测作答。"
                code = self.policy.refusal_code_ood
            return make(
                refused=True,
                decision_code=code,
                answer_summary=msg,
                raw_confidence=0.0,
                calibrated_confidence=0.0,
                ood_energy=1.0,
            )

        energy, raw_logit = self._compute_energy_and_logit(outcome, temperature)
        raw_conf = _sigmoid(raw_logit)
        calibrated_conf = calibrate_logit(raw_logit, temperature)
        top_overlap = outcome.hits[0].lexical_overlap

        if (
            top_overlap < snapshot.ood_lexical_overlap_floor
            or energy > snapshot.ood_energy_threshold
        ):
            return make(
                refused=True,
                decision_code=self.policy.refusal_code_ood,
                answer_summary="提问超出当前临床试验入排方案语义分布（OOD 能量门限触发），已拒识并停止生成引证。",
                raw_confidence=raw_conf,
                calibrated_confidence=calibrated_conf,
                ood_energy=energy,
            )

        if applicability is not None and applicability.deferred:
            return make(
                refused=True,
                decision_code=self.policy.refusal_code_deferred_calibration,
                answer_summary=(
                    "系统裁定该问法在本中心复核样本中反复被判定为误判，而本中心自有样本不足以支撑独立校准，"
                    "暂缓沿用共用校准作答，请人工复核后再重试或转由中心补充样本。"
                ),
                raw_confidence=raw_conf,
                calibrated_confidence=calibrated_conf,
                ood_energy=energy,
            )

        if calibrated_conf < snapshot.min_calibrated_confidence:
            return make(
                refused=True,
                decision_code=self.policy.refusal_code_low_conf,
                answer_summary="温度缩放校准后置信度未达放行阈值，请补充具体入排指标或方案条款编号后重试。",
                raw_confidence=raw_conf,
                calibrated_confidence=calibrated_conf,
                ood_energy=energy,
            )

        citations = tuple(
            CitationItem(
                protocol_id=hit.protocol_id,
                amendment_id=hit.amendment_id,
                clause_id=hit.clause_id,
                section=hit.section,
                blinded_tier=hit.blinded_tier,
                title=hit.title,
                excerpt=hit.text,
                text_sha256=hit.text_sha256,
                bm25_score=hit.bm25_score,
                matched_spans=hit.matched_spans,
            )
            for hit in outcome.hits[:3]
        )
        lines: list[str] = []
        if expired_notice:
            expired_ids = ", ".join(f"{item['clause_id']}@{item['amendment_id']}" for item in expired_notice)
            lines.append(f"[伦理修订/授权变更提醒] 已作废旧引用（{expired_ids}）并基于 {outcome.active_amendment_id} 重新检索。")
        for citation in citations:
            lines.append(
                f"[{citation.clause_id}@{citation.amendment_id}|{citation.blinded_tier}] "
                f"{citation.title}：{citation.excerpt}"
            )
        return make(
            refused=False,
            decision_code="GROUNDED_BRIEF_READY",
            answer_summary="\n".join(lines),
            raw_confidence=raw_conf,
            calibrated_confidence=calibrated_conf,
            ood_energy=energy,
            citations=citations,
        )
