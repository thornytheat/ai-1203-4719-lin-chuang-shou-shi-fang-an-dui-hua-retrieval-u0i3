from __future__ import annotations

import math
from collections import Counter
from typing import Sequence

from clinical_trial_rag.blinded_role_guard import BlindedRoleGuardService
from clinical_trial_rag.dialog_coref_tracker import ResolvedDialogQuery, tokenize_with_offsets
from clinical_trial_rag.protocol_amend_vault import ProtocolAmendVaultService, ProtocolClause

from .contracts import (
    ClauseEvidenceHit,
    EvaluatedQuerySample,
    RetrievalBatchMetrics,
    RetrievalOutcome,
    RetrievalPolicy,
)


def _safe_divide(numerator: float, denominator: float, default: float = 0.0) -> float:
    if denominator <= 0.0:
        return default
    return numerator / denominator


def _compute_pr_auc(scored_labels: Sequence[tuple[float, int]]) -> float:
    total_positives = sum(1 for _, label in scored_labels if label == 1)
    if total_positives == 0 or not scored_labels:
        return 0.0
    ordered = sorted(scored_labels, key=lambda item: item[0], reverse=True)
    tp = 0
    fp = 0
    prev_recall = 0.0
    area = 0.0
    for _, label in ordered:
        if label == 1:
            tp += 1
        else:
            fp += 1
        precision = tp / (tp + fp)
        recall = tp / total_positives
        area += (recall - prev_recall) * precision
        prev_recall = recall
    return area


def evaluate_retrieval_metrics(
    samples: Sequence[EvaluatedQuerySample],
    top_k: int = 5,
) -> RetrievalBatchMetrics:
    """TRAP-43: zero-division-safe NDCG/MRR/PR-AUC/Macro-Micro F1 under empty positives or zero hits."""
    if not samples:
        return RetrievalBatchMetrics(
            status_code="NO_EVALUATION_SAMPLES",
            evaluated_queries=0,
            valid_positive_queries=0,
            empty_positive_queries=0,
            zero_hit_queries=0,
            mean_ndcg_at_k=0.0,
            mean_mrr=0.0,
            macro_f1=0.0,
            micro_f1=0.0,
            pr_auc=0.0,
        )

    ndcg_scores: list[float] = []
    mrr_scores: list[float] = []
    f1_scores: list[float] = []
    scored_pairs: list[tuple[float, int]] = []

    empty_positives = 0
    zero_hits = 0
    global_tp = 0
    global_fp = 0
    global_fn = 0

    for sample in samples:
        ranked_top = sample.ranked_clause_ids[:top_k]
        if not ranked_top:
            zero_hits += 1

        for cid, score in zip(sample.ranked_clause_ids, sample.ranked_scores):
            scored_pairs.append((float(score), 1 if cid in sample.relevant_clause_ids else 0))

        tp = len(sample.predicted_positive_ids & sample.relevant_clause_ids)
        fp = len(sample.predicted_positive_ids - sample.relevant_clause_ids)
        fn = len(sample.relevant_clause_ids - sample.predicted_positive_ids)
        global_tp += tp
        global_fp += fp
        global_fn += fn

        if not sample.relevant_clause_ids:
            empty_positives += 1
            if not sample.predicted_positive_ids:
                f1_scores.append(0.0)
            else:
                f1_scores.append(0.0)
            continue

        dcg = 0.0
        first_hit_rank = 0
        for idx, cid in enumerate(ranked_top, start=1):
            if cid in sample.relevant_clause_ids:
                dcg += 1.0 / math.log2(idx + 1.0)
                if first_hit_rank == 0:
                    first_hit_rank = idx
        ideal_hits = min(len(sample.relevant_clause_ids), top_k)
        idcg = sum(1.0 / math.log2(idx + 1.0) for idx in range(1, ideal_hits + 1))
        ndcg_scores.append(_safe_divide(dcg, idcg, default=0.0))
        mrr_scores.append(_safe_divide(1.0, float(first_hit_rank), default=0.0) if first_hit_rank > 0 else 0.0)

        precision = _safe_divide(float(tp), float(tp + fp), default=0.0)
        recall = _safe_divide(float(tp), float(tp + fn), default=0.0)
        f1 = _safe_divide(2.0 * precision * recall, precision + recall, default=0.0)
        f1_scores.append(f1)

    valid_pos_count = len(samples) - empty_positives
    micro_precision = _safe_divide(float(global_tp), float(global_tp + global_fp), default=0.0)
    micro_recall = _safe_divide(float(global_tp), float(global_tp + global_fn), default=0.0)
    micro_f1 = _safe_divide(2.0 * micro_precision * micro_recall, micro_precision + micro_recall, default=0.0)

    if valid_pos_count == 0:
        status = "ALL_NEGATIVE_OR_EMPTY_POSITIVE_BUCKET"
    elif zero_hits == len(samples):
        status = "ALL_QUERIES_ZERO_HIT"
    elif empty_positives > 0:
        status = "OK_WITH_EMPTY_POSITIVE_EXCLUSIONS"
    else:
        status = "OK"

    return RetrievalBatchMetrics(
        status_code=status,
        evaluated_queries=len(samples),
        valid_positive_queries=valid_pos_count,
        empty_positive_queries=empty_positives,
        zero_hit_queries=zero_hits,
        mean_ndcg_at_k=_safe_divide(sum(ndcg_scores), float(len(ndcg_scores)), default=0.0),
        mean_mrr=_safe_divide(sum(mrr_scores), float(len(mrr_scores)), default=0.0),
        macro_f1=_safe_divide(sum(f1_scores), float(len(f1_scores)), default=0.0),
        micro_f1=micro_f1,
        pr_auc=_compute_pr_auc(scored_pairs),
    )


