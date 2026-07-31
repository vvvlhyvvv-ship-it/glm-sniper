# 通用 Web 自动化 / 抢购程序踩坑指南

> 提炼自 GLM Sniper 项目 12 轮迭代中的 26 条实战教训
> 适用于任何 Python + Playwright/HTTP 自动化项目

---

## 一、异步与状态机

### 1. AsyncMachine 必须在事件循环内创建
`transitions` 库的 `AsyncMachine` 初始状态回调在 `__init__` 阶段触发，此时 `asyncio.run()` 尚未调用，异步回调无法执行。

**原则**: 状态机对象在 `async def run()` 中创建，不要在 `__init__` 中创建。

### 2. 线性流程不要用状态机驱动
状态机适合事件驱动的复杂交互（用户点击、超时、重试）。简单顺序流程（A→B→C→D）用 `async def run()` 顺序调用各阶段函数即可。

**原则**: 手动编排 > 回调链自动驱动。状态机降级为状态追踪器。

---

## 二、Playwright / 浏览器自动化

### 3. timeout 单位是毫秒，不是秒
```python
# ❌ 3 毫秒，Vue 来不及渲染
await page.wait_for_selector("button", timeout=3)

# ✅ 3 秒
await page.wait_for_selector("button", timeout=3000)
```

**原则**: Playwright Python API 所有 `timeout` 参数单位是**毫秒（int）**。写代码时加注释 `# 3000ms = 3s`。

### 4. async 回调不能包在 sync lambda 里
```python
# ❌ lambda 是同步的，返回的协程对象永远不会被 await
page.on("response", lambda resp: self._on_response(resp))

# ✅ 直接传协程方法引用
page.on("response", self._on_response)
```

**原则**: Python 的 `RuntimeWarning: coroutine was never awaited` 是严重问题——那段代码从未执行。

### 5. DOM 状态不会自动更新
页面加载后，DOM 中的按钮状态、数据内容是**静态快照**，不会随服务器状态自动变化。做定时监控时必须 `page.reload()`。

**原则**: 预热 ≠ 保持新鲜。长时间 IDLE 后必须刷新页面。

### 6. DOM 选择器必须 F12 确认真实结构
```python
# ❌ 凭经验猜
selectors = ["button:has-text('立即购买')", ".buy-btn"]

# ✅ F12 → 右键 → 检查 → 看真实 HTML
# <button class="el-button buy-btn is-disabled" disabled>暂时售罄</button>
selectors = ["button.buy-btn"]
```

**原则**: 每个选择器都必须在真实页面上 F12 确认。不同 UI 框架（Element UI / Ant Design / 原生）的 class 命名完全不同。

### 7. DOM 探测用 `page.evaluate` 一次往返
逐个 selector 的 `query_selector` + `is_visible` + `is_enabled` 需要多次浏览器往返（~250ms/次）。改用单次 `page.evaluate` 读回所需全部状态（~30ms/次）。

```python
# ✅ 单次往返
state = await page.evaluate("""() => {
    const b = document.querySelector('button.buy-btn');
    return b ? {disabled: b.disabled, text: b.textContent.trim()} : null;
}""")
```

---

## 三、HTTP API 客户端

### 8. API 路径必须抓包确认，不能猜
```python
# ❌ 凭经验
PLAN_STOCK = "/api/v1/plan/stock"

# ✅ 浏览器 F12 → Network → 抓包确认
PLAN_STOCK = "/api/biz/pay/preview"
```

**原则**: 不同公司的 API 命名空间完全不同（`/api/v1/` vs `/api/biz/` vs `/gw/`）。

### 9. 接口能调通 ≠ 能用
`getTokenMagnitude` 永远返回 200，但它是**用户 token 额度查询**，不是库存查询。`data.get("soldOut", False)` 恒为 False 因为响应里根本没有这个字段。

**原则**: 接口的语义比接口的存在更重要。拿到 200 后先确认返回字段的业务含义。

### 10. 可选依赖必须 try/except 降级
```python
try:
    from curl_cffi.requests import AsyncSession
    session = AsyncSession(impersonate="chrome124")
except (ImportError, TypeError):
    session = httpx.AsyncClient(http2=True)  # 降级
```

**原则**: C 扩展依赖（curl_cffi）在 Windows/特定 Python 版本上可能不可用。必须提供纯 Python fallback。

