---
include("_db.pyp")
title = "Log in"
error = None
nxt = query.get("next") or form.get("next") or "/"
next_url = nxt if nxt.startswith("/") and not nxt.startswith("//") else "/"
if method == "POST":
    if auth.login(form.get("username"), form.get("password")):
        redirect(next_url)
    error = "Wrong username or password"
---
<h1>Log in</h1>
{% if error %}<p class="error">{{ error }}</p>{% end %}
<form class="box" method="post">
  <input type="hidden" name="next" value="{{ next_url }}">
  <input name="username" placeholder="username" required>
  <input name="password" type="password" placeholder="password" required>
  <button>Log in</button>
</form>
