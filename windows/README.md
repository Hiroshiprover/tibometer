# Tibometer · Windows

当前用户登录后以 pythonw 常驻。首次启动回填历史，随后每 15 秒检查日志。每 60 秒复用一个独立的 [Codex app-server](https://developers.openai.com/codex/app-server/) 子进程，经过 stdio 初始化后只请求 `account/rateLimits/read`。不创建模型任务，不读密钥文件。客户端不可用时继续采集日志，下一轮重试。

## 安装与操作

需要当前用户的 Windows 任务计划程序、本机已登录的 Codex、含 pythonw 的 CPython 3.11+。优先使用 3.14 的标准库压缩模块。较早版本用 ctypes 调用本机 libzstd，默认查找 Codex Python 运行时相邻的 Git 组件，也可通过用户环境变量 `TIBOMETER_ZSTD_DLL` 指定可信 DLL 的绝对路径。不安装 pip 包。

在仓库根目录的 PowerShell 中运行。默认使用 Codex 自带 Python，可用 `install -Python $pythonExe` 指定其他解释器。更新源码后再次 install 会更新用户目录中的运行副本。

```powershell
.\windows\tibometer.ps1 install
.\windows\tibometer.ps1 status
.\windows\tibometer.ps1 backfill
.\windows\tibometer.ps1 stop
.\windows\tibometer.ps1 start
.\windows\tibometer.ps1 uninstall
```

任务仅在登录期间运行，允许电池供电，无运行时长限制。异常退出后每分钟重试，最多 999 次。任务调度器忽略重复启动，进程另持单写锁。卸载保留 SQLite、预览和本地交换目录。休眠和离线期间无法独立测量的额度不补值。

- 数据目录为 `%LOCALAPPDATA%\Tibometer`，主库为 `tibometer.sqlite`。用 SQLite 只读连接查询，默认分析视图为 `non_review_usage`。不要在写入时只复制主文件而漏掉 WAL。
- 默认同时检查 `CODEX_HOME` 和用户目录下的 `.codex`。如有额外本地 Codex 根目录，可用用户环境变量 `TIBOMETER_EXTRA_HOMES` 指定，分号分隔。常驻进程不会启动 WSL。
- status 显示任务状态、最近扫描和独立额度读取的 UTC 毫秒、错误类别、最近一轮读取量与实时窗口。backfill 要求当前写入者重读全部日志。没有常驻写入者时直接执行。
- [本地实现说明](SCHEMA.md) 补充[共享协议](../SCHEMA.md)。[本地预览和交换](TIB-EXPORT-1.md) 说明数据分支与测试。真实发布默认关闭。
