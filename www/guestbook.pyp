<?py
title = "Guestbook"
db.script("""CREATE TABLE IF NOT EXISTS guestbook (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL, message TEXT NOT NULL, created TEXT DEFAULT CURRENT_TIMESTAMP)""")
error = None

if request.method == "POST":
    csrf_check()
    name, message = POST.get("name", "").strip(), POST.get("message", "").strip()
    if not name or not message:
        error = "Please fill in both fields."
    else:
        db.execute("INSERT INTO guestbook (name, message) VALUES (?, ?)", name[:60], message[:500])
        redirect("/guestbook")                      # post/redirect/get

entries = db.query("SELECT * FROM guestbook ORDER BY id DESC LIMIT 50")
include("_header.pyp")
?>
<h1>Guestbook</h1>

<?py if error: ?>
  <p class="error"><?= error ?></p>
<?py end ?>
<form method="post">
  <?= csrf_field() ?>
  <label>Name <input name="name" maxlength="60"></label>
  <label>Message <textarea name="message" rows="3" maxlength="500"></textarea></label>
  <button>Sign</button>
</form>

<?py for row in entries: ?>
  <div class="entry">
    <strong><?= row["name"] ?></strong> <small><?= row["created"] ?></small>
    <div><?= row["message"] ?></div>
  </div>
<?py end ?>
<?py include("_footer.pyp") ?>
