# AutomaticStockPush — 美股聪明钱与机构动向自动推送系统

纯 Python 3.12 标准库实现（零第三方依赖），直接对接 **SEC EDGAR 官方实时数据** 与 **主动管理 ETF 每日持仓**，经过 4 层降噪与共振打分后，通过 **Gemini → DeepSeek → 默认模板** 三级容灾生成中文摘要，由 **PushPlus** 推送到微信。

---

## 核心功能

1. **官方一手 SEC 监控（Form 4 + Schedule 13D/13G + 13F-HR）**：
   * **Form 4 深度去噪**：自动剥离股权激励 (`A`)、扣税 (`F`)、行权 (`M`) 及提前报备的 **`10b5-1` 自动卖单**，只抓高管/大股东在二级市场的真金白银买入 (`P`) 与临时手动大额减持 (`S`)，并计算占其个人持仓百分比 `Δ%`。
   * **Schedule 13D / 13G 结构化 XML 解析**：直接读取 SEC 2024 年底强制实施的结构化 XML，对比历史快照算出精准增减仓幅度，并过滤被动指数巨头（Vanguard / BlackRock / State Street）的例行微调。
2. **比木头姐更牛的顶级“聪明钱”矩阵**：
   * 覆盖 17 家顶级维权、宏观、科技与长周期机构 CIK（Elliott、Starboard、Pershing Square、ValueAct、Trian、Druckenmiller、Appaloosa、Altimeter、Coatue、Situational Awareness、Lone Pine、Tiger Global、Baupost、Berkshire、Citadel、Point72）。
   * 同步追踪主动管理 ETF（`ARKK/ARKW/ARKQ/ARKG/ARKF/ARKX`）按真实股数 `ΔShares` 还原的每日买卖。
3. **定制自选池 + 非自选全市场高共识雷达**：
   * 自选池：`NVDA`（英伟达）、`TSLA`（特斯拉）、`SNDK`（闪迪）、`SPCX`（SpaceX）、`MU`（美光），以及 `QQQ / VOO` 联动穿透核心科技权重股。
   * **非自选共振雷达**：即使不在自选池里，只要出现 **3 人以上内部人集群买入**、**顶级维权 13D 举牌**、**多家大股东同步 13G** 或 **≥2 只主动 ETF 同步净买入/卖出**，自动单独提示机会与风险。
4. **三级大模型容灾**：
   * `Gemini (gemini-3.8-flash / 2.5-flash)` → `DeepSeek (deepseek-chat / flash)` → `本地确定性 Markdown 模板兜底`。

---

## GitHub Actions 部署步骤（必读）

> ⚠️ 本仓库为公开仓库，**严禁将任何 Token / API Key 硬编码提交到代码中**。

1. 打开你的 GitHub 仓库页面：**Settings → Secrets and variables → Actions → New repository secret**。
2. 添加以下 **4 个 Secrets**：
   * `PUSHPLUS_TOKEN`：你的 PushPlus 微信推送 Token
   * `GEMINI_API_KEY`：你的 Google Gemini API Key（首选摘要引擎）
   * `DEEPSEEK_API_KEY`：你的 DeepSeek API Key（备选降级引擎）
   * `TIINGO_API_KEY`：你的 Tiingo 免费行情 API Key（用于 `QQQ & VOO` 回撤定投监控，注册网址 `https://www.tiingo.com`）
3. 前往仓库 **Actions** 页面，确认开启 Workflows：
   * **`daily-digest`**：北京时间周二～周六 09:30 发送聪明钱早报
   * **`intraday-alert`**：美股盘中/盘后每 20 分钟扫高优异动
   * **`dca-monitor`**：北京时间周二～周六 `08:30`（美股收盘后）与周一～周五 `15:35`（A股收盘后）自动检查 `QQQ / VOO / 中证A500 / 沪深300 / 创业板指 / 科创50` 回撤触发线；每周一 `15:35` 固定发送周度定投体温计

---

## 本地调试运行

```bash
# 仅跑通流程、不发微信且不污染 state（强制走本地模板）
python3 src/main.py --mode daily --lookback-days 3 --dry-run --no-save-state --no-llm

# 运行全量单元测试
python3 -m unittest discover -s tests -v
```
