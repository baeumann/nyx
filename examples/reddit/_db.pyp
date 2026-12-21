---
# Creates the tables once per process.  Works on sqlite and PostgreSQL (db.pk is the right "auto id" for each).
if not getattr(site, "_forum_ready", False):
    site.tables()
    db.script("""
CREATE TABLE IF NOT EXISTS posts (id %(pk)s, board VARCHAR(40) NOT NULL, user_id BIGINT NOT NULL, username VARCHAR(40) NOT NULL,
    title VARCHAR(300) NOT NULL, body TEXT, score INTEGER NOT NULL DEFAULT 0, comments INTEGER NOT NULL DEFAULT 0, created DOUBLE PRECISION);
CREATE TABLE IF NOT EXISTS comments (id %(pk)s, post_id BIGINT NOT NULL, parent_id BIGINT, user_id BIGINT NOT NULL,
    username VARCHAR(40) NOT NULL, body TEXT NOT NULL, score INTEGER NOT NULL DEFAULT 0, created DOUBLE PRECISION);
CREATE TABLE IF NOT EXISTS votes (user_id BIGINT NOT NULL, kind VARCHAR(8) NOT NULL, target BIGINT NOT NULL, v INTEGER NOT NULL,
    PRIMARY KEY (user_id, kind, target));
CREATE INDEX IF NOT EXISTS posts_board ON posts (board, created);
CREATE INDEX IF NOT EXISTS comments_post ON comments (post_id);
""" % {"pk": db.pk})
    site._forum_ready = True

def ago(t):
    s = int(time.time() - t)
    for n, unit in ((86400, "d"), (3600, "h"), (60, "m")):
        if s >= n:
            return "%d%s ago" % (s // n, unit)
    return "just now"

def hot(posts):
    now = time.time()
    return sorted(posts, key=lambda p: (p["score"] + 1) / ((now - p["created"]) / 3600 + 2) ** 1.5, reverse=True)

def my_votes(kind, ids):
    """{target id: +1/-1} for what the logged-in user voted on these items."""
    if not user or not ids:
        return {}
    marks = ", ".join("?" * len(ids))
    rows = db.query("SELECT target, v FROM votes WHERE user_id = ? AND kind = ? AND target IN (%s)" % marks, user["id"], kind, *ids)
    return {r["target"]: r["v"] for r in rows}

def safe_next(url):
    return url if url and url.startswith("/") and not url.startswith("//") else "/"
---
