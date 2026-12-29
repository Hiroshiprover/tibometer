# Windows 本地实现 · SQLite v1

[共享协议](../SCHEMA.md) 定义全部字段、格式与取值。[建表 SQL](schema.sql) 使用 `PRAGMA user_version=1`，不修改 SQLite 内部的 DDL 计数器。数据库只属于本机。首次生成 UUID 保存于 collector_status，后续运行复用。UTC 毫秒只在展示时转为当地时间。

## 标识和归属

H 是原值 UTF-8 的 SHA-256 小写十六进制，J 是不转义非 ASCII 的紧凑 JSON 数组。缺失值用 null。线程、父线程、轮次分别存储摘要。执行线程取请求 thread_id 或头部 id。根 session_id 可以在多条子线程间共享，不能用来合并子线程。父级依次取 parent_thread_id、spawn 的父级、forked_from_id。

- event_id 采用 `H(J(["response-v1",sid,H(response_id)]))`，sid 已经是摘要。无响应 ID 时接受稳定 event_id。都缺失则用 `H(J(["usage-v1",sid,turn,timestamp_ms,ordinal,counts]))`，counts 按表中六列顺序，无序号用 null。完全相同且无可区分字段的事件可能合并。
- snapshot_id 为 `H(J(["quota-v1",timestamp_ms,source,limit_id,window_minutes,used_percent,resets_at_ms,plan_type,credits_balance]))`，已用百分比与余额按有限浮点编码。每个有效窗口单独记录。实时多桶视图优先，兼容视图只补缺少的桶。
- 本地 rollout 默认 codex_rollout。旧 codex_work_desktop 与 chatgpt_handoff 记 work_mode。独立额度来自 codex_app_server。状态库和历史投影不作第二份用量来源。
- 逐请求优先使用 token_usage_record.usage。压缩请求本身保留，compacted 内的历史引用跳过。同文件进入逐请求模式后，token_count 只取额度。旧文件优先用相邻累计差，首笔有 last 才计，重复累计和回退基线不新增。仅有 last 的同时间同轮次重复快照去重。没有 ID 和累计量时无法区分跨时刻的重复快照。
- 每个文件以首条 session_meta 确定归属。子线程起始序号、分叉时间、请求的实际线程会过滤继承内容。显式指向当前线程的设置或请求可结束过期的序号边界。恢复和归档按事件身份去重。
- 模型优先取请求字段，然后取当前 turn_context 和当时的设置。服务档读请求或相应的 thread_settings_applied / turn_context。推理强度独立保存。无从确认的档位留 NULL，旧格式上下文与设置的模型有冲突时降为 partial。输入含缓存命中，输出含推理。由总量或明确口径证实推理另计时才并入输出。v1 不估算等价 Credits。
- guardian_review、guardian 标记和 codex-auto-review 均计入自动审批。父线程 raw_response_completed 的 guardian 用量按响应摘要匹配。只有父副本时保留原始数字、模型和父级，执行线程与轮次未知，标记 partial。真实子记录到达时在同一事务中替换副本。跨机逐请求合并前也应核对仅有父副本的覆盖差异。

## 本地辅助状态

checkpoints 只保存文件键摘要、修改时间、已读位置、边界摘要、无正文的解析状态和坏行数。普通日志停在最后的完整换行，检测缩短或边界变化后重放。归档只流式解压，压缩文件变化时以整个文件为单位重读。文件与检查点同事务提交。若外部原位替换保留了大小、时间和两端内容，需手工 backfill。原始文件被删不清除已入库历史。

review_responses 只含审批响应摘要。runtime 保存运行数字和错误类别。数据交换启用后，peer_blocks 和 peer_stats 独立保存 Mac 汇总，详见[交换说明](TIB-EXPORT-1.md)。采集器不写明文日志，不保存客户端错误正文。
