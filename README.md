# EU4 自动化测试工具（eu4-test-runner）

> [!WARNING]
> **项目状态：未完成的实验性半成品（WIP / Prototype v0.1.0）**  
> 本仓库是针对《欧陆风云 IV》Windows 私有桌面自动化测试、录屏观战与 AI 代玩验证的实验工程，**远未达到开箱即用的成品工具标准**。使用或参考前请务必了解以下局限。

## ⚠️ 已知缺点与当前局限（诚实披露）

1. **环境耦合极重、复现门槛高**：强依赖 Windows、已登录且运行中的 Steam、特定版本 **EU4 1.37.5** 及对应版本 **EU4 Harmony 0.3.2** 源码手工打补丁编译 `eu4_harmony_core.dll`，无法脱离本地私有游戏基准一键运行。
2. **私有桌面与 Direct3D 9 渲染链路脆弱**：虽已修复典型加载帧停滞，但跨显卡驱动、窗口分辨率或游戏弹窗变化仍可能导致画面采集停顿或输入失焦；且后台运行完整 EU4 实例会显著占用本机内存与磁盘空间。
3. **AI 长程战略推进稳定性不足**：实机 30 分钟与 60 分钟奥斯曼对照复盘显示，AI 代玩在前半段偶发节奏退步、超时需从最近月档重演恢复，且对非预设复杂突发事件仍需人工审批（`question-pending.json`）兜底。
4. **部分录屏/观战代码处于实验态**：1080p 私有游玩回放与观战服务位于 `trials/presentation/` 实验目录，工程抽象与异常处理尚不完善；AI 高光功能当前仅硬绑定特定 CLI（CodeBuddy），缺少多模型通用抽象层。
5. **配置与路径管理偏手工**：依赖人工维护 `config.local.json`、`media.local.json` 与 `EU4_HARMONY_CLI` 环境变量，缺少向导式初始化与完整异常诊断提示。

---

在 Windows 私有桌面运行《欧陆风云 IV》，通过结构化动作、真实存档和 JSON 回执复核结果。首个用例是苍龙大明非铁人开局的月度计数，另提供固定脚本与 CodeBuddy 使用同一接口的建工坊对照。观战和媒体留存按局启用。

## 环境与私有基准

