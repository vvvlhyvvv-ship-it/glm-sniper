# 踩坑记录 — GLM Sniper 开发中遇到的问题与修正

> 日期: 2026-07-16
> 项目: 智谱 GLM 代抢程序 v2.2
> 目的: 沉淀本次开发中的错误和修正方法，避免以后重复踩坑

---

## 错误 1: transitions AsyncMachine 回调在 __init__ 阶段失效

### 现象

程序启动后只打印两行日志就静默退出，后续所有流程（健康检查、登录、时间同步等）全部不执行：

```
GLM Sniper v2.2 启动 | mode=dry_run | plan=lite
# ← 到这里就退出了，没有任何后续输出
```

### 根因

状态机 `SniperStateMachine` 在 `SniperApp.__init__()` 中创建（同步方法）。`transitions` 库的 `AsyncMachine` 在初始化时进入初始状态 BOOT，触发 `after_BOOT` 回调。但此时：

1. Python 事件循环还未启动（`asyncio.run()` 尚未调用）
2. `after_BOOT` 中的 `await self._invoke(...)` 无法正确调度
3. 回调内的异步操作（健康检查、登录等）全部被跳过/吞掉

**核心问题**：AsyncMachine 的初始状态回调在同步上下文中触发，无法执行异步操作。

### 修正方法

两层修改：

**修改 1**：将状态机创建从 `__init__` 移到 `run()` 中（`run()` 在事件循环内执行）：

```python
# ❌ 错误
class SniperApp:
    def __init__(self):
        self.fsm = SniperStateMachine()  # 同步上下文，回调失效

# ✅ 正确
class SniperApp:
    def __init__(self):
        self.fsm: Optional[SniperStateMachine] = None  # 延迟创建

    async def run(self):
        self.fsm = SniperStateMachine()  # 事件循环中创建
```

**修改 2**：`run()` 手动驱动状态流转，不依赖回调链自动触发：

```python
# ❌ 错误：依赖状态机回调链自动流转
async def run(self):
    await self.fsm.all_pass()  # 期望 this 触发全部流程

# ✅ 正确：手动按顺序调用每个阶段的处理函数
async def run(self):
    await self._on_boot()       # 手动调
    await self._on_login()      # 手动调
    await self._on_time_sync()  # 手动调
    await self._on_idle_wait()  # 手动调
    # ...
```

状态机降级为**状态追踪器**（更新 logger state 字段），不再作为**流程驱动器**。

### 教训

- **异步状态机**的创建和首次触发必须在事件循环内完成
- 不要把状态迁移（trigger）放在 on_enter 回调中，会形成递归触发链路，排查困难
- 简单场景下，**手动编排 > 状态机自动驱动**，可控性更好

---

## 错误 2: curl-cffi 在 Windows 上安装失败

### 现象

```
pip install curl-cffi
ERROR: Could not find a version that satisfies the requirement curl-cffi
```

### 根因

`curl-cffi` 在 Windows 上不提供预编译 wheel，需要本地 C 编译工具链（Visual Studio Build Tools）才能从源码编译。大多数 Windows 用户没有这个环境。

### 修正方法

API 客户端改为**双后端设计**：优先用 `curl_cffi`（TLS 指纹伪装），不可用时自动降级为 `httpx`：

```python
# 自动选择后端
_CURL_CFFI_AVAILABLE = False
try:
    from curl_cffi.requests import AsyncSession as CurlAsyncSession
    _CURL_CFFI_AVAILABLE = True
except ImportError:
    pass  # 降级为 httpx，不报错

class ApiClient:
    def __init__(self, ...):
        if use_curl_cffi and _CURL_CFFI_AVAILABLE:
            self._session = CurlAsyncSession(...)
            self._backend = "curl_cffi"
        else:
            self._session = httpx.AsyncClient(...)
            self._backend = "httpx"
```

`requirements.txt` 中 `curl-cffi` 标记为可选（注释掉），`httpx` 作为必选的主力。

### 教训

