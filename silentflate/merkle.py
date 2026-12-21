"""Merkle hashing (SPEC section 8). Pure functions."""

import hashlib
from dataclasses import dataclass

from .canon import canonical_json


def _h(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def leaf_hash(key, canonical):
    return _h("LEAF:" + key + ":" + canonical)


@dataclass(frozen=True)
class Tree:
    root: str
    leaves: dict      # key -> leaf hash
    nodes: dict       # section path -> node hash
    children: dict    # section path ("" = top) -> (leaf keys, subsection paths)


def build(page_id, leaves):
    children = {"": (set(), set())}
    for key in leaves:
        parts = key.split("/")
        parent = ""
        for depth in range(1, len(parts)):
            path = "/".join(parts[:depth])
            children[parent][1].add(path)
            children.setdefault(path, (set(), set()))
            parent = path
        children[parent][0].add(key)

    nodes = {}

    def child_hashes(path):
        keys, subs = children[path]
        return sorted([leaves[k] for k in keys] + [nodes[s] for s in subs])

    for path in sorted((p for p in children if p), key=lambda p: -p.count("/")):
        nodes[path] = _h("NODE:" + path + ":" + "\n".join(child_hashes(path)))
    root = _h("ROOT:" + page_id + ":" + "\n".join(child_hashes("")))
    return Tree(root, dict(leaves), nodes, children)


def tree_of(page_id, values, masked=frozenset()):
    """Tree over {key: Value}, leaving masked keys out."""
    return build(page_id, {
        k: leaf_hash(k, canonical_json(v)) for k, v in values.items() if k not in masked
    })


def differing_keys(old, new):
    """Keys that differ, visiting only sections whose node hashes differ."""
    if old.root == new.root:
        return []
    found = []
    pending = [""]
    empty = (set(), set())
    while pending:
        path = pending.pop()
        old_keys, old_subs = old.children.get(path, empty)
        new_keys, new_subs = new.children.get(path, empty)
        found.extend(k for k in old_keys | new_keys if old.leaves.get(k) != new.leaves.get(k))
        pending.extend(s for s in old_subs | new_subs if old.nodes.get(s) != new.nodes.get(s))
    return sorted(found)
