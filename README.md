# Dayboard

theProject 的 environment design 工具：晨间例程 + 握力趋势 + 定时弹窗提醒。
单文件 Python（tkinter），零额外依赖，**数据全部本地**，存在 `data/` 下，不出本机。

## 启动

- 后台静默启动（无黑框）：`pythonw dayboard.py`，或双击你自建的 `start_dayboard.vbs`。
- 调试时想看报错：命令行跑 `python dayboard.py`。
- 首次运行会自动生成 `config.json`（默认配置见 `config.example.json`）和 `data/`。

## 三个页面

- **今日**：先测握力（左/右手 kg）→ 列今日 to-do（可打勾、可删、回车添加，勾选即时存盘）→ 对照「昨日计划完成情况」回顾昨天 → 写今日意图 → `保存今日`。每次保存自动留旧版本到 `data/.backups/`。
- **握力趋势**：自动画出近 30 天曲线，左右手分开两条线（绿=左、橙=右），看你精神状态 / 悬垂训练的反馈闭环。
- **设置**：顶部「开机自启」卡片显示当前状态、一键开关；下面改晨间提醒时间、每周回顾时间、定时提醒（默认含 11:30「把手机丢出去」）。

## 定时提醒（"cron"）

app 内置调度器，到点弹窗：
- **晨间例程**：到点把"今日"页怼到你脸上，强制你先测握力再写计划。
- **11:30 把手机丢出去**：弹窗 + "5 分钟后再提醒"。文案直指物理动作。
- **每周回顾**：默认周日 20:00，弹出本周回顾 / 下周规划窗口。

> 关机错过也不怕：每次启动会把**当天、此刻之前、还没弹过**的提醒补弹一次（昨天及更早的不补）。

关闭主窗口 = **收进右下角系统托盘**（提醒继续）。双击托盘图标重新打开；托盘右键 → 退出，或菜单 `文件 → 退出` 彻底停止。

## 开机自启

**设置页第一张卡片**就是「开机自启」，会显示当前是开还是关，点按钮一键切换。
开启后会在 Windows 启动文件夹放一个 `Dayboard.vbs`，登录后自动后台启动。

## 可选集成（`secrets.json`）

复制 `secrets.example.json` 为 `secrets.json`（已被 `.gitignore`，永不入库）后填写：

- **AI 整理待办**：今日页 to-do 区的「✨ AI 整理」按钮 —— 随手敲一段话，Moonshot **Kimi K2.6** 把它拆成结构化待办自动加入。需填 `moonshot_api_key`（也可用环境变量 `MOONSHOT_API_KEY`）。
- **推送到 OpenClaw**：把 `openclaw.enabled` 设为 `true` 并填 VM 的 `ssh_host` / `ssh_user`，每次「保存今日」会**单向** SSH 推一份当日 Markdown 摘要到 VM 的 `remote_dir`，OpenClaw 助手即可看到当天上下文。复用免密 SSH，数据不出局域网；推送在后台进行，失败只记日志、不打断你。

## 依赖

- 必需：Python 3 + tkinter（Anaconda 自带）。
- 托盘图标：`pystray` + `Pillow`（已装；缺失时自动降级为最小化，不影响其它功能）。

## 数据

- `data/daily/YYYY-MM-DD.json` —— 每天的握力 / 计划 / 回顾 / 意图
- `data/weekly/YYYY-Www.json` —— 每周回顾
- `config.json` —— 提醒时间配置
