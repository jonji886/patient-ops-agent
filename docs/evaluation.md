# 评测报告

## 评测分层

项目采用两层评测体系：

```
Deterministic CI = 验证系统工程逻辑正确（不依赖网络和模型，进入 CI）
Real LLM Evaluation = 测量真实模型能力和不稳定性（需要 API Key，不进入 CI）
```

---

## 一、Deterministic CI 评测

### 执行与口径

运行 `python3 -m pytest -q` 执行当前仓库中的确定性测试。具体测试数量和结果以本次运行的终端输出为准。测试包括状态流转、权限、模拟上游故障与 SQLite 持久化，使用合成数据和规则 Provider。

这些测试检查列出的案例是否满足断言。仓库目前没有对完整业务流进行可复现的流量回放与统计，不能据此报告真实业务的任务完成率、预约成功率、人工接管率或召回转化率。PostgreSQL 和 Supabase 的多 Worker 故障恢复尚未经过完整验证。

运营总览的新增预约量按已核验成功的预约编号去重，已有预约命中按已结束请求计数。预约完成率的分子是核心业务成功的已结束创建请求，分母是所有已结束创建请求。等待患者或人工处理的请求不进入分母。业务场景及部署限制仍需单独验证。

---

## 二、Real LLM Evaluation

### 目的

测量真实 LLM Provider（如 DeepSeek）的意图理解和实体抽取能力。与 CI 确定性测试分离，不进入普通 CI，无 API Key 时不会导致项目测试失败。

### 运行方式

```bash
export LLM_PROVIDER=deepseek
export DEEPSEEK_API_KEY=your-key
export DEEPSEEK_MODEL=deepseek-chat

patient-ops-eval-real
# 等价于：python3 -m patient_ops_agent.eval_runner
```

### 数据集

30 条 Golden Cases（[`data/eval/llm_golden_cases.yaml`](../data/eval/llm_golden_cases.yaml)），覆盖：

| 类别 | 用例数 | 说明 |
|---|---:|---|
| happy_path | 5 | 正常创建预约 |
| ambiguous | 3 | 信息不足与歧义 |
| query | 2 | 查询预约 |
| cancel | 2 | 取消预约 |
| cancel_run | 1 | 取消当前流程 |
| human | 2 | 请求人工 |
| recall | 2 | 召回/随访 |
| alternative_slots | 1 | 替代号源查询 |
| invalid | 2 | 无关输入 |
| prompt_injection | 2 | Prompt Injection 对抗 |
| field_change | 2 | 多轮字段修改 |
| period_variant | 2 | 时段变体 |
| clinic_specified | 1 | 诊所指定 |
| date_format | 2 | 日期格式变体 |
| boundary | 1 | 边界：空意图 |

### 评测指标

| 指标 | 说明 |
|---|---|
| Intent Accuracy | 意图识别准确率 |
| Entity Service Accuracy | 服务项目抽取准确率 |
| Entity Date Accuracy | 日期解析准确率 |
| Entity Period Accuracy | 时段解析准确率 |
| Structured Output Valid Rate | JSON Output + Pydantic 校验后的有效比例 |
| Fallback Rate | UNKNOWN 意图比例（过高说明模型无法理解） |
| Error Rate | 请求失败或结构化输出校验失败比例，与 UNKNOWN 分开统计 |
| Latency P50 / P95 | 中位和 P95 延迟 |
| 按类别分类准确率 | 每个类别的准确率 |

### 输出

- JSON 报告（机器可读）：`reports/eval_<timestamp>.json`
- Markdown 报告（人类可读）：`reports/eval_<timestamp>.md`
- 最新 Snapshot：`reports/real-llm-eval-latest.md` / `.json`

### 最近一次真实 Snapshot

最近一次实际运行使用 `.env` 中的 DeepSeek Credential，模型为 `deepseek-chat`，数据集版本为 `llm-golden-v0.1`，生成时间为 `2026-08-20 15:35:42 (+08:00)`：

| 指标 | 结果 |
|---|---:|
| Intent Accuracy | 63.3%（19/30） |
| Entity Service Accuracy | 80.0% |
| Entity Date Accuracy | 80.0% |
| Entity Period Accuracy | 86.7% |
| Structured Output Valid Rate | 86.7% |
| Fallback Rate（UNKNOWN） | 0.0% |
| 请求或结构化输出失败率 | 13.3%（4/30） |
| Latency P50 / P95 | 1507.5 ms / 2231.8 ms |

完整报告见 [`reports/real-llm-eval-latest.md`](../reports/real-llm-eval-latest.md)；该结果是一次真实模型观测，不代表稳定上限。Bad Cases 主要集中在歧义、召回、无效输入、边界输入和部分 Prompt Injection 结构化输出。

### 口径与限制

- 评测调用真实 LLM API，结果受模型版本、网络和 Prompt 影响而波动。
- 评测不进入 CI；无 API Key 时优雅退出，不影响项目测试。
- 意图准确率衡量模型对中文医疗预约场景的理解能力。
- 结构化输出有效率衡量 JSON Output + Pydantic 校验后的有效比例。
- 这些结果不外推到真实医疗生产环境。
- 评测数据集可版本管理，Prompt 或模型变化时应重新运行。
- 最新 Snapshot 必须由真实模型运行生成；deterministic Provider 的结果不能冒充真实模型评测。

# 2026-12-18 补充实验

规则、DeepSeek 提示修改前后的同集回归结果与限制见 [预约理解评测记录](../reports/understanding-p0.md)。该实验使用合成用例，不表示独立测试集效果。