需要 Windows、Python 3.12 或更新版本、已登录且正在运行的 Steam、与游戏版本匹配的 [EU4 Harmony 0.3.2](https://github.com/KisinTheFlame/eu4-harmony/releases/tag/v0.3.2)，以及现有、可启动的苍龙测试播放集。当前随附补丁与实机验收针对 EU4 1.37.5。

1. 将 [本机配置样例](config.example.json) 另存为 `config.local.json`。填写日常游戏、日常用户资料以及独立的跑次根目录。
2. 在跑次根目录中登记一套已有的私有基准。基准目录名采用 `YYYYMMDD-HHMMSS-harmony`，内含 `runtime/` 和 `profile/`。`runtime/` 是带有 Harmony 的既有私有游戏目录。其 `eu4.exe`、`version.dll`、`steam_api64.dll`、`eu4-harmony/eu4_harmony_core.dll` 参与指纹校验。
3. 在基准的 `profile/` 中保留窗口化的 `settings.txt`、启用 `mod/canglong_test.mod` 的 `dlc_load.json` 和现有的苍龙测试模组。描述符的 `path` 指向同一基准的 `profile/mod/canglong_test`。月度测试使用非铁人、月度自动存档和压缩存档。
4. 设置 `EU4_HARMONY_CLI` 为本机受信的 CLI 完整路径，再登记并检查基准。登记过程只计算指纹。可用 `--seed-save` 将已核对样例中的 DLC 清单一并固定。

~~~powershell
python -m pip install .
$env:EU4_HARMONY_CLI = 'D:/example/harmony/eu4-harmony.exe'
$baseline = 'D:/example/EU4TestRuns/20260101-120000-harmony'
python -m eu4_test.shared_runtime $baseline
python -m eu4_test doctor --config config.local.json --json
~~~

普通运行期间可继续使用宿主电脑。需要对照空闲宿主的全程采样时，使用 `--require-idle-host`。每轮复用同一套游戏和模组，派生独立的用户配置、日志和证据。工坊起点使用同卷硬链接。私有运行器在确认退出后清理可回收的试验缓存，始终按先预览、后明确应用的方式执行历史目录去重。临时游戏会占用 EU4 自身所需的内存。

## 固定用例与可选代玩

~~~powershell
python -m eu4_test run canglong-monthly-pulse --config config.local.json --json
python -m eu4_test replay 'D:/example/EU4TestRuns/20260101-123000-harmony' --json

$seed = 'D:/example/EU4TestRuns/20260101-123000-harmony/saves/ming.eu4'
python -m eu4_test.workshop_runner --config config.local.json --reuse-runtime $baseline --seed-save $seed --mode pair
python -m eu4_test.workshop_replay 'D:/example/EU4TestRuns/20260101-130000-harmony'
~~~

存在多套基准时，用 `--reuse-runtime` 明确选择。工坊种子需要已暂停的大明非铁人存档、行政科技至少 6 级，并能建工坊。`--mode fixed` 使用固定优先级，`--mode ai` 使用已配置的 Windows CodeBuddy CLI。`--mode pair` 在同一基准上分别跑固定、AI 和无操作对照，保存省份、建造队列、成本和国库。AI 用 JSON 提案选择候选省份，动作层核对所有权、可建性、资金、重复建造与结果。回执保留简短选择理由、实际动作、报错与结果。

主用例的退出码为 `0` 通过、`1` 断言失败、`2` 环境或运行失败、`3` 证据不足。运行时看 `run.log` 与持续更新的 `result.json`，结束后可重新解析 `saves/` 下的真实存档。只有已核对的苍龙唯一事件选项会自动执行。其他事件在跑次下生成 `question-pending.json`，可以通过写入 `question-approved.json` 核对后继续，字段为 `question`、`option` 和 `basis`。

## 只读观战与录屏

在匹配游戏版本的 Harmony 源码树中应用 [私有渲染补丁](patches/harmony-private-render.patch)，构建本机画面 core。使用苍龙且遇到 Harmony 文本词法器兼容问题时，再应用[苍龙文本兼容补丁](patches/harmony-canglong-lexer-compatibility.patch)。Harmony 补丁沿用[上游 MIT 许可](patches/HARMONY-LICENSE.txt)。

~~~powershell
$patch = 'D:/example/eu4-test-runner/patches/harmony-private-render.patch'
git apply $patch
cargo +stable build --locked --profile player -p eu4-harmony-core
~~~

默认关闭观战、录屏和 AI 高光。复制 [媒体配置样例](media.example.json)，为本局开启所需的开关。观看只需启用 `watch`。录屏或高光需要可选的 FFmpeg 依赖，随 `.[media]` 安装。启用 AI 高光时，当前实现只把一条候选游戏事件的结构化摘要交给 CodeBuddy，由它判断是否保存。游戏画面留在本机。

~~~powershell
python -m pip install '.[media]'
$core = 'D:/example/harmony/target/x86_64-pc-windows-msvc/player/eu4_harmony_core.dll'
python -m eu4_test run canglong-monthly-pulse --config config.local.json --media-config media.local.json --capture-core $core --json
~~~

游戏进入战役后，可自行打开当前跑次 `media.json` 或 `run.log` 中的回环地址。页面只读取游戏画面。游戏暂停时画面可保持不变。游戏结束后地址失效。

- `record` 独立决定是否保留当局录像。范围可设为 `{"type":"all"}`、`{"type":"seconds","start":0,"end":30}`、`{"type":"game_date","start":"1444.12.1","end":"1445.2.1"}`，或 `{"type":"phase","name":"ai"}`。阶段名称还支持 `advance` 和 `fixed`。
- `ai_highlights` 是本局单独授权。事件及片段都受同一个范围约束。高光只在模型选择且获得可核对的变化画面后写入。
- `fps` 支持 1 或 2。素材是 800×450 左右的游戏过程复盘，适合筛选与剪辑参考。每局 `max_seconds` 最多 300，`max_mib` 最多 48。常规录像和高光共用容量上限。
- 结束后检查 `media.json` 引用的 `recording.mp4` 或 `highlight.mp4`、文件指纹、采样日期区间和高光决定。媒体处理只读私有游戏的像素，不包含用户桌面、麦克风或游戏声音。

## 治国方法与 AI 接手

[EU4 治国与代玩 Skill](.agents/skills/eu4-country-play/SKILL.md) 提供跨国家治国流程、奥斯曼实机案例和从指定存档启动并继续操作的命令。将 Skill 路径、存档、阶段目标交给新 AI，即可按同样的方式读局势、操作、核验并保存交接。

## 1080p 私有游玩回放

`trials/presentation/` 支持 90 秒试片及 30 分钟原版中文奥斯曼游玩录像。游戏内通过鼠标、键盘和菜单操作。固定本机入口 [只读观战](http://127.0.0.1:5042/) 可在直播和历史录像之间切换。历史影片支持跳转、按片分享本机地址和刷新后继续选择。游戏结束后观战服务继续运行。

从项目目录用当前 Python 环境的 `pythonw.exe trials/presentation/viewer.py` 启动固定入口。实机依赖、操作方法与验收见 [私有录屏游玩试片](docs/exec-plans/私有录屏游玩试片.md)。

## 回归与存储

~~~powershell
python -m unittest discover -s tests
python -m eu4_test.storage 'D:/example/EU4TestRuns' --keep 20260101-120000-harmony
~~~

历史去重入口接受命名为 `EU4TestRuns` 的专用目录。去重预览可配合 `--apply` 执行。复用基准会自动跳过。去重后的历史硬链接用于归档。日常配置指纹、不同阶段采样与进程退出记录都保存在本机跑次中。

[EU4 快批次](.agents/skills/eu4-country-play/references/快速批次.md) 可把一组有确定条件的操作提交给本地持久连接。遇到游戏事件、条件不符或截止时停步，每条结果进入跑次回执。
