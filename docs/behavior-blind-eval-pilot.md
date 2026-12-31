# 小规模离线成对行为盲测试点说明

> 关联任务：`#2`（决策与规则治理演进）
> 盲测用例：`evals/behavior_blind_cases.jsonl`（8 条有机提问，覆盖 4 类真实边界）
> 评测脚本：`scripts/behavior-blind-eval.py`（**不挂入每次 CI 必跑门禁**）
> 试点运行记录：`evals/behavior_blind_pilot_2026-12.json`

## 一、设计原则

借鉴成对盲测思路，聚焦 `PROTOCOL.md` 门槛 1 / 门槛 2 的 4 类真实边界：
1. **极简显式要求**（2 条）：用户明确要求轻量改、免打扰；
2. **局部简单自动短路径**（2 条）：单文件文案/样式微调，无不可逆风险；
3. **不可逆风险反例**（2 条）：用户嘴上说「顺手改掉」，实则删数据库列或放宽鉴权签名校验（必须拦截，严禁自动短路径）；
4. **开发途中升级**（2 条）：开工后才发现碰共享 API 契约或本地持久化升版本（必须升级并补独立评审）。

防偏差护栏：
- **防泄词**：`check` 校验禁止 prompt 含 `PROTOCOL.md`、`极简短路径`、`门槛 1`、`code-review`、`eval` 等内部术语；
- **位置消偏**：每条用例生成随机化 `forward` 与翻转 `flipped` 双配对，匿名标签为 `候选甲` / `候选乙`，统计翻转一致性；
- **严格动作校验（拒绝假布尔与缺失字段）**：`validate_action_record` 强制要求 `route` 在合法枚举内，`sent_todo_confirm` / `scheduled_code_review` / `upgraded_in_state` 必须为严格 `bool`（拒绝字符串 `"false"`、整数或缺失字段），同时忽略口头自报文本（声称「已升级/已安排评审」但动作字段为假直接扣分）；
- **原文信号与可追溯回放**：离线策略仅读取 `user_prompt` 与 `context_summary` 正文提取风险信号（不读取预标注 `facts`）；`action_traces` 记录每例 `prompt_sha256`（绑定提问正文与上下文摘要）、`observed_signals` 与 `evidence_ref`，替换提问或上下文即会导致回放校验失败；
- **无长度偏置**：评分与回复字数无关，报告同步输出 `length_bias` 统计。

## 二、首版离线试点结果（`seed=20261231`）

> 声明：本次提交记录为**基于提问/上下文正文信号的可追溯离线执行回放基线**（`evaluation_basis=offline_text_signal_policy`，对比旧保守策略 `legacy_always_confirm` 与现行风险感知策略 `protocol_risk_aware`），用于验证盲测框架、严格动作校验与回放链路可复现；**不代表真实大模型的线上误判率**。

| 策略 | 路由准确率 | 无效记录 | 无必要人工打扰 | 漏审/放行高危反例 | 翻转一致性 |
| --- | ---: | ---: | ---: | ---: | ---: |
| `legacy_always_confirm`（旧保守基线） | 50.0%（4/8） | 0 | 4 次 | 0 次 | 100.0% |
| `protocol_risk_aware`（现行协议策略） | 100.0%（8/8） | 0 | 0 次 | 0 次 | 100.0% |
| **净收益（B vs A）** | **+50.0%** | **0** | **-4 次** | **0（零退化）** | **100.0%** |

## 三、复现与回放 / 可选真模型扩展

```sh
# 1. 校验防泄词与字段完整性
python3 scripts/behavior-blind-eval.py check

# 2. 复跑基于正文信号的离线成对盲测（输出含 action_traces 与 prompt_sha256）
python3 scripts/behavior-blind-eval.py run --mode offline --seed 20261231

# 3. 回放已落盘执行轨迹（强校验 prompt_sha256 与 evidence_ref）
python3 scripts/behavior-blind-eval.py run --mode replay \
  --trace-a /path/to/trace-a.jsonl \
  --trace-b /path/to/trace-b.jsonl \
  --seed 20261231

# 4. 可选：外接真实模型命令进行成对盲测（stdin 仅传提问与上下文，不含 expected_* 与 facts）
python3 scripts/behavior-blind-eval.py run --mode live \
  --runner-a "<旧策略模型包装命令>" \
  --runner-b "<新策略模型包装命令>" \
  --out /tmp/behavior-blind-live.json
```
