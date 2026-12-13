# IFZ 大厅、中转与自动部署

感染免区联机模组使用的房间目录、TCP 中转、遥测和管理面板。运行只需要
Python 3.11 或更高版本的标准库。每个房间支持房主加 7 名客人，共 8 人。

## 本地修改后发布

日常只修改这个仓库，提交并推送 `main`：

```sh
python -u -B tests/run_all.py
git add <本次修改的文件>
git commit -m "说明本次服务端修改"
git push origin main
```

GitHub Actions 在 Python 3.11 和 3.14 上运行全部测试。只有测试通过的版本才会
打包到 `deploy` 发布分支。服务器每 120 秒检查一次该分支，下载同一个不可变
Git 提交中的完整文件，检查文件清单、大小、SHA-256、Python 语法和节点配置。
请查看 GitHub 的 `Validate and Publish Servers` 工作流确认本次发布结果。
共享出口触发 GitHub API 限流时，更新器通过 Git HTTPS 引用通告取得同一发布
分支的提交编号；仍然按该不可变提交下载和校验，不需要在服务器保存 GitHub 令牌。

节点没有房间、没有等待中转的房主、没有中转连接时才会切换。正在使用的节点先
保留现有版本，空闲后自动更新。新版本在 35 秒内不能通过健康检查就回到上一版；
失败的版本会被记住，不会每轮反复重试。修复后提交一个新版本即可。

更新器、守护进程、启动脚本、大厅代码、节点列表和公开参数都在同一个发布包中。
正在运行的 bootstrap 保持稳定；其磁盘副本和启动入口跟随发布更新，下次启动使用。

## 配置改哪里

| 内容 | 文件 |
|---|---|
| 客户端收到的节点列表 | `servers.json` |
| 节点身份映射、公开地址、端口、轮询间隔、容量与健康阈值 | `config/nodes.json` |
| 大厅、中转、遥测和管理 API | `lobby_server.py` |
| 运行版本切换与健康回滚 | `deploy/bootstrap.py`、`deploy/runner.py` |
| 发布包校验、安装、数据边界 | `deploy/release.py` |
| 大厅进程恢复、健康检查、内存检查 | `deploy/supervisor.py` |
| 构建与 CI 发布 | `deploy/build_release.py`、`.github/workflows/deploy.yml` |

| 节点身份 | 对外服务地址 | 安装目录 |
|---|---|---|
| `noble` | `http://host.noblehost.cc:30811` | `/home/container` |
| `noble02` | `http://5.175.222.202:31037` | `/home/container` |
| `altara01` | `http://sg-sgp05.altare.global:26475` | `/opt/ifz-lobby` |

Altara 新加坡节点的 SSH 端口是 25380，业务端口是 26475。
修改业务端口时同时修改 `servers.json`，并先确认托管平台已分配新端口。
NobleHost 面板节点的 IP 与端口为精确登记值；其他裸 IP 不接受。管理密码和 SSH/SFTP 凭据不进入 GitHub。

`common.node_profiles` 将稳定的 `.node.json` 身份映射到运行 profile，`common.node_urls`
是公开地址来源，`common.node_aliases` 保留旧节点身份，`common.panel_node` 指定面板首次安装身份。新增或改名 profile 时更新这些
映射与 `servers.json`；发布校验按数据核对节点和端点，不再把 profile 名称、IP 或端口写死在
`deploy/release.py`。客户端地址白名单仍独立；新域名或裸 IP 还需通过客户端配置与运维节点白名单。
新管理节点也需在本地 `ifz-ops` 中登记对应的 SFTP/SSH 通道。

## 首次安装

先将本仓库文件放入新机器，执行：

```sh
sh deploy/bootstrap.sh altara01 /opt/ifz-lobby
```

香港使用 `noble /home/container`。
已初始化机器的面板入口仍然是 `python -u -B main.py`。无进程面板的容器可执行
`sh deploy/start.sh` 后台启动，Altara 新加坡节点的登录 shell 钩子在 `deploy/profile-hook.sh`。
单实例锁会阻止重复启动。启用 systemd 时将 `deploy/ifz-lobby.service` 安装到
系统服务目录；该服务同样运行 `main.py`。

首次迁移会先保存旧脚本和配置，SFTP 节点借助现有守护进程交接，不要求 SSH。
日常更新不需要 SFTP、SSH、服务器上的 Git 或服务器上的 GitHub 令牌。

NobleHost 的 `noble02` 面板只接受 Python 启动文件。服务器根目录 `panel_start.py` 负责加载
`deploy/panel_start.py`；启动命令设为 `python3 -u -B panel_start.py`。首次运行会从已验证的
`deploy` 发布分支安装节点配置，随后由同一入口守护并自动更新。面板需分配 TCP 业务端口
`31037`。启动器不会覆盖已有房间数据。

## 数据与回滚

发布内容只包括固定清单中的公开文件，以下内容始终属于每台机器：

- `admin.token`：管理令牌，建议权限 0600。
- `rooms.json`：当前注册房间。
- `telemetry/`：玩家遥测。
- `.node.json`：本机节点身份。
- `.deploy/state.json`：当前、上一版、候选和被拒版本。
- 日志、原部署记录与迁移备份。

完整版本保存在 `.deploy/releases/<源码提交>`。正常更新只保留当前、上一版和
少量候选目录，避免无限增长；不会清理遥测或用户数据。

可临时设置 `IFZ_RELEASE_CHECK_SECS=0` 暂停自动更新；恢复为 120 后重启入口。
`IFZ_AUTOUPDATE_SECS` 只属于旧的单文件更新机制，完整发布运行时会关闭它。

## 验证与排错

`/health` 包含 `ok`、`version`、`revision`、`node`、`rooms` 和中转数量。
`revision` 应与 GitHub 通过测试的源码提交一致。

```sh
curl --fail http://127.0.0.1:26475/health
```

运维操作统一从本地 `ifz-ops` 仓库执行：

```sh
python -m ifzops doctor --json
python -m ifzops node status --json
python -m ifzops config fix --json
python -m ifzops logs altara01 --lines 40 --json
```

`update.log` 记录发现、下载、延期和切换；`.deploy/runtime.json` 记录当前更新器；
`.supervisor.heartbeat`、`supervisor.log` 和 `lobby.log` 用于进程与业务排错。
网络检查失败会继续提供现有服务，按有限退避重试。

## API

```text
GET     /health                          健康状态和源码提交
GET     /metrics                         容量、流量与进程指标
GET     /api/servers                     节点列表
GET     /api/rooms?q=关键词                搜索房间，带中转码的条目附本节点 relay_free 可配对数
GET     /api/relay?room=<code>            查询本节点实时中转空位，供手填码与旧列表使用
POST    /api/room                        注册房间
POST    /api/room/<code>/heartbeat        房间保活
DELETE  /api/room/<code>?token=...        注销房间
CONNECT /relay?room=<code>&role=host      预留客人通道
CONNECT /relay?room=<code>&role=guest     连接中转
POST    /api/telemetry                   接收遥测
POST    /admin/api/telemetry/clean       按备份 SHA-256 原子核对并删除单日会话批次
GET     /admin                          管理面板
```

管理 API 需要 `X-Admin-Token`。每个中转客人使用一对 TCP 连接，房主在每台节点
预留 7 个座位。遥测清理接口要求 `date` 和 `files: [{session, sha256}]`；
只有当该日所有文件都仍逐字节匹配备份时才会一起删除。任一文件变化或缺失，整批均不删除。
服务器转发游戏字节，不运行游戏模拟或保存游戏存档。
