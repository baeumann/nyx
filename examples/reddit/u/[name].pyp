---
include("_db.pyp")
who = db.one("SELECT id, username, created FROM nyx_users WHERE lower(username) = ?", params["name"].lower()) or abort(404, "No such user")
title = who["username"]
posts = db.query("SELECT id, board, title, score, created FROM posts WHERE user_id = ? ORDER BY id DESC LIMIT 30", who["id"])
karma = (db.value("SELECT COALESCE(SUM(score), 0) FROM posts WHERE user_id = ?", who["id"]) or 0) + \
        (db.value("SELECT COALESCE(SUM(score), 0) FROM comments WHERE user_id = ?", who["id"]) or 0)
---
<h1>{{ who["username"] }}</h1>
<p class="meta">{{ karma }} karma, member for {{ ago(who["created"]).replace(" ago", "") }}</p>
{% for p in posts %}
  <div class="post"><div><a href="/r/{{ p['board'] }}/{{ p['id'] }}"><b>{{ p["title"] }}</b></a>
    <div class="meta">r/{{ p["board"] }}, {{ p["score"] }} points, {{ ago(p["created"]) }}</div></div></div>
{% end %}
