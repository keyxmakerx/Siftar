"""Write down speech in videos with whisper.cpp, into a Siftar block of each
video's description (see ``siftar.describe`` for the write rules).

The playback video is streamed from Immich straight into ffmpeg's stdin and
never written to disk. ffmpeg turns the first minutes of its sound into 16 kHz
mono audio in memory; whisper-cli reads that from its stdin. Both run with a
bare environment, a wall-clock limit (the whole process group is killed when
it runs out) and their messages discarded. Only exit codes and counts are
logged; the words go straight into Immich.
"""