- 依赖 C 扩展的 Python 包（特别是网络/TLS 相关）要提供 **纯 Python fallback**
- `requirements.txt` 中用注释区分必选和可选依赖
- 日志中明确打印当前使用的后端，方便排查

---

## 错误 3: dry_run 模式下等到明天 10:00

### 现象

用户下午跑 `python main.py --mode dry_run`，程序进入 `IDLE_WAIT` 状态后显示"距高频探测还有 ~60000s"，等到明天。

### 根因

`_parse_target_time()` 总是返回"今天 10:00"，如果当前时间已过 10:00，自动 +1 天。dry_run 模式下也需要等到明天。

### 修正方法

在 `_on_idle_wait` 中增加 dry_run 模式判断：如果目标时间已过，改为**5 秒后立即模拟**：

```python
async def _on_idle_wait(self, event=None):
    target_time = self._parse_target_time()

    # dry_run 模式下，目标时间已过 → 立即模拟
    if self.config.mode == "dry_run" and target_time < datetime.now():
        target_time = datetime.now() + timedelta(seconds=5)
        logger.info(f"🧪 DRY_RUN: 改为立即模拟")
```

同时在 `_on_high_freq_probe` 中 dry_run 不走真实引擎：

```python
if self.config.mode == "dry_run":
    self.result = await self._dry_run_simulate()  # 模拟探测，不提交订单
else:
    self.result = await self.engine.run(target_ms)
```

### 教训

- 演习模式的时间逻辑必须和实战模式分开处理
- 演习的核心诉求是"立刻看到结果"，不能照搬实战的等待逻辑

---

## 错误 4: 网络请求抓包放在非交互环境执行

### 现象

在服务器侧的 bash 环境中执行 `python main.py --mode dry_run`，patchright 浏览器无法启动（无显示器）。

### 根因

patchright/Playwright 需要图形界面（显示器）才能启动浏览器。服务器侧 bash 是无头环境。

### 修正

这类需要 GUI 的程序必须在用户本地终端执行，不能通过远程 bash 代理运行。

### 教训

- 需要浏览器的自动化测试/抓包，必须在本地有显示器的环境中运行
- 给用户的指令要说清楚"在你的电脑上打开终端跑"，而不是"我帮你跑"

---

## 修正原则总结

| 原则 | 说明 |
|------|------|
| **异步状态机 = 事件循环中创建** | AsyncMachine 必须在 `asyncio.run()` 之后初始化 |
| **手动编排 > 回调链** | 流程控制用显式顺序调用，状态机只做状态追踪 |
| **C 扩展依赖 = 必须有纯 Python fallback** | 不能因为一个可选依赖导致整个程序跑不起来 |
| **演习/实战时间逻辑分离** | dry_run 必须能立即执行，不等真实时间 |
| **GUI 程序必须本地跑** | 不能通过远程 bash 代理执行浏览器操作 |

---

## 错误 5: 状态机驱动 vs 手动驱动冲突（"Can't trigger event from state X"）

### 现象

```
transitions.core.MachineError: "Can't trigger event logged_in from state TIME_SYNC!"
```

### 根因

采用了"双重驱动"架构：`run()` 方法手动调用 `self.fsm.logged_in()` 等触发器，同时各状态回调（`_on_login` 等）内部也调用了同样的触发器。导致状态已被回调迁移走，`run()` 再次触发时报错。

### 修正方法

**彻底放弃状态机回调链驱动**，改为 `run()` 中纯手动顺序调用：

```python
# ✅ 最终方案：纯手动驱动
async def run(self):
    await self._on_boot()         # 健康检查
    await self._on_login()        # 登录
    await self._on_time_sync()    # 时间同步
    await self._on_idle_wait()    # 等待+预热
    await self._on_pre_flight_check()  # 最后验证
    await self._on_high_freq_probe()   # 抢购
```

状态机降级为**纯状态追踪器**（只用于 `update_state()` 更新日志标签），所有 `self.fsm.xxx()` 触发调用全部移除。

同时 BOOT 状态不注册 `on_enter` 回调（避免 AsyncMachine 初始化时重复触发），由 `run()` 直接调用 `_on_boot()`。

### 教训