class EligibilityRetrieverService:
    """Pre-retrieval blinded ACL filtering + time-cut BM25 retrieval without future IDF leakage."""

    def __init__(
        self,
        role_guard: BlindedRoleGuardService,
        amend_vault: ProtocolAmendVaultService,
        policy: RetrievalPolicy | None = None,
    ) -> None:
        self.role_guard = role_guard
        self.amend_vault = amend_vault
        self.policy = policy or RetrievalPolicy()

    def _tokenize_weighted(self, text: str) -> tuple[Counter[str], list[tuple[str, int, int, str]]]:
        spans = tokenize_with_offsets(text, include_cjk_bigrams=True)
        weights: Counter[str] = Counter()
        raw_spans: list[tuple[str, int, int, str]] = []
        for span in spans:
            if span.kind == "cjk_bigram":
                weight = self.policy.cjk_bigram_weight
            elif span.kind == "medical_threshold":
                weight = self.policy.exact_symbol_boost
            else:
                weight = 1.0
            weights[span.normalized_token] += weight
            raw_spans.append((span.normalized_token, span.start, span.end, span.raw_slice))
        return weights, raw_spans

    def _compute_idf_table(self, doc_term_maps: Sequence[Counter[str]]) -> dict[str, float]:
        """TRAP-42: fit IDF strictly over currently authorized and time-cut clauses only."""
        doc_count = len(doc_term_maps)
        if doc_count == 0:
            return {}
        df_counter: Counter[str] = Counter()
        for term_map in doc_term_maps:
            for term in term_map:
                df_counter[term] += 1
        return {
            term: math.log(1.0 + (doc_count - df + 0.5) / (df + 0.5))
            for term, df in df_counter.items()
        }

    def retrieve(
        self,
        protocol_id: str,
        site_id: str,
        user_id: str,
        as_of_timestamp: str,
        resolved_query: ResolvedDialogQuery,
    ) -> RetrievalOutcome:
        snapshot = self.amend_vault.get_effective_snapshot(protocol_id, as_of_timestamp)
        acl_digest = self.role_guard.compute_acl_digest(
            protocol_id=protocol_id,
            site_id=site_id,
            user_id=user_id,
        )
        if snapshot.active_amendment is None or not snapshot.clauses:
            return RetrievalOutcome(
                protocol_id=protocol_id,
                site_id=site_id,
                user_id=user_id,
                as_of_utc=snapshot.as_of_utc,
                active_amendment_id=None,
                revision_digest=snapshot.revision_digest,
                acl_digest=acl_digest,
                status_code="NO_EFFECTIVE_PROTOCOL_AMENDMENT",
                total_candidate_clauses=0,
                authorized_clause_count=0,
                denied_clause_count=0,
                denied_reasons={},
                excluded_future_amendments=snapshot.excluded_future_amendment_ids,
                hits=(),
                idf_snapshot={},
            )

        authorized_clauses: list[ProtocolClause] = []
        denied_reasons: Counter[str] = Counter()
        for clause in snapshot.clauses:
            decision = self.role_guard.evaluate_clause_access(
                protocol_id=protocol_id,
                site_id=site_id,
                user_id=user_id,
                required_tier=clause.blinded_tier,
                clause_site_scope=clause.site_scope,
            )
            if decision.allowed:
                authorized_clauses.append(clause)
            else:
                denied_reasons[decision.reason_code] += 1

        if not authorized_clauses:
            return RetrievalOutcome(
                protocol_id=protocol_id,
                site_id=site_id,
                user_id=user_id,
                as_of_utc=snapshot.as_of_utc,
                active_amendment_id=snapshot.active_amendment.amendment_id,
                revision_digest=snapshot.revision_digest,
                acl_digest=acl_digest,
                status_code=self.policy.all_denied_status,
                total_candidate_clauses=len(snapshot.clauses),
                authorized_clause_count=0,
                denied_clause_count=len(snapshot.clauses),
                denied_reasons=dict(denied_reasons),
                excluded_future_amendments=snapshot.excluded_future_amendment_ids,
                hits=(),
                idf_snapshot={},
            )

        query_text = resolved_query.rewritten_query
        query_weights, _ = self._tokenize_weighted(query_text)
        if not query_weights:
            return RetrievalOutcome(
                protocol_id=protocol_id,
                site_id=site_id,
                user_id=user_id,
                as_of_utc=snapshot.as_of_utc,
                active_amendment_id=snapshot.active_amendment.amendment_id,
                revision_digest=snapshot.revision_digest,
                acl_digest=acl_digest,
                status_code=self.policy.empty_query_status,
                total_candidate_clauses=len(snapshot.clauses),
                authorized_clause_count=len(authorized_clauses),
                denied_clause_count=len(snapshot.clauses) - len(authorized_clauses),
                denied_reasons=dict(denied_reasons),
                excluded_future_amendments=snapshot.excluded_future_amendment_ids,
                hits=(),
                idf_snapshot={},
            )

        doc_weights_list: list[Counter[str]] = []
        doc_text_spans: list[list[tuple[str, int, int, str]]] = []
        doc_lengths: list[float] = []
        for clause in authorized_clauses:
            title_weights, _ = self._tokenize_weighted(clause.title)
            body_weights, raw_spans = self._tokenize_weighted(clause.text)
            combined: Counter[str] = Counter(body_weights)
            for term, weight in title_weights.items():
                combined[term] += weight * 1.25
            doc_weights_list.append(combined)
            doc_text_spans.append(raw_spans)
            doc_lengths.append(sum(combined.values()))

        avgdl = _safe_divide(sum(doc_lengths), float(len(doc_lengths)), default=1.0)
        idf_table = self._compute_idf_table(doc_weights_list)
        k1 = self.policy.bm25_k1
        b_param = self.policy.bm25_b
        query_terms = set(query_weights.keys())

        hits: list[ClauseEvidenceHit] = []
        for clause, doc_weights, raw_spans, doc_len in zip(
            authorized_clauses, doc_weights_list, doc_text_spans, doc_lengths
        ):
            score = 0.0
            matched_terms: list[str] = []
            for q_term, q_weight in query_weights.items():
                tf = doc_weights.get(q_term, 0.0)
                if tf <= 0.0:
                    continue
                idf = idf_table.get(q_term, 0.0)
                denom = tf + k1 * (1.0 - b_param + b_param * _safe_divide(doc_len, avgdl, default=1.0))
                score += q_weight * idf * _safe_divide(tf * (k1 + 1.0), denom, default=0.0)
                matched_terms.append(q_term)

            if score < self.policy.min_score:
                continue

            overlap = _safe_divide(float(len(set(matched_terms))), float(len(query_terms)), default=0.0)
            matched_set = set(matched_terms)
            evidence_spans: list[dict[str, object]] = []
            seen_span_keys: set[tuple[int, int]] = set()
            for norm_tok, start, end, raw_slice in raw_spans:
                if norm_tok in matched_set and (start, end) not in seen_span_keys:
                    seen_span_keys.add((start, end))
                    evidence_spans.append(
                        {"term": norm_tok, "start": start, "end": end, "raw_slice": raw_slice}
                    )
                if len(evidence_spans) >= 8:
                    break

            hits.append(
                ClauseEvidenceHit(
                    protocol_id=clause.protocol_id,
                    amendment_id=clause.amendment_id,
                    clause_id=clause.clause_id,
                    section=clause.section,
                    blinded_tier=clause.blinded_tier,
                    title=clause.title,
                    text=clause.text,
                    text_sha256=clause.text_sha256,
                    bm25_score=score,
                    lexical_overlap=overlap,
                    matched_terms=tuple(sorted(set(matched_terms))),
                    matched_spans=tuple(evidence_spans),
                )
            )

        hits.sort(key=lambda item: (-item.bm25_score, item.clause_id))
        top_hits = tuple(hits[: self.policy.top_k])
        status_code = "OK" if top_hits else self.policy.empty_query_status

        return RetrievalOutcome(
            protocol_id=protocol_id,
            site_id=site_id,
            user_id=user_id,
            as_of_utc=snapshot.as_of_utc,
            active_amendment_id=snapshot.active_amendment.amendment_id,
            revision_digest=snapshot.revision_digest,
            acl_digest=acl_digest,
            status_code=status_code,
            total_candidate_clauses=len(snapshot.clauses),
            authorized_clause_count=len(authorized_clauses),
            denied_clause_count=len(snapshot.clauses) - len(authorized_clauses),
            denied_reasons=dict(denied_reasons),
            excluded_future_amendments=snapshot.excluded_future_amendment_ids,
            hits=top_hits,
            idf_snapshot=idf_table,
        )
