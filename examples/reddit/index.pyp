---
include("_db.pyp")
title = "nyxit"
sort = query.get("sort", "hot")
def front():
    rows = db.query("SELECT id, board, username, title, score, comments, created FROM posts ORDER BY id DESC LIMIT 200")
    return hot(rows)[:30] if sort == "hot" else rows[:30]
# the front page is shared by everybody: compute it at most every 10 seconds (the cache is shared by all workers)
posts = cache.remember("front:" + sort, 10, front)
mine = my_votes("post", [p["id"] for p in posts])
boards = db.query("SELECT board, COUNT(*) AS n FROM posts GROUP BY board ORDER BY n DESC LIMIT 10")
---
<h1>{{ "Hot" if sort == "hot" else "New" }}</h1>
<p class="meta">Boards: {% for b in boards %}<a href="/r/{{ b['board'] }}">r/{{ b["board"] }}</a> {% end %}
  <a href="/r/general">+ start posting</a></p>
{% for p in posts %}
  {% set v = mine.get(p["id"], 0) %}
  <div class="post">
    {% include "_votes.pyp", kind="post", item=p, v=v %}
    <div>
      <a href="/r/{{ p['board'] }}/{{ p['id'] }}"><b>{{ p["title"] }}</b></a>
      <div class="meta">r/{{ p["board"] }} by <a href="/u/{{ p['username'] }}">{{ p["username"] }}</a>, {{ ago(p["created"]) }}, {{ p["comments"] }} comments</div>
    </div>
  </div>
{% end %}
{% if not posts %}<p>Nothing here yet. Be the first: <a href="/r/general">post in r/general</a>.</p>{% end %}
