---
include("_db.pyp")
title = "nyxtube"
videos = db.query("SELECT id, username, title, views, created FROM videos ORDER BY id DESC LIMIT 60")
---
<h1>Videos</h1>
<div class="grid">
{% for v in videos %}
  <div class="card"><a href="/watch/{{ v['id'] }}"><b>{{ v["title"] }}</b></a>
    <div class="meta">{{ v["username"] }}, {{ v["views"] }} views</div></div>
{% end %}
</div>
{% if not videos %}<p>No videos yet. <a href="/upload">Upload the first one.</a></p>{% end %}
