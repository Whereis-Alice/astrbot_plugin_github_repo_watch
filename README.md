# GitHub Repo Watch

![GitHub Repo Watch logo](logo.png)

监控 GitHub 仓库的提交、Release 和 CHANGELOG 更新，并推送到 AstrBot 会话。插件包含订阅管理 WebUI、中文指令、失败重试和 API 额度监控。

## 功能

- 轮询多个 GitHub 仓库，监控 Commit/Push 和 Release。
- 检测 CHANGELOG 顶部或末尾新增的内容，并附在通知中。
- 订阅控制台可搜索仓库、编辑监控内容、管理 UMO 目标、调整轮询间隔和立即检查。
- 发送失败的通知会保存到本地待发送队列，按目标退避重试。
- 分支游标分别保存；切换分支时会重新建立基线。
- 提交积压时先分页查找旧游标，再按配置分批补发；仅推进到已进入通知队列的提交。
- CHANGELOG 内容和候选路径会缓存，减少重复请求。
- 支持公开仓库、带 Token 的私有仓库，以及使用自定义 API 地址的 GitHub Enterprise。

## 安装与配置

AstrBot 需要 `>=4.16,<5`。插件依赖 `httpx`：

```powershell
python -m pip install -r requirements.txt
```

在 AstrBot 插件详情打开 **仓库订阅** 页面即可添加仓库和通知会话。也可以在插件配置中设置：

- `github_token`：建议给多仓库监控配置只读 Token；不要把 Token 粘贴到聊天或 WebUI 页面。
- `poll_interval_seconds`：默认 300 秒，最少 60 秒。
- `default_targets`：选择“使用全局目标”的仓库会推送给这些会话。
- `changelog_cache_ttl_seconds`：默认 900 秒；出现提交或 Release 更新时会立即刷新 CHANGELOG。
- `github_api_base_url`：GitHub Enterprise API 地址。

仓库路由可以选择：

- `default`：继承全局 `default_targets`。
- `specific`：只推送给仓库自己的 `target_umos`；列表为空时暂停该仓库通知。

旧配置会在插件启动时迁移。当前会话快捷订阅会写入仓库专属目标，不会自动加入全局目标。

## 中文指令

管理和查询指令默认仅限 AstrBot 管理员；`/当前会话` 可由普通成员使用。

| 指令 | 用途 | 旧指令/别名 |
|---|---|---|
| `/订阅 owner/repo` | 验证并订阅仓库到当前会话 | `/ghwatchsub` |
| `/退订 owner/repo` | 取消当前会话订阅 | `/取消订阅`、`/ghwatchunsub` |
| `/订阅列表` | 查看当前会话订阅的仓库 | `/我的订阅`、`/ghwatchsubs` |
| `/监控状态` | 查看监控和 API 额度状态 | `/仓库状态`、`/ghwatchstatus` |
| `/检查更新` | 立即检查一次 | `/立即检查`、`/ghwatchcheck` |
| `/测试推送` | 向当前会话发送测试通知 | `/ghwatchtest` |
| `/当前会话` | 查看当前会话 UMO | `/ghwatchumo` |

`/检查更新` 成功时保持静默；失败时会返回简要错误，并把详细信息写入 AstrBot 日志。

## API 额度与状态

默认每 5 分钟轮询。未命中 CHANGELOG 时，插件会按缓存周期重新查找候选路径；使用多个仓库时建议配置 Token，并在 WebUI 观察 GitHub API 剩余额度。GitHub 公开匿名额度通常为每 IP 每小时 60 次，已认证额度更高。

状态文件 `state.json` 位于 AstrBot 插件数据目录，使用原子替换写入，保存提交游标、Release 游标和待发送通知。WebUI 不返回 Token，只显示是否已配置。

仓库订阅页面和写入 API 使用 AstrBot Dashboard 的登录会话。聊天中的配置修改指令默认要求管理员权限，避免群成员把有 Token 权限的私有仓库活动推送到群里。

`qq_official` 不支持本插件使用的主动 UMO 推送方式；其他平台还需支持 AstrBot 的主动发送接口。

## 许可与图标

仓库图标采用 GitHub Primer Octicons 的 GitHub 标记，并添加监控雷达和通知点。相关第三方许可见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。
