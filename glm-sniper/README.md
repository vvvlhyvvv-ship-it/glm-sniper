# GLM Sniper — 智谱订阅代抢程序

> **项目状态**: 归档 ✅  
> **最终结果**: 智谱 2026-07-31 全量开放，无需抢购  
> **迭代**: 12 轮 | **踩坑**: 26 条 | **实战**: 10+ 天

---

## 一、项目时间线

| 日期 | 事件 | 关键 |
|------|------|------|
| 7/16 | 项目启动，架构设计 v1.0~v2.2 | 五轮文档评审 |
| 7/16 | 首版开发完成 | 18 个源文件 |
| 7/17 | dry_run 联调通过 | 修状态机/curl-cffi/dry_run 时序 |
| 7/18 | 首次实战 | ❌ 页面不刷新 |
| 7/19 | 第二次实战 | ❌ timeout 单位 bug（3ms vs 3s） |
| 7/21 | 第三次实战 | ❌ NTP -14s 偏移 |
| 7/24 | 第四次实战 | ❌ 按钮始终 disabled |
| 7/25 | 第五次实战 | 发现拥堵态（"抢购人数过多"） |
| 7/26 | 第六次实战 | ❌ 20 次 reload 无效 |
| 7/27 | JS 逆向，Vue 绕行突破 | ✅ 找到 `pay/preview` API |
| 7/29~7/30 | Vue 绕行失效 → API 直调 | 字段名变更 |
| **7/31** | **智谱全量开放** | 🎉 无需抢购 |

---

## 二、技术架构

```
glm-sniper/
├── main.py                 # 入口，线性流程编排
├── config.yaml             # 全量配置
├── src/
│   ├── api/                # HTTP 层（curl_cffi/httpx 双后端）
│   ├── engine/             # 抢购引擎 + UI 兜底
│   ├── login/              # patchright 浏览器 + 登录态
│   ├── notify/             # 桌面通知
│   ├── time_sync.py        # NTP + EMA 时间校准
│   ├── network_tracer.py   # 浏览器侧抓包
│   └── ...
├── docs/
│   ├── lessons-learned.md  # 26 条踩坑记录 ⭐
│   └── api-spec.md         # API 端点文档
├── logs/                   # 运行日志 + 抓包
└── data/                   # Session 持久化
```

---

## 三、最终策略（全自动）

程序支持三种抢购链路，按优先级降级：

| 优先级 | 策略 | 说明 |
|--------|------|------|
| 1 | API 直调 | `POST /api/biz/pay/preview`，绕过前端 |
| 2 | Vue 绕行 | 触发 PayComponent 弹支付框+验证码 |
| 3 | DOM 探测 | 轮询按钮状态 + 自动点击 |
| 4 | UI 兜底 | 浏览器 DOM 操作 |

### 确认的 API

| 端点 | 方法 | 用途 |
|------|------|------|
| `/api/biz/pay/preview` | POST | 下单（含库存检查） |
| `/api/biz/pay/status?bizId=xxx` | GET | 支付状态轮询 |
| `/api/biz/tokenResPack/productIdInfo` | GET | 产品 ID 映射 |
| `/api/biz/customer/getTokenMagnitude` | GET | Token 额度 |

Lite 套餐 productId: `product-02434c`

### 鉴权

Cookie: `bigmodel_token_production` → Authorization Bearer

---

## 四、运行方式

```bash
# 演习（不真下手）
双击 【演习测试】双击我.bat

# 实战
双击 【实战抢购】双击我.bat
```

---

## 五、关键资产

- **`docs/lessons-learned.md`** — 26 条踩坑记录，覆盖 async 状态机、Playwright、NTP、DOM、Vue 逆向
- **`docs/lessons-guide-universal.md`** — 通用 Web 自动化踩坑指南
- **`docs/api-spec.md`** — 智谱 API 端点确认文档
- **`logs/`** — 历次实战日志 + 抓包数据

---

> 12 轮迭代。26 条踩坑。最终结果：智谱全量开放。
> 代码没抢到，但踩过的坑永远留在文档里。🍀
