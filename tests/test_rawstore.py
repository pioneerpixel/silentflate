import gzip
import hashlib
import tempfile
import unittest

from silentflate.rawstore import FileRawStore, RawStoreError


class RawStoreTest(unittest.TestCase):
    def test_round_trip_and_dedupe(self):
        with tempfile.TemporaryDirectory() as folder:
            store = FileRawStore(folder)
            data = b"<html>\x00\xff</html>"
            sha = store.put(data)
            self.assertEqual(sha, hashlib.sha256(data).hexdigest())
            path = store.path(sha)
            self.assertEqual(path.relative_to(store.root).parts, (sha[:2], sha + ".gz"))
            self.assertEqual(gzip.decompress(path.read_bytes()), data)
            self.assertEqual(store.put(data), sha)
            self.assertEqual(len([p for p in store.root.rglob("*") if p.is_file()]), 1)
            self.assertEqual(store.get(sha), data)

            path.write_bytes(gzip.compress(b"tampered"))
            with self.assertRaises(RawStoreError):
                store.get(sha)
            path.write_bytes(b"junk")
            with self.assertRaises(RawStoreError):
                store.get(sha)
            with self.assertRaises(RawStoreError):
                store.get("../../etc/passwd")


if __name__ == "__main__":
    unittest.main()
