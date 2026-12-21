"""The accuracy check: the operator says whether tags fit a sample of pictures.

A round is one sample. A *quick* round draws (picture, tag) pairs at random
from what the tag plan would write, so the share of "yes" is how often
Siftar's tags are right. A *tag* round draws pictures for one tag across each
model's range of scores, a little under the cutoff included.

The worker draws the sample and puts the pictures in a RAM disk (job.py,
pictures.py). The web page shows them one at a time and keeps the answers
(store.py). gate.py decides whether a picture may be shown at all, when it is
drawn, when it is fetched, and again each time it is served. sample.py is the
arithmetic.

Nothing here writes to Immich. Answers are per-asset results: they stay in
the database, never in logs, reports, job params, audit rows or notifications.
"""
