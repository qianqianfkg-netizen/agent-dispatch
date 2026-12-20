# Hub 正式加载源切换记录（2026-12-20）

授权：用户在 P2 通过后授权切换 Pi 正式加载的 Hub 来源，要求先备份旧版、记录回退命令、确认实际加载的是自维护仓 `aa9f2d8` 对应版本（不能仅凭模型列表判断，因为新旧版本号相同）、验证失败自动回退；不得修改真实账号池、扩大宿主权限或启用付费渠道。

## 操作

1. 备份旧安装副本（目录整体移动，保留原文件）：
   `~/.pi/agent/npm/node_modules/pi-workbuddy-hub.bak-20261220-155800`
2. 建立软链：
   `~/.pi/agent/npm/node_modules/pi-workbuddy-hub -> /Users/qianqian/Workspace/plugins/pi-workbuddy-hub`
   `realpath` 确认指向自维护仓；仓 HEAD = `aa9f2d8`。
3. 实际加载验证（非模型列表）：
   启动真实 Pi RPC（不带 `--no-extensions`，走正式设置里的 `npm:pi-workbuddy-hub` 加载路径），设置 `WORKBUDDY_PLUGIN_DATA_DIR=/tmp/adp2-live/official-hub-verify`、`WORKBUDDY_AUTH_FILE=/tmp/adp2-live/no-such-desktop-auth`（隔离，不碰真实账号池/不调模型），发送 `/wb failover reset` 扩展命令。
   结果：`/tmp/adp2-live/official-hub-verify/pool.json` 被写出，顶层键为
   `['claims', 'credits', 'modelProbes', 'probes', 'rotation', 'version']` —— `modelProbes` 与 `claims` 是自维护仓新版新增字段，旧版不会写；证明真实 Pi 进程加载并执行了新版 Hub 代码。
   验证脚本退出码 0，未触发回退；未调用任何模型、未产生费用、未触碰真实账号池（隔离数据目录）。

## 回退命令（需要时执行）

```bash
rm ~/.pi/agent/npm/node_modules/pi-workbuddy-hub && \
mv ~/.pi/agent/npm/node_modules/pi-workbuddy-hub.bak-20261220-155800 ~/.pi/agent/npm/node_modules/pi-workbuddy-hub
```

回退后新开的 Pi 会话即恢复旧副本；回退只恢复加载来源，不影响自维护仓代码与已落盘任务摘要。
