# AutomaticStockPush v2.0 产品与技术需求文档（PRD）

## 1. 升级背景与目标

当前系统已跑通「美股 SEC Form 4 / 144 / 13D / 13G + ARK 主动 ETF」和「美股 & A 股 6 大宽基回撤定投」两条链路。本次 v2.0 升级坚持 **零服务器成本、零付费 API、纯 Python 3.12 标准库** 原则，聚焦四大目标：

1. **信息差提速（纯免费低延迟链路）**：绕过慢索引与 LLM 同步阻塞，通过 SEC 实时 Atom Feed、A 股实时公告/电报流及「快慢双通道」推送机制，把突发 P0 信号的触达延迟压到最低。
2. **美股与 A 股彻底分开播报**：两个市场在配置文件、采集管道、去重状态、GitHub Actions 定时窗口及微信/强提醒推送上完全独立，按各自交易时段与盘后节奏分别发送，绝不混发。
3. **美股多维信号扩展**：将 **8-K 重大事项、VIX 恐慌指数、财报日历、宏观经济日历、免费公开期权/情绪指标** 统一封装为 `SmartSignal` 注入 `AnalysisBundle`，复用现有排序、P0 判定与摘要推送链路。
4. **解除 13F 与监控池硬编码**：废除 `src/analyzer.py` 中写死 4 家基金与 5 家公司的逻辑，全面配置化并扩充至 25–30+ 家顶级机构与全行业自选池。

---

## 2. 需求一：纯免费「低延迟信息差」提速方案（无服务器 / 零付费）

针对当前从公告发出到手机收到存在的四层延迟，采用以下纯免费改造：

| 延迟环节 | 当前痛点 | v2.0 纯免费提速方案 | 预期提速效果 |
| :--- | :--- | :--- | :--- |
| **1. 数据源索引延迟** | 美股全市场走 `EFTS search-index`，SEC 建全文索引比挂网慢 1–5 分钟 | 新增 **SEC 官方实时 Atom Feed** 轮询（`browse-edgar?action=getcurrent`，支持 `8-K`、`4`、`SC 13D`），公告一挂网直接抓取 XML | 提前 **1–5 分钟** 拿到一手公告 |
| **2. A 股实时信息源** | 仅靠盘后定时指标，缺少盘中/午间突发公告与电报监控 | 盘中直连 **巨潮资讯网（CNINFO）实时公告流** + **财联社免费公开电报流**，覆盖自选股关键词与突发利空/利好 | 午间 `11:30` 与晚间第一波公告 **分钟级** 触达 |
| **3. LLM 生成阻塞** | 盘中命中 P0 后同步等 Gemini / DeepSeek 生成长文（超时最高卡 25–50 秒） | 实行 **「快慢双通道」**：盘中 P0 触发时**跳过 LLM**，**1 秒内**用纯代码极简模板推送快讯（标的+动作+金额+直链）；早/晚报再由 LLM 输出深度买方解读 | 推送耗时从 ~30s 降至 **< 1s** |
| **4. 推送通道折叠** | PushPlus 走微信公众号模板消息，易被折叠且有网关延迟 | 早/晚报继续用 **PushPlus**；突发 P0 快讯支持免费并联 **Bark（iOS 锁屏强提醒）**、**飞书/企业微信机器人 Webhook** 或 **Telegram Bot** | 手机锁屏 **即时亮屏弹窗** |
| **5. 定时调度漂移** | GitHub Actions `cron` 在高峰期排队，且单次运行负担重 | ① 精简盘中 workflow（剥离 13F/ARK 重任务，冷启动+运行压到 15s 内），美股盘中加密至每 **5–10 分钟** 扫描；<br>② 提供可选 **本地 Mac 免费常驻脚本（`launchd`）**，电脑开机时自动每 **30–60 秒** 轮询一次（不依赖付费云服务器） | GitHub Actions 提速 2–4 倍；本地开机时可达 **秒级** |

### 2.1 「快慢双通道」推送规则

