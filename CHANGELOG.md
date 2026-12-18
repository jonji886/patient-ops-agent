# Changelog

本项目变更记录。格式参考 [Keep a Changelog](https://keepachangelog.com/)。

## [Unreleased]

### Added

- **Supabase 托管 PostgreSQL 接入**：
  - 新增 `patient_ops_agent/db.py`：统一 URL 规范化（`postgresql://` → `postgresql+psycopg://`）、Supabase 自动 `sslmode=require`、Transaction pooler（6543）自动关闭 prepared statements
  - 新增 `patient-ops-supabase-setup` 命令（`patient_ops_agent/supabase_setup.py`）：幂等创建三个最小权限角色并执行 `infra/postgres/` Migration
  - 新增 `SUPABASE_ADMIN_DATABASE_URL` 配置项与 Supabase 连接串示例
  - 补充单元测试 `tests/unit/test_supabase_config.py`，更新 README 与 `docs/architecture.md`
- **公网运行保护：入口限流 + 真实模型降级兜底**：
  - 新增 `patient_ops_agent/ratelimit.py`：固定窗口限流器，key 空间上限 4096 并淘汰过期窗口，超限抛 `RateLimitExceeded`
  - `client_ip()` 取 `X-Forwarded-For` 最右侧条目（nginx 以 `$proxy_add_x_forwarded_for` 追加的真实 peer），伪造前缀无法绕过限流
  - 登录按来源 IP 限流（默认 10/min），消息按 actor 限流（默认 30/min）；幂等重放由命令结果缓存返回，不消耗模型额度
  - 超限返回 429 + `Retry-After` + 统一错误信封（`retryable: true`、`outcome: NOT_EXECUTED`）
  - 新增 `patient_ops_agent/llm/resilient.py`：`ResilientUnderstandingProvider` 包裹 DeepSeek，在失败、超时、Schema 校验失败或熔断打开时降级到确定性规则 Provider，复用既有 `CircuitBreaker`
  - DeepSeek adapter 记录响应 `usage`；`GET /api/v1/admin/health-metrics` 新增 `llm`（请求数、成功/失败、降级次数、熔断跳过、token 累计、最近耗时与错误）与 `rate_limit`（`tracked_keys`、`rejected_total`）字段，`contracts/agent-api.yaml` 同步
  - 新增 28 条测试（限流器单测、降级 Provider 单测、429 API 集成测试）；测试总数 174 → 202
- **CI 门禁**：新增 `.github/workflows/ci.yml`，三个 job —— backend（Python 3.9/3.11，ruff + pytest）、web（typecheck + 生产构建 + Playwright E2E）、image（根 Dockerfile 与 `web/Dockerfile` 构建）
- **MIT LICENSE**，并在 README 顶部加入 CI 与 License 徽章

### Changed

- `pyproject.toml`：`dev` extra 增加 `ruff`；新增 `[tool.ruff.lint] select = ["E9", "F63", "F7", "F82", "F401", "F541"]`，只门禁缺陷类规则，风格类规则（UP/I/SIM/B/FA）暂不纳入；显式声明规则集以避免 ruff 默认集随版本漂移
- `.env.example`：新增 `LLM_FALLBACK_ENABLED`、`LLM_FAILURE_THRESHOLD`、`LLM_RECOVERY_TIMEOUT_SECONDS`、`RATE_LIMIT_ENABLED`、`RATE_LIMIT_LOGIN_PER_MINUTE`、`RATE_LIMIT_MESSAGE_PER_MINUTE`
- README：修正运行指标段落中「尚无模型成本」的表述（现已有进程内 token 累计，但未折算金额）；新增「公网运行保护」小节

### Fixed

- 清理 11 处未使用导入与空 f-string（F401/F541），使 lint 门禁可为绿
- `LLM_MAX_ATTEMPTS` 此前是未被读取的死配置，现已接入降级 Provider 的重试预算

## [0.2.0] - 2026-08-17

### Added

- **Recall 完整闭环**：基于确定性 `RecallEligibilityRule` 的患者召回资格判定
  - 新增 `domain/recall.py`：`RecallEligibilityRule` + `RecallStatus` + `RecallEligibilityResult`
  - 召回规则由确定性代码强制（距上次洗牙 ≥5 个月 + 触达许可 + 无未来预约），LLM 不参与
  - `AgentRun` 新增 `recall_status` 和 `next_best_action` 字段
  - 预约成功后回写 `recall_status=CONVERTED`，Writeback payload 包含召回状态
  - 患者可拒绝召回（`recall_status=DECLINED`），不继续自动推进
- **Real LLM Evaluation 框架**：独立于 CI 的真实模型评测
  - 30 条 Golden Dataset（`data/eval/llm_golden_cases.yaml`），覆盖 15 个类别
  - 评测脚本 `python3 -m patient_ops_agent.eval_runner`
  - 输出 JSON + Markdown 报告，不进入 CI，无 API Key 优雅退出
  - 指标：Intent Accuracy、Entity Accuracy、Structured Output Valid Rate、Fallback Rate、Latency P50/P95
- **Recall 测试**：8 条 Eligibility 单元测试 + 5 条场景测试
  - 覆盖 Case 1-7：Eligible、Not Yet Due、No Facts、Skip、Consent Denied、Decline、Handoff、Timeout

### Changed

- **README 重构**：增加 Failure Case 前置展示、Architecture Story（Why/What/How/Failure/Measure）、业务指标、Recall Demo、Real LLM Evaluation 说明
- **文档与代码 Drift 修复**：
  - `docs/architecture.md §20` 代码映射更新为真实代码结构（移除不存在的 `tools/`、`ports/`、`workers/`、`observability/` 等目录）
  - README 项目结构更新为真实目录（移除不存在的 `services/` 目录，Mock 实际在 `src/patient_ops_agent/mocks/`）
- **`docs/evaluation.md`**：增加两层评测体系说明、业务指标、Real LLM Evaluation 章节
- Follow-up 测试更新为验证完整 Recall 闭环（trace event 名称、`recall_status` 断言）

### Fixed

- 修复 `architecture.md §20` 描述了大量不存在的目录和文件的问题
- 修复 README 项目结构中引用了不存在的 `services/` 目录的问题

## [0.1.0] - 2026-08-14

### Added

- MVP 初始版本：创建预约、查询预约、取消预约、人工接管
- LangGraph 显式状态机 + Policy + 幂等 Tool Executor + Outbox
- 超时对账、号源竞争、重复请求防护
- Transactional Outbox 副作用隔离
- Human Handoff 执行权原子转移
- 109 条自动化测试（AC-01 至 AC-09）
- DeepSeek LLM Adapter + RuleBasedUnderstandingProvider
- React 前端：Patient Chat、Operator、Admin 工作台
- Follow-up 最小垂直切片（基于 `last_cleaning_date` 推荐洗牙复查）
