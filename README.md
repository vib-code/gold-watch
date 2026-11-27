# 金价观测台

本地跑的金价监控：每 3 秒取一次行情，存成文件，波动超过阈值时弹窗 + 发声。

目录在 `~/gold-watch`，桌面上留了一个软链 `~/Desktop/gold-watch` 方便点开——数据不再走 OneDrive 同步。

## 启动

**已经装成开机自启的后台服务**（macOS LaunchAgent），登录即启动、崩溃自动拉起，不需要开终端：

```bash
launchctl print gui/$(id -u)/com.fanhang.goldwatch | grep -E 'state|pid'   # 看状态
launchctl kickstart -k gui/$(id -u)/com.fanhang.goldwatch                  # 重启
launchctl bootout  gui/$(id -u)/com.fanhang.goldwatch                      # 停止并卸载（临时）
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.fanhang.goldwatch.plist  # 重新装上
```

配置文件：`~/Library/LaunchAgents/com.fanhang.goldwatch.plist`
日志：`data/launchd.out.log` / `data/launchd.err.log`

服务在后台跑，**不自动开浏览器**。看页面就双击 `start.command`（它会发现端口已占用，直接开页面）或直接访问 http://127.0.0.1:8765 。

手动前台运行（调试用）：

```bash
cd ~/gold-watch
python3 server.py --port 9000     # 换个端口，避免和后台服务打架
```

## 数据来源

新浪财经公开行情（GBK 编码，需带 Referer，已在服务端处理）：

| 代码 | 含义 | 用途 |
|---|---|---|
| `nf_AU0` | 沪金连续 | **主价格**，人民币/克，含税实盘 |
| `hf_XAU` | 伦敦金现 | 美元/盎司，作对照 |
| `fx_susdcny` | 在岸美元兑人民币 | 折算用 |

主价格优先取沪金；取不到时用 `伦敦金 × 汇率 ÷ 31.1034768` 兜底，并在 `source` 字段标记。

## 报警规则

窗口 **30 分钟**，取窗口内的最高点和最低点作基准，比的是**绝对价差（元/克）**，不是百分比：

```
低点 = 窗口内最低价   高点 = 窗口内最高价
当前价 − 低点 ≥ 5 元  → 激增
高点 − 当前价 ≥ 5 元  → 急跌
```

两个条件同时成立时取价差更大的那个；另外要求距上次报警超过 `cooldown_seconds`（默认 300 秒），避免连环刷屏。

报警同时做三件事：写 `alerts.jsonl`、`osascript` 发 macOS 通知、`afplay` 播放提示音（涨用 Glass，跌用 Sosumi）。页面开着时另有一层浮层 + 可选浏览器通知。

阈值、窗口、冷却都在页面上可改（阈值单位是元/克，步进 0.5），写回 `data/config.json` 立刻生效。

> 5 元/克 在 784 的价位上约等于 0.64%，比按百分比灵敏得多；觉得吵就调到 8–10 元，想更灵敏调到 2–3 元。

## 图表

画**当日**走势：横轴从当天第一个采样点到最新一条，纵轴按当日最高/最低自适应，右侧带价格刻度。

- **鼠标移到曲线上**：出现十字线 + 气泡，显示该采样点的时间（时分秒）和价格。
- 采样点超过 900 时自动降采样：按桶保留每段的**最高点和最低点**，所以折线形状和当日极值都不会丢。
- 跨午休/收盘的空档超过 10 分钟会断开，不会用直线把两段行情连起来。
- 右侧淡金色底纹是当前 30 分钟报警窗口的范围。

### 沪金收盘后自动切换

沪金连续（`nf_AU0`）只在 09:00–11:30、13:30–15:00、21:00–02:30 交易。收盘后新浪返回的最后一条报价时间戳会停在 `150000`，价格不再变化——如果一直用它，页面就会定格在收盘价上。

服务端每取一次行情都会检查 `nf_AU0` 自带的时间戳，**超过 120 秒没更新就判定为收盘**，自动改用「伦敦金 × 汇率 ÷ 31.1034768」折算：

- 首页标题从「沪金连续 · 人民币/克」变成「国际金折算 · 人民币/克」
- 下面出现一行提示：沪金 15:00 已收盘，改按伦敦金 × 汇率折算
- 曲线在切换点断开并标注「沪金收盘·转折算」，不会看起来像跌了 3 元
- 报警窗口只统计**同一口径**的采样点，避免升水差造成假跳变

折算值与沪金之间有升水差（今天约 0.4%），只作收盘后的参考，不能替代实盘价。

## 文件结构

```
~/gold-watch/
├── server.py              采集 + HTTP 服务（仅用标准库）
├── start.command          双击启动
├── web/
│   ├── index.html
│   ├── styles.css
│   └── app.js
└── data/                  运行时自动生成
    ├── gold.db            SQLite 主库（WAL 模式）
    ├── config.json        阈值设置
    └── legacy/            迁移前的 ticks-*.jsonl 原始文件
```

## 数据存储（SQLite）

所有行情写在 `data/gold.db`，单行 **121 字节**（旧 jsonl 是 551 字节，省 4.5 倍）。

