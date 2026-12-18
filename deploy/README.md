# Supabase 部署 Profile 运行手册

把本仓库部署到一台已有 Docker 的主机，数据库使用 Supabase 托管 PostgreSQL。
对应 `docs/architecture.md` 第 5.5 节：五个应用进程，主机上**不跑数据库容器**。

```text
web (nginx, 唯一对外端口)
  └─ /api/ → agent-api ─┬─→ patient-ops-mock  (patient_ops schema)
                        ├─→ clinic-core-mock  (clinic_core schema)
                        └─→ DeepSeek API      (外部)
agent-worker ─→ patient-ops-mock（Outbox 回写与通知、延迟对账）
所有进程 ─→ Supabase PostgreSQL（agent_ops / patient_ops / clinic_core 三个 schema，三个最小权限角色）
```

## 1. 前置条件

- 主机已安装 Docker 与 Docker Compose v2；
- Supabase 项目已完成初始化：三个 schema、三个角色、迁移已执行。若尚未初始化，在本机代码检出目录执行一次
  `patient-ops-supabase-setup`（它需要 `SUPABASE_ADMIN_DATABASE_URL` 与仓库内的 `infra/postgres/`，因此从代码检出运行，不在运行时镜像里）；
- 一个 DeepSeek API Key（真实模型演示）；不填则 `LLM_PROVIDER=fake`，走确定性规则理解器；
- 主机到 Supabase 的网络可达。实测上海主机 → 新加坡 Supabase TCP RTT 约 69 ms；
  一次预约流程包含多次数据库往返与整份文档写入，请据此评估演示延迟。

## 2. 配置 .env

在仓库根目录创建 `.env`（已被 `.gitignore` 忽略，不要提交）。必填项：

| 变量 | 说明 |
|---|---|
| `AGENT_DATABASE_URL` | `agent_app` 角色连接串（Session pooler 5432 优先） |
| `PATIENT_OPS_DATABASE_URL` | `patient_ops_app` 角色连接串 |
| `CLINIC_CORE_DATABASE_URL` | `clinic_core_app` 角色连接串 |
| `ACTOR_TOKEN_SIGNING_SECRET` | 强随机值，例如 `openssl rand -hex 32`。不要用可读单词 |
| `LLM_PROVIDER` / `DEEPSEEK_API_KEY` / `DEEPSEEK_MODEL` | 真实模型演示填 `deepseek` + Key + 模型名 |
| `WEB_PORT` | 对外端口，默认 8099 |\n| `PIP_INDEX_URL` | 可选。镜像构建用的 Python 索引，默认官方 PyPI |\n| `NPM_REGISTRY` | 可选。镜像构建用的 npm registry，默认官方源 |\n\n国内主机构建镜像时，`files.pythonhosted.org` 常常读超时（索引可达但下载包文件失败）。\n此时在 `.env` 里指定可信镜像源即可，无需改 Dockerfile，也不会把镜像源硬编码进代码：\n\n```bash\nPIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple\nNPM_REGISTRY=https://registry.npmjs.org   # 若 npm 也超时再换可信镜像\n```\n\n默认值保持官方源，因此 CI 的镜像构建不会被镜像源悄悄替换。

运行时**不需要** `SUPABASE_ADMIN_DATABASE_URL`；按最小权限原则不要放进部署环境。
权限 600：`chmod 600 .env`。

## 3. 部署

```bash
git clone https://github.com/jonji886/patient-ops-agent.git && cd patient-ops-agent
# 写好 .env 后：
docker compose -f deploy/docker-compose.supabase.yml --env-file .env \
  -p patient-ops up -d --build
```

`--env-file .env` 必须显式指定：compose 默认到 project directory（即 `deploy/`）找 `.env`。
`-p` 指定项目名，便于与主机上其他栈共存；本文件刻意不写 `container_name`，避免与既有部署撞名。

只有 `web` 发布端口。`agent-api` 与两个 mock 只在 compose 内网，主机上无法直连，
因此不会绕过 nginx，也不会与主机上其他服务抢端口。

## 4. 验证

```bash
docker compose -f deploy/docker-compose.supabase.yml --env-file .env -p patient-ops ps
curl -sS "http://127.0.0.1:${WEB_PORT:-8099}/api/v1/auth/demo-accounts"
```

期望：五个服务 Up，`agent-api` 与两个 mock 为 `healthy`；demo-accounts 返回三个角色且不含密码。
随后在浏览器完成一次真实预约（登录演示患者 → 「我想预约明天下午洗牙」→ 选号源 → 确认），
并核对：

- Run 详情 Trace 的 `understanding_produced.model` 是你配置的模型名（降级时会显示 `rule-based-fallback`）；
- 管理员「运行诊断」的 `llm` 段有请求数与 token 累计，`rate_limit` 段有计数；
- Outbox 的 WRITEBACK 与 NOTIFICATION 事件由 `agent-worker` 处理为 SUCCEEDED；
- 连续登录超过 `RATE_LIMIT_LOGIN_PER_MINUTE` 会返回 429 且带 `Retry-After`。

## 5. 回滚

```bash
docker compose -f deploy/docker-compose.supabase.yml --env-file .env -p patient-ops down
```

数据在 Supabase，不在主机；`down` 不会删除业务数据（也没有本地卷）。
回退到上一个 git 版本：`git checkout <sha>` 后重新 `up -d --build`。

## 6. 运维注意事项

- **不要扩容 `clinic-core-mock`**：mock 以整份文档覆盖保存，第二个副本会互相覆盖。
  这个单写入者不变量正是 `DYNAMIC_DEMO` 在本 Profile 下安全的原因。
- **`DYNAMIC_DEMO` 保持开启**：真实时钟部署下，过期号源过滤只在该模式执行，
  关掉会把 fixtures 里 2026-08 的历史号源当作可预约时段返回。
- **故障注入场景在本 Profile 不可用**：`FailureInjector` 与 `DemoScenarioController` 仅在
  SQLite 内嵌 Profile 装配。API 返回 404 `DEMO_SCENARIOS_DISABLED`，前端面板自动隐藏，
  不会报错。需要演示超时对账、连续失败转人工、通知失败、并发抢号源时，用 SQLite Profile。
- **Supabase Free 计划闲置约一周会暂停项目**，演示前先在控制台确认已恢复。
- Transaction pooler（6543）下驱动会自动关闭服务端 prepared statements；优先用 Session pooler（5432）。
- 限流计数是单副本进程内的；多副本部署需要共享计数存储。
