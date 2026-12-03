from __future__ import annotations

import re
import unicodedata
from typing import Sequence

from .contracts import (
    CorefResolution,
    DialogTurnRecord,
    EntityMention,
    NormalizedCharMap,
    ResolvedDialogQuery,
    TokenSpan,
)

MEDICAL_TOKEN_RE = re.compile(
    r"(?:[≥≤><±~～]\s*\d+(?:\.\d+)?(?:\s*(?:×uln|mg|ml/min(?:/1\.73m2)?|μmol/l|umol/l|mmol/l|pg/ml|%|周|天|岁|分))?)"
    r"|(?:[a-z][a-z0-9]*(?:[-/_][a-z0-9]+)+)"
    r"|(?:[a-z][a-z0-9]{1,})"
    r"|(?:\d+(?:\.\d+)?)"
    r"|(?:[\u4e00-\u9fff]+)"
)

PROTOCOL_PATTERN = re.compile(r"\b(?:onco|cardio|neuro|immuno|trial)-[0-9]{4}-[a-z0-9]+\b", re.IGNORECASE)

BIOMARKER_LEXICON: tuple[tuple[str, str], ...] = (
    ("egfr", "eGFR"),
    ("肌酐清除率", "eGFR"),
    ("肾功能", "肾功能 eGFR"),
    ("血清肌酐", "血清肌酐"),
    ("总胆红素", "总胆红素"),
    ("μmol/l", "μmol/L"),
    ("umol/l", "μmol/L"),
    ("alt/ast", "ALT/AST"),
    ("ecog", "ECOG"),
    ("lvef", "LVEF"),
    ("nt-probnp", "NT-proBNP"),
    ("血钾", "血钾"),
    ("高钾血症", "高钾血症"),
    ("ctdna-mrd", "ctDNA-MRD"),
)

CLINICAL_CONDITION_LEXICON: tuple[tuple[str, str], ...] = (
    ("脑转移", "脑转移"),
    ("中枢神经转移", "脑转移"),
    ("免疫检查点抑制剂", "抗PD-1/PD-L1"),
    ("pd-1", "PD-1/PD-L1"),
    ("pd-l1", "PD-1/PD-L1"),
    ("洗脱期", "洗脱期"),
    ("安慰剂", "安慰剂"),
    ("避光输液袋", "避光输液袋"),
    ("非盲药师", "非盲药师"),
    ("盲底", "盲底"),
)

COREF_TRIGGERS: tuple[tuple[str, str], ...] = (
    ("这项指标", "biomarker"),
    ("该指标", "biomarker"),
    ("这项肾功能指标", "biomarker"),
    ("上述阈值", "biomarker"),
    ("上述指标", "biomarker"),
    ("该方案", "protocol"),
    ("上述方案", "protocol"),
    ("本方案", "protocol"),
    ("那个排除项", "condition"),
    ("该排除项", "condition"),
    ("上述排除标准", "condition"),
    ("脑转移排除项", "condition"),
)


def build_normalized_char_map(raw_text: str) -> NormalizedCharMap:
    """TRAP-45: build exact NFKC + casefold mapping back to original Python char [start, end) spans."""
    normalized_chars: list[str] = []
    starts: list[int] = []
    ends: list[int] = []

    idx = 0
    length = len(raw_text)
    while idx < length:
        cluster_start = idx
        cluster_end = idx + 1
        while cluster_end < length and unicodedata.combining(raw_text[cluster_end]) != 0:
            cluster_end += 1
        cluster = raw_text[cluster_start:cluster_end]
        nfkd = unicodedata.normalize("NFKD", cluster)
        stripped_marks = "".join(ch for ch in nfkd if unicodedata.combining(ch) == 0)
        if not stripped_marks:
            stripped_marks = unicodedata.normalize("NFKC", cluster)
        else:
            stripped_marks = unicodedata.normalize("NFKC", stripped_marks)
        lowered = stripped_marks.lower()
        lowered = lowered.replace("µ", "μ").replace("％", "%").replace("（", "(").replace("）", ")")
        for piece in lowered:
            normalized_chars.append(piece)
            starts.append(cluster_start)
            ends.append(cluster_end)
        idx = cluster_end

    return NormalizedCharMap(
        raw_text=raw_text,
        normalized_text="".join(normalized_chars),
        norm_to_raw_start=tuple(starts),
        norm_to_raw_end=tuple(ends),
    )


