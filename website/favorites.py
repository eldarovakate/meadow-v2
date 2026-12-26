from .shopping import edit_state, state


def get_favorite_ids(request):
    return set(state(request).favorites)


def get_favorite_count(request):
    return len(state(request).favorites)


def toggle_favorite(request, page_id, desired=None):
    with edit_state(request) as row:
        ids = set(row.favorites)
        selected = page_id not in ids if desired is None else desired
        if selected:
            ids.add(page_id)
        else:
            ids.discard(page_id)
        row.favorites = sorted(ids)
    return selected
