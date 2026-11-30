# 安装与运行

本仓库自有代码按 MIT 授权（见根目录 `LICENSE`），第三方抖音签名代码保留 Apache 2.0 许可及 NOTICE；许可范围见 `LICENSES/SCOPE.md`。

## 准备

目标电脑需要 Python 3.11 或更新版本、Node.js/npm、网络，以及用于登录的 Chrome 或 Edge。系统权限不足、浏览器缺失、平台验证码或手机扫码等情况，需要用户本人处理。**没有本机文件与命令执行权限的 AI 不能代替用户执行安装。**

Windows 建议使用 64 位 Python。项目固定依赖 `curl_cffi==0.17.0` 的已核对发行文件包含 Windows x64 和 ARM64 预编译包，没有发现 32 位 Windows 预编译包；32 位环境可能需要源码构建，其可用性尚未验证。发行文件核对不代表所有 Windows 环境均可安装。

提供一个或多个作者的完整主页链接或稳定 ID：同花顺使用 `user_code`，抖音使用主页链接中的 `sec_uid`。昵称、视频链接和短分享链接不是已验证的作者身份，请先确认，不要猜测。账号可配置在同一平台下，也可跨平台。无帖响应和身份未确认不能当作采集成功。

## 一条命令安装与启动

在仓库目录执行。把示例中的占位符替换为用户提供的真实主页或 ID；不同作者可重复 `--author`。`--target-dir` 必须是尚不存在的新目录，`--archive-dir` 为用户选择的本地归档；已有文件不会因为安装而主动清空。安装器会要求明确接受本项目许可（MIT），创建隔离运行目录、安装依赖、注册并启动当前登录用户的定时任务。抖音首次登录需要本机交互终端。本人在独立浏览器扫码，完成手机端要求的验证，确认网页已登录后，在原终端输入大写 `SAVE` 并回车。关闭窗口、取消输入或超时都会停止本次保存。

如果平台显示安全风险提示或访问拦截，停止当前登录或访问，按平台官方指引由用户本人处理；不要绕过拦截、自动重试或声称登录成功。处理完毕后，只有用户明确提出才重新检查。如果没有看到独立窗口，可以先查看 Chrome 或 Edge 的窗口列表；这不能保证窗口会自动显示。

macOS：

```sh
mkdir -p "$HOME/.local/share"
python3 tools/install.py \
  --target-dir "$HOME/.local/share/multi-author-monitor" \
  --archive-dir "$HOME/Desktop/作者内容归档" \
  --author 'douyin=抖音主页链接或sec_uid' \
  --author 'tonghuashun=同花顺主页链接或user_code' \
  --accept-license --activate
```

Windows PowerShell：

```powershell
$archive = Join-Path ([Environment]::GetFolderPath('Desktop')) '作者内容归档'
py -3 tools/install.py --target-dir "$env:LOCALAPPDATA\MultiAuthorMonitor" --archive-dir "$archive" --author 'douyin=抖音主页链接或sec_uid' --author 'tonghuashun=同花顺主页链接或user_code' --accept-license --activate
```

如果只监控一个平台，删除另一条 `--author`。默认只采集；明确需要虾推啥公众号时，在命令末尾加 `--xtuis`，按提示在本机隐藏输入 Token，或者用 `--xtuis-token-file` 指定已受限权限保护的本机文件。不要将 Token 写在命令行、聊天、仓库或日志中。`--skip-douyin-login` 仅供离线准备，跳过后不能宣称抖音已配置或采集成功。其他可用选项参见 `python3 tools/install.py --help`；Windows 使用 `py -3`。

去掉 `--activate` 可先看只读计划；`--prepare --accept-license` 只准备，不注册任务。出现失败时保留新目录供排查，不自动覆盖旧安装。macOS 与 Windows 都只在用户登录会话内运行；电脑休眠、注销、关机或断网时不能保证采集。默认间隔 5 分钟，网络和历史分页可能延迟，不是秒级实时。