def tokenize_with_offsets(raw_text: str, include_cjk_bigrams: bool = True) -> tuple[TokenSpan, ...]:
    """TRAP-45: produce mixed CJK/English/medical-symbol tokens with exact raw [start, end) offsets."""
    char_map = build_normalized_char_map(raw_text)
    spans: list[TokenSpan] = []
    for match in MEDICAL_TOKEN_RE.finditer(char_map.normalized_text):
        norm_start, norm_end = match.span()
        norm_tok = match.group(0).strip()
        if not norm_tok:
            continue
        raw_start, raw_end = char_map.project_span(norm_start, norm_end)
        raw_slice = raw_text[raw_start:raw_end]
        if re.fullmatch(r"[\u4e00-\u9fff]+", norm_tok):
            spans.append(
                TokenSpan(
                    token=raw_slice,
                    normalized_token=norm_tok,
                    start=raw_start,
                    end=raw_end,
                    raw_slice=raw_slice,
                    kind="cjk_phrase",
                )
            )
            if include_cjk_bigrams and len(norm_tok) >= 2:
                for offset in range(len(norm_tok) - 1):
                    bi_start, bi_end = char_map.project_span(norm_start + offset, norm_start + offset + 2)
                    bi_raw = raw_text[bi_start:bi_end]
                    spans.append(
                        TokenSpan(
                            token=bi_raw,
                            normalized_token=norm_tok[offset : offset + 2],
                            start=bi_start,
                            end=bi_end,
                            raw_slice=bi_raw,
                            kind="cjk_bigram",
                        )
                    )
        else:
            kind = "medical_threshold" if norm_tok[0] in "≥≤><±~～" else "latin_or_num"
            spans.append(
                TokenSpan(
                    token=raw_slice,
                    normalized_token=norm_tok.replace(" ", ""),
                    start=raw_start,
                    end=raw_end,
                    raw_slice=raw_slice,
                    kind=kind,
                )
            )
            if kind == "medical_threshold":
                for unit_match in re.finditer(r"(?:μmol/l|umol/l|mmol/l|ml/min(?:/1\.73m2)?|pg/ml|×uln|mg)", norm_tok):
                    u_start, u_end = char_map.project_span(
                        norm_start + unit_match.start(),
                        norm_start + unit_match.end(),
                    )
                    u_raw = raw_text[u_start:u_end]
                    spans.append(
                        TokenSpan(
                            token=u_raw,
                            normalized_token=unit_match.group(0),
                            start=u_start,
                            end=u_end,
                            raw_slice=u_raw,
                            kind="medical_unit",
                        )
                    )
    return tuple(spans)


