# Tibometer 本地协议 v1

SQLite 使用 `PRAGMA user_version = 1` 标记应用数据版本。SQLite 自己维护的 `schema_version` 是内部 DDL 变更计数，不能手工覆盖。跨端交换以下三张核心表时保留字段顺序和含义。辅助表和索引留在本机。

```sql
CREATE TABLE usage_events (
    event_id TEXT PRIMARY KEY,
    device_id TEXT NOT NULL,
    timestamp_ms INTEGER NOT NULL,
    session_id TEXT,
    parent_session_id TEXT,
    turn_id TEXT,
    source TEXT NOT NULL,
    agent_type TEXT NOT NULL,
    model TEXT,
    service_tier TEXT,
    reasoning_effort TEXT,
    input_tokens INTEGER,
    cached_input_tokens INTEGER,
    cache_write_input_tokens INTEGER,
    output_tokens INTEGER,
    reasoning_output_tokens INTEGER,
    total_tokens INTEGER,
    is_auto_review INTEGER NOT NULL,
    data_quality TEXT NOT NULL
);
CREATE TABLE quota_snapshots (
    snapshot_id TEXT PRIMARY KEY,
    device_id TEXT NOT NULL,
    timestamp_ms INTEGER NOT NULL,
    source TEXT NOT NULL,
    limit_id TEXT,
    window_minutes INTEGER,
    used_percent REAL,
    resets_at_ms INTEGER,
    plan_type TEXT,
    credits_balance REAL,
    data_quality TEXT NOT NULL
);
CREATE TABLE collector_status (
    device_id TEXT PRIMARY KEY,
    platform TEXT NOT NULL,
    collector_version TEXT NOT NULL,
    last_scan_ms INTEGER,
    last_success_ms INTEGER,
    last_quota_success_ms INTEGER,
    last_error TEXT
);
```

## 共同口径

- `device_id` 为首次创建本地库时生成的随机 UUID，后续从本地状态复用。所有时间用 UTC Unix 毫秒，展示时才转本地时区。缺失值一律 NULL。观测到的零保留为零。
- `session_id`、`parent_session_id`、`turn_id` 分别为原始标识的 UTF-8 SHA-256 小写十六进制，无原值时为 NULL。会话指实际执行请求的线程，即 rollout 头部 `session_meta.id` 或请求的 `thread_id`。子线程共享的根 `session_meta.session_id` 不能替代子线程 ID。父级依次读取 `parent_thread_id`、spawn 中同名字段、`forked_from_id`。
- `source` 取 `codex_rollout`、`codex_app_server`、`work_mode`、`other`。`agent_type` 取 `main`、`subagent`、`auto_review`、`unknown`。自动审批原数入库，`is_auto_review=1`，分析默认筛选 `is_auto_review=0`。
- `data_quality` 取 `exact`（直接观测）、`derived`（可验证的差分或口径换算）、`partial`（字段不全）、`unknown`（无法判断）。模型、原始速度档和推理强度分别保存。不按会话最终配置回填。
- `input_tokens` 包含 `cached_input_tokens`，`output_tokens` 包含 `reasoning_output_tokens`。缓存写入量单列。总量不重复加缓存与推理。额度的 `used_percent` 是已用百分比，`resets_at_ms` 是观测到的重置点，`credits_balance` 是余额。v1 没有逐请求等价 Credits 字段，不以余额或推测价格填充。
- `last_scan_ms` 记录最近一轮扫描开始，`last_success_ms` 记录最近成功扫描结束，`last_quota_success_ms` 仅由独立额度读取成功更新。`last_error` 只存错误类别。
- 禁止把对话、文件内容、工作区名称、路径、账号邮箱或认证信息写入核心表。完整 SQLite、检查点、配置和运行日志均不得进入 Git。

## Mac 端身份与去重

设 H 为 UTF-8 SHA-256 小写十六进制。J 将数组按所列顺序编码为紧凑 UTF-8 JSON，不转义非 ASCII，无多余空白。下文的 sid 和 turn 已是摘要。数字型百分比和余额使用 Python JSON 的有限浮点数表示，缺失值为 JSON null。

- 有响应 ID 时，`event_id = H(J(["response-v1", sid, H(response_id)]))`。没有时使用 `H(J(["usage-v1", sid, turn, timestamp_ms, ordinal, counts]))`。ordinal 为原始日志序号，可缺失。counts 依次为输入、缓存命中、缓存写入、输出、推理、总量。这种降级无法区分同毫秒、同计数且无序号的两条相同记录。
- `snapshot_id = H(J(["quota-v1", timestamp_ms, source, limit_id, window_minutes, used_percent, resets_at_ms, plan_type, credits_balance]))`。相同内容在不同观测时刻保留。身份不含扫描时间、路径或设备。合并逐事件数据前要核对两端身份算法。公开汇总无法还原 ID，也无法消除两端重复采集同一原始会话的影响。
- 优先使用 `token_usage_record.usage`，逐请求记录与日志中的压缩请求均只计一次。`compacted.latest_token_usage_record` 为历史引用。后随的 `token_count` 仍提供额度，但其计数器可能排除压缩。单独的旧格式用 `last_token_usage` 和累计变化识别新增，只有累计时从相邻有效观测差分。相同累计、重置基线和继承前缀不产生新增。
- 当前线程第一次元数据确定归属。显式属于子线程的设置或请求可提前结束过期的继承区间。按日志顺序应用 `thread_settings_applied`、`turn_context` 和请求自身字段。独立任务和开发子任务按来源区分。guardian 或 `codex-auto-review` 单列。旧 `codex_work_desktop` 和 `chatgpt_handoff` 标作 `work_mode`，仅代表有本地记录的部分。
- 历史额度拆分 primary 和 secondary。实时从官方 `account/rateLimits/read` 读取所有返回的限额桶，去除兼容视图的重复。没有窗口但有余额时，窗口列留空。无观测不插值。
- 本地 `local_files` 保存文件键摘要、元数据、偏移、边界摘要和仅含计数与分类的解析状态。`local_sessions` 保留根会话摘要和交接标记。`local_compactions` 用事件摘要标记压缩。`usage_excluding_reviews` 是默认统计视图。
