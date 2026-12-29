# Windows 统计交换

遵守[公共 TIB-EXPORT-1](../TIB-EXPORT-1.md) 的类型、枚举、排序和 UTC 规则。用量与重置时间的桶号分别为 `timestamp_ms // 300000` 和 `resets_at_ms // 300000`。每天一个 `v1/<bucket // 288>.jsonl.gz`。真实 UTC 时间可能反映活动规律。

## 本地检查

在仓库根目录运行以下 PowerShell 命令。使用其他 Python 安装时替换解释器路径。

```powershell
$py = Join-Path $HOME '.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe'
& $py -B -m unittest discover -s windows -v
& $py -B windows\exchange.py preview
```

preview 只读 SQLite，把完整汇总样本写入 `%LOCALAPPDATA%\Tibometer\preview\v1`，输出日块数、压缩字节数和未纳入的其他限额记录数。使用同目录临时文件替换。公开格式只放白名单字段。不认识的枚举先变成 unknown 再分组，缺失任一计数则该项汇总为 null。额度只选 codex。每个窗口、桶、重置段各取末次有效值，同毫秒优先实时记录。只保留实测值，不求和百分比。

测试使用临时目录、虚构数据及本地 Git 仓库。压缩级别 9、mtime 0、无原始文件名，UTF-8 无 BOM，LF 结尾。写入 Git 对象时直接传字节，不走工作区换行转换。不同 zlib 版本之间应比较解压后的行。

## 发布和拉取

**默认禁用**。预览不会启用同步。审核完成且明确允许公开后，才可在用户数据目录放置名为 `publish.enabled` 的文件，内容严格为 ASCII 字节 `TIB-EXPORT-1`，无换行。删除该文件可禁止发起下一次同步。手动 `exchange.py sync` 也检查同一开关。

启用后首次检查在一分钟内，随后每两小时一次，失败约五分钟后重试。独立子进程使用本机 Git 和已配置的非交互登录，在用户数据目录 `exchange/git` 构建独立提交树。只向 data/windows 普通推送。没有 main 时不写入。数据分支首个提交无父提交。固定中性作者、空邮箱、UTC 和固定消息，不读取开发分支的工作区文件。失败时只在 `exchange/last.json` 保留检查时间及错误类别。

每轮从本地一致读事务重新生成所有日块，未变化时不提交。迟到记录会更新旧块。发现远端存在本地缺失的日期时停止发布，防止历史丢失。data/mac 不存在时跳过导入。存在时验证路径、压缩头、类型、字段及枚举，按块在事务中替换 peer_stats。peer_blocks 保存对应 Git 对象标识。行号保留同桶内重置顺序。对端汇总永远不进入 usage_events 或 quota_snapshots，也不会再次导出。两端额度是同账号的平行观测。