- **快通道（`--mode intraday` 突发快讯，不走 LLM）**：
  - 触发条件：`score >= 85` 的高优信号（如 8-K 财报重述/高管突然离职、顶级机构首次 13D 举牌、3 人以上集群非计划买卖、A 股立案调查/大幅预增预亏/大额回购）。
  - 消息格式（3–5 行纯模板，1 秒发出）：
    ```text
    ⚡ [美股/A股 突发快讯] NVDA（英伟达）
    📌 信号：SEC Form 8-K (Item 5.02) 高管变动
    📝 摘要：...（核心金额/比例/一句话事实）
    🔗 原文：https://...
    ```
- **慢通道（`--mode daily` 每日深度早报/晚报，走 LLM）**：
  - 汇总全天所有信号 + 13F/ARK/龙虎榜/ETF 资金流，由 `Gemini → DeepSeek → 默认模板` 生成 1500–2300 字买方研报推至 PushPlus。

---

## 3. 需求二：美股与 A 股「完全分开报」架构

两个市场**配置独立、代码管道独立、状态缓存独立、推送节奏独立**，互不干扰：

| 维度 | 美股聪明钱系统 | A 股聪明钱系统 |
| :--- | :--- | :--- |
| **配置文件** | `config/watchlist.json` | `config/cn_watchlist.json` |
| **主入口与分析器** | `src/main.py` / `src/analyzer.py` | `src/cn_main.py` / `src/cn_analyzer.py` |
| **状态缓存** | `state/seen_accessions.json`、`state/sec_13dg_history.json`、`state/sec_13f_cache.json` | `state/cn_seen_events.json`、`state/cn_etf_shares_prev.json` |
| **最新报告产物** | `reports/latest.md` | `reports/cn_latest.md` |
| **每日深度汇总窗口** | `daily-digest.yml`（北京时间周二～周六 `09:30`） | `cn-daily-digest.yml`（北京时间周一～周五 `17:30`） |
| **盘中/突发快讯窗口** | `intraday-alert.yml`（美股盘中及盘后每 `5–10` 分钟） | `cn-intraday-alert.yml`（午间 `11:40`、收盘 `15:10`、晚间公告高峰 `18:30–21:30`） |
| **微信推送标题** | `📊 MM-DD 美股聪明钱每日汇总`<br>`⚡ MM-DD 美股聪明钱异动快讯` | `📊 MM-DD A股聪明钱每日汇总`<br>`⚡ MM-DD A股聪明钱异动快讯` |

---

## 4. 需求三：插件化美股新信号源（全部基于免费公开数据）

在 `src/providers/` 目录下建立统一插件接口：`collect_signals(cfg, state) -> tuple[list[SmartSignal], dict]`，所有新数据直接封装为 `SmartSignal` 追加到 `AnalysisBundle`：

