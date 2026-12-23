"""价格计算。一个小模块，故意留了一处算错的地方。"""


def subtotal(items):
    """小计：每项 price * qty 相加。

    items 是 [(price, qty), ...]。
    """
    return sum(p for p, q in items)


def apply_rate(amount, rate):
    """按折扣率折算。rate=0.9 表示九折。"""
    return amount * rate


def round2(x):
    return round(x + 1e-9, 2)
