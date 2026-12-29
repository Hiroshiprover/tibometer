# TIB-EXPORT-1

每台设备只发布自身 SQLite 中的五分钟汇总。逐请求记录、完整快照和导入的对端汇总全部留在本地。真实 UTC 时间和使用规律会公开。

## 时间与文件

```text
bucket       = floor(timestamp_ms / 300000)
reset_bucket = floor(resets_at_ms / 300000)
block        = floor(bucket / 288)
path         = v1/<block>.jsonl.gz
```

每块对应一个 UTC 自然日，block 使用十进制整数，无前导零。文件为 UTF-8 JSONL，逐行 LF 结尾，无 BOM、空行和多余空格。单个 gzip 流，压缩级别 9，mtime 为 0，禁用文件名、注释和扩展头。Mac 用 OS 字节 255。相同实现、压缩库和输入下字节一致，跨实现对账使用解压后的记录。

只允许以下两种记录。下面使用虚构数据，字段顺序也是写出顺序。

```jsonl
{"v":1,"kind":"usage","bucket":123456,"model":"gpt-6.3-astra","tier":"default","effort":"high","review":false,"requests":100,"input":100000,"cached":90000,"cache_write":0,"output":1000,"reasoning":300}
{"v":1,"kind":"quota","bucket":123456,"window_minutes":10080,"used_percent":35,"reset_bucket":124000}
```

按 bucket 升序，同桶先 usage 后 quota。usage 按 model、tier、effort、review 升序，false 在前。quota 按窗口分钟数升序，同一窗口在桶内按实际观测先后排列，接收端保留行序。

## 计数与额度

- 按 bucket、model、tier、effort、review 分组。requests 是请求条数，正整数。review 是布尔值，自动审批单列，默认分析排除。其余计数为非负整数或 null。某项只要有一条未知，该项汇总即为 null。input 包含 cached，output 包含 reasoning。cache_write 单列。
- 先把每个字符串映射到下表的已知值，其他值和 NULL 归入 `unknown`，再分组。导入只接受已知值与 `unknown`，新增枚举需两端同步更新。

| 字段 | 已知值 |
| --- | --- |
| model | codex-auto-review, gpt-5.6-sol, gpt-6-sol, gpt-6-luna, gpt-6-astra, gpt-6.1-sol, gpt-6.1-terra, gpt-6.2-sol, gpt-6.2-astra, gpt-6.3-astra |
| tier | default, priority |
| effort | none, minimal, low, medium, high, xhigh, max, ultra, persistent |

- v1 仅发布 `limit_id=codex` 且窗口为正整数、百分比为 0 到 100 的有限实数的观测。其他限额和无法表达的余额留在本地。reset_bucket 可为 null。每个五分钟桶、每个窗口取最后有效观测。同毫秒优先实时读数，仍并列时按 snapshot_id 确定稳定顺序。
- 同桶发生重置时保留上段最后一条和新段最后一条，多次重置按段处理。Mac 以跨过前次重置点并进入新周期为依据，重置点缺失或向后推进且百分比回落时也保留两侧。不要把百分比相加或插值。两台设备的 quota 都是同一账号的独立观测，分析时按来源对照。
- 所有 JSON 字段严格验证，布尔值不能充当整数。额外字段、重复键、非有限数、越界或不匹配的块都拒绝。禁止导出身份标识及其摘要、设备信息、路径、项目名、正文、命令、凭据、余额或诊断信息。

## Git 交换

发布方只写自己的独立数据分支 `data/mac` 或 `data/windows`。数据分支从空树开始，只含协议块。提交使用固定的中性作者、消息和 UTC 时间，不携带本机 Git 身份。源码、数据库和运行目录不得进入数据历史。

每两小时检查一次。相同内容跳过提交，离线后重试。迟到记录可以替换旧块。只做普通推送。导入按对端和块整体替换，在事务内去重与修正，不回写本地逐请求表。缺少对端分支时继续本地采集。首次真实发布须先检查本地脱敏样本并明确启用。