使用同一会话的抖音作者共享访问状态。遇到需要人工核对的访问拒绝、验证页面或登录要求后，`maintain.py author-status` 会显示 `douyin_access.state = verification_required`。按抖音官方指引处理完，再由本人运行 `login-douyin`。限流期间状态为 `rate_limited`，`retry_at_unix` 是可再次请求的 Unix 时间戳。若服务端缺少有效等待时间，则使用 15 分钟。请求处理中可能短暂显示 `request_pending`。如果进程在收到并保存结果前中断，下次采集会暂停并提示人工核对。

### 继续未完成的安装

由本版安装器成功完成 `--prepare`，或依赖已安装但抖音扫码未完成时，可用原来的安装命令及相同的目录、作者和选项，将 `--prepare` 替换为 `--activate --resume`。如果原安装使用 `--xtuis`，继续时仍须指定 `--xtuis`，程序会保留并使用该安装中已保存的私有 Token；不要再次传入 `--xtuis-token-file`。默认端口可省略，若曾指定固定端口，继续时使用同一端口。继续安装不会覆盖归档、作者配置或已有任务。

若提示“会话已保存，但临时浏览器资料清理失败”，先关闭本次登录窗口并检查此次遗留的临时资料目录。清理完成后，用原参数和 `--activate --resume` 继续，安装器会沿用已保存的会话。

安装器只恢复带有本版私有恢复标记且代码、配置及依赖快照完整的本机目录，并在任务不存在、运行锁空闲时继续。旧版无标记目录、文件被修改、环境不完整或任务冲突时会拒绝继续；依赖安装中途失败或中断后若快照已变化，也会拒绝在原目录重试。保留这些文件用于排查，选择新的、尚不存在的安装目录重新执行安装；不要为重试而盲目删除原目录或用户文件。任务注册成功但首次立即运行失败时，应先检查新建任务状态，不要再次注册。

激活成功后，安装结果中的 `dashboard_url` 是本机阅读页面地址，只监听本机；默认自动选择可用端口。需要固定端口时可以指定 `--dashboard-port 端口号`，若端口已被占用，安装会停止而不会覆盖已有服务。页面可用、采集成功和微信到达是分别检查的结果。

## 后续维护

目标配置在安装目录的 `targets.json`；使用该安装目录中的 `targets.py` 增删作者，修改和发送使用同一把配置锁。例如：

```sh
python3 /安装目录/targets.py add --platform douyin --account-id '抖音主页链接或sec_uid' --name '作者显示名'
python3 /安装目录/targets.py list
python3 /安装目录/targets.py remove --platform douyin --account-id '抖音主页链接或sec_uid'
```

Windows 使用安装目录的 `.venv\Scripts\python.exe`。移除最后一个作者后采集和推送保持安静；移除完成前已经发出的消息无法撤回。

查看作者采集情况时，可运行安装目录中的 `maintain.py author-status`。默认只显示每个平台各状态的数量，不显示作者身份；如需辨认具体作者，由用户主动选择 `--local-details`。详情包含作者名称或 ID、上次尝试及成功时间、上次结果和历史分页状态，不含帖子正文、Cookie、Token 或异常原文。信息仅适合在本机查看，不要贴入公开聊天。

```sh
"/安装目录/.venv/bin/python" "/安装目录/maintain.py" author-status
"/安装目录/.venv/bin/python" "/安装目录/maintain.py" author-status --local-details
```

Windows PowerShell 使用安装目录的 `.venv\Scripts\python.exe`，例如 `& 'C:\安装目录\.venv\Scripts\python.exe' 'C:\安装目录\maintain.py' author-status --local-details`。尚无数据库或尚未尝试的作者显示 `pending`；超过 15 分钟的上次尝试标记为 `stale`。这些都是已记录的上次结果，近期成功也不能保证后台任务或平台此刻正常；被移除的作者不会列出。

如果先安装了同花顺、后来添加抖音作者，或者抖音会话过期，在已安装目录执行下列维护命令并自行完成扫码。登录窗口打开前，采集器会暂停使用该安装的抖音会话。取消或超时会保留旧会话文件，并让抖音采集保持暂停。完成官方验证、确认网页已登录并在终端输入 `SAVE` 后，采集器才会使用新会话。已收到的限流期限仍然有效。同花顺按原计划运行。下一轮可用 `author-status` 查看采集结果。

