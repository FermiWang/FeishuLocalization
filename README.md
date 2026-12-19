# Feishu Archive

**每日洞察 V2.1 升级**　已有 0.6.4 请使用[专用身份登记](docs/insights-214-enrollment.md)和[升级与验收说明](docs/insights-v21.md)。统一调度启用后，原独立日报与历史回填服务停用。下文旧版双任务命令仅适用于尚未切换的安装。

Feishu Archive 是一个本地优先的飞书离线归档 PoC。它只通过飞书官方授权接口同步当前用户可见的聊天记录、知识空间和飞书邮箱，将消息、目录、文档正文、邮件正文、图片、文件、附件、全文索引与同步状态保存在本机，并提供只监听回环地址的离线网页阅读器。

项目不会读取、复制或尝试解密 `LarkShell`、`messages.db`、`im.db`、`Core.db` 等飞书客户端私有数据。邮箱同步使用飞书 Mail OpenAPI，不通过 IMAP，也不读取飞书客户端的本地邮件数据库。

## 部署文档

- [普通用户手工部署与飞书配置 SOP](docs/manual-deployment-sop.zh-CN.md)
- [使用 ChatGPT Codex 或 Kimi Code 的 AI 辅助部署 SOP](docs/codex-kimi-code-deployment-sop.zh-CN.md)

## 先看平台支持范围

当前版本为 `0.6.5`，完整的“授权、同步、自动增量更新”链路仍以 macOS 为目标平台。Linux 和 Windows 可以复用部分源码，但不能在不改代码的情况下获得与 macOS 相同的完整同步能力。

| 能力 | macOS 原生 | Linux 原生 | Windows 原生 | Windows + WSL2 |
| --- | --- | --- | --- | --- |
| 初始化 SQLite、写入示例数据 | 支持 | 支持 | 不支持 | 支持 |
| 启动本地离线阅读器 | 支持 | 支持 | 不支持 | 支持 |
| 飞书 OAuth、聊天、知识库与邮箱同步 | 支持 | 暂不支持 | 不支持 | 暂不支持 |
| 安全保存应用凭据和用户令牌 | macOS Keychain | 尚未适配 Secret Service | 尚未适配 Credential Manager | 尚未适配 |
| 重复同步进程锁 | `fcntl` | `fcntl` | 尚未适配 | `fcntl` |
| 后台启动和每日计划任务 | LaunchAgent | 可为阅读器配置 systemd；同步尚不可用 | 尚未适配 Task Scheduler | 可运行阅读器 |
| `doctor` 安全检查 | 支持 FileVault | 尚未适配 LUKS | 尚未适配 BitLocker | 尚未适配 |

因此：

- 需要真实授权和完整同步时，请部署在 macOS。
- Linux 可用于开发、测试、示例数据和不触发同步的本地阅读器。
- Windows 当前应使用 WSL2 运行示例和阅读器；原生 Python 会因 `fcntl` 不可用而启动失败。
- 不要把 Linux、Windows 或 WSL2 的演示部署描述为已经支持真实飞书同步。

### 源码授权状态

仓库公开可见不等于已经取得开源许可。当前 `pyproject.toml` 仍声明 `Proprietary - no license granted`，仓库也没有 OSI 开源许可证。第三方目前只能在获得仓库所有者授权后复制、修改或部署；如果计划正式开源，应先添加 `LICENSE`，并同步修改项目元数据和本节说明。

## 主要能力

- OAuth 2.0 用户授权；应用凭据、`access_token` 和 `refresh_token` 保存在 macOS Keychain。
- 发现用户可见的群聊，并通过消息搜索补发现有可见消息的单聊。
- 默认同步全部可获取历史；普通群消息包含 `thread_id` 时，继续同步话题回复。
- SQLite 保存会话、成员、消息、编辑/删除状态、资源清单与同步游标。
- SQLite FTS5 支持按会话、日期、人员、消息类型和正文搜索。
- 同步用户可见的知识空间与目录树；新版文档保存正文、文档块、内嵌图片和附件，普通文件节点保存文件本体。
- 为知识库建立独立 FTS5 索引，并为每篇新版文档生成本地 HTML 副本。
- 知识库阅读采用“左侧空间、右侧节点目录、点击节点查看正文”的三级导航；图片在正文内显示，网页和文件从新窗口打开。
- 未适配的旧版文档、表格、多维表格、思维笔记、幻灯片等保留目录元数据并标记为“仅目录”。
- 将飞书邮箱作为聊天、知识库之外的第三条独立同步通道，通过 Mail OpenAPI 同步收件箱和已发送邮件、正文及附件。
- 邮箱使用独立的 `mail.sqlite3`、`mail/blobs` 内容寻址存储和 `mail-sync.lock`，不会把邮件写入聊天/知识库数据库，也不会共用同步锁。
- 邮箱阅读器默认使用短期本机会话，并支持显式、可回锁的永久本机解锁；邮件 HTML 不直接渲染，附件只以强制下载方式提供；HTML、SVG、脚本和可执行格式还需要二次风险确认。
- 保存本人和其他人发送的图片并直接显示；普通文件只归档其他人或机器人发送的文件。本人发送的普通文件会保留消息和资源元数据，但当前不会保存文件本体。
- 单个资源限制为 100 MB；消息资源和知识库资源分别设置本地总容量上限。
- 以保留提交历史的 `meeting-minutes/` 独立运行单元整理详细会议记录；支持多录音、TXT/DOCX、粘贴文本、不可变修订和同源 DOCX。
- 使用独立 `meeting-records.sqlite3` 每 5 分钟从 179 通过固定 SSH 命令增量拉取已完成记录；不复制原始录音或识别稿。
- macOS 每天 03:30 增量同步消息、03:45 增量同步知识库、04:00 增量同步邮箱，并每 5 分钟同步详细会议记录；阅读器也提供手工同步按钮。
- 离线阅读器不加载 CDN、外部字体、统计脚本或其他网络资源。
- 单个会话可导出 JSON 或自包含 HTML。

## 通用准备

无论使用哪种系统，都应先准备：

