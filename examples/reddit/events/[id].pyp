---
if not params["id"].isdigit():
    abort(404)
sse("post:" + params["id"])
---
