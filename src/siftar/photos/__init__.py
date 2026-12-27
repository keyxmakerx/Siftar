"""The Photos page: which item has which tag, and what couldn't be read.

``index``: worker side, a small table to sort and filter thousands of items by.
``pics``: the small pictures of the open page, in the RAM disk only.
``keeper``: the worker's thread that does both, also while a long job runs.
``view``: what the signed-in page gets.

Which item has which tag is for the signed-in page only. It never goes into a
log line, a job's counts, the audit log, a notification or to an AI app.
"""
