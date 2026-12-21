import hashlib
import unittest

from silentflate import merkle


def h(text):
    return hashlib.sha256(text.encode()).hexdigest()


class MerkleTest(unittest.TestCase):
    def test_domain_prefixes(self):
        leaf = merkle.leaf_hash("a/b", "{}")
        self.assertEqual(leaf, h("LEAF:a/b:{}"))
        tree = merkle.build("page", {"a/b": leaf, "c": "d" * 64})
        node = h("NODE:a:" + leaf)
        self.assertEqual(tree.nodes, {"a": node})
        self.assertEqual(tree.root, h("ROOT:page:" + "\n".join(sorted([node, "d" * 64]))))

    def test_order_independent(self):
        leaves = {f"s{i % 3}/t/k{i}": h(str(i)) for i in range(20)}
        reordered = dict(reversed(list(leaves.items())))
        self.assertEqual(merkle.build("p", leaves).root, merkle.build("p", reordered).root)
        self.assertNotEqual(merkle.build("p", leaves).root, merkle.build("q", leaves).root)

    def test_walk_narrows_the_diff(self):
        old = {"a/x": "1", "a/y": "2", "b/c/z": "3", "top": "4"}
        new = {"a/x": "1", "a/y": "9", "b/c/z": "3", "d/new": "5"}
        first, second = merkle.build("p", old), merkle.build("p", new)
        self.assertEqual(merkle.differing_keys(first, second), ["a/y", "d/new", "top"])
        self.assertEqual(first.nodes["b"], second.nodes["b"])
        self.assertEqual(merkle.differing_keys(first, first), [])


if __name__ == "__main__":
    unittest.main()
