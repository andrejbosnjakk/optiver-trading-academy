"""FloorBandit guardrails: one level per epoch, never below the hedge-cost floor, exploit-only mode,
and it learns the best arm with discounting.

Run:  python -m optisim.tests.test_bandit
"""
import random

from optisim.strategies.fv_engine import FloorBandit


def main():
    b = FloorBandit((0.10, 0.15, 0.20, 0.25, 0.30), start=2)
    for _ in range(200):                       # moves at most one level
        prev = b.i
        b.choose()
        assert abs(b.i - prev) <= 1
        b.update(b.i, random.gauss(0, 1))
    b.i = 0
    for k in range(1, 5):                      # below the floor: climbs one level per epoch
        b.choose(min_i=4)
        assert b.i == k, (b.i, k)
    b.choose(min_i=4)
    assert b.i == 4
    # learns the best arm (level 1 pays 10, others 0) and exploit mode follows the posterior mean
    b, rng = FloorBandit((0.03, 0.05, 0.07, 0.09), start=3, seed=1), random.Random(2)
    for _ in range(300):
        b.choose()
        b.update(b.i, (10 if b.i == 1 else 0) + rng.gauss(0, 2))
    picks = []
    for _ in range(50):
        b.choose(explore=False)
        picks.append(b.i)
        b.update(b.i, (10 if b.i == 1 else 0) + rng.gauss(0, 2))
    assert picks.count(1) >= 45, picks
    # discounting: after the best arm changes to level 3 it moves there
    for _ in range(300):
        b.choose()
        b.update(b.i, (10 if b.i == 3 else 0) + rng.gauss(0, 2))
    assert b.i == 3, b.i
    print("PASS")


if __name__ == "__main__":
    main()
