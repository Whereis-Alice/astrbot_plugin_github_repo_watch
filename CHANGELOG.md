# Changelog

## v0.3.0

- 新增 AstrBot Dashboard 订阅控制台，可管理仓库、UMO 目标、轮询设置并查看最近动态和 GitHub API 额度
- 新增 GitHub Octocat 品牌图标，并添加 Primer Octicons 第三方许可说明
- 增加简体中文指令别名，并为配置修改和状态查询指令添加管理员权限限制
- 修复最后一个会话退订后回落到全局目标的问题；订阅路由现在明确区分全局和专属目标
- 通知先进入持久化待发送队列，按目标记录成功状态并对失败消息指数退避重试
- 提交游标按分支保存，避免切换分支时补发另一分支的历史提交
- 支持补发轮询间隔内新增的多个 Release，最多向前检查 500 个版本
- CHANGELOG 改用 GitHub API 内的 base64 内容，避免把 Token 发送到 API 返回的下载主机
- 缓存 CHANGELOG 查询结果以降低匿名 API 额度消耗，并显示剩余额度
- 提交查询每页最多读取 100 条，并继续分页查找旧游标，避免活跃仓库漏报
- 原子写入状态文件，并修正追加式 CHANGELOG 的增量提取
- WebUI 修改与轮询串行执行，编辑时保留自定义 CHANGELOG 路径及通知高级设置
- 全局订阅转为专属订阅时保留暂时禁用的会话
- GitHub Enterprise 通知链接使用仓库 API 返回的 Web 地址

## v0.2.2

- 新增 `/ghwatchsub owner/repo` 重复订阅提示：当前会话已订阅该仓库时，直接提示“已经订阅过”，不再重复写配置

## v0.2.1

- `/ghwatchcheck` 成功时改为完全静默，不再回复“已执行”或摘要
- 文档补充说明 `/ghwatchsub` 会自动把当前会话补进默认推送会话列表
- 重新整理测试打包内容，避免携带本地 `__pycache__`
- 修复 `/ghwatchsub` 动态写入配置时缺少 `template_list` 模板标记，导致配置面板不同步的问题
- 修复 `/ghwatchsubs` 未统计默认推送会话继承仓库的问题
- 新增启动时自动迁移旧脏配置，自动修复旧版 `default_targets` / `repositories` 的格式和订阅路由字段

## v0.2.0

- 简化推送目标配置，默认仅需填写会话 `UMO`
- 去掉目标名称依赖，仓库路由改为直接使用 `target_umos`
- 新增 `/ghwatchsub owner/repo`，可在当前会话快捷订阅仓库
- `/ghwatchsub` 订阅时会自动把当前会话补进默认推送会话列表
- 新增 `/ghwatchunsub owner/repo`，可在当前会话取消订阅仓库
- 新增 `/ghwatchsubs`，查看当前会话已订阅仓库
- 调整 `/ghwatchtest` 为直接测试当前会话
- 调整 `/ghwatchcheck`，成功时完全静默，不再向会话发送执行结果，只在后台日志记录
- 保留对旧配置字段 `target_names`、旧式目标配置的兼容读取
- 增强调试日志，便于 Linux 服务器排障

## v0.1.0

- 初始版本
- 支持监控 GitHub 仓库的 commit/push 与 release
- 支持可选附带 CHANGELOG 增量
- 支持多仓库与主动推送到 QQ 会话
