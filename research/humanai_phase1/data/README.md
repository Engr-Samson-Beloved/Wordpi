# Private evaluation data

Store only consented or appropriately licensed material here. Each JSONL row must follow `../sample.schema.json`. Keep source documents out of Git. Do not use evaluation samples for fine-tuning.

For a rewrite-feedback record, keep the original `input`, generated `model_output`, approval state, user-selected feedback categories, and the final `target_rewrite` or `reviewer_correction`. A user approval is useful supervision only when the exact accepted text and prompt/model version are saved. Rejected or pending rows are error-analysis data and must not become positive training targets. Start with a curated, versioned retrieval/example set. Consider fine-tuning only after reviewing rights, sample quality, category balance, and held-out evaluation results.
