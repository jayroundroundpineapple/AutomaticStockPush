# AutoPush 股票监控

AutoPush 汇总 A 股公告、股东增减持、龙虎榜、大宗交易和 ETF 份额，也跟踪美股 SEC 披露、ARK 交易与持仓，以及六个指数或 ETF 的回撤。项目使用 Python 3.12，保留个人版、SaaS 和 8 个 GitHub Actions 工作流。

## 先用归档试用投资工作台

在 Mac 上双击 **离线试用投资工作台.command**，也可以在项目根目录运行 `python3.12 -m src.admin --offline`。终端会打开仅在本机可用的地址，按 Ctrl+C 关闭。离线试用无需订阅、数据库和密钥，独立保存自选草稿，禁用证券目录联网、远端同步和发布。点「打开原文」会由浏览器访问对应外部网站。

1. 在「今日关注」切换持仓、自选、风险、修订或未读。事件日和收录日分列。点开事件可以查看原文、上个版本、排序依据和按当前规则推演的快讯路径。「回放至」仅显示截至所选北京时间可见的证据，持仓、自选和已读标签仍用当前值。
2. 在「监测状态」检查报价、公告来源与分片回执。旧归档缺少逐项凭证时保留待核验。渠道受理无法证明收件人已阅读。
3. 「我的组合」支持手录或先预览 UTF-8 CSV，再确认写入。持仓表头为 `market,symbol,quantity,cost,currency,group`，价格表头为 `market,symbol,date,close,currency,basis`。使用 `cn` 配 `CNY`、`us` 配 `USD`。日期为 YYYY-MM-DD，价格口径选 `raw` 或 `adjusted`。同一证券数量与单位成本整体替换，价格按证券和日期替换。支持撤销最近一次导入。持仓不自动加入扫描名单。
4. 「指数观察」显示档位、趋势、提醒历史及下一次核对条件。数据过期会标注。个人观点、反证和复查日期在事件详情记录。「研究复盘」用手动导入的两组同口径收盘价计算相对表现。起点为首次可见之后首个完成的收盘，比较随后 1、5、20 个交易日。样本不足、缺价格或口径不一致会单列。
5. 研究档案默认放在 `~/.autopush/research/<工作目录摘要>/research.json`，可用 `--research-dir` 指定私人目录。文件仅限当前系统用户访问，内容为明文。避免放入仓库或共享盘。支持本机导出和确认清空，已导出副本需另行管理。研究数据不发送给模型、通知渠道或运营后台。

阅读[重构验收报告](docs/重构验收报告.md)、[SaaS 投递核对](docs/SaaS投递恢复.md)及[后台操作说明](docs/自选股后台.md)。当前为开发候选版本，生产启用需另行确认。

## 通知里怎么看时间

| 数据 | 通知里显示的时间 |
| --- | --- |
| A 股大宗交易 | 逐笔列交易日、买卖席位、成交价与金额。来源只提供日期时，标注具体时刻未披露。 |
| 龙虎榜 | 单日榜列交易日，多日榜列统计截止日和上榜原因。买入额、卖出额和净额沿用同一统计口径。 |
| 股东增减持、公司公告 | 增减持列起止日和公告日。公告另列可核实的公开展示时间。 |
| SEC、ARK | Form 4 列每笔交易日和独立的 SEC 披露记录；Form 144 列拟售日。13F 列报告期末，持仓快照列两次日期，ARK 有交易披露时列买卖方向和交易日。 |
| 指数和 ETF | 行情列截至日，估算申赎列份额比较区间；缺少基准或来源过期会在报告中说明。 |

A 股晚报和盘中快讯会在微信正文先给出买卖方向、信号偏利好或偏利空的理由，以及需要继续观察的情况。双边均为机构的大宗交易会写明席位之间换手，龙虎榜净额限于上榜席位。金额、参与方、日期与原文由采集记录提供；Gemini 或 DeepSeek 根据这些记录撰写解读。未能取得有效模型结果时，首屏会标明“规则解读”。完整报告保留逐项证据。

## 管理自选股

正式管理时在本项目目录运行 `python3 -m src.admin`，选择「自选与提醒」。该模式保留发布到远端分支的能力。A 股可输入六位代码或中文简称，美股可输入 Ticker，例如 `AAPL` 或 `BRK.B`。新增时默认进入日报，可为每只证券单独开启紧急提醒。[自选股后台说明](docs/自选股后台.md)

## 美股阈值监控（NVDA / 科技股 / QQQ / VOO / ANT）

`config/market_radar.json` 配置监控宇宙与阈值：核心 NVDA、科技股篮子（AAPL/MSFT/GOOGL/AMZN/META/AVGO/TSLA/AMD/TSM/MU）、QQQ/VOO/SMH，以及 ANT（Anthropic，通过 ARK ETF 每日持仓变动监控）。美股盘中每 10 分钟与早报扫描会刷新 `state/market_radar.json`；触发日内涨跌 ±%、5 日涨跌 ±% 或 52 周回撤新档位时走快讯通道推送（同标的同类型每日只提醒一次，首次运行只记录基线不补推）。ARK 某只 ETF 若对几乎全部持仓做同幅变动（如全组合约 -0.47%），会被识别为「全组合等比例调仓」：相关信号、ANT 快讯与 AI 早报摘要会注明这只是组合层面微调而非针对单只标的的定向看空/看多，幅度明显偏离的标的（如约 2 倍）才作为例外单独提示。盘中轮次不重拉 ARK 持仓，控制台沿用最近一次早报的 ANT 快照。在 SaaS 控制台（`python3 -m src.saas.web_portal`）的「市场监控」页可查看最新快照、今日告警与 ANT 持仓。

