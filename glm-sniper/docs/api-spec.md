# API 接口规格文档

> **状态**: ⚠️ 待抓包确认
> **最后更新**: 2026-07-16
>
> **本文档所有字段均为占位/假设值，需通过抓包确认后回填！**

---

## 抓包方法

1. 打开 Chrome DevTools → Network 面板
2. 勾选 "Preserve log"
3. 在 bigmodel.cn 完成一次完整下单流程
4. 导出 HAR 文件或手动记录以下接口

### 替代方案
- **mitmproxy**: `mitmproxy -p 8888` + 浏览器代理设置
- **Charles Proxy**: GUI 抓包工具

---

## 1. 登录相关

### 1.1 用户信息验证

用于验证登录态是否有效。

| 项目 | 值 |
|------|-----|
| 方法 | `GET` |
| 路径 | **待确认**（假设: `/api/user/info`） |
| 实际路径 | |
| 认证 | Cookie / Bearer Token（待确认） |

**响应示例（待确认）**:
```json
{
  "code": 0,
  "data": {
    "user_id": "xxx",
    "nickname": "xxx",
    "timestamp": 1752645600000
  }
}
```

---

## 2. 库存探测

### 2.1 独立库存接口（如果存在）

| 项目 | 值 |
|------|-----|
| 方法 | **待确认**（假设: `GET`） |
| 路径 | **待确认**（假设: `/api/v1/plan/stock?plan=lite`） |
| 实际路径 | |
| 返回字段 | **待确认**（in_stock? stock? available?） |

**响应示例（待确认）**:
```json
{
  "code": 0,
  "data": {
    "plan": "lite",
    "in_stock": true,
    "remaining": 100,
    "timestamp": 1752645600000
  }
}
```

### 2.2 套餐页面接口（兜底探测）

| 项目 | 值 |
|------|-----|
| 方法 | **待确认** |
| 路径 | **待确认** |
| 实际路径 | |
| 库存字段 | **待确认** |

---

## 3. 下单相关

### 3.1 预下单（创建订单）

**语义确认**: ⚠️ 以下为假设，需抓包确认是"查询"还是"创建"

| 项目 | 值 |
|------|-----|
| 方法 | **待确认**（假设: `POST`） |
| 路径 | **待确认**（假设: `/api/v1/order/precreate`） |
| 实际路径 | |
| 请求体 | **待确认** |
| 售罄时表现 | **待确认**（HTTP 400? 200 + sold_out?） |
| 响应字段 | **待确认**（order_id? data.order_id?） |
| 是否锁定库存 | **待确认** |
| 是否支持幂等 | **待确认** |

**请求体（待确认）**:
```json
{
  "plan": "lite"
}
```

**响应示例 — 成功（待确认）**:
```json
{
  "code": 0,
  "data": {
    "order_id": "ord_xxxx",
    "plan": "lite",
    "amount": 49.00,
    "timestamp": 1752645600000
  }
}
```

**响应示例 — 售罄（待确认）**:
```json
{
  "code": 10001,
  "message": "已售罄"
}
```

### 3.2 提交订单

| 项目 | 值 |
|------|-----|
| 方法 | **待确认**（假设: `POST`） |
| 路径 | **待确认**（假设: `/api/v1/order/submit`） |
| 实际路径 | |
| 请求体 | **待确认** |
| 响应字段 | **待确认**（pay_url? data.pay_url?） |
| 是否幂等 | **待确认** |
| 幂等键字段 | **待确认**（X-Idempotency-Key? 还是 order_id 本身?） |

**请求体（待确认）**:
```json
{
  "order_id": "ord_xxxx"
}
```

**响应示例（待确认）**:
```json
{
  "code": 0,
  "data": {
    "order_id": "ord_xxxx",
    "pay_url": "https://pay.bigmodel.cn/xxx",
    "qr_code": "https://...",
    "status": "pending_payment"
  }
}
```

---

## 4. 待确认清单

| # | 确认项 | 影响 | 状态 |
|---|--------|------|------|
| 1 | pre_order 接口路径和请求体 | 探测/下单 | ⬜ |
| 2 | pre_order 语义（查询/创建/锁定库存） | 探测策略 | ⬜ |
| 3 | pre_order 售罄时返回什么？ | 探测判断 | ⬜ |
| 4 | submit 接口路径和请求体 | 下单 | ⬜ |
| 5 | submit 是否支持服务端幂等？基于什么键？ | 并发决策 | ⬜ |
| 6 | 是否有独立库存接口？路径？ | 探测策略 | ⬜ |
| 7 | 响应体是否含 timestamp 字段？字段名？ | 时间校准精度 | ⬜ |
| 8 | 登录态关键字段（cookie/token/header） | Session 持久化 | ⬜ |
| 9 | 是否支持 refresh_token？接口路径？ | 紧急重登 | ⬜ |
| 10 | Cookie 有效期多长？ | 验证策略 | ⬜ |
| 11 | 是否有验证码/风控弹窗？触发条件？ | 可靠性 | ⬜ |
| 12 | 支付是否需要扫码确认？页面还是弹窗？ | 成功判定 | ⬜ |

---

## 5. 抓包完成后操作

1. 回填上表中的"实际路径"和"实际字段"
2. 回到 `src/api/endpoints.py` 更新端点常量
3. 根据确认结果调整 `config.yaml`:
   - `engine.probe_strategy`: dedicated 或 pre_order
   - `engine.server_idempotency_confirmed`: 服务端幂等确认
   - `engine.concurrency`: 幂等确认后调大
   - `session.refresh_token_support`: refresh_token 支持情况
4. 运行 dry_run 验证全链路
