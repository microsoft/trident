import unittest

from trident_test import globs


class GlobTests(unittest.TestCase):
    def test_basename_pattern_matches_at_any_depth(self):
        self.assertTrue(globs.match("*.md", "README.md"))
        self.assertTrue(globs.match("*.md", "crates/osutils/README.md"))
        self.assertFalse(globs.match("*.md", "crates/osutils/src/lib.rs"))

    def test_slash_anchors_at_root(self):
        self.assertTrue(globs.match("docs/**", "docs/a/b.md"))
        self.assertFalse(globs.match("docs/**", "website/docs/a.md"))
        self.assertTrue(globs.match("/Makefile", "Makefile"))
        self.assertFalse(globs.match("/Makefile", "tools/Makefile"))

    def test_star_does_not_cross_directories(self):
        self.assertTrue(globs.match("crates/*/Cargo.toml", "crates/osutils/Cargo.toml"))
        self.assertFalse(globs.match("crates/*/Cargo.toml", "crates/a/b/Cargo.toml"))
        self.assertTrue(globs.match("crates/**/Cargo.toml", "crates/a/b/Cargo.toml"))
        self.assertTrue(globs.match("crates/**/Cargo.toml", "crates/Cargo.toml"))

    def test_directory_pattern_matches_contents(self):
        self.assertTrue(globs.match("crates/osutils", "crates/osutils/src/lib.rs"))
        self.assertTrue(globs.match("crates/osutils/", "crates/osutils/src/lib.rs"))
        self.assertFalse(globs.match("crates/osutils", "crates/osutils2/src/lib.rs"))

    def test_prefix_wildcard_in_name(self):
        self.assertTrue(globs.match("src/storage/raid*", "src/storage/raid.rs"))
        self.assertTrue(globs.match("src/storage/raid*", "src/storage/raid/mod.rs"))
        self.assertFalse(globs.match("src/storage/raid*", "src/storage/verity.rs"))

    def test_character_class_and_literal_dots(self):
        self.assertTrue(globs.match("v[0-9].txt", "v1.txt"))
        self.assertFalse(globs.match("v[!0-9].txt", "v1.txt"))
        self.assertFalse(globs.match("a.b", "axb"))

    def test_rejects_negation(self):
        with self.assertRaises(globs.GlobError):
            globs.compile_glob("!docs/**")


if __name__ == "__main__":
    unittest.main()
