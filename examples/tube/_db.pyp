---
# Videos are stored OUTSIDE the site folder (default ./tube-data, or env TUBE_DATA), so nobody can fetch them by file name.
DATA = os.environ.get("TUBE_DATA", os.path.join(os.getcwd(), "tube-data"))
if not getattr(site, "_tube_ready", False):
    site.tables()
    os.makedirs(DATA, exist_ok=True)
    db.script("""CREATE TABLE IF NOT EXISTS videos (id %(pk)s, user_id BIGINT NOT NULL, username VARCHAR(40) NOT NULL,
        title VARCHAR(200) NOT NULL, ext VARCHAR(8) NOT NULL, mime VARCHAR(60) NOT NULL, size BIGINT NOT NULL,
        views INTEGER NOT NULL DEFAULT 0, created DOUBLE PRECISION)""" % {"pk": db.pk})
    site._tube_ready = True

def human(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return "%.0f %s" % (n, unit) if unit == "B" else "%.1f %s" % (n, unit)
        n /= 1024
---
