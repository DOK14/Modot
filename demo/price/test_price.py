from price import subtotal, apply_rate, round2

assert subtotal([(10, 2), (5, 3)]) == 35, subtotal([(10, 2), (5, 3)])
assert subtotal([]) == 0, subtotal([])
assert apply_rate(100, 0.9) == 90
assert round2(0.145) == 0.15, round2(0.145)
print("ok")
