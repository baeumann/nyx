---
include("_db.pyp")
title = "Sign up"
error = None
if method == "POST":
    try:
        auth.register(form.get("username"), form.get("password"), form.get("email") or None)
        auth.login(form["username"], form["password"])
        redirect("/")
    except ValueError as ex:
        error = str(ex)
---
<h1>Sign up</h1>
{% if error %}<p class="error">{{ error }}</p>{% end %}
<form class="card" method="post">
  <input name="username" placeholder="username" required minlength="3" maxlength="32">
  <input name="email" type="email" placeholder="email (optional)">
  <input name="password" type="password" placeholder="password (8+ characters)" required minlength="8">
  <button>Create account</button>
</form>
