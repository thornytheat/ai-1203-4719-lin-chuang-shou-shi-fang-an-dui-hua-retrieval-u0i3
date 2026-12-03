from __future__ import annotations

import unittest

from clinical_trial_rag.dialog_coref_tracker import (
    DialogCorefTrackerService,
    build_normalized_char_map,
    tokenize_with_offsets,
)


class TestDialogCorefTracker(unittest.TestCase):
    def setUp(self) -> None:
        self.tracker = DialogCorefTrackerService(max_history_turns=4)

    def test_trap45_mixed_cjk_english_medical_symbols_offset_exact_match(self) -> None:
        """TRAP-45: NFKC/casefold tokenization preserves exact raw [start, end) offsets with symbols/emoji."""
        raw_text = "🧬 受试者 eGFR ≥60 mL/min/1.73m²，总胆红素 ≤25.6 μmol/L（café = cafe\u0301）！"
        spans = tokenize_with_offsets(raw_text, include_cjk_bigrams=True)
        self.assertGreater(len(spans), 5)
        for span in spans:
            self.assertEqual(raw_text[span.start : span.end], span.raw_slice)
            self.assertEqual(span.token, span.raw_slice)
        norm_tokens = {span.normalized_token for span in spans}
        self.assertIn("egfr", norm_tokens)
        self.assertIn("μmol/l", norm_tokens)
        self.assertIn("cafe", norm_tokens)

    def test_trap45_fullwidth_and_combining_accent_projection(self) -> None:
        """TRAP-45: fullwidth digits/punctuation and combining accents slice cleanly back to original."""
        raw_text = "ＡＬＴ／ＡＳＴ ≤２．５×ULN，e\u0301GFR＝50％"
        char_map = build_normalized_char_map(raw_text)
        pos = char_map.normalized_text.find("egfr")
        self.assertGreaterEqual(pos, 0)
        raw_slice = char_map.slice_raw(pos, pos + 4)
        self.assertEqual(raw_slice, "e\u0301GFR")

    def test_multiturn_biomarker_and_protocol_coreference_resolution(self) -> None:
        turn1 = self.tracker.resolve_turn(
            session_id="SES-01",
            raw_query="ONCO-2026-III 入组时肾功能 eGFR 与总胆红素要求是什么？",
            asked_at_utc="2026-11-10T06:00:00Z",
            default_protocol_id="ONCO-2026-III",
        )
        self.assertEqual(turn1.turn_no, 1)
        turn2 = self.tracker.resolve_turn(
            session_id="SES-01",
            raw_query="请复核这项指标在最新伦理修订后的阈值，以及上述方案是否放宽？",
            asked_at_utc="2026-11-16T01:30:00Z",
            default_protocol_id="ONCO-2026-III",
        )
        self.assertEqual(turn2.turn_no, 2)
        self.assertGreaterEqual(len(turn2.resolutions), 2)
        self.assertIn("eGFR", turn2.rewritten_query)
        self.assertIn("ONCO-2026-III", turn2.rewritten_query)
        for res in turn2.resolutions:
            self.assertEqual(
                turn2.raw_query[res.pronoun_start : res.pronoun_end],
                res.pronoun_text,
            )

    def test_condition_coref_resolves_brain_metastasis(self) -> None:
        self.tracker.resolve_turn(
            session_id="SES-02",
            raw_query="存在无症状脑转移的患者能否筛选？",
            asked_at_utc="2026-11-10T06:00:00Z",
        )
        turn2 = self.tracker.resolve_turn(
            session_id="SES-02",
            raw_query="那个排除项在 3.0 版本里怎么改的？",
            asked_at_utc="2026-11-16T02:00:00Z",
        )
        self.assertIn("脑转移", turn2.rewritten_query)

    def test_history_window_truncates_to_max_turns(self) -> None:
        for idx in range(6):
            self.tracker.resolve_turn(
                session_id="SES-WINDOW",
                raw_query=f"第 {idx + 1} 轮询问 eGFR 标准",
                asked_at_utc=f"2026-11-1{idx}T00:00:00Z",
            )
        history = self.tracker.get_history("SES-WINDOW")
        self.assertEqual(len(history), 4)
        self.assertEqual(history[-1].turn_no, 6)

    def test_extract_mentions_offsets_align_with_original_text(self) -> None:
        text = "请核查 CARDIO-2026-II 的 NT-proBNP 与高钾血症排除标准。"
        mentions = self.tracker.extract_mentions(text)
        self.assertGreaterEqual(len(mentions), 3)
        for mention in mentions:
            self.assertEqual(text[mention.start : mention.end], mention.raw_text)


if __name__ == "__main__":
    unittest.main()
