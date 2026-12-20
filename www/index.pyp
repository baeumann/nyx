---
title = "Home"
name = query.get("name", "world")
fruits = ["apple", "banana", "<cherry>"]
---
<h1>Hello {{ name }}!</h1>
<p>Try <a href="/?name=%3Cb%3EBob%3C/b%3E">a name with HTML in it</a>: <code>&#123;&#123; x &#125;&#125;</code> escapes it.</p>

<h2>A loop</h2>
<ul>
{% for i, f in enumerate(fruits, 1) %}
  <li>{{ i }}. {{ f | upper }}</li>
{% end %}
</ul>

<h2>If / else</h2>
{% if len(fruits) > 2 %}
  <p>More than two fruits.</p>
{% else %}
  <p>Two or fewer.</p>
{% end %}

<p>{{ request.method }} {{ request.path }}</p>
