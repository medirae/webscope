# webscope


## SQL

```text
website:
    id
    name
    root_url
    domain
    created_at

    katana_config
```

```text
# one record per downloaded html
page:
    id
    website_id
    url
    raw_url
    filepath

    katana_response
```

```text
link:
    id
    website_id
    source_page_id
    target_raw_url
    target_url
    element_id
    
    text
    rel
    class
    aria_label
    aria_current
    alt
    title
    roles: set[str]
```

```
resources:
    id
    website_id
    url (raw)
    sources: set[page_id]

    extension
    content_type
    status_code
    content_length
    last_modified
```

## Structures: data to represent in TUI

1. URL prefix trie
    ```text
    domain/
        path1/
            subpath1/
        path2/
    ```

2. source-to-target link tree

    beware of cycles
    ```text
    domain/
        domain/path1/
            domain/path1/subpath1
        domain/path2/
            domain/path1/ (halt: cycle)
    ```

3. resource url trie
    ```text
    url1/
        assets/
            css/
            js/
            images/
        downloads/
        releases/
    ```

4. resource source tree
    ```text
    resource-url1/
        source-page1
        source-page2
    ```

5. resource table

### Suggested Structures: not decided upon yet

6. navigation tree
    tree built via
    `breadcrumb_link`, `sidebar_link`, `toc_link`, `menu_link`,
    `tree_link`, `pagination_link`, `next_previous_link`, `current_page_link`

7. page relationship index
    tree built via
    `canonical`, `alternate_page`, `next_page`, `previous_page`,
    `next_previous_link`

8. page importance / connectivity
    `in-degree`, `out-degree`,
    `internal in-degree`, `external out-degree`,
    `unique sources`,
    `navigation references`

9. url parameter inventory
    ```text
    url1/
        parameter-set1
        parameter-set2
    url2/
    ```

## TUI: Textual

- A collapsible tree widget.
- Tables.
- Search inputs.
- Keyboard bindings.
- Multiple screens.
- Scrollable views.
- A Python-first development experience.

## Code Structure

```text
webscope/
    db.py
    models.py
    extract.py
    ingest.py
    cli.py
    queries.py

    structures/
        url_trie.py
        link_graph.py
        navigation.py
        resources.py
    tui/
        app.py
        tree.py
        table.py
        detail.py
```