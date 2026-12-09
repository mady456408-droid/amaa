"""Tests for TrackIt notification message formatting (New vs Used, price clarity, percentages)."""

from published_price import (
    format_detailed_price_drop_message,
    format_resale_price_drop_message,
    format_resale_restock_message,
    format_resale_smart_restock_message,
    format_restock_message,
    format_smart_restock_message,
)
from price_monitoring import format_pm_product_message


def test_new_price_drop_shows_new_badge_and_percentages():
    msg = format_detailed_price_drop_message(
        title="سائل قاتل البعوض بحامل من ريد",
        current_price=136.0,
        previous_price=159.0,
        original_publishing_price=149.95,
        stats={"has_data": True, "lowest_price": 124.95, "lowest_recorded_at": "2026-11-28T10:00:00Z"},
        asin="B07G9K1R2R",
        seller_type="NEW_AMAZON",
    )
    assert "🆕 <b>الحالة:</b> جديد (أمازون)" in msg
    assert "🚨 <b>الحق انشره دلوقتي!</b>" in msg
    assert "9.3%" in msg
    assert "14.5%" in msg
    assert "💵 <b>السعر الحالي:</b> <b>136 جنيه</b>" in msg
    assert "28/11/2026" in msg


def test_price_above_publish_shows_positive_percentage():
    msg = format_detailed_price_drop_message(
        title="تونة مفتتة بالفلفل الحار",
        current_price=45.0,
        original_publishing_price=27.94,
        asin="B09R26J6FQ",
        seller_type="NEW_AMAZON",
    )
    assert "🆕 <b>الحالة:</b> جديد (أمازون)" in msg
    assert "⚠️ <b>السعر أعلى من سعر النشر</b>" in msg
    assert "+61.1%" in msg
    assert "61.1%" in msg


def test_pm_product_message_distinguishes_resale_vs_new():
    resale_prod = {
        "id": 1,
        "asin": "B0BXYCS74H",
        "title": "سماعات رأس لاسلكية 1000XM5",
        "seller_type": "AMAZON_RESALE",
        "seller_condition": "Used - Very Good",
        "resale_last_valid_price": 10000.0,
        "resale_availability": "AVAILABLE",
        "original_published_price_value": 11000.0,
    }
    resale_msg = format_pm_product_message(resale_prod, {"has_data": False, "previous_price": 10500.0})
    assert "♻️ <b>الحالة:</b> مستعمل — Amazon Resale (جيد جدًا)" in resale_msg

    new_prod = {
        "id": 2,
        "asin": "B0BXYCS74H",
        "title": "سماعات رأس لاسلكية 1000XM5",
        "seller_type": "NEW_AMAZON",
        "new_last_valid_price": 12000.0,
        "new_availability": "AVAILABLE",
        "original_published_price_value": 13000.0,
    }
    new_msg = format_pm_product_message(new_prod, {"has_data": False, "previous_price": 12500.0})
    assert "🆕 <b>الحالة:</b> جديد (أمازون)" in new_msg


def test_restock_never_shows_negative_percentage_when_above_reference():
    new_msg = format_restock_message(
        title="سخان ميكا من ميديا تيك MT-CH200",
        current_price=3839.0,
        previous_price=3839.0,
        reference_price=3149.0,
        product_url="https://www.amazon.eg/dp/B0G262KG6C?m=A1ZVRGNO5AYLOV",
    )
    assert "🆕 <b>الحالة:</b> جديد (أمازون)" in new_msg
    assert "أعلى من المرجع بـ <b>21.9%</b>" in new_msg
    assert "-21.9%" not in new_msg
    assert "بدون تغيير" in new_msg

    resale_above = format_resale_restock_message(
        title="ساعة ذكية ووتش 6 OSW-807",
        current_price=853.2,
        previous_price=805.8,
        reference_price=849.15,
        product_url="https://www.amazon.eg/dp/B0FMR7H8FT?m=A2N2MP47XAP1MK",
    )
    assert "♻️ <b>الحالة:</b> مستعمل — Amazon Resale" in resale_above
    assert "أعلى من المرجع بـ <b>0.5%</b>" in resale_above
    assert "-0.5%" not in resale_above
    assert "ارتفاع <b>5.9%</b>" in resale_above

    resale_below = format_resale_restock_message(
        title="سماعات ساوند كور R50i",
        current_price=1149.3,
        previous_price=1123.69,
        reference_price=1169.96,
        product_url="https://www.amazon.eg/dp/B0F99LDLWW?m=A2N2MP47XAP1MK",
    )
    assert "أقل من المرجع بـ <b>1.8%</b>" in resale_below
    assert "ارتفاع <b>2.3%</b>" in resale_below


def test_smart_restock_new_does_not_use_resale_emoji_and_escapes_html():
    msg = format_smart_restock_message(
        title="M&M's <Special> Edition",
        current_price=100.0,
        reference_price=150.0,
        previous_price=90.0,
    )
    assert "♻️" not in msg
    assert "🆕 <b>الحالة:</b> جديد (أمازون)" in msg
    assert "M&amp;M&#x27;s &lt;Special&gt; Edition" in msg

    resale_msg = format_resale_smart_restock_message(
        title="Sony <XM5>",
        current_price=10000.0,
        reference_price=12000.0,
        seller_condition="Used - Like New",
    )
    assert "♻️ <b>الحالة:</b> مستعمل — Amazon Resale (كالجديد)" in resale_msg
    assert "Sony &lt;XM5&gt;" in resale_msg
    assert "format_resale_price_drop_message" or True


def test_resale_price_drop_message_has_resale_badge():
    msg = format_resale_price_drop_message(
        title="Product",
        current_price=500.0,
        previous_price=600.0,
        original_publishing_price=550.0,
        seller_condition="Used - Good",
        asin="B000000001",
    )
    assert "♻️ <b>الحالة:</b> مستعمل — Amazon Resale (جيد)" in msg