| 信号源 (`source`) | 免费公开数据源与鉴权 | 核心抓取字段 | 过滤与 P0 触发规则 |
| :--- | :--- | :--- | :--- |
| **SEC Form 8-K 重大事项** (`FORM8K`) | 复用 `SecClient` + SEC 实时 Atom Feed（免 Key） | Item 编号、公告日期、摘要、SEC 原文链接 | 仅抓自选池及权重股高优 Item：`1.01`（重大协议）、`1.02`（协议终止）、`2.01`（并购/剥离）、`2.02`（业绩披露）、`4.02`（财报重述，直接 `RISK` `score=95`）、`5.02`（高管/董事变动，`score=85`） |
| **恐慌指数 VIX** (`MACRO_VIX`) | [FRED VIXCLS](https://fred.stlouisfed.org/series/VIXCLS) / [Cboe 历史 CSV](https://www.cboe.com/tradable_products/vix/vix_historical_data)（免 Key） | 最新收盘价、日涨跌幅、近 20 日分位 | 日报固定展示水位；**VIX 突破 20 / 25 / 30** 或 **单日飙升 >= +15%** 时生成 `RISK` 信号（`score=88`），带冷却锁防刷屏 |
| **财报日历** (`EARNINGS_CAL`) | [Finnhub Earnings Calendar](https://finnhub.io/docs/api/earnings-calendar)（免费层，需免费 `FINNHUB_API_KEY`） | 标的、财报日期、盘前/盘后、一致预期 EPS/营收 | 扫描未来 `7` 天内自选池及 `QQQ` 核心权重股；**T-3 天**进日报（`score=65`），**T-1 天 / 当日**升级提示（`score=80`） |
| **宏观经济日历** (`MACRO_CAL`) | [Finnhub Economic Calendar](https://finnhub.io/docs/api/economic-calendar)（免费层）+ 本地静态事件表 `config/macro_events.json` | 事件名、北京时间、预期值/前值/影响星级 | 仅保留高影响美股事件：**FOMC 利率决议、CPI、核心 PCE、非农就业(NFP)**；发布前 24 小时在日报顶部高亮提醒 |
| **免费情绪与期权异动参考** (`OPTIONS_SENTIMENT`) | Cboe 公开全市场 Put/Call Ratio CSV + 可选免费 Yahoo 公开期权链（零付费） | 市场整体 Put/Call 比值；自选股近月异常高成交量/未平仓比合约 | 市场 Put/Call 极端值进宏观温度计；个股期权仅在免费接口可用且 `Vol/OI >= 3.0` 时触发提示，超时或限流时静默跳过 |

---

## 5. 需求四：解除硬编码，全面升级 13F 与机构/自选池配置

### 5.1 解除 `src/analyzer.py` 硬编码

- 废除 `_collect_spotlight_13f()` 中写死的 4 家基金和 5 个公司名关键词。
- 改为完全读取 `config/watchlist.json` 中的公司池与机构列表：
  - **公司池扩充**：支持在 `core_tickers`、`spotlight_tickers` 和新增的 `sector_watch`（按 AI 算力、存储、半导体设备、云/软件、新能源、生物科技等分组）中自由增删标的，并支持配置 `cusip` 与 `issuer_aliases` 提高 13F 匹配准确率。
  - **顶级机构库扩充（`elite_ciks` 从 17 家扩至 25–30+ 家）**：新增 `"track_13f_holdings": true/false` 开关，按投资流派分组：
    - **维权/事件驱动**：Elliott、Starboard、Pershing Square、ValueAct、Trian、Third Point、Icahn
    - **宏观/趋势**：Duquesne（Druckenmiller）、Appaloosa（Tepper）、Bridgewater、Soros Fund
    - **AI / 科技成长**：Altimeter、Coatue、Situational Awareness、Tiger Global、Lone Pine、Viking Global、Dragoneer
    - **价值/长周期**：Berkshire Hathaway、Baupost（Seth Klarman）、Himalaya Capital（李录）、Daily Journal、Oaktree
    - **生物科技垂直**：OrbiMed（奥博）、RA Capital、Baker Bros.、Perceptive Advisors
    - **多策略量化**：Citadel、Point72、Millennium、Renaissance

### 5.2 全量 13F 对比与稳定性增强

- **13F 自动对比与缓存**：对开启 `track_13f_holdings: true` 的机构，自动拉取最近 2 期 `informationTable` XML，按 `CUSIP`（回退 `nameOfIssuer`）算出 **Top 5 新建仓 / 加仓 / 清仓大减仓** 及 **多机构交叉持仓共识**，结果缓存至 `state/sec_13f_cache.json`。
- **EFTS 与 ARK 增强**：提高全市场 EFTS 扫描上限并支持分页；`src/etf_tracker.py` 增加 ARK 官方 CSV 直链作为 `arkfunds.io` 的免费降级兜底源。

---

## 6. 需求五：新增「A 股聪明钱异动快讯」模块（独立推送）

排版与买方解读风格完全对齐美股简报（`reports/latest.md`），全部采用**免费公开接口**：

| 信号维度 | A 股免费数据源 | 去噪与触发规则 |
| :--- | :--- | :--- |
| **重要股东与高管增减持** | 东方财富股东增减持 / 高管持股变动接口 | 剔除股权激励、非交易过户；聚焦二级市场**高管/大股东集群增持**（`OPPORTUNITY`）及**大比例/清仓式减持**（`RISK`） |
| **龙虎榜机构与北向共振** | 东方财富龙虎榜（盘后 `16:35`、`17:05` 定点扫） | 过滤纯游资营业部噪音；提取 **>= 2 家「机构专用」席位同日净买入** 或 **机构 + 沪/深股通同向净买 >= 5000 万** |
| **大宗交易折溢价** | 东方财富大宗交易公开接口 | 捕捉 **折价率 >= 8% 且大额成交** 的减持预警，以及 **机构席位平价/溢价接盘** 线索 |
| **实时公告与盘中电报** | 巨潮资讯网（CNINFO）公告流 + 财联社免费电报流 | 监控自选股及全市场：5% 举牌、大额回购注销（`>= 2亿`）、业绩大幅预增/暴雷、实控人变更、立案调查（`RISK` `score=95`） |
| **核心 ETF 份额资金流** | 公开基金份额与净值估算 | 对比 T vs T-1 份额变化 × 净值，追踪沪深300、中证A500、科创50、创业板、半导体、AI、红利等 ETF 净申赎主线 |

### 6.1 A 股报告固定四大板块

1. **🎯 一、A 股自选池现状深度解读**（每只标的的最新增减持/龙虎榜/大宗/公告 + `🧭 买方定性`）
2. **🔥 二、全市场：避雷样本（Top 3） vs 机会线索（Top 3）**（附公告/榜单链接）
3. **📈 三、核心 ETF 资金流与市场主线**（宽基申赎 + 行业资金切换总结）
4. **🧭 四、买方行动总结**（4–5 条极简操作定调，附免责声明）

---

## 7. 非功能约束与分阶段实施路线

- **零第三方依赖 & 零付费**：全部使用 Python 3.12 标准库；仅需免费注册的 `FINNHUB_API_KEY`（可选）与免费推送通道（PushPlus / Bark / 飞书 / Telegram Webhook，可选），缺省时自动降级不报错。
- **并发与限流保护**：所有 GitHub Actions 共用 `concurrency: group: smart-money-state`；SEC 请求保持 `>= 0.22s` 节流，A 股接口配备随机 UA 与指数退避重试。

| 阶段 | 实施内容 | 核心交付物 | 验收标准 |
| :--- | :--- | :--- | :--- |
| **Phase 1：美股配置化 + 提速基座** | 解除 13F 硬编码 + 扩充 25–30+ 机构池 + 接入 **SEC Atom Feed 8-K** 与 **VIX** + **快慢双通道推送** | `watchlist.json` 升级、`src/providers/sec_8k.py`、`src/providers/vix.py`、`state/sec_13f_cache.json`、快讯模板与 Bark/Webhook 适配器 | 任意增删配置无需改代码；盘中 P0 信号 `< 1s` 直发快讯不卡 LLM；单测全绿 |
| **Phase 2：A 股聪明钱独立上线** | 搭建 A 股采集、巨潮/财联社快讯、龙虎榜/增减持/ETF 分析与独立工作流 | `config/cn_watchlist.json`、`src/cn_*.py`、`cn-daily-digest.yml`、`cn-intraday-alert.yml`、`reports/cn_latest.md` | A 股与美股彻底分开播报；工作日 `17:30` 发深度汇总，盘中/午间突发走快通道 |
| **Phase 3：日历与免费情绪指标补全** | 接入 **财报日历**、**宏观经济日历** 与 **Cboe 免费 Put/Call + 期权参考** | `src/providers/calendar.py`、`src/providers/options_sentiment.py`、`config/macro_events.json` | 财报前 T-3/T-1 与 FOMC/CPI 前 24h 准确高亮提醒；无可选 Key 时优雅跳过 |
