"""Describe pictures overnight with a local captioning model.

The model runs in the separate ``captioner`` service (``siftar captioner``),
which has no network at all: it starts llama.cpp's server on a unix socket in
a small RAM disk it shares with the worker, only while the worker holds a
lease, and stops it when the lease ends. The worker sends each picture's
preview over that socket and writes the answer into a Siftar block of the
picture's description, with the same rules as text in pictures (see
``siftar.describe``). Nothing of a description is logged or kept.
"""