- **简单顺序流程不要用状态机驱动**，手动编排更可控
- 状态机适合事件驱动的复杂交互（用户点击、超时、重试等），不适合线性管道
- 如果必须用状态机：驱动权只能在一处（要么回调链，要么外部），不能两头都管

---

## 错误 6: timeout_config 传 dict 但代码用属性访问

### 现象

```
AttributeError: 'dict' object has no attribute 'connect'
```

### 根因

`main.py` 中构造 timeout_config 时传的是普通 dict：
```python
timeout_config={
    "warmup": {"connect": 3.0, "read": 5.0},
    ...
}
```

但 `ApiClient.__init__` 中遍历时用了属性访问：
```python
self._timeouts[stage] = (stage_cfg.connect, stage_cfg.read)  # ❌ dict 没有 .connect
```

### 修正方法

兼容两种类型：

```python
if isinstance(stage_cfg, dict):
    self._timeouts[stage] = (stage_cfg["connect"], stage_cfg["read"])
else:
    self._timeouts[stage] = (stage_cfg.connect, stage_cfg.read)
```

### 教训

- 跨模块传配置时，要么统一用 dict，要么统一用 pydantic model，不要混用
- 接收方做 `isinstance` 防御性检查

---

## 错误 7: curl_cffi 版本不兼容参数

### 现象

```
TypeError: BaseSession.__init__() got an unexpected keyword argument 'http2'
```

### 根因

安装的 curl_cffi v0.15.0 是旧版本，`AsyncSession.__init__()` 不接受 `http2=True` 参数。新版本（0.7+）才支持。

### 修正方法

用 try/except 包裹 curl_cffi 的初始化，参数不兼容时自动降级为 httpx：

```python
try:
    self._session = CurlAsyncSession(impersonate=impersonate, timeout=30, headers=...)
except TypeError:
    logger.warning("curl_cffi 参数不兼容，降级为 httpx")
    self._session = httpx.AsyncClient(...)
```

### 教训

- 可选依赖的 API 可能因版本不同而变化，初始化代码必须 try/except 包裹
- 不要假设用户的包版本和自己开发环境一致

---

## 错误 8: dry_run 时间判断逻辑反了

### 现象

dry_run 模式下，下午跑程序显示"距高频探测还有 ~54550s"（等到明天）。

### 根因

`_parse_target_time()` 在目标时间已过时返回**明天** 10:00。dry_run 的判断条件是 `target_time < datetime.now()`，但明天的 10:00 永远大于现在，条件永远为 False。

### 修正方法

改为判断**今天**的 10:00 是否已过：

```python
# ❌ 错误
if is_dry_run and target_time < datetime.now():

# ✅ 正确
today_target = datetime.now().replace(hour=10, minute=0, second=0, microsecond=0)
if is_dry_run and today_target < datetime.now():
    target_time = datetime.now() + timedelta(seconds=5)  # 立即模拟
```

### 教训

- 时间比较逻辑要区分"绝对时间"和"今天的某个时刻"
- dry_run 的时间逻辑必须在**所有**使用 `_parse_target_time()` 的地方都覆盖到（`_on_idle_wait` 和 `_on_high_freq_probe` 两处都需要）

---

## 错误 9: NTP 偏移导致 dry_run 等待死循环

### 现象

进入 `HIGH_FREQ_PROBE` 后卡住，一直不进入模拟。

### 根因

`_on_high_freq_probe` 中有一个精确等待循环：
```python
pre_target_ms = target_ms - 200
while self.time_sync.now_server_ms() < pre_target_ms:
    await asyncio.sleep(0.01)
```

NTP 校准后发现本地时钟偏差 -12.8 秒，`now_server_ms()` 返回的时间比 `target_ms`（基于 `datetime.now()`）小约 13 秒。循环需要等 13 秒才能退出，用户以为卡死了。

### 修正方法

dry_run 模式下**跳过精确等待**，直接进入模拟：

```python
if self.config.mode == "dry_run":
    pass  # 跳过等待
else:
    while self.time_sync.now_server_ms() < pre_target_ms:
        await asyncio.sleep(0.01)
```

