# V0.2 結構化輸出

V0.2 的角色使用 Provider Transport → 受保護的 Raw Capture → Provider-specific Decoder → Normalization → Schema／語意驗證 → Acceptance Gate。V0.1 Adapter 的介面與輸出保持相容。

- Codex 要求原生 `--output-schema`，選取已完成的 agent message 並核對 turn completion。
- Copilot 要求 JSONL 傳輸及明確的模型輸出契約，使用 start/end 相符的 turn。只採用單一 final message。若傳輸含 message delta，以相同 message ID 組合，並要求 final event 確認。沒有 final event 的 fragment 不可當成完整回覆。
- 解析接受 UTF-8 BOM、空白、CRLF、單一完整 JSON fence。多個物件、重複鍵、衝突的事件、無 final message、缺欄位、無效 enum、尾端自然語言、未完成或截斷均停止，保持 Gate 照原條件判定。
- Copilot 的 `copilot-json-fence/1` 只在完整 final message 與持久化原始回覆重新核對一致後啟用。唯一完整 JSON 圍欄可以有明確中性的固定格式前後綴。具有審查語意、無法排除矛盾或額外物件的前後綴回覆 `AMBIGUOUS_RESPONSE`，不得用外部文字改寫 Verdict、Severity 或 Findings。Codex 仍使用嚴格解析和原生 Schema。
- Prompt、Schema 與 Decoder 均有版本。Prompt 保留需求、Candidate Diff、測試、政策與審查責任，要求把所有說明放在 schema 欄位。Reviewer 範例表示資料形狀，獨立 Reviewer 自行決定 verdict。
- 失敗有 `TRANSPORT_ERROR`、`OUTPUT_TRUNCATED`、`INCOMPLETE_STREAM`、`FINAL_MESSAGE_MISSING`、`INVALID_JSON`、`AMBIGUOUS_RESPONSE`、`SCHEMA_VALIDATION_FAILED`、`SEMANTIC_VALIDATION_FAILED`、`EVIDENCE_INCOMPLETE`。維持既有上層 Status，細項留在稽核事件。

[Provider 能力矩陣](provider-capabilities.md) · [Evidence Schema](evidence-schema.md)
