---
user_id = params["id"]                   # /users/42  ->  "42"
if not user_id.isdigit():
    abort(404, "No such user")
title = "User " + user_id
---
<h1>User {{ user_id }}</h1>
<p>The file <code>users/[id].pyp</code> answers every <code>/users/&lt;number&gt;</code>.</p>
