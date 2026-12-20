<?py
title = "Users"
user_id = request.path_info.strip("/")        # /users/42  ->  "42"
include("_header.pyp")
?>
<h1>Users</h1>
<?py if user_id.isdigit(): ?>
  <p>This page answers <code>/users/<?= user_id ?></code>: the file is <code>users.pyp</code> and the rest of the URL is <code>request.path_info</code>.</p>
<?py elif user_id: ?>
  <?py abort(404, "No such user") ?>
<?py else: ?>
  <p>Open <a href="/users/42">/users/42</a>.</p>
<?py end ?>
<?py include("_footer.pyp") ?>
