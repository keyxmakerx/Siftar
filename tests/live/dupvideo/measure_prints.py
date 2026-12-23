# ruff: noqa
import sys, glob, collections, time, pickle, os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from siftar.dupvideo import prints, compare
from siftar.scoring.video import duration
import numpy as np

t = time.time()
fs = sorted(glob.glob(sys.argv[1] + "/*__*.*"))


def one(f):
    d = duration("ffprobe", Path(f), 60)
    return compare.Video(d, prints.unpack(prints.read("ffmpeg", Path(f), d, timeout=300).pack()))


with ThreadPoolExecutor(4) as ex:
    vs = list(ex.map(one, fs))
print("read", round(time.time() - t, 1))
t = time.time()
P, loops = compare.pairs(vs)
print(
    "compare",
    round(time.time() - t, 2),
    "pairs",
    len(P),
    "repeat themselves",
    len(loops),
    [Path(fs[i]).stem for i in sorted(loops)][:40],
)
nm = [tuple(Path(f).stem.split("__")) for f in fs]
wrong = [(nm[a], nm[b]) for a, b in P if nm[a][0] != nm[b][0]]
print("wrong", len(wrong), wrong[:5])
S = {frozenset(p) for p in P}
ix = {n: i for i, n in enumerate(nm)}
tot = collections.Counter()
hit = collections.Counter()
miss = collections.defaultdict(list)
short = collections.Counter()
for (c, v), i in ix.items():
    if v == "original":
        continue
    o = ix[(c, "original")]
    tot[v] += 1
    if frozenset((o, i)) in S:
        hit[v] += 1
    elif not compare.fits(vs[o].length, vs[i].length):
        short[v] += 1
    else:
        miss[v].append(c)
for v in tot:
    print(f"{v:12} {hit[v]}/{tot[v]} too short {short[v]} missed", miss[v][:6])


# Different clips and different pieces of one film: how close do they come?
def top(rows, what):
    rows.sort(key=lambda r: -r[0])
    print(what, len(rows), [(round(r[0], 2), *r[1:]) for r in rows[:5]])


o = [(n, vs[i]) for n, i in ix.items() if n[1] == "original"]
rows = []
for x in range(len(o)):
    for y in range(x + 1, len(o)):
        a, b = sorted((o[x][1], o[y][1]), key=lambda v: v.length)
        m = max((compare.same(a, b, s).movement for s in range(int(-b.length * 8), 9)), default=0)
        rows.append((m, o[x][0][0], o[y][0][0]))
top(rows, "closest different originals")
low = []
for f in S:
    a, b = sorted((vs[i] for i in f), key=lambda v: v.length)
    low.append(compare.best(a, b, range(int((a.length - b.length) * 8) - 12, 12)).movement)
print("lowest movement of a pair", np.round(np.percentile(low, [0, 1, 5, 50]), 3))