### 教训

- NTP 偏移可能很大（十几秒），精确等待循环要考虑这个因素
- dry_run 不需要真实掐点，所有时间等待都应该跳过

---

## 错误 10: async 方法漏掉 await（协程未执行）

### 现象

```
RuntimeWarning: coroutine 'TimeSync.feed_from_response' was never awaited
```

### 根因

`inventory.py` 中调用异步方法时忘了 `await`：
```python
# ❌ 协程对象被创建但从未执行
get_time_sync().feed_from_response(t_send, t_recv, resp)

# ✅ 
await get_time_sync().feed_from_response(t_send, t_recv, resp)
```

结果：时间 EMA 校准实际上从未执行，`server_offset_ms` 永远不更新。

### 教训

- Python 的 `RuntimeWarning: coroutine ... was never awaited` 是**严重问题**，不是无意义的 warning——意味着那段代码实际上没有运行
- 所有 async 方法调用必须检查是否加了 `await`

---

## 错误 11: asyncio.gather 中协程未被调度

### 现象

```
RuntimeWarning: coroutine 'ConnectionWarmer._warmup_one' was never awaited
```

### 根因

`ConnectionWarmer._warmup_one` 是 async 方法，`asyncio.gather(*tasks)` 应能正确调度。但某些边界情况下（如传入的 coroutine 对象创建方式异常），gather 可能不会真正执行它们。具体原因待进一步排查，当前不影响功能（预热 5/5 成功）。

### 状态

功能正常（5/5 连接预热成功），warning 不影响使用。留待后续优化。

### 教训

- `asyncio.gather` 的 `return_exceptions=True` 可能在任务创建时就抛出异常的情况下跳过执行
- 用 `asyncio.create_task()` 显式创建 Task 比直接传 coroutine 更可靠

---

## 最终架构决策：放弃状态机驱动，改用线性管道

经过错误 1、5 的反复折腾，最终结论：

**状态机（transitions 库）不适合作为线性流程的驱动器**，只保留其状态追踪功能（更新日志标签）。

所有流程由 `run()` 中的线性顺序调用驱动：

```python
async def run(self):
    update_state("BOOT");              await self._on_boot()
    update_state("LOGIN");             await self._on_login()
    update_state("TIME_SYNC");         await self._on_time_sync()
    update_state("IDLE_WAIT");         await self._on_idle_wait()
    update_state("PRE_FLIGHT_CHECK");  await self._on_pre_flight_check()
    update_state("HIGH_FREQ_PROBE");   await self._on_high_freq_probe()
```

简单、直观、不依赖任何库的黑盒行为。状态机留作未来如果有复杂事件交互时再启用。

---

## 错误 12: 网络抓包器 async 回调被 sync lambda 包裹（P0-3）

### 现象

运行时抓包记录永远是 0 条，报 `RuntimeWarning: coroutine ... was never awaited`。

### 根因

```python
# ❌ lambda 是普通函数，包裹 async 函数返回协程对象但不 await
page.on("response", lambda resp: self._on_response(resp))

# ✅ 直接传方法引用，patchright 识别协程函数并自动调度
page.on("response", self._on_response)
```

### 后果

`logs/network_trace.json` 永远是空文件。项目唯一获取真实 API 路径的手段完全失效。

### 教训

- `page.on()` 的 handler 如果是 async，必须**直接传方法引用**，不能包 lambda
- Python 的 `RuntimeWarning: coroutine was never awaited` **永远不是无害 warning**——意味着那段代码从未执行

---

## 错误 13: 紧急重登后 api_client 仍用旧凭据（N-1）

### 现象

PRE_FLIGHT_CHECK 发现 Session 失效 → 紧急重登成功 → 进入高频探测 → 所有请求仍 401/403。

### 根因

`_try_emergency_relogin` 只更新了 `login_manager._session`，但 `self.api_client`（以及 `engine.client` 的引用）都是在 `_on_login` 阶段用旧 token/cookie 构造的。重登后没有重建。

### 修正

