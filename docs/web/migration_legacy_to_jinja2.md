# Migration: Legacy Templates to Jinja2

This guide maps common legacy template patterns to their modern Jinja2 equivalents.

## Overview

Legacy projects typically use `.httkweb.html` templates with formatter-style constructs such as `{name:repeat::...}`, `{func:call:...}`, and conditional specifiers. Modern projects should use `.html.j2` (or `.jinja`/`.j2`) with standard Jinja2 syntax.

## Template file naming

### Legacy

- `default.httkweb.html`
- `base_default.httkweb.html`
- function fragments like `search_result.httkweb.html`

### Modern

- `default.html.j2`
- `base_default.html.j2`
- function fragments like `search_result.html.j2`

## Variable access

Legacy:

```text
{title}
{page.relurl}
```

Modern:

```jinja
{{ title }}
{{ page.relurl }}
```

## Escaping behavior

Legacy templates often rely on formatter-level quote/unquoted controls.
In Jinja2, use autoescaping defaults and explicit `|safe` only when needed.

The legacy formatter HTML-escapes every field, `getitem`/`getattr` lookups
included, unless the value is marked trusted or the spec says `unquoted`. Only
the author's text is parsed: a single-brace field nested in a spec, as in
`{flag:if::Reason: {reason}}`, is substituted as literal data, so braces, `::`
or `::else::` in its value are never read as template syntax, at any nesting
depth, and an eager `getitem`, `getattr` or `call` argument is used exactly as
written. A value is never spliced into a field name, so a deferred field such
as `{{nums[{idx}]}}` no longer resolves; use `{nums:getitem:{idx}}`. Legacy
templates take keyword arguments only.

A standard format spec may be built from values, as in `{n:{width}}` or
`{x:{w}.{p}f}`, but the result must be a standard spec with width and precision
of at most three digits; anything else, such as a type-specific spec like a
date's `%Y` supplied by a value, renders the field empty (an author-written
`{day:%Y}` still works). An attribute or method whose name starts with `_`
is never reached: `{obj._hidden}`, `{obj:getattr:_hidden}` and
`{data:getitem:k._method:call}` all render empty.

Legacy:

```text
{content}
{content:unquoted}
```

Modern:

```jinja
{{ content }}
{{ content|safe }}
```

## Loops

Legacy `repeat`:

```text
{menuitems:repeat::
  <li>{{item}}</li>
}
```

Modern Jinja2:

```jinja
{% for item in menuitems %}
<li>{{ item }}</li>
{% endfor %}
```

## Conditionals

Legacy conditionals are encoded in format specs (for example `if` / `if-not`).
Use Jinja2 control blocks directly.

Legacy:

```text
{error_404_reason:if::Reason: {error_404_reason}}
```

Modern:

```jinja
{% if error_404_reason %}
Reason: {{ error_404_reason }}
{% endif %}
```

## Function-style calls

Legacy `call` often appears around helper access:

```text
{{pages:call:{{item}}:title}}
```

Modern:

```jinja
{{ pages(item, 'title') }}
```

## Indexing and attribute access

Legacy:

```text
{{item[id]}}
{{item[formula]}}
```

Modern:

```jinja
{{ item['id'] }}
{{ item['formula'] }}
```

## Function fragments (metadata)

Legacy metadata often points to fragment names without modern suffixes.
Modern projects should use clear names and Jinja templates.

Legacy metadata:

```yaml
results-function: search:q:search_result
```

Modern metadata (same key format, modern template files):

```yaml
results-function: search:q:search_result
```

and template file:

```text
templates/search_result.html.j2
```

## Metadata key casing and structure

Prefer lowercase keys in modern projects:

- `template` instead of `Template`
- `base_template` instead of `Base_template`
- `title` instead of `Title`

Both styles may work in compatibility contexts, but lowercase metadata avoids surprises and keeps templates predictable.

## Migration checklist

1. Rename templates to `.html.j2`.
2. Replace legacy formatter expressions with Jinja2 syntax.
3. Keep helper usage explicit: `pages(...)`, `first_value(...)`, `listdir(...)`.
4. Normalize metadata keys to lowercase.
5. Run your site with `compatibility_mode=False` and verify output.

## Tip

If needed, migrate page-by-page:

- Keep legacy project operational in compatibility mode.
- Port one template at a time to Jinja2.
- Switch the site to current mode once templates and metadata are fully modernized.