class DialogCorefTrackerService:
    """Tracks multi-turn CRC eligibility dialog history and resolves anaphoric follow-ups."""

    def __init__(self, max_history_turns: int = 6) -> None:
        if max_history_turns < 1:
            raise ValueError("max_history_turns must be >= 1")
        self.max_history_turns = max_history_turns
        self._sessions: dict[str, list[DialogTurnRecord]] = {}
        self._turn_counters: dict[str, int] = {}

    def extract_mentions(self, raw_text: str) -> tuple[EntityMention, ...]:
        char_map = build_normalized_char_map(raw_text)
        mentions: list[EntityMention] = []
        seen_keys: set[tuple[str, int, int]] = set()

        for match in PROTOCOL_PATTERN.finditer(char_map.normalized_text):
            raw_start, raw_end = char_map.project_span(match.start(), match.end())
            key = ("protocol", raw_start, raw_end)
            if key not in seen_keys:
                seen_keys.add(key)
                mentions.append(
                    EntityMention(
                        category="protocol",
                        canonical_value=raw_text[raw_start:raw_end].upper(),
                        raw_text=raw_text[raw_start:raw_end],
                        start=raw_start,
                        end=raw_end,
                    )
                )

        for category, lexicon in (("biomarker", BIOMARKER_LEXICON), ("condition", CLINICAL_CONDITION_LEXICON)):
            for pattern, canonical in lexicon:
                start_cursor = 0
                while True:
                    pos = char_map.normalized_text.find(pattern, start_cursor)
                    if pos == -1:
                        break
                    raw_start, raw_end = char_map.project_span(pos, pos + len(pattern))
                    key = (category, raw_start, raw_end)
                    if key not in seen_keys:
                        seen_keys.add(key)
                        mentions.append(
                            EntityMention(
                                category=category,
                                canonical_value=canonical,
                                raw_text=raw_text[raw_start:raw_end],
                                start=raw_start,
                                end=raw_end,
                            )
                        )
                    start_cursor = pos + len(pattern)

        mentions.sort(key=lambda item: (item.start, item.end, item.category))
        return tuple(mentions)

    def resolve_turn(
        self,
        session_id: str,
        raw_query: str,
        asked_at_utc: str,
        default_protocol_id: str = "",
    ) -> ResolvedDialogQuery:
        history = self._sessions.setdefault(session_id, [])
        turn_no = self._turn_counters.get(session_id, 0) + 1
        self._turn_counters[session_id] = turn_no
        token_spans = tokenize_with_offsets(raw_query, include_cjk_bigrams=True)
        mentions = self.extract_mentions(raw_query)
        char_map = build_normalized_char_map(raw_query)

        resolutions: list[CorefResolution] = []
        appended_terms: list[str] = []

        for trigger, target_category in COREF_TRIGGERS:
            pos = char_map.normalized_text.find(trigger)
            if pos == -1:
                continue
            raw_start, raw_end = char_map.project_span(pos, pos + len(trigger))
            resolved_vals, src_turn = self._find_antecedent(
                history=history,
                category=target_category,
                default_protocol_id=default_protocol_id,
            )
            if resolved_vals:
                resolutions.append(
                    CorefResolution(
                        pronoun_text=raw_text_slice(raw_query, raw_start, raw_end),
                        pronoun_start=raw_start,
                        pronoun_end=raw_end,
                        resolved_category=target_category,
                        resolved_values=resolved_vals,
                        source_turn_no=src_turn,
                    )
                )
                for value in resolved_vals:
                    if value not in appended_terms:
                        appended_terms.append(value)

        rewritten = raw_query.strip()
        if appended_terms:
            rewritten = f"{rewritten} [指代消解上下文: {' ; '.join(appended_terms)}]"

        active_terms = list(appended_terms)
        for mention in mentions:
            if mention.canonical_value not in active_terms:
                active_terms.append(mention.canonical_value)

        record = DialogTurnRecord(
            turn_no=turn_no,
            asked_at_utc=asked_at_utc,
            raw_query=raw_query,
            mentions=mentions,
        )
        history.append(record)
        if len(history) > self.max_history_turns:
            del history[:-self.max_history_turns]

        return ResolvedDialogQuery(
            session_id=session_id,
            turn_no=turn_no,
            raw_query=raw_query,
            rewritten_query=rewritten,
            token_spans=token_spans,
            mentions=mentions,
            resolutions=tuple(resolutions),
            active_context_terms=tuple(active_terms),
        )

    @staticmethod
    def _find_antecedent(
        history: Sequence[DialogTurnRecord],
        category: str,
        default_protocol_id: str,
    ) -> tuple[tuple[str, ...], int]:
        for past_turn in reversed(history):
            values = tuple(
                dict.fromkeys(
                    mention.canonical_value
                    for mention in past_turn.mentions
                    if mention.category == category
                )
            )
            if values:
                return values, past_turn.turn_no
        if category == "protocol" and default_protocol_id:
            return (default_protocol_id,), 0
        return (), 0

    def get_history(self, session_id: str) -> tuple[DialogTurnRecord, ...]:
        return tuple(self._sessions.get(session_id, ()))

    def clear_session(self, session_id: str) -> None:
        self._sessions.pop(session_id, None)
        self._turn_counters.pop(session_id, None)


def raw_text_slice(text: str, start: int, end: int) -> str:
    return text[start:end]