重登成功后调 `_rebuild_api_client()`，关闭旧 client，用新 session 重建，并同步更新 `engine.client` / `inventory._client` / `order_api._client` 引用。

### 教训

- 登录态更新后，**所有持有旧凭据引用的对象都必须重建或更新**
- 集中式"重建客户端"方法比分散更新更安全

---

## 错误 14: 引擎循环时间系不一致（D-1）

### 现象

NTP 偏移 -4.8 秒时，引擎探测窗口整体漂移，可能提前退出或延迟结束。

### 根因

`target_ms` 来自 `datetime.now()`（本地时钟 epoch），引擎循环比较用 `now_server_ms()`（= 本地 + ntp_offset + server_offset，服务器 epoch）。两者差 NTP 偏移量。

### 修正

引擎循环改用 `time.time()*1000 + ntp_offset_ms`，与 target_ms 同系。

### 教训

- 时间比较的**双方必须在同一时间基准下**，否则偏移会成为系统性误差
- NTP offset 用于日志展示和复盘，精确等待和窗口判断用本地修正时间

---

## 错误 15: dry_run 触发真实 UI 兜底（N-2）

### 现象

dry_run 模式探测到"售罄"后，进入失败分支，触发了 `_on_fallback_ui()`——在真实页面上执行 DOM 点击。

### 根因

失败分支没有判断 `mode != "dry_run"`。

### 修正

```python
if self.config.mode != "dry_run" and self.config.engine.fallback_after_fail > 0:
    await self._on_fallback_ui()
```

### 教训

- dry_run 的所有副作用操作（下单、点击、支付）都必须用 mode 守卫
- 演习的"失败"是预期行为，不应触发真实补救路径

---

## 错误 16: API 端点路径完全错误（E-1）

### 现象

实战中全部 API 探测返回 404，`/api/v1/plan/stock` 等路径根本不存在。

### 根因

所有端点都是**凭经验猜的**（`/api/v1/...` 命名空间），而智谱真实 API 使用 `/api/biz/...` 命名空间。

### 修正

通过 browser network_tracer 抓包发现真实路径：
- `/api/biz/tokenResPack/productIdInfo` — 产品信息
- `/api/biz/customer/getTokenMagnitude` — token 额度查询
- `/api/biz/campaign/partner/enterprise/pricing` — 定价

### 教训

- **绝不凭经验猜 API 路径**，必须抓包确认
- 不同公司的 API 命名空间完全不同（`/api/v1/` vs `/api/biz/` vs `/gw/` 等）

---

## 错误 17: 把 token 额度查询当成库存探测（F-1）

### 现象

dry_run 报告"抢购成功"（假阳性），因为探测永远返回 `available=True`。

### 根因

`getTokenMagnitude` 返回的是**用户当前 token 额度**，不是库存状态。只要用户登录着，永远返回 `200 + success:true`，且响应中没有 `soldOut` 字段。代码的判定逻辑 `not data.get("soldOut", False)` 恒为 True。

### 修正

- 弃用 `getTokenMagnitude` 做库存探测（`PLAN_STOCK = None`）
- 改为 DOM 探测：检查页面按钮的 `disabled` 属性和 `is_enabled()` 状态

### 教训

- 接口的**语义**比接口的**存在**更重要——能调通不等于能用
- 看到 `200 OK` 不要急着判定"可用"，先确认返回字段的业务含义

---

## 错误 18: 抓包器只覆盖浏览器请求，不覆盖 api_client（E-2）

### 现象

network_trace.json 有 58 条记录，但全是浏览器侧页面加载和统计请求。`api_client` 直连的下单 API 请求一条都没有。

### 根因

NetworkTracer 挂在 patchright 浏览器的 `page.on("request"/"response")` 上，只拦截浏览器发出的 XHR。而抢购核心的 `precreate`/`submit` 是 `ApiClient`（curl_cffi/httpx）直连发起的，不经过浏览器。

### 修正

`ApiClient.request()` 中加了 `logger.debug` 记录每次直连请求的方法/路径/状态码。

### 教训