macOS（将 `/安装目录` 替换为实际安装目录）：

```sh
"/安装目录/.venv/bin/python" "/安装目录/maintain.py" login-douyin
```

Windows PowerShell（将 `C:\安装目录` 替换为实际安装目录）：

```powershell
& 'C:\安装目录\.venv\Scripts\python.exe' 'C:\安装目录\maintain.py' login-douyin
```

安装后也可启用或停用虾推啥；使用与上述登录命令相同的安装目录及 Python：

```sh
"/安装目录/.venv/bin/python" "/安装目录/maintain.py" enable-xtuis
"/安装目录/.venv/bin/python" "/安装目录/maintain.py" disable-xtuis
```

Windows PowerShell 使用 `& 'C:\安装目录\.venv\Scripts\python.exe' 'C:\安装目录\maintain.py' enable-xtuis`，停用时将最后的操作改为 `disable-xtuis`。启用时在本机安全终端隐藏输入 Token；也可加 `--xtuis-token-file` 指定权限受限的本机文件。首次启用或停用后重新启用时，仅从本机已有的记录中选择北京时间当天最新一篇作为基线，并保留已发送去重。存在发送中、结果未知等未处理事件时会阻止重新启用，不自动重发。停用会等待当前采集及发送操作释放锁，完成后不会开始新发送；此前已交给服务商的消息仍可能到达。如启用过程中断，推送会保持暂停；先执行停用并检查未处理事件，再按需重新启用。

如果某篇帖子已有分片发送，但本地内容后来变化，推送会因 `revision_conflict` 暂停，避免混发两个版本。以下命令列出仅含平台与脱敏标识的待处理项：

```sh
"/安装目录/.venv/bin/python" "/安装目录/maintain.py" list-revision-conflicts
```

如需在本机辨认具体帖子，由用户主动选择详情；它会显示来源原始发布时间（北京时间）、待处理分片数量，以及可安全读取时的本地标题和文件名，不显示正文或 Token。这些信息可能包含私人文件名或关注记录，请勿把详情贴入公开聊天。若详情标记 `ambiguous`，说明现有可见信息无法安全区分相关帖子，须先恢复可辨认的本地归档，不能盲目跳过：

```sh
"/安装目录/.venv/bin/python" "/安装目录/maintain.py" list-revision-conflicts --local-details
```

用户确认要放弃其中一篇帖子尚未发送的剩余分片后，用该命令输出的完整 `conflict_id` 指定它：

```sh
"/安装目录/.venv/bin/python" "/安装目录/maintain.py" skip-revision-conflict --conflict-id '完整冲突标识' --confirm-skip-remaining
```

Windows 使用前述安装目录的 `.venv\\Scripts\\python.exe` 和 `maintain.py`，操作及参数相同。AI 必须先向用户明确说明这是跳过该帖剩余内容，并取得对指定冲突的明确确认；不能自行逐项执行。此操作保留已发送分片及服务商事件，不补发被跳过的内容；还有其他冲突时仍会暂停。有发送中、结果未知、失败或等待回执的事件时必须先核对处理，不能通过此命令绕过。若原先已停用推送，处理后仍需按需重新启用。

每位作者有独立抓取状态。首页之后新增的缺页和未完成的旧历史各自保存断点。首页游标稳定且历史已补齐时，每轮只检查首页，约每 24 小时重新检查旧内容。首页采集、历史分页完成和微信服务商回执是不同结果。平台分页、置顶或中断可能导致连续性未确认，须报告而非声称抓齐全部历史。删除作者、未知原始时间、跨作者相同帖子 ID 及既有归档与来源不匹配时，保守保留已有文件、不冒认身份。既有归档缺少可验证的作者归属时可能需要人工检查，不能承诺自动无损迁移。

首次启用推送时，在各目标完成一轮采集尝试并同步本地归档后，仅从已有来源时间证据的本地记录中选择当天最新一篇。空响应或采集失败仍单独报告，不能当作成功，但不会一直阻塞其他作者；稍后恢复时，基线之前才发现的旧帖只存档、不补推。

