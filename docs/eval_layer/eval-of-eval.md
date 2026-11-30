# 评测评测（Eval-of-Eval）规范与门禁

在每次评测器（`evaluator_version`）提示词、工具或裁判模型迭代时，按版本粒度量化归因质量与稳定性，防止上线退化。

## 1. 四项核心量化指标

| 指标 | 计算口径 | 说明 |
|---|---|---|
| **P0–P4 评级一致率** | `exact_match_rate`、`within_1_rate`、二次加权 **Cohen's Kappa**、6×6 混淆矩阵 | 序数等级 `GOLD(0)<P4(1)<P3(2)<P2(3)<P1(4)<P0(5)`，另算偏严率 `over_severe_rate` 与偏松率 `under_severe_rate` |
| **证据闭环程度** | `coverage_rate`（有证据问题占比）、`located_rate`（可定位坐标占比）、可选 `logic_score` | 纯存在/定位按 `0.5*cov + 0.5*loc`；带抽检逻辑分按 `0.4*cov + 0.4*loc + 0.2*logic`；`GOLD` 无问题不计入分母 |
| **问题准确率** | 1-to-1 贪心对齐（`cluster_code` > L3/L2 前缀 > `component_family`+关键词），产出 **P / R / F1** | 单列 **`badcase_miss_rate`**（badcase 误放行成 GOLD）与 **`golden_fpr`**（goldencase 误报率） |
| **重复一致率** | 同题独立运行 `K` 次（`repeat_k >= 2`） | **众数一致率**、**序数 Krippendorff's α**、问题集合平均两两 **Jaccard**、**`GOLD` ↔ 非 `GOLD` 翻转率** |

## 2. 回归测试集治理（`badcase` / `goldencase`）

- 数据落库 `eval_regression_sets` 与 `eval_regression_cases`（可选挂 `source_input_id` 或独立 Zstd payload）。
- **用例类型**：`badcase`（已核实典型缺陷与定级）、`goldencase`（已核实无缺陷防误报集）、`edge_case`（边界与易争议样本）。
- **人工金标**：需标注 `expected_max_severity`、`expected_problems[]`（建议至少含 `component_family`/`cluster_code`/`severity`/`match_keyword`）、`reviewer` 与 `review_status=verified`。
- **发版门禁配置**：存放在 `eval_regression_sets.gate_config`（JSONB），支持任意组合规则：
  `min_sev_exact_match`、`min_sev_within_1`、`min_sev_kappa`、`min_evidence_closure`、`min_problem_precision`、`min_problem_recall`、`min_problem_f1`、`max_golden_fpr`、`max_badcase_miss_rate`、`min_repeat_sev_agreement`、`min_repeat_jaccard`、`max_repeat_gold_flip_rate`。

## 3. 版本迭代流程（`/api/v1/data-core/eval-eval/*`）

1. **登记版本**：`POST /eval-eval/versions`（Admin）记录 `evaluator_version`、`git_commit`、`judge_model`、`prompt_hash`。
2. **维护题集**：`POST /eval-eval/sets` 建集，`POST /eval-eval/sets/<set_key>/cases` 录入或更新 `badcase`/`goldencase`。
3. **拉题与跑批**：`GET /eval-eval/sets/<set_key>/cases?include_payload=true` 取题，调用 `POST /eval-eval/runs`（`run_kind=regression|repeatability|audit`，`repeat_k`）建批。
4. **回传与定级**：`POST /eval-eval/runs/<run_id>/trials`（`finalize=true`）回传各试次 `attribution_record`/`actual_problems`，服务端自动算齐 4 项指标、触发门禁并写回 `evaluator_versions.last_gate_passed`。
5. **跨版本对比**：`GET /eval-eval/compare?versions=r533,r534&set_key=...` 查看各项指标增减幅，决定是否切流上线。
