"""AI access: apps that may use Siftar over MCP (the Model Context Protocol).

Off until the operator turns it on. What an app may read leaves the server and
goes to whoever runs that app, so everything here fails closed:

* Each app is a **connection** with its own key and its own permissions, and
  sees one Immich server. A permission is allowed, "ask me" or denied; one
  that is missing or unknown is denied (``permissions``, ``store``).
* An app can ask for a permission. Only the signed-in page can give one.
* **Hidden tags** are left out of every answer, with (unless the operator
  says otherwise) the items that carry them, before anything is counted
  (``hidden``, ``names``, ``counts``).
* Pictures, file names, places, people, descriptions and text read from
  pictures are never offered. There is no permission for them.
* **Changes** are named by tag, never by item. Each is counted in a practice
  run first, then waits for the operator's yes unless they allowed that kind
  (``changes``). They are kept apart from the tag plan and the rules
  (``marks``), and can be undone.

The endpoint itself is ``api/mcp.py``, the page's routes ``api/ai_routes.py``.
"""
