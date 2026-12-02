# AutomaticStockPush 商业化运营与多用户订阅（SaaS）轻量化方案

## 1. 产品定位与合规红线

- **核心定位**：**「美股 & A 股公开公告降噪与数据提醒工具」**（信息效率 SaaS），而非证券投资咨询服务。
- **合规红线**：
  - 严禁出现“荐股、喊单、买卖点指令、目标价预测、保证收益”等表述。
  - 所有推送内容坚持「清洗后的客观公开事实 + 风险/方向标签 + 官方原文链接 + 免责声明」，沿用 `src/cn_commentary.py` 的防买卖建议校验机制。

---

## 2. 定价与产品分层设计

| 档位 | 定价 | 交付方式 | 核心权益 | 边际成本 |
| :--- | :--- | :--- | :--- | :--- |
| **免费体验版**（引流池） | `0 元` | 公开小红书/公众号/免费交流群 | 每周一「全球 6 大宽基定投体温计」+ 每日精选 1 条避雷/共识样本 | 几乎为 0 |
| **省心标准版**（走量主力） | **`9.9 元/月`** | 付费专属企微群 / 广播通道 | 美股聪明钱早报 + A 股聪明钱晚报 + 全市场高优异动 + 6 大宽基回撤加仓提醒（全员统一精选池） | 极低（一次群发覆盖全员） |
| **自选定制版**（高客单） | **`19.9 元/月`** | 1 对 1 专属推送（企微/Bark/飞书/邮件/服务号） | 包含 9.9 元全部内容 + **自助绑定 5–10 只个人美股/A 股自选股** + 持仓股突发 8-K/立案/大宗折价/高管减持**盘中实时预警** | 低（一次采集、按用户路由分发） |

---

## 3. 冷启动宣传策略与引流脚本模板

### 3.1 核心卖点 Slogan（卖「省时间」与「避雷」）

- *“每天 3 毛钱，雇一个 24 小时盯盘的华尔街 + A 股公告助理。”*
- *“避开一次高管清仓或大宗大幅折价出货，直接省回 10 年订阅费。”*
- *“自动过滤 90% 假信号（10b5-1 自动卖单、机构左手倒右手平价对倒），只推真金白银。”*

### 3.2 三套真实案例引流脚本（小红书 / 雪球通用）

#### 脚本 1：美股去噪避雷（Form 4 / 144 对比）
- **标题**：别再被“高管减持”吓跑了！同样是卖股票，英伟达和美光完全是两码事📉
- **配图**：封面大字 + `NVDA`（10b5-1 自动计划 + Third Point/Appaloosa 加仓）vs `MU/SNDK`（非 10b5-1 临时手动拟减持 + 基金清仓）对比卡 + 3 秒区分干货卡 + 微信早报真实截图。
- **核心引导**：评论区置顶“扣「雷达」领取每日公开版 + 7 天免费体验群”。

#### 脚本 2：A 股反常识揭秘（涨停出货 vs 机构共振）
- **标题**：涨停了别急着追！昨天 A 股这两只涨停股，机构竟然在板上 0 买入疯狂出货🚨
- **配图**：封面 + 涨停日 3 家机构零买入单边净卖样本（金海通、华懋科技）vs 多机构共振买入样本（福晶科技、光迅科技）+ 沪深300ETF 净赎回 vs 科创50ETF 逆势净申购截图。
- **核心引导**：评论区置顶“扣「A股」看今日完整去噪晚报 + 7 天免费体验”。

#### 脚本 3：宽基定投纪律（最易破圈走量）
- **标题**：定投总管不住手？我给自己写了个「全球 6 大宽基回撤体温计」🌡️
- **配图**：封面 + `dca_latest.md` 真实数据卡片（QQQ/VOO/中证A500/沪深300/创业板指/科创50 回撤与倍率）+ 冷却锁规则说明。
- **核心引导**：评论区置顶“扣「体温计」进每周一 15:35 免费同步群”。

---

## 4. 多用户订阅轻量技术架构（平滑迁移方案）

核心架构原则：**「一次全市场抓取与 LLM 公共分析 + 多用户按自选池 N 路精准分发」**，避免触发上游限流，同时让大模型 Token 成本不随用户数线性增长。

### 4.1 最小可行 SQLite 数据表设计

单台 2C2G 轻量云服务器（约 30–50 元/月，Nginx + HTTPS + Python 3.12 + SQLite）即可稳定支撑 **5,000+ 付费订阅用户**：

