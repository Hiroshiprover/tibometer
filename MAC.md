# Tibometer for macOS

需要系统 Python 3.9 或更新版、SQLite、Git。压缩历史用已有的 `zstd` 命令解码。实时额度优先用 ChatGPT.app 自带的 Codex CLI，找不到时尝试 PATH。采集器无需第三方 Python 包、root 或模型调用。

## 本机操作

在 dev/mac 目录中执行下列命令。安装和更新时使用同一组 install 命令。运行文件安装在 `~/Library/Application Support/Tibometer/runtime/`，开发分支切换不会中断后台服务。

```sh
./tibometer.py backfill
./tibometer.py install
./tibometer.py status
./sync.py install
./sync.py status
```

| 目标 | 命令 |
| --- | --- |
| 手动补采或恢复遗漏 | `./tibometer.py backfill` |
| 跳过检查点重放所有可读文件 | `./tibometer.py backfill --replay` |
| 停止或恢复采集 | `./tibometer.py stop`、`./tibometer.py start` |
| 生成本地预览 | `./sync.py preview` |
| 手动只读检查对端 | `./sync.py check` |
| 移除两个用户任务 | `./sync.py uninstall`、`./tibometer.py uninstall` |
| 运行离线测试 | `/usr/bin/python3 -B -m unittest -v` |

stop 卸载本次登录中的采集任务，保留下次登录自启。卸载命令移除 LaunchAgent，保留数据库、预览和运行文件。重放只补缺失事件，不能覆盖已经入库的同 ID 数据。若新版有问题，从可用旧版重新安装即可继续使用 v1 数据库。

## 数据和故障恢复

`~/Library/Application Support/Tibometer/` 为本机私有目录。数据库是 `tibometer.sqlite3`，使用 WAL。查看时使用只读 SQLite 连接，备份使用 SQLite backup API。分析从 `usage_excluding_reviews` 开始。查询时间用 `datetime(timestamp_ms/1000,'unixepoch','localtime')` 转换。详见[字段说明](SCHEMA.md)。

登录后用户级 launchd 在异常退出时重新启动采集进程。每分钟用官方 stdio app-server 读取一次账户额度，随后扫描 `~/.codex/sessions` 和 `~/.codex/archived_sessions`。仅访问有变化的 JSONL 和 zstd 文件。普通文件按字节偏移续读，半行等待写完。边界摘要改变或长度缩短时重读。压缩文件发生变化时流式重读。每个文件的数据与进度在同一事务提交。极端情况下文件中段被原地改写且边界不变，使用手动重放补漏。

官方客户端使用独立 SQLite 目录，先在空目录初始化索引，禁用诊断落盘和可选遥测。采集器不打开认证文件。客户端退出、离线或读取失败时下一轮重试，继续采集日志。状态里的 `quota_unavailable` 表示未取得独立额度，`scan_unavailable` 表示有文件暂时不可用，`invalid_lines` 表示存在坏行。休眠和停机期间不会补造实时快照。没有逐请求日志的 ChatGPT 云端活动不计入本机请求。当前无可验证等价 Credits 的请求保持缺测。

## 公开前检查

`preview/v1/` 中的文件包含真实 UTC 活动时间。只读任务每两小时读取 `data/windows`，没有该分支时返回 `missing`。接收记录进入 `peer_stats`，按块和行序保存已验证 JSON，`peer_blocks` 记录已导入版本。两个端的额度反映同一账号。Git 工作目录 `exchange/` 独立于源码。每次发布重新生成全部块并比较内容，避免漏掉迟到记录。若本地缺少远端已有块，先恢复本地历史。

默认安装不发布。只有用户明确批准真实公开后，才可用 `./sync.py check --publish` 单次发布，或用 `./sync.py install --publish` 持续发布到 `data/mac`。再次执行 `./sync.py install` 恢复只读。检查 `./sync.py status` 返回的 `publish_enabled`。离线或远端拒绝更新时不强推，下次检查重试。详见 [TIB-EXPORT-1](TIB-EXPORT-1.md)。
