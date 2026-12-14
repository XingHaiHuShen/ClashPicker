# ClashPicker

给 Windows 上的 Clash Verge Rev 增加一次真实下载检查。它在现有自动选择组中比较主站延迟和文件下载速度，默认用于 GitHub，保留原来的手动选择入口。

GitHub 仓库页面能打开时，README 里的图片仍可能下载到一半就断开。Mihomo 的 [URLTest](https://github.com/MetaCubeX/mihomo/blob/v1.19.33/adapter/adapter.go#L218-L276) 发出 HEAD 请求，只检查响应头。ClashPicker 额外下载一张来自 [OpenCV 固定版本](https://github.com/opencv/opencv/blob/71d3237a093b60a27601c20e9ee6c3e52154e8b1/samples/data/smarties.png) 的约 89 KiB 图片，跟随 GitHub 到原图域名的跳转，核对 HTTP 200 和 SHA-256。

## 开始使用

需要 Windows、Python 3.11 以上版本、系统自带的 curl.exe 和 Clash Verge Rev。已在 Mihomo v1.19.33 上验证。使用规则模式，现有配置需要满足以下条件。

- 外层为 `select`，当前选中内层的 `url-test`。默认组名分别为 `GitHub` 和 `GitHub自动选择`。
- 自动组引用有本地 YAML 缓存的 `proxy-providers`，并定期进行主站测速。GitHub 示例使用 `https://github.com/robots.txt`，每 120 秒检测一次。
- 适用于可以独立连接的节点。支持名称前后缀和常用正则改名，暂不支持链式代理或覆盖连接参数的订阅。

在脚本目录打开 PowerShell，先安装依赖。

```powershell
python -m pip install -r requirements.txt
```

在同目录新建 `config.local.json`，把内核路径改成你电脑上的实际位置。这里也可以覆盖 [config.json](config.json) 中的其他选项。

```json
{
  "core": "C:/Program Files/Clash Verge/verge-mihomo.exe",
  "group": "GitHub",
  "auto_group": "GitHub自动选择"
}
```

先试跑一轮，确认能看到候选节点和下载耗时，再启动。

```powershell
python clashpicker.py --dry-run
python clashpicker.py
```

前台按 Ctrl+C 停止。想在后台运行，可用 `pythonw clashpicker.py` 启动，再用 `python clashpicker.py --stop` 停止。每个目录只运行一个实例。编辑配置后重启生效。

## 如何选节点

1. 每 5 分钟读取自动组最近三次主站测速记录。跳过最新测速失败、超过 7 分钟没有记录或正在冷却的节点，取延迟中位数最低的 3 个，并加上符合条件的当前节点。
2. 为这些候选临时启动一个仅监听本机的独立内核。每个节点最多用 6 秒下载验证文件。失败后再试一次，两次都失败就跳过 15 分钟。若全部失败，先交回原生自动选择，1 分钟后尝试其他候选。
3. 按 `0.4 × 主站延迟毫秒 / 100 + 0.6 × 下载耗时毫秒 / 1000` 计算分数，越低越好。当前节点通过检查时，候选分数至少低 25% 才切换。
4. 仅在内层组设置优选。外层切到手动节点时暂停，切回自动组后继续。其他服务可以改组名、`probe_url` 和 `sha256`，选用内容固定、无需登录且小于 1 MiB 的 HTTPS 文件。

## 运行与退出

- 日志和冷却记录保存在 `runtime/`，其中包含本地节点名。只通过本机命名管道连接 Clash Verge，候选配置通过标准输入交给临时内核。脚本不会把订阅配置写入项目或修改原订阅。
- 每轮成功下载 3–4 次，连续运行 30 天的图片流量约 2.4–3.2 GB，另计重试、协议开销和线路倍率。检查成功只代表该文件在当时可下载。
- Mihomo 会缓存优选。请在 Clash 运行时正常停止脚本以释放优选。若脚本意外退出，重新打开 Clash 后，在原目录执行 `python clashpicker.py --stop` 即可清理本程序留下的选择。