查看任务和采集状态时只显示脱敏摘要，不输出 Cookie、Token、账号资料或帖子正文；不把“任务已注册”“服务商报告成功”当作“已采集齐/微信已读”。如果浏览器异常终止，检查私有 state 下 `.douyin-login-*` 临时目录是否需要清理；不要把 state、日志或归档上传公开仓库。

## 导出成一张网页

归档目录里的 Markdown 可以再合成一个可直接打开的单文件页面，给不熟悉 Markdown 的人看：

```sh
"/安装目录/.venv/bin/python" "/安装目录/export_html.py" --archive "$HOME/Desktop/作者内容归档"
```

也可以走维护命令（自动读取本安装配置里的归档目录）：

```sh
"/安装目录/.venv/bin/python" "/安装目录/maintain.py" export-html
"/安装目录/.venv/bin/python" "/安装目录/maintain.py" export-html --output "$HOME/Desktop/归档.html" --embed-images
```

输出默认为归档目录下的 `index.html`。可指定其他目录的 `.html` 或 `.htm` 文件，同名的既有归档导出页可以更新。无关文件、Markdown 原文及配图目录受到保护。跨盘导出配图或需要单文件转发时，使用 `--embed-images` 将配图嵌入网页，文件体积会随之增大。页面只读取已登记的归档 Markdown 与配图，不读取 state、Cookie 或 Token，也不发起网络请求。Windows 使用安装目录的 `.venv\Scripts\python.exe`。

## 验证

在隔离目录和空 HOME 中运行测试，不连接真实账号；缺失 Windows 机器时只能报告模拟结果。至少核验：多作者隔离与同 ID 冲突、分页中断续扫、移除作者与并发锁、原始发布时间与去重、私有 Cookie/Token 权限、安装器计划和回滚。真实平台登录、源站访问和微信公众号送达需要在用户授权环境中单独实测，不能把本仓库测试结果冒充实机验收。

Windows 实机验收还应检查包含空格和中文的安装及归档路径、两个计划任务 XML 的实际导入和运行、登录会话内定时采集、后台重启后的状态与私有目录权限。仅在确认用户选择的本机环境可用并核验后报告结果。

### Windows 临时任务实机检查

Windows 已有 Python、Node.js/npm 和网络时，可在仓库根目录执行下列命令；传入选项表示接受本项目许可。它会联网下载公开依赖，在私有临时目录注册两个当前用户任务，用合成作者验证计划任务、本地页面和无会话时的首轮错误状态；不会登录平台、读取其他安装的 Cookie 或 Token，也不会发送微信。验证不代表真实账号采集、扫码或微信投递成功。

```powershell
py -3 tools/windows_smoke.py --accept-license
```

脚本只尝试清除经任务名称、当前用户 SID 和唯一执行命令核验属于本次测试的任务，并在完整成功且检查进程退出后清理临时文件；安装失败或超时、查询失败、任务导出与预期不一致、链接或清理不确定时会保留临时证据，并显示系统临时目录中的随机目录名供排查。任务查询与删除不是原子操作，无法排除并发更改；不要随意删除身份不明的任务。Windows 调度器可能规范化导出身份，或依赖目录含链接，脚本会保守保留而非保证自动清理。

2026-11-28 在一台 Windows 机器上通过临时安装、计划任务、本地页面、模拟无 Cookie 采集及自动清理验收；未验证真实抖音登录、真实作者采集或微信推送。这一结果不能代表所有 Windows 配置均可用。

### 可复制的隔离测试命令

从仓库根目录运行相应系统的命令。脚本在系统临时目录创建独立虚拟环境、空 HOME 和临时环境变量，先从包索引安装 `requirements.txt`，然后测试安装器及采集核心；Node.js 不可用时相关测试会标记跳过。测试使用模拟数据、临时文件及本机回环连接，不登录账号、不请求真实平台或发送微信。依赖安装需要联网；完成后临时目录自动清理。模拟测试不能代替真实账号采集或微信送达的验收。

macOS：

```sh
python3 tests/run_isolated.py
```

Windows PowerShell：

```powershell
py -3 tests/run_isolated.py
```

测试通过仅证明上述隔离场景，不能证明作者主页可访问、登录成功、历史已完整或微信已收到消息。
