"""Unit tests for core utility modules: affiliate_tag, dedup, and coupon_normalize."""

import time
import unittest

import affiliate_tag
from coupon_normalize import coupon_caption_line, matches_coupon_pattern, normalize_coupon_text
from dedup import TTLCache


class TestAffiliateTag(unittest.TestCase):
    def tearDown(self) -> None:
        affiliate_tag.set_affiliate_settings(False, "")

    def test_valid_affiliate_tag(self) -> None:
        self.assertTrue(affiliate_tag.is_valid_affiliate_tag("mytag-21"))
        self.assertTrue(affiliate_tag.is_valid_affiliate_tag("tag_123"))
        self.assertFalse(affiliate_tag.is_valid_affiliate_tag(""))
        self.assertFalse(affiliate_tag.is_valid_affiliate_tag("invalid tag!"))

    def test_apply_affiliate_tag_disabled(self) -> None:
        affiliate_tag.set_affiliate_settings(False, "mytag-21")
        url = "https://www.amazon.eg/dp/B000TEST01?psc=1"
        self.assertEqual(affiliate_tag.apply_affiliate_tag(url), url)

    def test_apply_affiliate_tag_replaces_existing_and_preserves_params(self) -> None:
        affiliate_tag.set_affiliate_settings(True, "newtag-21")
        url = "https://www.amazon.eg/dp/B000TEST01?tag=oldtag-20&psc=1#reviews"
        result = affiliate_tag.apply_affiliate_tag(url)
        self.assertIn("tag=newtag-21", result)
        self.assertNotIn("oldtag-20", result)
        self.assertIn("psc=1", result)
        self.assertTrue(result.endswith("#reviews"))


class TestTTLCache(unittest.TestCase):
    def test_add_and_dedup(self) -> None:
        cache = TTLCache(ttl_seconds=60, max_size=3)
        self.assertTrue(cache.add("a"))
        self.assertFalse(cache.add("a"))
        self.assertTrue(cache.contains("a"))

    def test_max_size_eviction(self) -> None:
        cache = TTLCache(ttl_seconds=60, max_size=2)
        self.assertTrue(cache.add("k1"))
        self.assertTrue(cache.add("k2"))
        self.assertTrue(cache.add("k3"))
        self.assertFalse(cache.contains("k1"))
        self.assertTrue(cache.contains("k2"))
        self.assertTrue(cache.contains("k3"))

    def test_ttl_expiration(self) -> None:
        cache = TTLCache(ttl_seconds=0, max_size=5)
        self.assertTrue(cache.add("temp"))
        time.sleep(0.02)
        self.assertFalse(cache.contains("temp"))
        self.assertTrue(cache.add("temp"))


class TestCouponNormalize(unittest.TestCase):
    def test_english_and_arabic_coupons(self) -> None:
        self.assertEqual(normalize_coupon_text("Apply EGP 60 coupon"), "كوبون إضافي 60 جنيه")
        self.assertEqual(normalize_coupon_text("Apply 15% coupon"), "كوبون خصم 15%")
        self.assertEqual(normalize_coupon_text("تطبيق EGP120 كوبون"), "كوبون إضافي 120 جنيه")
        self.assertEqual(normalize_coupon_text("تطبيق كوبون 20%"), "كوبون خصم 20%")
        self.assertEqual(normalize_coupon_text("وفر 50 جنيه"), "كوبون إضافي 50 جنيه")
        self.assertEqual(normalize_coupon_text("وفر ٥٠ جنيه"), "كوبون إضافي 50 جنيه")
        self.assertEqual(normalize_coupon_text("تطبيق قسيمة خصم ١٥%"), "كوبون خصم 15%")
        self.assertEqual(normalize_coupon_text("تطبيق 75 جنيه كوبون"), "كوبون إضافي 75 جنيه")
        self.assertEqual(normalize_coupon_text("Save 15% with coupon"), "كوبون خصم 15%")
        self.assertEqual(normalize_coupon_text("Save EGP 80 with coupon"), "كوبون إضافي 80 جنيه")
        self.assertEqual(normalize_coupon_text("Extra 10% off coupon"), "كوبون خصم 10%")
        self.assertEqual(normalize_coupon_text("EGP 40 off coupon"), "كوبون إضافي 40 جنيه")

    def test_strips_noise_and_rejects_garbage(self) -> None:
        noisy = "<style>.a{color:red}</style> Apply EGP 100 coupon Terms & conditions"
        self.assertEqual(normalize_coupon_text(noisy), "كوبون إضافي 100 جنيه")
        self.assertFalse(matches_coupon_pattern("كوبون:"))
        self.assertIsNone(normalize_coupon_text("Currently unavailable"))
        self.assertIsNone(normalize_coupon_text(None))

    def test_coupon_caption_line(self) -> None:
        self.assertEqual(coupon_caption_line("كوبون خصم 15%"), "🎟 كوبون خصم 15%")
        self.assertIsNone(coupon_caption_line(None))


if __name__ == "__main__":
    unittest.main()
