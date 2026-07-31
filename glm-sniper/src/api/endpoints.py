"""
API 端点常量 — 7/27 JS 逆向确认的真实路径
"""

# ============================================================
# 支付下单（已确认）
# ============================================================

# 支付预览/库存检查（验证码后调用）
PAY_PREVIEW = "/api/biz/pay/preview"
# 请求体: {"productId":"product-02434c","invitationCode":"","ticket":"...","randstr":"..."}
# 响应: {"code":200,"data":{"soldOut":true/false,...}}

# 支付提交（预览通过后调用，待抓包确认路径）
# 推测: /api/biz/pay/create 或 /api/biz/pay/submit
PAY_CREATE = "/api/biz/pay/create"

# ============================================================
# 产品 ID（已确认）
# ============================================================

# Lite 套餐真实 productId
PRODUCT_ID_LITE = "product-02434c"

# ============================================================
# 库存探测 — 改用 PAY_PREVIEW
# ============================================================

PLAN_STOCK = "/api/biz/pay/preview"

# ============================================================
# 用户/产品信息
# ============================================================

USER_INFO = "/api/user/info"
PRODUCT_INFO = "/api/biz/tokenResPack/productIdInfo"
TOKEN_MAGNITUDE = "/api/biz/customer/getTokenMagnitude"

# ============================================================
# 下单（旧占位，待确认）
# ============================================================

ORDER_PRE_CREATE = "/api/biz/pay/preview"      # 替代旧占位
ORDER_SUBMIT = "/api/biz/pay/create"             # 推测，待确认
