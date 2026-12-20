<?py
title = "Counter"
session["visits"] = session.get("visits", 0) + 1     # kept in a signed cookie
include("_header.pyp")
?>
<h1>Counter</h1>
<p>You have loaded this page <strong><?= session["visits"] ?></strong> time(s) in this browser.</p>
<?py include("_footer.pyp") ?>