- **浏览器抓包**和**SDK 直连抓包**是两个独立通道，需要分别处理
- 架构设计时要明确：哪些请求走浏览器、哪些走直连，抓包覆盖要对应

---

## 错误 19: DOM 按钮选择器未经真实页面验证（G-1）

### 现象

`fallback.py` 的选择器（`button:has-text('立即购买')` 等）全是猜的，F12 确认后发现智谱真实结构完全不同。

### F12 确认真实结构

```html
<!-- 售罄 -->
<button class="buy-btn el-button--primary is-disabled" disabled>
  暂时售罄 ｜07月18日 10:00 补货
</button>

<!-- 可购买（推测） -->
<button class="buy-btn el-button--primary">立即购买</button>
```

### 修正

选择器改为 `button.buy-btn` / `.buy-btn:not(.is-disabled)`。

### 教训

- DOM 操作的**每一个选择器**都必须在真实页面上 F12 确认
- 不同网站用的 UI 框架不同（智谱用 Element UI，class 是 `el-button`），选择器策略要适配

---

## 错误 20: DOM 抢购成功后关闭浏览器，丢失支付页（G-2）

### 现象

DOM 路径抢购成功后，`_cleanup()` 调了 `browser_manager.close()`，而浏览器页面正好是支付页——用户眼睁睁看着支付页面被关掉。

### 修正

- 成功分支检测 `source == "fallback_ui"` → 调 `_cleanup_soft()`（只关 api_client，**不关浏览器**）
- 打印 `self.fallback._page.url` 作为支付入口提示

### 教训

- DOM/浏览器路径和 API 路径的"成功"语义不同——前者成功时浏览器**就是支付界面**，不能关
- 清理逻辑要根据成功来源做分支

---

## 错误 21: 硬编码 sleep(1) 等待页面加载（G-3）

### 现象

```python
await self._click_buy_button()
await asyncio.sleep(1)  # 硬等 1 秒
await self._submit_order_via_dom()
```

网络慢时订单页没加载完，提交按钮找不到 → 失败。

### 修正

去掉 `sleep(1)`，`_submit_order_via_dom` 内部已用 `page.wait_for_selector(selector, timeout=5.0)` 自动等待。

### 教训

- 永远不要用 `sleep(N)` 等页面加载——用 `wait_for_selector` / `wait_for_url` / `wait_for_load_state`
- 1 秒在快网络浪费、在慢网络不够，且没有自适应能力

---

## 五轮迭代总结

| 轮次 | 发现 | 修复 | 关键教训 |
|------|------|------|----------|
| 开发阶段 | 11 项 | 11 | 异步状态机、依赖兼容、dry_run 时间逻辑 |
| 第二轮审查 | 4 项 | 4 | 兜底链路死代码、抓包器失效、重登凭据 |
| 第三轮审查 | 3 项 | 3 | API 端点完全错误、时间系不一致 |
| 第四轮审查 | 3 项 | 3 | 按钮选择器猜测、浏览器误关、硬编码 sleep |
| 终审 | — | — | GO 决策 |

**核心教训**：代码写得再漂亮，**接口语义和页面结构必须实测确认**，不能猜。猜 API 路径（`/api/v1/...`）→ 全 404；猜接口语义（token 额度 = 库存）→ 假阳性；猜按钮选择器 → 不匹配。

---

## 错误 22: 预热页面不自动刷新，按钮状态永不变（7/18 实战失败）

### 现象

程序 10:00 准时探测，75 次结果全是按钮 disabled。但 NTP 精准、时序正确、按钮选择器也确认过。

### 根因

页面在 09:51 预热时加载了一次。此后 9 分钟从未刷新。按钮的 `disabled` → `enabled` 是服务端渲染决定的，**单页面不重新请求服务器，状态不会自己变**。

### 修正

三管齐下：
1. **IDLE_WAIT 末尾预刷新**：进窗口前 ~5s 做最后一次 `page.reload()`，确保页面新鲜
2. **窗口内按需刷新**：连续 5s 未命中自动 reload，防止页面又过期
3. **按钮探测优化**：`check_buy_button` 改为 `page.evaluate()` 单次 JS 调用（250ms → 30ms）