1. 64 位操作系统和 Python 3.11 或更高版本。
2. Git，或从 GitHub 下载源码 ZIP。
3. 至少 10 GiB 可用磁盘空间；启用邮箱附件同步时，运行保护要求保留超过 100 GiB 可用空间。
4. 本机端口 `8765` 用于阅读器；真实 OAuth 授权还需要 `8766`。
5. 只通过 `127.0.0.1` 或 `localhost` 访问阅读器，不要配置公网反向代理。

当前开发分支尚未合并到 `main` 时，可明确克隆该分支：

```bash
git clone --branch agent/feishu-archive-poc --single-branch \
  https://github.com/FermiWang/FeishuLocalization.git
cd FeishuLocalization
```

已经合并到 `main` 后，可改用普通的 `git clone`。Python 官方文档说明了 [macOS 安装方式](https://docs.python.org/3/using/mac.html) 和 [虚拟环境用法](https://docs.python.org/3/library/venv.html)。

## macOS：完整部署

macOS 是当前唯一支持真实 OAuth、聊天同步、知识库同步、邮箱同步和每日计划任务的完整平台。

### 1. 安装并确认 Python

从 [Python.org macOS 下载页](https://www.python.org/downloads/macos/) 安装受支持版本，或使用已有的稳定 Python 3.11+。不要修改 Apple 管理的 `/usr/bin/python3`。

```bash
python3 --version
python3 -c 'import sys; assert sys.version_info >= (3, 11); print(sys.executable)'
```

项目运行时没有第三方 Python 依赖。直接从源码执行即可：

```bash
./bin/feishu-archive --version
```

也可以为开发测试创建虚拟环境：

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
feishu-archive --version
```

`scripts/install-local.sh` 会把当时找到的 `python3` 路径写入 LaunchAgent。正式安装后台服务前，应退出一次性虚拟环境，并确保 `command -v python3` 指向长期保留的 Python；否则删除或移动源码目录后，后台服务可能找不到解释器。

### 2. 先用隔离目录验证阅读器

不要把示例数据写进真实档案目录：

```bash
DEMO_ARCHIVE="$HOME/Library/Application Support/Feishu Archive Demo"
./bin/feishu-archive --archive-dir "$DEMO_ARCHIVE" init
./bin/feishu-archive --archive-dir "$DEMO_ARCHIVE" demo
./bin/feishu-archive --archive-dir "$DEMO_ARCHIVE" serve
```

浏览器打开 <http://127.0.0.1:8765>。确认页面正常后按 `Ctrl+C` 停止演示服务。

### 3. 创建飞书企业自建应用

在飞书开放平台创建企业自建应用，开启机器人能力，并申请、发布下列权限：

- `im:message:readonly`
- `im:message.p2p_msg:get_as_user`
- `im:message.group_msg:get_as_user`
- `im:chat:readonly` 或开放平台当前显示的等价群信息只读权限
- `im:chat.members:read`
- `search:message`
- `wiki:wiki:readonly`
- `docx:document:readonly`
- `drive:drive:readonly`
- `offline_access`

在应用安全设置中添加回调地址：

```text
http://127.0.0.1:8766/oauth/callback
```

权限变更必须发布新版本，然后重新执行 OAuth；只在后台勾选但未发布，不会改变已授权令牌。

邮箱同步还需要在飞书开放平台为应用申请并发布以下只读权限；此列表与源码中的 `MAIL_SCOPES` 保持一致：

- `mail:user_mailbox:readonly`
- `mail:user_mailbox.folder:read`
- `mail:user_mailbox.message:readonly`
- `mail:user_mailbox.message.subject:read`
- `mail:user_mailbox.message.address:read`
- `mail:user_mailbox.message.body:read`
- `offline_access`

推荐为邮箱准备独立的企业自建应用，使邮件授权和聊天/知识库授权保持边界清晰。也可以复用主应用，但必须在主应用中保留原有权限、追加上述邮箱权限、发布新版本，并重新执行 `mail-auth`；原有 `auth` 令牌不会自动取得新增邮箱权限。

### 4. 保存凭据并完成 OAuth

先在开放平台复制 App ID：

```bash
pbpaste | ./bin/feishu-archive configure --app-id-stdin
```

再复制 App Secret：

```bash
pbpaste | ./bin/feishu-archive configure --app-secret-stdin
```

命令不会回显凭据。也可以临时设置 `FEISHU_APP_ID`、`FEISHU_APP_SECRET` 和 `FEISHU_REDIRECT_URI`，但 OAuth 用户令牌仍会写入 macOS Keychain。

启动授权：

```bash
./bin/feishu-archive auth
```

浏览器完成授权后，终端应显示授权成功和实际权限范围。若浏览器没有自动打开：

```bash
./bin/feishu-archive auth --no-open
```

复制命令输出的授权链接到浏览器，并保持当前终端运行，直到 `8766` 回调完成。

如使用独立邮箱应用，按相同方式把它的 App ID 和 App Secret 保存到邮箱专用 Keychain 项：

```bash
pbpaste | ./bin/feishu-archive mail-configure --app-id-stdin
pbpaste | ./bin/feishu-archive mail-configure --app-secret-stdin
./bin/feishu-archive mail-auth
```

如复用主应用，不需要执行 `mail-configure`；发布邮箱权限后直接执行 `mail-auth`。程序会以“原聊天/知识库权限 + 邮箱只读权限”的并集发起授权，但邮箱令牌固定写入 `{app_id}:mail:*` Keychain 命名空间，不会覆盖聊天/知识库使用的 `{app_id}:*` 令牌。独立邮箱应用仍是推荐方案，因为它还能在开放平台的应用、权限发布和撤销层面保持隔离。浏览器不能自动打开时可使用 `mail-auth --no-open`。

### 5. 首次发现和完整同步

首次回溯可能需要较长时间，并受租户保留期、机器人群成员身份、历史消息可见性和接口限流影响。

```bash
# 在发起长时间同步前检查应用配置、主 OAuth 权限、数据库、磁盘和 FileVault
./bin/feishu-archive doctor

# 发现群聊和有可见消息的单聊
./bin/feishu-archive discover

# 同步全部已发现会话的全部可获取历史
./bin/feishu-archive sync --all-discovered

# 同步全部可见知识空间
./bin/feishu-archive wiki-sync

# 同步全部系统与自定义邮件文件夹的全部可获取历史
./bin/feishu-archive mail-sync

# 检查独立邮件库、授权范围、容量和本机安全边界
./bin/feishu-archive mail-status
./bin/feishu-archive mail-doctor
```

`doctor` 现在只在全部主应用配置、主 OAuth 权限和本机安全检查通过时返回成功；它检查本机保存的授权范围，不能替代 `discover`、`wiki-sync` 等真实接口调用。首次全量同步应让 Mac 保持唤醒并避免并行启动同一通道；命令被网络、限流或关机中断后，可安全重跑同一命令，已有记录与内容寻址资源会复用。

常用的范围和容量参数：

```bash
# 只同步最近 30 天
./bin/feishu-archive sync --all-discovered --days 30

# 只同步指定会话
./bin/feishu-archive sync --chat-id oc_xxx

# 不下载消息资源
./bin/feishu-archive sync --all-discovered --skip-attachments

# 续传资源，最多 4 路并发
./bin/feishu-archive attachments --workers 4

# 分别把消息和知识库资源总量限制为 10 GiB
./bin/feishu-archive sync --all-discovered --max-attachment-gib 10
./bin/feishu-archive wiki-sync --max-asset-gib 10

# 只同步一个知识空间，或强制重新生成文档
./bin/feishu-archive wiki-sync --space-id spc_xxx
./bin/feishu-archive wiki-sync --force

# 只使用本地原始内容块升级正文显示，不访问飞书也不重新下载附件
./bin/feishu-archive wiki-rebuild

# 排查或开发时强制重建，即使渲染版本未变化
./bin/feishu-archive wiki-rebuild --force

# 只同步指定文件夹；可重复使用系统 ID、自定义文件夹 ID、名称或父/子路径
./bin/feishu-archive mail-sync --folder INBOX
./bin/feishu-archive mail-sync --folder DRAFT --folder 7421369296749756417

# 邮箱元数据与正文照常同步，但不下载附件
./bin/feishu-archive mail-sync --skip-attachments

# 如需临时限时同步，可显式限定最近 30 天并调整容量上限
./bin/feishu-archive mail-sync --days 30 --max-mail-gib 10 --max-attachment-mib 1024

# 手工执行每日增量同步（至少回看 2 天，停更后自动扩展到缺口起点）
./bin/feishu-archive mail-scheduled-sync --days 2
```

`wiki-rebuild` 用于阅读器升级后的本地迁移。它会保留已有消息、知识空间、正文原始块和资源文件，只重新生成正文 HTML 与离线导出。
macOS 的 `scripts/install-local.sh` 会在启动新版阅读器前自动执行一次；渲染版本没有变化时会直接跳过。

手工邮箱同步默认按飞书原始文件夹 ID 分页枚举收件箱、已发送、草稿、定时发送、垃圾箱、垃圾邮件、归档和全部自定义文件夹，覆盖 Mail OpenAPI 当前可获取的全部历史；定时发送按 `SCHEDULED` 标签枚举。只有显式传入 `--days N` 时才按飞书要求的系统别名或 `父目录/子目录` 路径执行限时搜索。阅读器中的“同步邮箱”同样执行全历史枚举；每天 04:00 的计划任务至少回看最近 2 天，停更后根据最后一轮正文完整的同步记录自动扩展回看范围，避免恢复后遗留中间日期。历史附件缺口通过手工全历史同步补齐。邮箱分页总预算默认为 5000 页。邮箱内容与附件合计默认最多写入 10 GiB，单个附件默认最多 1 GiB。可用空间低于 75 GiB 或磁盘使用率达到 97% 时，邮箱同步硬停止；可用空间低于 100 GiB 或使用率达到 95% 时，暂停下载附件并保留邮件同步结果。容量门槛是保护本机磁盘的运行条件，不应通过修改状态库或删除锁文件绕过。

OAuth、磁盘容量、邮箱资料和文件夹枚举阶段的失败也会保存为同步记录，包含失败阶段和错误类型；阅读器不会继续把旧成功时间显示为最新任务结果。OAuth 返回 `invalid_grant`（例如错误码 `20037`）时需要重新完成 `mail-auth`，释放磁盘空间无法修复失效授权；程序不会输出 OAuth 错误描述中的凭据。

邮件回补水位只按相接或重叠的正文同步区间推进。停更后仅手工同步最近一天，不会把中间未覆盖日期标成已完成；计划任务仍会回补该缺口，相关日期的洞察也会等待缺口补齐。

### 6. 安装 macOS 后台服务

确认前台命令正常后，先只安装不调用 AI 的核心服务：

```bash
deactivate 2>/dev/null || true
command -v python3
./scripts/install-local.sh --without-insights
```

安装脚本会：

- 在停止现有服务前，用候选运行时预检邮件 schema、FTS 和解锁密钥；
- 把稳定运行副本保存到 `~/Library/Application Support/Feishu Archive/runtime`；
- 注册阅读器 LaunchAgent `com.fermiwang.feishu-archive`；
- 注册每天 03:30 的消息同步任务；
- 注册每天 03:45 的知识库同步任务；
- 注册每天 04:00 的独立邮箱同步任务 `com.fermiwang.feishu-archive-mail-sync`；
- 注册每 300 秒运行的会议记录同步任务 `com.fermiwang.feishu-archive-meeting-records-sync`；
- 把日志写入 `~/Library/Application Support/Feishu Archive/logs`；
- 只让阅读器监听 <http://127.0.0.1:8765>。

只有在完成下一节的数据边界确认、模型连通测试与一次人工日报验收后，才显式启用 Insights：

```bash
./scripts/install-local.sh --with-insights
```

此模式会额外注册每天 04:30 的洞察任务（05:00、05:30 幂等重试），以及依据模型空闲状态连续推进的 KeepAlive 历史回填任务。安装器不带选项时，新安装默认等同 `--without-insights`；已有安装则保留当前是否已经安装 Insights。正式操作建议始终写明选项，避免误解。

候选运行时通过预检后，脚本会临时保留上一版运行时和 LaunchAgent；如果后续正文重建、plist 安装、服务启动或健康检查失败，会自动恢复上一版并重新注册原服务。只有新版阅读器通过 `/api/status` 健康检查后，回滚副本才会删除。

邮箱计划任务使用独立的 `mail-sync.lock`。开放平台权限尚未发布、尚未执行 `mail-auth` 或授权已经失效时，任务会安全跳过，不会降级到 IMAP，也不会影响 03:30 的聊天同步或 03:45 的知识库同步。

### 7. 详细会议记录同步与日报刷新

179 上的 `meeting-minutes/` 保持独立服务和局域网入口，但源码及原提交历史由本仓库统一管理。详细用法、输入权威规则、FunASR 模型和修订机制见 [meeting-minutes/README.md](meeting-minutes/README.md)。其中“整理详细会议记录”只使用 `http://192.168.100.214:8007` 上的精确模型 `Qwen3.8-27B-FP8`；0.6.4 的 Feishu Archive 每日洞察也默认选用该精确模型，但两者仍保持独立的调度和验收边界。

Feishu Archive 不开放新的局域网同步 API。它使用已有 SSH 信任执行固定导出命令，只拉取已完成记录的结构化章节、会议日期、修订号、模型溯源与哈希，保存到独立的 `meeting-records.sqlite3`；录音、用户识别稿、FunASR 生成稿和服务器文件路径不会进入本机档案。

```bash
# 手工增量同步与状态检查
./bin/feishu-archive meeting-records-sync
./bin/feishu-archive meeting-records-status

# 安装后每 300 秒自动同步
launchctl print "gui/$(id -u)/com.fermiwang.feishu-archive-meeting-records-sync"
```

每日洞察运行前还会做一次最长 45 秒的会议同步。每个章节形成 `meeting:<id>:r<revision>:<section>` 证据；超长章节分块而不截断，并按会议填写日期归入自然日。某日尚无成功日报时，最新会议记录随首次生成自动纳入；某日已有日报后，会议新增、修订或删除只把该日期标为“会议证据已更新，待人工刷新”，不会自动改写旧日报。

阅读器的人工刷新按钮沿用邮箱本机会话，并要求回环 Host/Origin、`X-Feishu-Archive-Action: insights-refresh` 确认头和独占 `insights.lock`。刷新成功会生成引用新修订的新运行，旧运行保留；模型繁忙、失败或未发布时待刷新状态不清除。会议同步失败只让日报覆盖状态显示“不完整”，不会阻断聊天、知识库和邮箱阅读。

### 8. 每日洞察与 Qwen214

每日洞察是聊天、知识库、邮箱和详细会议记录四条证据通道之上的只读派生层，保存到独立的
`insights.sqlite3`，不会自动发送消息、创建飞书任务或修改知识库。默认以
`Asia/Shanghai` 自然日生成昨日小结、今日规划和商业机会识别；页面入口为
<http://127.0.0.1:8765/?mode=insights>。因为报告可能包含邮件派生信息，相关 API
沿用邮箱的本机会话与永久解锁策略。

默认 provider 为 `qwen214`。客户端只连接字面回环 IP 上的本地端口；受限 SSH 隧道先到
`192.168.100.179`，再从 179 固定转发到 `192.168.100.214:8007`，且只接受精确模型
`Qwen3.8-27B-FP8`。日报和历史回填的本地端口分别为 `18137` 和 `18138`。这条路由不新增
Bearer，也不会读取旧 vMLX 凭据。SSH 只保护本机到 179 的链路；179 到 214 是固定的内网
HTTP 转发，不应表述为端到端加密。

```bash
./bin/feishu-archive insights-run \
  --date 2026-09-06 \
  --provider qwen214 \
  --model Qwen3.8-27B-FP8 \
  --local-port 18137 \
  --minimum-idle-seconds 60 \
  --no-activate
./bin/feishu-archive insights-status
```

正常当日日报不传 `--no-activate`；历史重算可使用该参数保存结果而不覆盖首页当前日报。
provider、精确模型、结构化输出版本、`activate` 和 `include_carryover` 都进入运行身份与缓存键，
切换 provider 或请求语义时不会复用旧结果。

Qwen214 请求固定携带 `reasoning_effort=none`、`thinking_token_budget=0`、
`include_reasoning=false` 和 `chat_template_kwargs.enable_thinking=false`。这套请求语义以
`openai-json-object-no-thinking-v2` 进入运行、缓存和回填 campaign 身份，不能复用旧请求语义的结果。
只有 `finish_reason=stop` 且正文为非空、严格 JSON 对象的响应才算成功；响应达到 token 上限、
为空或不是有效 JSON 时，会重新经过同一负荷门禁并只用 16384 token 预算重试一次。第二次仍失败、
模型拒答或以其他原因结束时保持失败，不发布不完整日报。

仅在需要兼容旧路由时才显式选择 `vmlx179`。使用 8067 时，独立 Bearer 仍只从标准输入进入
macOS 钥匙串：

```bash
printf '%s' "$VMLINUX_BEARER_TOKEN" | ./bin/feishu-archive insights-configure --bearer-token-stdin
./bin/feishu-archive insights-run --provider vmlx179 --remote-port 8067
```

隧道禁用用户 SSH 配置和 agent 身份注入；自定义名称的专用私钥必须用 `--identity-file` 指向现有绝对路径。默认身份文件可在 `src/feishu_archive/config.py` 的 `DEFAULT_VMLX_IDENTITY_FILE` 中配置，后台任务会采用该值。不要把私钥复制进仓库。

只验证本地抽取、日期口径和覆盖数量，不调用模型也不写洞察库：

```bash
./bin/feishu-archive insights-run --no-model --dry-run
```

模型接收的正文均标记为不可信数据；不发送 raw JSON、BCC、HTML/MIME、认证信息
或附件二进制。当前附件仅纳入名称、类型、大小、哈希和归档状态。模型不可用时，
系统降级为确定性覆盖统计，不推断新待办或商业机会，且不会影响四条证据通道。
如果邮件同步唯一的不完整项是磁盘容量门禁暂停了附件二进制下载，洞察仍可使用已同步的
邮件正文和附件元数据；其他未知或混合的 `partial` 状态仍会阻止报告发布。
降级或任一源通道覆盖不完整的运行记为 `partial`，不会替换上一份已发布日报，也不会
更新任务或机会台账。
各来源还必须在当前运行时保持新鲜：聊天、知识库和邮箱最近完成同步须在 23 小时以内，
会议记录须在 15 分钟以内；该判断也适用于历史回填。旧的成功记录或仅附件受限的
`partial` 记录不能无限期作为完整覆盖。计划日报未发布时返回非零退出码，便于调度器识别业务失败。

历史回填由独立 LaunchAgent 自主运行，不依赖 Codex 会话。它从本地四条证据通道中实际观察到的
最早日期开始，按自然日严格向最近日期推进，目标上界始终包含“昨日”。只有源快照、模型、
提示词、分片参数和投影版本全部精确匹配的已发布常规日报，才会被认定为该日期已覆盖；存在
任意旧日报不会缩短范围。上界随后增长时只在末端追加日期，不会把正序游标重置到最早日。
没有最近 30 天限制。每一步最多完成一个日期，状态原子保存在
`insights/backfill-state.json`，模型繁忙、网络失败、系统重启或进程中断后仍从同一日期继续，
不会跨过失败日期形成静默空洞。04:30 常规日报若因负荷失败，会在 05:00、05:30 使用独立
断点重试；仍未成功的日期最终由回填通道按正序补齐。成功的 Map 分片以同一源快照和配置为键保存在
`insights/backfill-checkpoints`；重试只补未成功分片，整日报告发布后即清除对应断点。历史报告
单独导出到 `insights/exports/history`，永不替换当前活动日报，也不把当前的累计待办倒灌进旧
日期报告。

回填任务以 KeepAlive 常驻进程全天候运行，不再按固定间隔定时唤醒，也不设置 06:00–22:00 运行窗口或跨午夜截止点。
它以 `insights-backfill-step --loop` 循环执行，日报和回填的每个模型请求都使用同一套 Qwen214 门禁。
`/v1/models` 与 `/metrics` 的单次探测超时为 10 秒，生成请求超时为 3600 秒；探测不会临时改写共享客户端超时。
门禁只读取精确 `model_name=Qwen3.8-27B-FP8` 且 `engine=0` 的指标，要求
`num_requests_running=0` 和 `num_requests_waiting=0`，同时 `prompt_tokens_total`、
`generation_tokens_total` 与全部 `finished_reason` 系列的 `request_success_total` 连续稳定至少 60 秒。
相邻样本最多间隔 35 秒；队列繁忙、任一计数器增减、系列新增或消失、字段缺失、模型不匹配、传输或探测失败，
都会清除已观察的空闲时间。因此两次空队列样本之间完成的短请求也会由计数器变化捕获。
未完整生成的历史日报不发布。每个回填步骤采用 30 分钟的新请求提交预算；已提交的请求仍受单次 3600 秒超时约束，
不会在 30 分钟点强制取消，后续步骤从分片断点续跑。每一步独立获取和释放 `insights.lock`，不会长期
占用而阻塞 04:30 常规日报。连续 10 步出错时循环进程主动退出，由 launchd 的 ThrottleInterval 延迟后自动重启。
常驻回填使用独立的本地隧道端口 18138，不会与常规日报的 18137 隧道冲突。回填日志以及
计划任务的常规日报日志只写日期、状态和错误码，不写报告或邮件派生正文。

该门禁是提交前的建议性负荷判断，不是 214 服务端的原子容量预约；门禁通过与实际提交之间仍可能出现竞争。
HTTP 健康、模型目录和空闲门禁通过都不等于真实日报生成已验收；发布前仍需用一个指定日期完成真实推理和业务回读。

可手工查看状态或触发一个受同样门禁约束的步骤：

```bash
./bin/feishu-archive insights-status
./bin/feishu-archive insights-backfill-step
launchctl print "gui/$(id -u)/com.fermiwang.feishu-archive-insights-backfill"
```

历史分析明确采用“当前本地归档快照”口径，不声明飞书服务端历史绝对完整。邮件文件夹归属、
聊天撤回状态按当前归档状态解释；如果知识库当前正文版本晚于目标日期，该历史日只发送文档
元数据，不把未来版本正文交给模型。任务与机会按最早到最近的事件顺序逐步投影；每个邮件线程、
聊天话题/会话或知识库文档容器独立生成投影，同一条跨容器观察会分别更新各容器，不凭标题跨容器
合并或关闭事项，避免不同来源的同名事项相互影响。升级前的机器投影
保留审计记录但退出当前台账，人工维护的状态不清除。可由来源范围、标题、项目和负责人唯一证明
为同一事项的旧人工状态继续作为投影锚点，不会被重新打开；旧的多容器人工项保留为一个标记
`requires_split` 的 legacy 锚点，等待人工拆分而不复制状态，存在多个候选时不猜测。游标到达最近日期后，系统再从最早日期到
最近日期复核一轮每日源快照，复核通过才标记累计台账完成；之后继续循环复核。若后来补入或修改
已处理日期的历史证据，会建立新 campaign、保留变更记录，并从最早日期重新正序投影。

验证服务：

```bash
curl --fail http://127.0.0.1:8765/api/status
curl --fail http://127.0.0.1:8765/api/wiki/status
launchctl print "gui/$(id -u)/com.fermiwang.feishu-archive"
launchctl print "gui/$(id -u)/com.fermiwang.feishu-archive-mail-sync"
./bin/feishu-archive mail-status
./bin/feishu-archive mail-doctor
```

邮箱 API 默认在未建立本机会话时返回 `401`。使用下列命令生成并打开带 URL fragment 的解锁地址；fragment 不会作为 HTTP 请求的一部分发送给服务端，页面只用它交换 15 分钟、仅驻留内存的本机会话：

```bash
curl -i http://127.0.0.1:8765/api/mail/status
./bin/feishu-archive mail-reader-url --open
```

如需让当前档案在服务重启和重新部署后仍保持本机解锁，可显式启用永久模式：

```bash
./bin/feishu-archive mail-reader-url --permanent --open
```

该命令在档案根目录写入权限为 `0600` 的版本化策略文件 `mail-reader.always-unlocked`，并通过同权限的 `mail-reader.policy-generation` 撤销旧会话，不会把长期密钥放入 URL 或 Cookie。阅读器仍只监听回环地址，并严格拒绝非字面回环 Host、端口不匹配及非本机 Origin。需要恢复默认锁定时执行：

```bash
./bin/feishu-archive mail-reader-url --lock
```

永久模式会允许同机进程、浏览器扩展和能够连接本机回环端口的其他本机用户直接读取邮件；它不防主动配置的代理、隧道或端口转发。只应在受信任、启用磁盘加密且账户访问受控的 Mac 上使用。

查看日志：

```bash
tail -f "$HOME/Library/Application Support/Feishu Archive/logs/service.error.log"
tail -f "$HOME/Library/Application Support/Feishu Archive/logs/sync.error.log"
tail -f "$HOME/Library/Application Support/Feishu Archive/logs/wiki-sync.error.log"
tail -f "$HOME/Library/Application Support/Feishu Archive/logs/mail-sync.error.log"
```

移除后台服务但保留档案数据：

```bash
./scripts/uninstall-local.sh
```

## Linux：演示和离线阅读部署

Linux 当前可以运行源码、SQLite、FTS5 和本地网页阅读器，但真实 OAuth 和同步会因为 macOS Keychain 依赖而失败。以下步骤只适用于示例数据、界面开发或阅读已经兼容的本地数据。

### 1. 准备 Python 和源码

使用发行版包管理器安装 Python 3.11+、`venv` 和 Git，然后执行：

```bash
git clone --branch agent/feishu-archive-poc --single-branch \
  https://github.com/FermiWang/FeishuLocalization.git
cd FeishuLocalization

python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
feishu-archive --version
```

### 2. 使用 Linux 数据目录启动

项目默认目录仍是 macOS 风格，因此 Linux 必须显式指定目录：

```bash
export FEISHU_ARCHIVE_DIR="$HOME/.local/share/feishu-archive"
feishu-archive init
feishu-archive demo
feishu-archive serve --host 127.0.0.1 --port 8765
```

浏览器打开 <http://127.0.0.1:8765>。不要点击同步按钮；它会尝试访问尚未适配的 macOS Keychain。

### 3. 可选：配置 systemd 用户服务

该服务只保持离线阅读器运行，不会启用真实同步。将下列内容保存到 `~/.config/systemd/user/feishu-archive-reader.service`，并确保仓库路径为 `~/FeishuLocalization`：

```ini
[Unit]
Description=Feishu Archive local reader
After=network.target

[Service]
Type=simple
WorkingDirectory=%h/FeishuLocalization
Environment=FEISHU_ARCHIVE_DIR=%h/.local/share/feishu-archive
ExecStart=%h/FeishuLocalization/.venv/bin/python -m feishu_archive serve --host 127.0.0.1 --port 8765
Restart=on-failure
RestartSec=5
UMask=0077

[Install]
WantedBy=default.target
```

启用并验证：

```bash
systemctl --user daemon-reload
systemctl --user enable --now feishu-archive-reader.service
systemctl --user status feishu-archive-reader.service
curl --fail http://127.0.0.1:8765/api/status
journalctl --user -u feishu-archive-reader.service -f
```

没有 systemd 的发行版可直接运行 `feishu-archive serve`，或使用本机现有的用户级进程管理器。

## Windows：通过 WSL2 运行演示和阅读器

Windows 原生 Python 当前不能导入 `fcntl`，因此不要在 PowerShell 中直接运行 `python -m feishu_archive`。现阶段可使用 WSL2 获得 Linux 兼容环境，但 OAuth 和真实同步仍不可用。

### 1. 安装 WSL2

以管理员身份打开 PowerShell：

```powershell
wsl --install
```

按提示重启并创建 Linux 用户。具体要求和旧版 Windows 的处理方式见 [Microsoft WSL 安装文档](https://learn.microsoft.com/windows/wsl/install)。

### 2. 在 WSL 发行版内安装

下面的命令必须在 Ubuntu、Debian 等 WSL 终端内执行，不是在 PowerShell 内执行：

```bash
sudo apt update
sudo apt install -y git python3 python3-venv

cd ~
git clone --branch agent/feishu-archive-poc --single-branch \
  https://github.com/FermiWang/FeishuLocalization.git
cd FeishuLocalization

python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .

export FEISHU_ARCHIVE_DIR="$HOME/.local/share/feishu-archive"
feishu-archive init
feishu-archive demo
feishu-archive serve --host 127.0.0.1 --port 8765
```

通常可在 Windows 浏览器打开 <http://localhost:8765>。源码、虚拟环境和档案目录建议放在 WSL 的 Linux 文件系统中，不要放到 `/mnt/c`；这可以减少权限语义差异和 SQLite 文件访问问题。

如果 WSL 已启用 systemd，可复用上一节的用户服务配置。WSL 停止或注销后是否持续运行取决于本机 WSL 和 systemd 设置，不能等同于 Windows 原生服务。

## 在另一台机器上迁移已有档案

档案不是只复制一个 SQLite 文件就能完整迁移。应处理聊天与知识库数据库、独立邮件数据库、WAL、附件、知识库资源、邮件 blob、HTML 导出和凭据边界。

### 安全迁移流程

1. 在源机器停止阅读器和聊天、知识库、邮箱三个同步任务，避免复制过程中继续写入。
2. 复制整个档案根目录，而不是只复制 `archive.sqlite3`。
3. 不复制 `.venv`；在目标机器重新创建虚拟环境。
4. macOS Keychain 项不会随档案目录复制；目标 Mac 需要重新配置应用凭据并执行 OAuth。
5. 将目标目录权限限制为仅当前用户可读写，并确认磁盘加密已开启。
6. 启动前执行 SQLite 完整性检查；在 macOS 上可直接运行 `doctor`。

### 当前迁移限制

- 运行中直接复制 SQLite 可能遗漏 `archive.sqlite3-wal` 中的数据。
- 邮件保存在独立的 `mail.sqlite3` 和 `mail/blobs`；只复制其中一项会得到不完整的邮件档案，运行中复制也可能遗漏 `mail.sqlite3-wal`。
- 聊天附件主要使用档案根目录下的相对路径，整目录迁移后通常仍可读取。
- 新写入的知识库资源和导出路径相对档案根目录保存；版本 0.5.3 及更早的绝对路径会在读取时按 `knowledge/assets` 目录结构自动重映射。迁移后运行 `wiki-rebuild --force`，再抽查图片、附件和 `knowledge/exports` 中的 HTML。
- 自动重映射依赖完整保留档案根目录内的 `knowledge/assets` 结构；不要只移动数据库或单独改名资源子目录。
- 不要把 macOS Keychain、明文 App Secret 或 OAuth 令牌打包进公开备份。

## Windows 和 Linux 完整同步所需改造

要把平台表中的“暂不支持”升级为完整支持，至少需要完成并测试：

1. 把 `KeychainStore` 抽象为多后端凭据存储：macOS Keychain、Windows Credential Manager/DPAPI、Linux Secret Service；无安全存储时应拒绝保存，而不是退化为明文文件。
2. 用跨平台实现替换或封装 `fcntl.flock`，并验证多进程重复同步保护。
3. 按平台选择默认数据目录：macOS Application Support、Windows Local AppData、Linux XDG Data Home。
4. 为知识库旧绝对路径增加可选的一次性数据库规范化工具；当前读取兼容和本地重建已经支持跨根目录恢复。
5. 将 `doctor` 分为 FileVault、BitLocker 和 LUKS/发行版磁盘加密检查。
6. 增加 systemd timer 和 Windows Task Scheduler 安装/卸载脚本。
7. 在 GitHub Actions 中增加 macOS、Ubuntu 和 Windows 测试矩阵，再把 README 支持状态改为“支持”。

在这些改造进入代码和自动化测试之前，不应对外承诺 Windows 或 Linux 的完整飞书归档能力。

## 安全边界

- 阅读器只允许绑定 `127.0.0.1` 或 `localhost`，并校验请求 Host 与实际监听端口。
- OAuth `state` 会校验，授权码只在本地回调服务中交换。
- macOS 上的应用凭据和令牌保存在 Keychain，日志和 SQLite 不写入这些值。
- 邮箱 API 默认需要短期、仅驻留服务进程内存的本机会话；解锁密钥通过 URL fragment 交给页面，不写入查询字符串或服务访问日志。永久本机解锁必须显式启用，并可随时回锁。
- 邮件 HTML 正文不在阅读器中直接渲染，避免远程资源、脚本和跟踪像素被激活；附件响应固定为强制下载，不以内联方式打开。
- HTML、SVG、脚本、XML 和可执行附件标记为 `quarantined`；直接下载会被拒绝，只有阅读器显示风险提示并由用户二次确认后才提供强制下载。
- 邮箱数据、内容 blob、同步状态和进程锁分别位于 `mail.sqlite3`、`mail/blobs` 和 `mail-sync.lock`，不与聊天/知识库通道混写。
- 邮件内容使用 SHA-256 内容寻址；重叠同步会复核已有文件的大小与摘要并修复损坏对象，`mail-doctor` 会扫描索引中的 blob 完整性。
- SQLite、FTS 索引、附件和 HTML 导出仍是本机文件；macOS 建议启用 FileVault。
- App Secret 只从环境变量或 macOS Keychain 读取，不写入项目配置文件。
- 导出文件是明文副本，需要自行控制保存位置、备份和传播范围。
- 不要把阅读器改为监听 `0.0.0.0`，也不要直接暴露到局域网或公网。

## 常见故障

| 现象 | 原因与处理 |
| --- | --- |
| `0 个会话 · 0 条消息` | 服务可能正常，但真实档案还没有数据。依次检查应用凭据、OAuth、`discover` 和 `sync --all-discovered`。不要用 demo 数据冒充真实同步。 |
| 浏览器没有出现飞书登录页 | 运行 `auth --no-open` 并手工打开链接；同时保持终端运行，确认 `8766` 未被占用。 |
| OAuth 后仍提示缺少权限 | 在开放平台发布新增权限后重新执行 `auth`；旧令牌不会自动获得新权限。 |
| `mail-auth` 后仍提示缺少邮箱权限 | 核对 `MAIL_SCOPES` 对应的只读权限是否已经发布，而不只是保存在开放平台草稿中；随后重新执行 `mail-auth`。复用主应用时也必须重新授权。 |
| 邮箱计划任务显示跳过 | 尚未配置/发布邮箱权限或没有有效邮箱 OAuth 令牌时属于安全行为；完成 `mail-auth` 后再运行 `mail-doctor`，聊天和知识库同步不受影响。 |
| 邮件正文存在但附件未下载 | 检查 1 GiB 单附件上限、10 GiB 邮件总量上限，以及 100 GiB/95% 的附件暂停阈值；达到 75 GiB/97% 硬停止阈值时应先释放磁盘空间。 |
| 风险格式附件不能直接下载 | `quarantined` 附件需要在本机阅读器中阅读风险提示并二次确认；不要通过改数据库状态或绕过确认链接来打开不可信文件。 |
| 直接访问 `/api/mail/*` 返回 `401` | 默认模式要求短期本机会话；运行 `mail-reader-url --open` 临时解锁。若确认接受同机访问风险，可运行 `mail-reader-url --permanent --open` 持久解锁；用 `mail-reader-url --lock` 恢复默认锁定。不要把 fragment 中的密钥复制到日志或聊天中。 |
| 单聊数量明显少于飞书客户端 | 群列表接口不返回单聊；需要 `search:message`，且超出租户保留期或不可搜索的单聊仍无法发现。 |
| 图片或附件缺失 | 检查机器人是否在会话内、资源是否超过 100 MB、是否受防泄密策略限制，并运行 `attachments --workers 4`。 |
| 知识空间有节点数量但正文显示方式仍旧 | 运行 `wiki-rebuild`，使用已保存的原始内容块重建正文；无需执行 `wiki-sync --force`。 |
| `Address already in use` | `8765` 或 `8766` 已被占用；停止旧进程，或为前台测试指定其他端口并同步修改飞书回调地址。 |
| Insights 页面或 API 返回 `401` | Insights 沿用邮箱阅读会话；运行 `mail-reader-url --open`，或在接受同机访问风险后使用永久解锁。 |
| Insights SSH 报公钥或身份错误 | 自定义私钥不会从 SSH 配置或 agent 自动注入；在手工命令中传入 `--identity-file`，后台任务则配置 `DEFAULT_VMLX_IDENTITY_FILE` 后重新执行 `install-local.sh --with-insights`。 |
| Linux 提示找不到 `/usr/bin/security` | 当前真实 OAuth 不支持 Linux；只能运行演示或阅读器，不能用明文脚本伪造钥匙串。 |
| Windows 提示没有 `fcntl` | 原生 Windows 尚未支持；改用 WSL2 运行演示，或先完成跨平台锁改造。 |
| macOS TLS 证书错误 | 使用受支持的 Python 安装，并完成其证书安装步骤；必要时通过 `SSL_CERT_FILE` 指向可信 CA 文件。 |
| SQLite 被锁定或迁移后损坏 | 停止服务后复制整个档案目录，不要在同步运行时只复制主数据库文件。 |

## 检查与测试

macOS 运行安全和授权检查：

```bash
./bin/feishu-archive doctor
```

在 macOS 或 Linux 开发环境运行测试：

```bash
PYTHONPATH=src python3 -m compileall -q src tests
PYTHONPATH=src python3 -m unittest discover -s tests -v
sh -n scripts/install-local.sh
sh -n scripts/uninstall-local.sh
```

当前测试主要在 macOS 验证；在完成 Windows 兼容改造前，不能把测试通过解释为原生 Windows 支持。

## 飞书官方覆盖限制

- 获取指定消息和资源仍要求应用开启机器人能力，机器人需要位于消息所属会话。
- 群列表接口不包含单聊；程序使用消息搜索的空查询结果补发现 `p2p` 会话，但不可见或已超出租户保留期的单聊仍无法发现。
- 普通对话群中，按 `chat` 查询只能取得话题根消息；回复需要再按 `thread` 查询。
- `thread` 查询不支持 `start_time` 和 `end_time`，程序拉取后在本地按时间范围过滤。
- 资源接口限制单文件不超过 100 MB，不支持部分卡片、合并转发子消息、表情包和防泄密资源。
- 本人发送的图片可归档；本人发送的普通文件当前只保留消息和资源元数据，不下载文件本体。其他人或机器人发送的普通文件仍受 100 MB、会话成员身份和防泄密限制。
- 被删除、撤回、超过租户保留期限或受历史消息可见性限制的内容无法补救性恢复。
- 知识库只保存 OAuth 用户当前可见的空间和节点；暂时不可见的旧节点会标记为 `missing`，不会因一次权限变化静默删除本地正文。
- 当前完整正文适配覆盖新版文档和普通文件；旧版文档、电子表格、多维表格、思维笔记、幻灯片及第三方组件只保存目录元数据。
- 知识库附件同样限制单文件不超过 100 MB；超限或受防泄密策略限制时，正文仍会保留并记录资源错误。
- 邮箱通道只覆盖 Mail OpenAPI 和当前 OAuth 用户可见的数据，不尝试从 IMAP 或飞书客户端私有数据库补齐；被删除、超出接口可见范围或受租户策略限制的邮件无法恢复。
- 邮箱手工同步默认按文件夹 ID 覆盖 7 个系统目录与 Mail OpenAPI 返回的全部自定义文件夹的全部可获取历史；每天 04:00 使用至少 2 天的重叠窗口，停更后自动扩展到最后完整同步之后的缺口。可用范围仍受租户保留策略、当前用户权限和 Mail OpenAPI 可见性约束；远端永久删除尚不会自动映射为本地删除或墓碑记录。

飞书接口参考：

- [获取会话历史消息](https://open.feishu.cn/document/server-docs/im-v1/message/list)
- [话题概述](https://open.feishu.cn/document/im-v1/message/thread-introduction)
- [获取用户或机器人所在的群列表](https://open.feishu.cn/document/server-docs/group/chat/list)
- [搜索消息](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/reference/im-v1/message/search)
- [获取消息中的资源文件](https://open.feishu.cn/document/server-docs/im-v1/message/get-2)
- [浏览器网页授权接入指南](https://open.feishu.cn/document/sso/web-application-end-user-consent/guide)
- [获取知识空间列表](https://open.feishu.cn/document/server-docs/docs/wiki-v2/space/list)
- [获取知识空间子节点列表](https://open.feishu.cn/document/server-docs/docs/wiki-v2/space-node/list)
- [获取新版文档纯文本内容](https://open.feishu.cn/document/server-docs/docs/docs/docx-v1/document/raw_content)
- [获取新版文档所有块](https://open.feishu.cn/document/server-docs/docs/docs/docx-v1/document-block/list)
- [飞书邮箱 Mail OpenAPI](https://open.feishu.cn/document/server-docs/mail-v1/user_mailbox)
- [获取邮箱文件夹列表](https://open.feishu.cn/document/mail-v1/user_mailbox-folder/list)
- [获取文件夹或标签中的邮件列表](https://open.feishu.cn/document/mail-v1/user_mailbox-message/list)
- [搜索邮件](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/reference/mail-v1/user_mailbox/search)

## 项目阶段

当前已经完成 macOS 上的聊天历史回溯、知识库新版文档与文件节点离线化，以及基于飞书 Mail OpenAPI 的第三条独立邮箱同步通道；聊天、知识库、邮箱分别执行每日增量同步。邮箱投入真实运行前，仍须先在飞书开放平台发布 `MAIL_SCOPES` 对应权限并完成 `mail-auth`，未授权的计划任务只会安全跳过。下一阶段若要面向任何 macOS、Windows 和 Linux 机器发布，应优先完成多平台凭据存储、锁、数据目录、资源路径、磁盘加密检查、后台任务安装器和 CI 测试矩阵，再发布新的平台支持声明。
