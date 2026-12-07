"""Benchmark workload 2: a little user code driving a lot of pure-Python
standard library code (fractions, statistics, textwrap)."""
import statistics
import textwrap
from fractions import Fraction


def harmonic(n):
    total = Fraction(0)
    for k in range(1, n + 1):
        total += Fraction(1, k)
    return total


def summarize(values):
    return statistics.mean(values), statistics.median(values), statistics.pstdev(values)


h = harmonic(300)
stats = summarize([float(Fraction(i, 7)) for i in range(2000)])
text = textwrap.fill("lorem ipsum dolor sit amet " * 400, width=60)
print(len(str(h.denominator)), [round(s, 3) for s in stats], text.count("\n"))
