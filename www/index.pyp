<?py
title = "Home"
include("_header.pyp")
name = GET.get("name", "world")
fruits = ["apple", "banana", "<cherry>"]
?>
<h1>Hello <?= name ?>!</h1>
<p>Try <a href="/?name=%3Cb%3EBob%3C/b%3E">a name with HTML in it</a>: <code>&lt;?= ?&gt;</code> escapes it.</p>

<h2>A loop</h2>
<ul>
<?py for i, f in enumerate(fruits, 1): ?>
  <li><?= i ?>. <?= f ?></li>
<?py end ?>
</ul>

<h2>If / else</h2>
<?py if len(fruits) > 2: ?>
  <p>More than two fruits.</p>
<?py else: ?>
  <p>Two or fewer.</p>
<?py end ?>

<h2>Your request</h2>
<p><?= request.method ?> <?= request.path ?> from <?= request.ip ?></p>
<?py include("_footer.pyp") ?>