```sql
-- 1. 订阅用户表
CREATE TABLE users (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    sub_code        TEXT UNIQUE NOT NULL,        -- 用户唯一订阅码（直接用于登录工作台）
    plan            TEXT NOT NULL,               -- 'basic_9_9' | 'pro_19_9'
    expires_at      TEXT NOT NULL,               -- UTC ISO8601 到期时间
    channel_type    TEXT DEFAULT '',             -- 'wecom' | 'bark' | 'feishu' | 'email' | 'pushplus'
    channel_target  TEXT DEFAULT '',             -- Webhook URL / Bark URL / 邮箱等
    status          TEXT DEFAULT 'active',       -- 'active' | 'paused' | 'expired'
    created_at      TEXT NOT NULL
);

-- 2. 用户个人自选池表（19.9元定制版）
CREATE TABLE user_watchlists (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id         INTEGER NOT NULL REFERENCES users(id),
    market          TEXT NOT NULL,               -- 'us' | 'cn'
    symbol          TEXT NOT NULL,               -- 标准化代码，如 NVDA / 300750
    urgent          INTEGER DEFAULT 1,           -- 1=接收盘中紧急提醒，0=仅进日报
    spotlight       INTEGER DEFAULT 0,           -- 美股深度画像开关
    UNIQUE(user_id, market, symbol)
);

-- 3. 卡密与续费表（对接面包多/爱发电/小报童自动发卡）
CREATE TABLE redeem_codes (
    code            TEXT PRIMARY KEY,
    plan            TEXT NOT NULL,               -- 'basic_9_9' | 'pro_19_9'
    days            INTEGER NOT NULL,            -- 30 / 90 / 365
    used_by         INTEGER REFERENCES users(id),
    used_at         TEXT
);

-- 4. 幂等投递回执表
CREATE TABLE delivery_logs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id         INTEGER NOT NULL,
    batch_id        TEXT NOT NULL,
    market          TEXT NOT NULL,               -- 'us' | 'cn' | 'dca'
    status          TEXT NOT NULL,               -- 'accepted' | 'failed' | 'retry'
    sent_at         TEXT NOT NULL,
    UNIQUE(user_id, batch_id, market)
);
```

### 4.2 三个核心模块平滑改造点

1. **共享采集层（复用现有 `src/analyzer.py`、`src/cn_analyzer.py`、`src/dca_monitor.py`）**
   - 定时任务启动前，先从 `user_watchlists` 联表查询所有 `status='active' AND expires_at > now()` 的 19.9 元用户自选股并集，合并进默认池。
   - **只抓取 1 遍**全市场公告、SEC XML、龙虎榜、大宗交易、ETF 份额，并生成 1 份公共全市场 AI 解读底座。
2. **多租户分发层（复用 `src/notifier.py` 与 `src/delivery.py`）**
   - **9.9 元标准版**：直接将标准早报 / 晚报 / 定投体温计广播至付费企微群或标准通道。
   - **19.9 元定制版**：按每个用户的 `user_watchlists` 从本轮 `AnalysisBundle` 筛选命中的「我的关注」拼在顶部，下方复用公共市场解读，按用户绑定的 `channel_target` 并发投递并写入 `delivery_logs` 防重发；盘中 `intraday` 仅对命中其自选且 `urgent=1` 的用户即时弹窗。
3. **在线自选股工作台（改造现有 `src/admin.py`）**
   - 保留现有 `src/admin_assets/` 前端页面及巨潮/SEC 官方证券目录校验能力。
   - 将后端存储从「写 Git 仓库」替换为「读写 SQLite」。
   - 采用「**订阅码登录 + 卡密自助续期**」极简闭环，支持在手机浏览器中自助增删美股/A 股自选、绑定推送渠道并点击「发送测试消息」即时验证。

---

## 5. 零风险三阶段演进路线

| 阶段 | 付费用户规模 | 架构与运营策略 | 月度固定成本 |
| :--- | :--- | :--- | :--- |
| **Step 1：冷启动验证** | `0 – 50 人` | **暂不写多用户代码**。用面包多 / 小报童 / 知识星球售卖 **9.9 元/月标准版**，建付费企微群并把群机器人填入现有 `FAST_WEBHOOK_URL`，直接用现有 GitHub Actions 跑通付费与续费验证。 | `0 元` |
| **Step 2：上线 19.9 定制版** | `50 – 300 人` | 租用 1 台 2C2G 轻量云，迁移采集脚本至 `systemd`/cron（消除 GitHub 排队延迟），上线 SQLite + 订阅码版 Web 工作台 + 卡密自动续期，开放 19.9 元 1 对 1 自选推送。 | `~40 元/月` |
| **Step 3：规模化稳态** | `300+ 人` | 用部分月订阅收入采购合规商用行情/公告 API（如 Tushare Pro / 正规美股行情源），并接入认证微信服务号模板消息，实现高并发稳定投递与数据源合规兜底。 | `~500 元/月` |