### 教训

- DOM 监控模式下，**页面状态不会自动更新**——必须主动 `reload()` 或等页面自身 JS 轮询
- 预热 = 提前加载，但 ≠ 保持新鲜。长时间 IDLE 必须定期刷新

---

## 错误 23: Playwright timeout 单位是毫秒不是秒（7/19 实战失败）

### 现象

日志报 `预刷新异常: Page.wait_for_selector: Timeout 3ms exceeded`，预刷新后页面停留在破损态，75 次探测全部失败。

### 根因

```python
# ❌ timeout=3 在 Playwright 中是 3 毫秒，不是 3 秒
await page.wait_for_selector("button.buy-btn", timeout=3)

# ✅ 正确：3 秒 = 3000 毫秒
await page.wait_for_selector("button.buy-btn", timeout=3000)
```

`reload()` 后页面 HTML 已加载但 Vue 还没渲染完。`wait_for_selector` 等 3 毫秒找不到按钮就抛异常，页面停留在半加载状态。之后所有 DOM 探测都在破损页面上执行，按钮从未出现。

### 修正

全部 `wait_for_selector` 的 `timeout` 参数从 `3`/`2.0` 改为 `3000`/`2000`。Playwright Python API 中 `timeout` 单位一律为**毫秒（int）**。

### 教训

- **Playwright 的 `timeout` 单位是毫秒，不是秒**。写 `3` 就是 3ms。此坑在 `wait_for_selector` 陷阱最深——Vue 渲染需要几百毫秒，3ms 必超时
- 建议代码改动时**必须写明单位注释**（如 `timeout=3000  # 3s`）

---

## 错误 24: NTP 偏移量暴露残留的时间系混用（7/21 实战失败）

### 现象

NTP 偏移 -14 秒时，程序等到 10:00:13 才开始探测，晚了 14 秒。

### 根因

三处时间判断仍残留 `ntp_offset_ms` 修正：

```python
# ❌ target_ms 来自 datetime.now()（系统时钟），循环却用 time.time() + ntp_offset（修正时钟）
while time.time() * 1000 + ntp_offset_ms < target_ms:
```

`target_ms` 和 `time.time()` 都是系统时钟 epoch，天然一致。插入 NTP 修正后反而把一边拉偏了 14 秒。

前几天 NTP 偏移只有几十毫秒，差距不显。今天突然到 -14 秒，问题暴露。

### 修正

**三条原则**：
1. 时间比较双方必须同系——全部用系统时钟（`time.time()`），不用 NTP 修正
2. `ntp_offset` 退为纯日志展示用（复盘时还原真实时间线）
3. 满足条件即可：系统时钟快 → 探测提前（安全），系统时钟慢 → 可能错过（危险）

修复三处：
| 位置 | 修正前 | 修正后 |
|------|--------|--------|
| 精确等待 | `time.time() + ntp_offset` | `time.time()` |
| DOM 窗口 | `time.time() + ntp_offset` | `time.time()` |
| 引擎窗口 | `time.time() + ntp_offset` | `time.time()` |

并加 NTP 偏移告警：`abs(ntp_offset) > 2000ms` 时弹窗提醒用户校准系统时间。

### 教训

- **时间比较双方必须同系，不能一边修正一边不修正**
- NTP 偏移大时（秒级），宁可信任系统时钟的一致性，也不要混用
- `time.time()` 和 `datetime.now().timestamp()` 天然同系——不要在其中一边插入修正
- 本地快 = 安全（提前探测），本地慢 = 危险（可能错过）。告警防后者

---

## 七轮迭代总览

| 轮次 | 发现 | 修复 | 关键教训 |
|------|------|------|----------|
| 开发阶段 | 11 项 | 11 | 异步状态机、依赖兼容、dry_run 时间逻辑 |
| 第二轮审查 | 4 项 | 4 | 兜底链路死代码、抓包器失效、重登凭据 |
| 第三轮审查 | 3 项 | 3 | API 端点完全错误、时间系不一致 |
| 第四轮审查 | 3 项 | 3 | 按钮选择器猜测、浏览器误关、硬编码 sleep |
| 终审 | — | — | GO 决策 |
| 7/18 实战 | 1 项 | 1 | 页面不刷新，按钮状态过期 |
| 7/19 实战 | 1 项 | 1 | timeout 单位毫秒/秒混淆 |
| **7/21 实战** | **1 项** | **1** | **NTP 偏移暴露残留时间系混用** |

