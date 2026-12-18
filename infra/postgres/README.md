# PostgreSQL 验证 Profile 初始化说明

SQLite 是默认本地开发 Profile，不需要本目录中的 Migration 或数据库服务。本目录仅服务于 Docker / 接近部署的 PostgreSQL 验证 Profile，验证多进程 Worker、行级并发与数据库角色隔离。

MVP 使用一个 PostgreSQL 实例和三个逻辑 Schema：`agent_ops`、`patient_ops`、`clinic_core`。

执行顺序：

1. 使用 Migration Role 执行 `001_create_schemas.sql`；
2. 由部署环境创建 `agent_app`、`patient_ops_app`、`clinic_core_app`，密码只从 Secret Store 或本地环境变量注入；
3. 使用 Migration Role 执行 `002_grants.sql`；
4. 分别使用三个运行角色执行各自 Schema 的 Migration；
5. 使用权限测试确认运行角色不能读取其他 Schema。

不要把数据库密码写入 SQL、仓库、日志或 `.env.example`。本地 Docker Compose 的密码也必须是开发占位值，并且不能复用于生产环境。

Supabase 托管 PostgreSQL 复用本目录的 Migration：设置三个 Supabase 业务连接串与 `SUPABASE_ADMIN_DATABASE_URL` 后执行 `patient-ops-supabase-setup`，命令会创建/同步三个运行角色并顺序执行 001→004（幂等，可重复执行）。连接串与运行步骤见根目录 `README.md` 的「Supabase 模式」。

运行 `PYTHONPATH=src python3 scripts/verify_supabase_leases.py` 可验证真实 Supabase 上两个连接的领取竞争、过期重领、旧租约拦截、领取后强制终止进程再恢复，以及模拟核心业务提交后在 Outbox 保存前中断的恢复。脚本使用管理员连接创建随机名称的独立 schema 和虚构记录，并在退出时删除该 schema。外部预约服务使用进程内 Mock，此测试未覆盖真实外部服务故障或租户隔离。
