<div align="center">

# 🌾 omni-glean

#### 盯着几个作者，把他们在同花顺和抖音发的帖子，自动存成你电脑里的 Markdown

[![License](https://img.shields.io/badge/License-MIT-3B82F6?style=for-the-badge)](./LICENSE)
[![Python](https://img.shields.io/badge/Python-3.11%2B-F59E0B?style=for-the-badge)](https://www.python.org/)
[![免费](https://img.shields.io/badge/%E5%85%8D%E8%B4%B9-0%E5%85%83-10B981?style=for-the-badge)]()
[![平台](https://img.shields.io/badge/macOS-%E2%9C%93-3B82F6?style=for-the-badge)]()
[![Windows](https://img.shields.io/badge/Windows-%E5%AE%9E%E6%B5%8B%E4%B8%80%E5%8F%B0-F59E0B?style=for-the-badge)]()

</div>

## 为什么有这个东西

我盯的那几个人，一个在同花顺写长文，一个在抖音发短评。每天切两个 App 翻一遍，翻完就忘，想找上个月那篇还得靠回忆。

也试过现成的采集工具：要么是"全平台无差别爬虫"，抓一堆我不要的；要么得把账号 Cookie 传到别人服务器上，我不敢；还有一类必须一直挂着某个 AI 窗口才跑。

我要的其实就三件事：**点名几个作者** → **每 5 分钟自动存一份 Markdown 到我桌面** → **有新帖推我微信一下**。于是有了这个。

## 它跟"通用爬虫"不是一类东西

| | 市面上的通用爬虫 | **omni-glean** |
|---|---|---|
| 抓谁 | 全平台、全站扫 | **只抓你点名的那几个作者** |
| 数据去哪 | 常要上传到服务端 | **只落在本机 Markdown** |
| 怎么认人 | 按昵称、关键词猜 | **只认 `user_code` / `sec_uid`，猜不到就报错** |
| 推送 | 有 | **可选，默认关；Token 只在你本机** |
| 历史 | 号称"全部抓完" | **不承诺；分页断了就说"未确认"** |

## 它怎么跑

![流程总览](docs/flow.png)

一张图看完全流程，拆开是五段：

1. **安装（一次性）**：`tools/install.py` 校验作者身份 → 建独立目录装依赖 → 写 `targets.json` → 抖音本人扫码 → 注册后台任务
2. **采集（每 5 分钟）**：`multi_monitor.py` 先抓每位作者的首页，按断点补历史，每轮每人最多再抓两页，**回包里的作者 ID 对不上就整页拒收**
3. **归档**：`archive_md.py` 写 Markdown + 图片本地缓存，`change_tracking.py` 记修订（不覆盖你的手改）
4. **推送（可选）**：只有显式开 `--xtuis` 才走；必须有**来源原始发布时间 + 完整时区**，只看北京时间当天
5. **运维**：`targets.py` 增删作者、`maintain.py` 看状态 / 重登 / 开关推送

## 📦 安装

macOS：

```sh
python3 tools/install.py \
  --target-dir "$HOME/.local/share/omni-glean" \
  --archive-dir "$HOME/Desktop/作者内容归档" \
  --author 'douyin=抖音主页链接或sec_uid' \
  --author 'tonghuashun=同花顺主页链接或user_code' \
  --accept-license --activate
```

Windows（PowerShell）：

```powershell
$archive = Join-Path ([Environment]::GetFolderPath('Desktop')) '作者内容归档'
py -3 tools/install.py --target-dir "$env:LOCALAPPDATA\OmniGlean" --archive-dir "$archive" --author 'douyin=抖音主页链接或sec_uid' --author 'tonghuashun=同花顺主页链接或user_code' --accept-license --activate
```

`--author` 可以重复传入；只监控一个平台就删掉另一条。想先看它打算干什么，去掉 `--activate` 只打印只读计划。需要微信就在末尾加 `--xtuis`，Token 会要求你在本机隐藏输入。

## 🚀 三步开始

1. 准备：Python 3.11+、Node.js、Chrome 或 Edge
2. 跑上面那条命令
3. 在本机终端运行安装命令。抖音窗口打开后，本人扫码并完成官方验证。手机提示风险时，关闭登录窗口。确认手机已批准、网页已登录后，回到终端输入大写 `SAVE` 并回车。

## 📄 再导出成一张网页

Markdown 是给你自己翻的；想给家里人看、或者想一眼扫完所有作者的时候，还有个导出：

```sh
"/安装目录/.venv/bin/python" "/安装目录/export_html.py" --archive "$HOME/Desktop/作者内容归档"
```

装完之后也可以用维护命令：`maintain.py export-html`。

生成的是归档目录里的 `index.html`，**双击就能打开，不用服务器、不联网**。

![导出页预览](docs/export-preview.png)

点左侧日期，只那一天；地址栏会带上 `#2026-11-28` 这样的锚点，收藏或发给别人就能直接落到那天：

![按日期查看](docs/export-day.png)

页面上：

- 每篇都带作者、平台、原始发布时间（没时间就明确写"未知发布时间"，不猜）、标题、正文、本地配图、原文链接
- **左侧日期栏**：按天列出（带当天篇数），点哪一天就只看那天的采集；所有日期之外还有一条"未知时间"单独归类
- 顶部一键按作者 / 平台筛选，输入框实时搜标题和正文，可按发布时间或更新时间排序
- 点缩略图看大图，`←` `→` 翻页，`Esc` 关；深浅色一键切换，记住你的选择
- 想整个发给别人：加 `--embed-images`，配图会内嵌成 base64，真正一个文件带走（体积会变大）

> 页面是脚本按归档现算的，**不包含任何 Cookie、Token 或运行状态**；`index.html` 只是给你看的一个快照，删了下次导出会重新生成。

## ⚠️ 几个实话

| 坑 | 表现 | 怎么办 |
|---|---|---|
| 抖音要求验证 | 使用同一会话的抖音作者全部暂停 | 在抖音 App 内处理提示，完成后运行 `maintain.py login-douyin` 并确认保存 |
| 抖音限流 | 后台等待服务端指定的期限 | 用 `maintain.py author-status` 查看等待状态。缺少有效等待时间时，默认等 15 分钟 |
| 不是实时 | 5 分钟一轮，还会被网络和分页拖慢 | 别指望秒级 |
| 抓不齐历史 | 平台置顶、分页会断 | 它会说"未确认"，不会假装抓完 |
| 同花顺正文 | 列表接口给多少就是多少 | 全文完整性取决于平台 |
| 微信送达 | 服务商说成功 ≠ 你真收到 | 结果不明就停下等你核对，不自动重发 |
| 首次开推送 | 不会把历史全推一遍 | 只拿当天最新一篇当基线，之后才推新帖 |

## 🔒 安全边界（说人话）

- 只监听 `127.0.0.1`，不开公网端口，别人扫不到你的看板
- Token / Cookie 只存在本机私有文件，不写命令行、不进日志、不上传
- 不读你日常浏览器的 Cookie，抖音登录在独立资料目录里
- 这是抓取类工具：请遵守平台条款和当地法律，别拿去大规模扫

## 🛠 自己改、自己打包

- 增删作者：`targets.py add / list / remove`（改用安装目录里的那份，和发送共用一把配置锁）
- 查状态：`maintain.py author-status`（默认只给数量，加 `--local-details` 才显示作者身份）
- 打发布包：`python3 tools/build_release.py --output ../omni-glean.zip`，包内自带 `SHA256SUMS` 可逐文件校验

## 🧪 CI 跑到哪一步（别误会）

每次推送，GitHub Actions 在 macOS 和 Windows（Python 3.11 / 3.13）上都会：

1. 构建发布包
2. 校验包内 `SHA256SUMS` 与文件安全（路径、链接、重复项）
3. 解压到临时目录

然后：

| 平台 | 隔离测试套件 |
|---|---|
| macOS 3.11 / 3.13 | **运行完整隔离测试套件** |
| Windows 3.11 / 3.13 | **只构建+校验，不跑套件** |

Windows 这里不是省事：安装器的 `--prepare` 要求"私有目录 ACL 可验证"，而托管 runner 的临时目录继承了 `Administrators`/`Users` 的 ACE，**连准备阶段都过不去**（实测：失败集中在安装类用例，其余用例是好的）。与其把断言改松，不如把边界写清楚。

完整的 Windows 套件我在真实桌面上跑过：**88 个用例全过，13 个跳过**（跳过的是依赖私有临时目录的用例，`tests/private_acl.py` 会在条件不满足时显式跳过并说明原因）。你换了 Windows 机器想自己验一遍：

```powershell
py -3 tests\run_isolated.py
```

## 🌟 关于

这东西是给我自己盯几个作者写的，坑都是我真踩过的。现在是 MIT——你爱怎么改怎么改，商用也行。有想法、或者踩了新坑，Issues 里说一声。

<div align="center">

[MIT License](./LICENSE) · 自由使用 / 修改 / 再分发 · Made by [@iTrimut](https://github.com/iTrimut)

</div>
