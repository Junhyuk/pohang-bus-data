"""Per-route comparison of two validated catalog snapshots."""

from bisect import bisect_left

from catalog import Catalog, Route, sort_key


def visits(stops):
    # A stop ID can occur more than once, including on circular routes.
    counts, result = {}, {}
    for position, stop in enumerate(stops):
        counts[stop.id] = counts.get(stop.id, 0) + 1
        result[stop.id, counts[stop.id]] = dict(
            visit=counts[stop.id], position=position, sequence=stop.sequence, name=stop.name,
            latitude=stop.latitude, longitude=stop.longitude)
    return result


def align_visits(old, new):
    # Only repeated IDs with unequal visit counts need disambiguation.
    old_keys, new_keys = list(old), list(new)
    left, right = {}, {}
    for i, (sid, _) in enumerate(old_keys):
        left.setdefault(sid, []).append(i)
    for j, (sid, _) in enumerate(new_keys):
        right.setdefault(sid, []).append(j)
    ambiguous = [sid for sid in left if sid in right and len(left[sid]) != len(right[sid])]
    if not ambiguous:
        return new

    # Longest common subsequence via increasing positions of matching stop IDs.
    # Reverse each group so an old visit cannot match twice. Prefer earlier ties.
    tails, links = [], []
    for i, (sid, _) in enumerate(old_keys):
        for j in reversed(right.get(sid, [])):
            k = bisect_left(tails, j)
            link = (i, j, links[k - 1] if k else None)
            if k == len(tails):
                tails.append(j)
                links.append(link)
            elif j < tails[k]:
                tails[k], links[k] = j, link
    matched_old, matched_new = set(), set()
    link = links[-1]
    while link:
        i, j, link = link
        matched_old.add(i)
        matched_new.add(j)

    # Retain the anchors first, then pair any remaining visits in route order.
    # Negative internal keys keep added visits distinct from retained ones.
    keys = new_keys.copy()
    for sid in ambiguous:
        count = min(len(left[sid]), len(right[sid]))
        keep_old = sorted(left[sid], key=lambda i: i not in matched_old)[:count]
        keep_new = sorted(right[sid], key=lambda j: j not in matched_new)[:count]
        for j in right[sid]:
            keys[j] = (sid, -new_keys[j][1])
        for i, j in zip(sorted(keep_old), sorted(keep_new)):
            keys[j] = old_keys[i]
    return dict(zip(keys, new.values()))


def compare_stops(previous, current):
    old, new = visits(previous), visits(current)
    new = align_visits(old, new)
    # Compare the relative order of retained visits. An insertion alone shifts
    # positions but should not mark every subsequent stop as reordered.
    old_order = [key for key in old if key in new]
    new_order = [key for key in new if key in old]
    moved = {a for a, b in zip(old_order, new_order) if a != b}
    changes = []
    for key in old | new:
        before, after = old.get(key), new.get(key)
        fields = []
        if before is None:
            status = "added"
        elif after is None:
            status = "removed"
        else:
            fields = [k for k in before if k not in ("position", "visit") and before[k] != after[k]]
            if key in moved:
                fields.append("order")
            if not fields:
                continue
            status = "changed"
        changes.append(dict(stop_id=key[0], visit=(after or before)["visit"], status=status, fields=fields,
                            before=before, after=after))
    return bool(moved), changes


def route_changes(baseline: Catalog | None, data: Catalog, previous, entry):
    old = {r.id: r for r in baseline.routes} if baseline else {}
    new = {r.id: r for r in data.routes}
    summary = dict(initial=0, added=0, removed=0, changed=0, unchanged=0)
    routes = []
    for route in sorted((old | new).values(), key=sort_key):
        rid = route.id
        before, after = old.get(rid), new.get(rid)
        old_stops = baseline.stops.get(rid, []) if baseline else []
        new_stops = data.stops.get(rid, [])
        if baseline is None:
            status = "initial"
        elif before is None:
            status = "added"
        elif after is None:
            status = "removed"
        elif before == after and old_stops == new_stops:
            status = "unchanged"
        else:
            status = "changed"
        item = dict(route_id=rid, number=route.number, status=status,
                    previous_stop_count=len(old_stops), stop_count=len(new_stops))
        if status in ("added", "removed", "changed"):
            fields = {}
            for field in Route._fields:
                a, b = getattr(before, field, None), getattr(after, field, None)
                if field != "id" and a != b:
                    fields[field] = dict(before=a, after=b)
            reordered, changes = compare_stops(old_stops, new_stops)
            item.update(fields=fields, stop_order_changed=reordered, stop_changes=changes)
        summary[status] += 1
        routes.append(item)
    return dict(schema_version=1, previous_tag=previous["tag"] if previous else None,
                previous_verified_at=previous["verified_at"] if previous else None,
                tag=entry["tag"], verified_at=entry["verified_at"], summary=summary, routes=routes)
