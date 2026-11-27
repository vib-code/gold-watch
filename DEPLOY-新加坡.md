# 部署说明（新加坡服务器 · 2026-11-27）

原项目按 macOS（launchd）设计，本机改为 systemd 常驻；因新浪财经对境外 IP 返回 403，另加了一套备用数据源。

## 访问

```
https://gold.vib-co.de        用户名 fanhang（Basic 认证）
```

- 密码明文只存在服务器本地：`/root/gold-watch/.webpass`（600），不写入任何文档/聊天
- nginx 反代到 `127.0.0.1:8765`，应用本身不监听公网
- 域名走 Cloudflare 代理，**「域名:8765」这种直连端口不通也不需要开**
- 证书 Let's Encrypt，certbot 自动续期

## 服务

```bash
systemctl status gold-watch
systemctl restart gold-watch
tail -f /root/gold-watch/data/service.log
```

- 单元：`/etc/systemd/system/gold-watch.service`
- 启动：`python3 /root/gold-watch/server.py --host 127.0.0.1 --port 8765`
- 开机自启：已 enable

## 数据源备用链

新浪能通时仍优先新浪；境外 IP 必然 403，于是逐品种降级（每级都实测）：

| 品种 | 1 | 2 | 3 | 本机实测 |
|---|---|---|---|---|
| 沪金主连 | 新浪 `nf_AU0` | **东财 `113.aum`** | 上金所 `Au99.99` | 东财 785.84 元/克 |
| 伦敦金 | 新浪 `hf_XAU` | **腾讯 `qt.gtimg.cn`** | gold-api.com / Yahoo `GC=F` | 腾讯 3674.22 美元/盎司 |
| 美元人民币 | 新浪 `fx_susdcny` | **东财 `133.USDCNH`** | er-api.com / Yahoo `CNY=X` | 东财 6.6548 |

要点：

- 汇率优先东财实时价；er-api 是日更数据（实测差 0.02，约合 2 元/克），只作末端兜底
- 备用源带短缓存（沪金/伦敦金 2s、汇率 30s），3 秒采样不会把三家都打爆
- `source` 字段直接标出实际来源：`em:AU0`、`tx:XAU/em:CNH`、`sge:AU0(滞后)` …
- 新浪 403 的警告做了 10 分钟限流，日志不刷屏
- 沪金 15:00 收盘后自动切「伦敦金 × 汇率 ÷ 31.1034768」，21:00 开盘后回到 `em:AU0`

## 文件

```
/root/gold-watch/
├── server.py       采集 + HTTP（标准库，无第三方依赖）
├── web/            前端
├── .webpass        Basic 认证密码（600）
└── data/
    ├── gold.db     SQLite（WAL）
    └── service.log systemd 输出
```

## 已知差异

- macOS 的通知（osascript）与提示音（afplay）在 Linux 上不生效；页面浮层与浏览器通知仍可用
- 上金所数据带约 15 分钟延时，用到它会落入「AU0(滞后)」分支，属预期
- 仓库 README 的 launchctl 段落仅适用于 Mac