## 运行和验证

```sh
# 按当前来源读数生成预览，仅输出到终端
python3 -m src.cn_main --mode daily --ignore-seen --dry-run --no-llm
python3 -m src.main --mode daily --lookback-days 3 --ignore-seen --dry-run --no-llm
python3 -m src.dca_monitor --mode weekly --dry-run

# 本机已有模型密钥时，生成一份真实 AI 预览并保留现有投递状态
python3 -m src.cn_main --mode daily --ignore-seen --dry-run --require-ai

# 查询状态和最近七天运行质量
python3 -m src.delivery cn
python3 -m src.health --days 7

# 在临时副本中运行离线用例，另做旧文件回退及静态入口核对
python3.12 -B tests/run_offline.py
python3.12 -B tests/verify_snapshot.py
python3.12 -B tests/verify_surface.py
```

订户自动投递可由 GitHub Actions 和现有 Supabase 承担。部署前请先阅读[云端切换与验收](docs/云端切换与验收.md)。启用后，以 `cloud / scheduler` 心跳检查调度状态。旧电脑的 `primary` 心跳不再决定任务领取。

上述行情预览仍会访问供应商。无网络试用请使用顶部的离线入口。Actions 包括 A 股盘中与晚报、美股盘中与早报、指数监控，以及 13F、SaaS 哨兵和收盘回执，详见 [.github/workflows](.github/workflows)。个人版的每个市场独立排队，采集任务先写事件和待发记录，成功推送这些状态到 Git 后才联系通知渠道。每次外发前和拿到回执后分别写回。跨市场同时运行可合并各自的文件，同市场发生远端竞争时任务中止并等待从最新状态重跑。

## 渠道和归档设置

在 GitHub Actions Secrets 或本机环境中配置所用密钥。PushPlus 用 `PUSHPLUS_TOKEN`，企业微信或飞书可用 `WECOM_WEBHOOK_URL`、`FEISHU_WEBHOOK_URL`，并兼容 `FAST_WEBHOOK_URL`。Bark 和 Telegram 可用于快讯。美股数据可配置 `SEC_USER_AGENT`、`FINNHUB_API_KEY`，收盘价使用 `TIINGO_API_KEY`。AI 解读可配置 `GEMINI_API_KEY`、`DEEPSEEK_API_KEY`。密钥只放在 Secrets 或被 Git 忽略的本机配置中。

- A 股、美股的日报默认送已配置的 PushPlus 和群机器人。快讯另用已配置的 Bark、Telegram。指数监控默认送 PushPlus。试运行可以通过仓库变量 `AUTOPUSH_CN_CHANNELS`、`AUTOPUSH_US_CHANNELS`、`AUTOPUSH_DCA_CHANNELS` 指定该市场的渠道，例如 `wecom`；指定的每个渠道都记入待发表。
- Bark 按市场分组。普通通知为默认，显式将 `BARK_TIME_SENSITIVE=1` 才启用时效性通知。快讯按标的和来源合并，默认间隔 15 分钟。可在相应市场 JSON 的 `fast_channel` 中设置 `group_minutes` 和 `quiet_hours`，如 `{"zone":"Asia/Shanghai","start":"23:00","end":"07:00"}`。静默期间的有效事件仍可入日报，次日恢复扫描时也可汇总尚未发布的快讯。
- 分市场归档位于 `reports/<市场>/<日期>/`，历史快讯和日报分别保存。公开 GitHub 仓库默认用首屏摘要链接当批全文。自托管或私有仓库可用 `AUTOPUSH_REPORT_BASE_URL` 设置收件人可访问的 reports 根地址。没有全文地址时分片发送。设置 `AUTOPUSH_FORMAT=full` 可切回全文分片。
- `accepted` 表示接口受理。PushPlus 返回的流水号随分片记录；配置有效的 `PUSHPLUS_ACCESS_KEY` 后可查询平台最终状态。超时或发送中断记为 `unknown`，待人工核对。渠道拒绝、未配置与可退避重试分别记录，工作流会反映异常。[PushPlus 结果查询](https://www.pushplus.plus/doc/guide/openApi.html)
- 用 `python3 -m src.delivery cn` 核对批次。确认需要补送时，可用 `python3 -m src.delivery cn --send --batch '实际批次ID' --channel wecom --retry-failed`。该命令会真实发送，请在与调度共享最新状态的环境使用。对未知回执重试可能造成重复，已受理的分片会跳过。如果收件人或平台已核实结果，可以用同一命令的查询入口加上 `--batch 批次 --channel 渠道 --part 分片号 --resolve confirmed` 单独登记，无需再次发送。

有关首次上线后的时延、覆盖和抽检，可查看[运行质量说明](docs/运行质量.md)。
