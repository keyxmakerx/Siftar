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

The endpoint itself is ``api/mcp.py``, the page's routes ``api/ai_routes.py``.
"""
