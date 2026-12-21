"""Second opinions: a large, slow picture model that judges Siftar's tags.

The taggers are quick and know a fixed list of labels. A judge is a general
picture model (a catalogue model with task "caption") that is shown a picture
and the operator's own list of tags, and says which ones apply. It runs in
the captioner service, which has no network, and is one more source beside
the taggers: its answers go into the ordinary ``scores`` table and count for
a tag, and for ``min_sources``, like any other model's.

What it may never do:

* see a picture that no child-safety model has cleared (tagging/job.py has
  the one rule for that, shared with learned and detector tags);
* count as a child-safety model itself;
* let a picture through when it says a minor may be shown, or can't tell:
  such a picture is held for good, and there is no setting for that.

The list of questions comes from the operator's tag mapping each time it is
needed. Tag names and questions are never stored, logged or reported: stored
answers are filed under a keyed hash of each (questions.py).
"""
