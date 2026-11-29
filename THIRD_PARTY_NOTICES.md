# 第三方代码与许可

本仓库自有代码与文档按根目录 [MIT](./LICENSE) 授权。第三方组件保留其各自许可，MIT 不覆盖、也不撤销其权利人授予的权利。

## Apache-2.0 抖音签名实现

`implementation/monitor/dtk/signing/native/abogus.py` 和 `sm3.py` 是来自 [Evil0ctal/Douyin_TikTok_Download_API](https://github.com/Evil0ctal/Douyin_TikTok_Download_API) 固定提交 `ed4ec42534b1194f8d8c18be7b4ba493334f5321` 的未修改文件。上游著作权归 Evil0ctal 与贡献者；版权声明见 [原始 NOTICE](LICENSES/Evil0ctal-NOTICE.txt)，许可全文见 [Apache License 2.0](LICENSES/Apache-2.0.txt)。源码与文件哈希见 `implementation/monitor/dtk/UPSTREAM.md`。

原始 NOTICE 提到同目录的 `LICENSE`；在 `LICENSES/` 中，对应的许可全文文件名为 `Apache-2.0.txt`。组件目录中的原始 NOTICE 及同目录 LICENSE 也一并保留。

`implementation/monitor/douyin_signer_apache.py` 是本项目的适配层，按项目自有代码的 MIT 许可授权。

## 未包含的旧签名组件

本项目历史开发副本曾使用 `vendor/mediacrawler_douyin.js`（随附非商业学习许可，文件头另引用其他上游来源）。该文件的公开再分发授权与完整权利链未确认，**不在本仓库内，也不得重新加入**。抖音签名现由上面的 Apache-2.0 实现承担。

## 独立安装的依赖

Node.js 及 `puppeteer-core` 的依赖信息以 `implementation/monitor/package.json` 和 `package-lock.json` 为准；Python 依赖以 `implementation/monitor/requirements.txt` 和实际安装包所附许可证为准。`node_modules`、依赖发行包和用户账号数据不属于本项目源码。