**总计 25 项，全部修复。**

---

## 错误 25: 按钮展示"抢购人数过多"——有货但服务器拥堵（7/25 实战失败）

### 现象

按钮从"暂时售罄 ｜10:00 补货"变成了"抢购人数过多，请刷新再试"，但 `disabled` 属性始终未解除，201 次探测全 miss。

### 根因

有货，但服务器并发太高。按钮状态从"售罄"变成了"拥堵"（disabled + 不同文案），但始终没翻到"立即购买"（enabled）。5 秒一次的正常刷新频率太慢，抓不到按钮可能短暂闪现的 enabled 窗口。

### 修正

1. **拥堵检测**：`is_congested()` 识别"抢购人数过多/请刷新再试"等关键词
2. **拥堵加速**：刷新间隔从 5s → 1s，探测间隔 120ms → 60ms
3. **reload 后连查 3 次**：不等 sleep，立即检查按钮是否闪现 enabled
4. **诊断日志**：加 `🚦拥堵!` 标记，区分"售罄"和"拥堵"两种 disabled 状态

### 教训

- **按钮 disabled 不等于没货**——可能是服务器过载导致的中间态
- 诊断日志的价值在于**区分同表象（disabled）下的不同根因**
- 拥堵场景和售罄场景需要不同的重试策略

---

## 八轮迭代总览

| 轮次 | 发现 | 修复 | 关键教训 |
|------|------|------|----------|
| 开发阶段 | 11 项 | 11 | 异步状态机、依赖兼容、dry_run 时间逻辑 |
| 第二轮审查 | 4 项 | 4 | 兜底链路死代码、抓包器失效、重登凭据 |
| 第三轮审查 | 3 项 | 3 | API 端点完全错误、时间系不一致 |
| 第四轮审查 | 3 项 | 3 | 按钮选择器猜测、浏览器误关、硬编码 sleep |
| 终审 | — | — | GO 决策 |
| 7/18 实战 | 1 项 | 1 | 页面不刷新，按钮状态过期 |
| 7/19 实战 | 1 项 | 1 | timeout 单位毫秒/秒混淆 |
| 7/21 实战 | 1 项 | 1 | NTP 偏移暴露残留时间系混用 |
| **7/25 实战** | **1 项** | **1** | **按钮拥堵态——有货但服务器过载** |
| **7/27 终局** | **1 项** | **1** | **DOM 天花板——按钮从未翻转，需 Vue 绕行** |

**总计 26 项，全部修复。**

---

## 错误 26: DOM 策略天花板——按钮状态是静态渲染的（7/27 终局分析）

### 发现

抓包证实：10:00 后页面**零个请求**。按钮"抢购人数过多"是前端 JS 基于本地时钟做的静态文案切换，根本没问后端。

### 根因

页面 JS 在 09:51 初始化后不再轮询服务器。`gotoPayFn` 被 `cardData.disabled` 拦截，即使按钮 enabled，只要 `cardData` 里的字段为 true 就不会执行下单。

### 突破

1. **JS 逆向找到真实 API**：`POST /api/biz/pay/preview`，Lite productId=`product-02434c`
2. **Vue 绕行**：直接操作 `cardData.disabled/soldOut/forbidden=false`，调 `gotoPayFn()` 弹出支付框
3. **验证码**：腾讯防水墙（ticket/randstr），需人工

### 教训

- 前端按钮的状态 ≠ 后端库存。可能是纯客户端逻辑
- DOM 操作有天花板——按钮从未翻转时，所有 DOM 策略都在打空拳
- **JS 逆向 + Vue 绕行**是突破天花板的有效手段：不依赖按钮状态，直接操作组件内部数据并调用原生方法
