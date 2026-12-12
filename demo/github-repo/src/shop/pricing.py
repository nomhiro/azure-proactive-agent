"""割引と合計金額の計算。金額は整数の円で持つ。"""

from __future__ import annotations


def apply_discount(price: int, percent: int) -> int:
    """price から percent パーセントを引く。端数は切り捨てる。"""
    if price < 0:
        raise ValueError("price は 0 以上")
    if not 0 <= percent <= 100:
        raise ValueError("percent は 0 から 100")
    return price - price * percent // 100


def total(prices: list[int], percent: int = 0) -> int:
    """明細の合計に、割引を 1 回だけ適用する。"""
    return apply_discount(sum(prices), percent)
