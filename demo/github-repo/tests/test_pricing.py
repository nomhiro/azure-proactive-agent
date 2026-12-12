import pytest

from shop.pricing import apply_discount, total


def test_discount_rounds_down():
    assert apply_discount(999, 10) == 900


def test_no_discount_keeps_the_price():
    assert apply_discount(1200, 0) == 1200


def test_full_discount_is_free():
    assert apply_discount(1200, 100) == 0


@pytest.mark.parametrize(("price", "percent"), [(-1, 0), (100, -1), (100, 101)])
def test_invalid_input_is_rejected(price: int, percent: int):
    with pytest.raises(ValueError):
        apply_discount(price, percent)


def test_total_applies_the_discount_once():
    assert total([1000, 500, 500], 25) == 1500


def test_total_of_nothing_is_zero():
    assert total([]) == 0