### 11. 跨模块传配置要统一类型
```python
# ❌ dict 和 pydantic model 混用，接收方访问方式不同
timeout_config = {"warmup": {"connect": 3.0, "read": 5.0}}
stage_cfg.connect  # AttributeError: 'dict' object has no attribute 'connect'

# ✅ 接收方做防御
if isinstance(stage_cfg, dict):
    connect = stage_cfg["connect"]
else:
    connect = stage_cfg.connect
```

---

## 四、时间与 NTP

### 12. 时间比较双方必须同系
```python
# ❌ target_ms 来自 datetime.now()（系统时钟），循环用 now_server_ms()（修正时钟）
while time_sync.now_server_ms() < target_ms:

# ✅ 双方都用系统时钟
while time.time() * 1000 < target_ms:
```

**原则**: `time.time()` 和 `datetime.now().timestamp()` 天然同系。NTP 偏移只用于日志复盘，不参与时序判断。

### 13. 别在精确等待里掺 NTP 修正
`target_ms = datetime.now().timestamp() * 1000` 是系统时钟 epoch。等待循环如果是 `time.time() + ntp_offset`，NTP 偏移大时（十几秒），循环会严重错位。

**原则**: 精确等待用裸 `time.time()`。系统时钟快 = 提前探测（安全），系统时钟慢 = 可能错过（危险，应加 NTP 告警）。

### 14. NTP 偏移 > 2s 应告警
```python
if abs(ntp_offset_ms) > 2000:
    notify_alert("时钟偏差大", f"本地时钟{方向}{abs(offset)}秒，建议先同步系统时间")
```

---

## 五、Vue / 前端逆向

### 15. 按钮 disabled ≠ 没货
按钮的 `disabled` 可能是纯客户端状态（CSS class `is-disabled`），与后端库存无关。页面 JS 可能根本不轮询服务器。

**原则**: 抓包确认页面是否有实时请求。若无，DOM 状态是静态的。

### 16. Vue 组件逆向可绕过 DOM 限制
```javascript
// 直接操作 Vue 组件内部数据，调用原生方法
const el = document.querySelector('*');
const v = el.__vue__;
if (v && v.$options?.name === 'PayComponent') {
    v.payDialogVisible = true;
    v.openVerifyCaptcha();
}
```

**原则**: DOM 有天花板时，Vue 组件逆向是突破手段。但组件字段名（`allCardDataList`/`gotoPayFn`）每次前端更新都可能变——不够稳定。

---

## 六、工程健壮性

### 17. 登录态更新后重建所有持有旧凭据的对象
紧急重登成功后，旧 `api_client` 仍持有旧 token。必须重建 client 并同步所有引用（engine、inventory、order_api 等）。

### 18. dry_run 的副作用操作必须 mode 守卫
```python
if self.config.mode != "dry_run":
    await self._on_fallback_ui()  # 真实 DOM 点击
```

演习的"失败"是预期行为，不应触发真实补救路径。

### 19. DOM 成功后不能关闭浏览器
DOM/浏览器路径抢购成功后，浏览器页面就是支付界面。`cleanup()` 时必须区分来源，DOM 成功 skip 浏览器关闭。

### 20. 永远不用 `sleep(N)` 等页面加载
```python
# ❌
await page.click(".buy-btn")
await asyncio.sleep(1)  # 1 秒快网络浪费，慢网络不够

# ✅
await page.wait_for_selector("button.submit", timeout=5000)
```

---

## 七、策略层面

### 21. 诊断日志区分同表象下的不同根因
按钮一直是 disabled——可能是售罄、拥堵、页面破损、按钮不存在。每次探测都在日志里输出当前状态文本和 classes，问题一目了然。

### 22. 拥堵态和售罄态需要不同策略
"抢购人数过多"说明有货但服务器挤爆，不应频繁 reload（加重服务器压力）。售罄态"暂时售罄"说明没货，正常轮询即可。

### 23. 先 F12 确认，再写代码
这个项目的 #1 教训：猜 API 路径→全 404；猜接口语义→假阳性；猜按钮选择器→不匹配。**每一步都必须实测确认后再写代码。**

---

> 提炼自 GLM Sniper v2.2 | 12 轮迭代 | 26 条踩坑 | 2026.07