```sql
CREATE TABLE ticks (
  ts       REAL PRIMARY KEY,   -- unix 秒，天然去重
  iso      TEXT NOT NULL,      -- 本地时间 2026-11-27T16:24:23
  cny_gram REAL NOT NULL,      -- 人民币/克
  source   TEXT NOT NULL,      -- sina:AU0 / sina:XAU/USDCNY(收盘折算)
  xau_usd  REAL,               -- 伦敦金，美元/盎司
  usdcny   REAL                -- 在岸汇率
);

CREATE TABLE alerts (
  ts, iso, direction, basis, delta_abs, delta_pct,
  from_price, to_price, from_iso, window_seconds,
  window_high, window_low, simulated
);
```

- `PRAGMA journal_mode=WAL` + `synchronous=NORMAL`：读写不打架，崩溃不丢已提交的事务
- `ts` 是主键，按时间查自带索引；`INSERT OR REPLACE` 保证同秒重复写入不报错
- 老版本的 `ticks-*.jsonl` 会在首次启动时自动导入，然后挪到 `data/legacy/`

## 用 SQL 查数据

CLI（`sqlite3` 系统自带），或者用 DB Browser for SQLite / DataGrip 打开 `data/gold.db`：

```bash
sqlite3 -header -column ~/gold-watch/data/gold.db
```

**当日每分钟的高低点**

```sql
SELECT strftime('%H:%M', ts, 'unixepoch', 'localtime') AS 分钟,
       ROUND(MIN(cny_gram), 2) AS 低, ROUND(MAX(cny_gram), 2) AS 高,
       ROUND(MAX(cny_gram) - MIN(cny_gram), 2) AS 振幅, COUNT(*) AS 点数
FROM ticks
WHERE date(ts, 'unixepoch', 'localtime') = date('now', 'localtime')
GROUP BY 分钟 ORDER BY 分钟;
```

**每天的开高低收**

```sql
SELECT date(ts, 'unixepoch', 'localtime') AS 日期,
       ROUND(MIN(cny_gram), 2) AS 最低,
       ROUND(MAX(cny_gram), 2) AS 最高,
       ROUND(MAX(cny_gram) - MIN(cny_gram), 2) AS 振幅,
       COUNT(*) AS 点数
FROM ticks GROUP BY 日期 ORDER BY 日期 DESC;
```

**任意 30 分钟内涨跌幅最大的时段**（窗口函数，SQLite 3.44+）

```sql
WITH w AS (
  SELECT ts, cny_gram,
         (SELECT MIN(cny_gram) FROM ticks t2 WHERE t2.ts BETWEEN ticks.ts - 1800 AND ticks.ts) AS low30,
         (SELECT MAX(cny_gram) FROM ticks t2 WHERE t2.ts BETWEEN ticks.ts - 1800 AND ticks.ts) AS high30
  FROM ticks
)
SELECT datetime(ts, 'unixepoch', 'localtime') AS 时刻,
       ROUND(cny_gram - low30, 2) AS 自低点上涨,
       ROUND(high30 - cny_gram, 2) AS 自高点下跌
FROM w ORDER BY ABS(cny_gram - low30) DESC LIMIT 10;
```

**报警发生在什么行情里**

```sql
SELECT datetime(a.ts, 'unixepoch', 'localtime') AS 时间, a.direction,
       ROUND(a.delta_abs, 2) AS 变动, a.from_price, a.to_price,
       ROUND(a.window_low, 2) AS 窗口低, ROUND(a.window_high, 2) AS 窗口高
FROM alerts a ORDER BY a.ts DESC LIMIT 20;
```

**导出 CSV**

```bash
sqlite3 -header -csv ~/gold-watch/data/gold.db \
  "SELECT * FROM ticks WHERE date(ts,'unixepoch','localtime')=date('now','localtime');" > today.csv
```

> 服务运行时 DB 处于 WAL 模式，`sqlite3` 直接读是安全的（读不会阻塞写入线程）。
> 想边写边做大批量分析，先 `cp data/gold.db* /tmp/` 拷一份再折腾更省心。

## 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/state` | 最新价 + 当日曲线（已降采样）+ 30 分钟窗口高低点 + 报警 + 配置 |
| GET | `/api/history` | 最近 20000 条（降采样后最多 4000 条） |
| POST | `/api/config` | `{"threshold_abs":5,"window_seconds":1800}` |
| POST | `/api/test-alert` | 造一条假报警，测试弹窗与声音 |

## 注意

- **只在 127.0.0.1 监听**，不对外暴露；要局域网访问加 `--host 0.0.0.0`，但没有鉴权。
- 新浪接口是公开的免费行情，可能限频或改格式；失败时页面顶部显示「连不上本地服务 / 数据滞后」，服务端 stderr 有原因。
- python.org 的 Python 没有内置根证书，服务端会自动挑选 certifi → `/etc/ssl/cert.pem`，不要图省事关掉校验。
- 页面音效受浏览器自动播放策略限制（需先点过一次页面）；系统通知和提示音由服务端发，不受此影响。