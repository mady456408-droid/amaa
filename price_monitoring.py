"""Published price monitoring — batch Creators API checks, price history, auto scheduler, and admin reports."""

from __future__ import annotations

import asyncio
import logging
import os
import random
import time
import inspect
import re
from datetime import datetime, timedelta, timezone
from html import escape as html_escape
from typing import Any

from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import CallbackQueryHandler, ContextTypes

from ai_caption import build_product_caption
from ai_rewriter import rewrite_caption
from amazon_shortener import shorten_amazon_url
from config import (
    ADMIN_USER_IDS,
    AMAZON_DOMAIN,
    CREATORS_API_TPD_LIMIT,
    CREATORS_API_TPD_RESERVE,
    CREATORS_API_TPS_LIMIT,
    FRAME_PRODUCT_IMAGES,
)
from coupon_price import coupon_apply_kwargs_from_product, parse_price_number
from creators_api import (
    AMAZON_RESALE_SELLER_ID,
    DRAFT_PROFILE,
    NEW_AMAZON_SELLER_ID,
    PRICE_DROP_PROFILE,
    CreatorsAPIError,
    _format_egp_price,
    creators_api_configured,
    extract_seller_offer,
    get_creators_client,
    get_raw_listing_merchant_ids,
    is_valid_asin,
    log_new_offer_evidence,
    log_resale_offer_evidence,
)
from database import Database, compute_reference_price
from file_cleanup import cleanup_files
from image_processor import apply_frame_creators_product
from inline_buttons import build_inline_keyboard
from link_resolver import (
    build_clean_url,
    extract_merchant_id,
    resolve_asin_from_input,
    resolve_product_input,
)
from product_fetcher import (
    _download_best_amazon_image,
    _require_screenshot,
    fetch_product,
    resolve_display_url,
)


def _valid_price(text: str | None) -> bool:
    """Check if price is valid (not None, not empty, not 'Not found')."""
    return bool(text) and text.strip() != "Not found"

from telegram_publisher import build_resale_caption
from published_price import (
    calculate_publish_recommendation,
    drop_index_emoji,
    extract_published_price_fields,
    format_currency_amount,
    format_detailed_price_drop_message,
    format_resale_price_drop_message,
    format_resale_restock_message,
    format_resale_smart_restock_message,
    format_restock_message,
    format_savings,
    format_smart_restock_message,
    generate_price_chart_image,
    short_title,
)
from telegram_publisher import build_caption, publish_to_channel_with_overflow
from multi_publisher import publish_to_destinations
from upload_prep import to_jpeg_for_telegram

logger = logging.getLogger(__name__)

CB_REPUBLISH = "republish_drop:"
CB_REPUBLISH_CONFIRM = "republish_confirm:"
CB_VIEW_OLD_POST = "view_old_post:"
CB_PRICE_HISTORY_LIST = "ph_list"
CB_PRICE_HISTORY_VIEW = "ph_view:"
CB_PRICE_CHART_VIEW = "ph_chart:"

# Interactive product-monitoring message callbacks
CB_PM_PUBLISH = "pm_publish:"
CB_PM_HISTORY = "pm_history:"
CB_PM_REFRESH = "pm_refresh:"
CB_PM_BACK = "pm_back:"

# Atomic publish locks — asyncio.Lock per published_id
_pm_publish_locks: dict[int, asyncio.Lock] = {}
# Prevent overlapping price_monitoring cycles (scheduler vs manual trigger)
_price_check_lock = asyncio.Lock()


def _get_pm_publish_lock(published_id: int) -> asyncio.Lock:
    """Get or create an asyncio.Lock for a specific published product."""
    if published_id not in _pm_publish_locks:
        _pm_publish_locks[published_id] = asyncio.Lock()
    return _pm_publish_locks[published_id]


_MAX_PRODUCTS_PER_MESSAGE = 8
_TELEGRAM_TEXT_LIMIT = 4000
_RESTOCK_MAX_INCREASE_PCT = 10.0


class AdaptiveSemaphore:
    """
    Dynamic concurrency controller for price monitoring batches.
    Decreases concurrency upon 429 errors (e.g. 4 -> 2 -> 1).
    Gradually restores concurrency upon consecutive successful batches (e.g. 1 -> 2 -> 3 -> 4).
    """

    def __init__(
        self,
        initial: int = 4,
        min_limit: int = 1,
        max_limit: int = 4,
        recovery_threshold: int = 3,
    ):
        self.min_limit = min_limit
        self.max_limit = max_limit
        self.current_limit = initial
        self.recovery_threshold = recovery_threshold
        self._active_count = 0
        self._consecutive_successes = 0
        self._cond: asyncio.Condition | None = None

    def _get_cond(self) -> asyncio.Condition:
        if self._cond is None:
            self._cond = asyncio.Condition()
        return self._cond

    async def acquire(self) -> None:
        cond = self._get_cond()
        async with cond:
            while self._active_count >= self.current_limit:
                await cond.wait()
            self._active_count += 1

    async def release(self) -> None:
        cond = self._get_cond()
        async with cond:
            self._active_count = max(0, self._active_count - 1)
            cond.notify_all()

    async def __aenter__(self):
        await self.acquire()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.release()

    async def record_429(self) -> int:
        cond = self._get_cond()
        async with cond:
            self._consecutive_successes = 0
            if self.current_limit > 2:
                self.current_limit = 2
            elif self.current_limit > self.min_limit:
                self.current_limit = self.min_limit
            cond.notify_all()
            return self.current_limit

    async def record_success(self) -> int:
        cond = self._get_cond()
        async with cond:
            self._consecutive_successes += 1
            if self._consecutive_successes >= self.recovery_threshold:
                self._consecutive_successes = 0
                if self.current_limit < self.max_limit:
                    self.current_limit += 1
                    cond.notify_all()
            return self.current_limit

    @property
    def concurrency(self) -> int:
        return self.current_limit

    @property
    def active_tasks(self) -> int:
        return self._active_count


def _db(context: ContextTypes.DEFAULT_TYPE) -> Database:
    return context.application.bot_data["db"]


def is_admin(user_id: int | None) -> bool:
    return user_id is not None and user_id in ADMIN_USER_IDS


def channel_post_url(channel_id: int, message_id: int) -> str:
    """Build t.me/c/ link for a channel post."""
    raw = str(channel_id)
    if raw.startswith("-100"):
        raw = raw[4:]
    elif raw.startswith("-"):
        raw = raw[1:]
    return f"https://t.me/c/{raw}/{message_id}"


def _format_drop_block(index: int, drop: dict[str, Any]) -> str:
    """Format a drop block using the unified recommendation-first formatter."""
    prod = {
        "title": drop.get("title", ""),
        "asin": drop.get("asin", ""),
        "seller_type": drop.get("seller_type", "NEW_AMAZON"),
        "current_price_value": drop.get("current_value"),
        "original_published_price_value": drop.get("published_value"),
        "new_availability": "AVAILABLE",
    }
    return format_pm_product_message(prod, {}, currency=drop.get("currency", "EGP"))


def _build_drop_keyboard(drops: list[dict[str, Any]]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for drop in drops:
        pid = drop["published_id"]
        channel_id = drop.get("destination_channel_id")
        message_id = drop.get("destination_message_id")
        row: list[InlineKeyboardButton] = [
            InlineKeyboardButton("📢 Republish", callback_data=f"{CB_REPUBLISH}{pid}"),
            InlineKeyboardButton("📊 Price History", callback_data=f"{CB_PRICE_HISTORY_VIEW}{drop['asin']}"),
        ]
        if channel_id and message_id:
            row.append(
                InlineKeyboardButton(
                    "📝 View Old Post",
                    url=channel_post_url(channel_id, message_id),
                )
            )
        rows.append(row)
    return InlineKeyboardMarkup(rows)


def _build_pm_keyboard(
    published_id: int,
    product: dict[str, Any] | None = None,
    include_publish: bool = True,
) -> InlineKeyboardMarkup:
    """Build the interactive button grid for the product-monitoring and alert messages."""
    product = product or {}
    asin = product.get("asin") or ""
    clean_url = product.get("clean_url") or build_clean_url(asin, AMAZON_DOMAIN)
    if not clean_url or not clean_url.startswith("http"):
        clean_url = f"https://{AMAZON_DOMAIN}/dp/{asin}" if asin else f"https://{AMAZON_DOMAIN}"

    row1: list[InlineKeyboardButton] = []
    if include_publish:
        row1.append(
            InlineKeyboardButton(
                "🚨 انشر العرض",
                callback_data=f"{CB_PM_PUBLISH}{published_id}",
            )
        )
    row1.append(
        InlineKeyboardButton(
            "📊 سجل الأسعار",
            callback_data=f"{CB_PM_HISTORY}{published_id}",
        )
    )

    row2: list[InlineKeyboardButton] = [
        InlineKeyboardButton(
            "🔄 تحديث",
            callback_data=f"{CB_PM_REFRESH}{published_id}",
        ),
        InlineKeyboardButton(
            "🔗 فتح المنتج",
            url=clean_url,
        ),
    ]

    rows = [row1, row2]
    return InlineKeyboardMarkup(rows)


def _build_republish_confirm_keyboard(published_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "✅ Yes, Republish",
                    callback_data=f"{CB_REPUBLISH_CONFIRM}{published_id}",
                ),
                InlineKeyboardButton("❌ Cancel", callback_data="republish_cancel"),
            ],
        ]
    )





async def _safe_send_message(
    bot: Bot, chat_id: int | str | None, text: str, **kwargs
) -> bool:
    if not chat_id or str(chat_id).strip() in ("0", "None", ""):
        return False
    try:
        await bot.send_message(chat_id=chat_id, text=text, **kwargs)
        return True
    except Exception as exc:
        logger.warning(
            "PRICE MONITOR → ADMIN STATUS MESSAGE FAILED chat_id=%s error=%s continuing monitoring cycle",
            chat_id,
            exc,
        )
        return False


async def price_monitoring_scheduler_loop(application: Any) -> None:
    """Background task loop that automatically executes price checks on interval."""
    logger.info("PRICE MONITOR → SCHEDULER STARTED")
    try:
        while True:
            db: Database = application.bot_data["db"]
            enabled = db.get_auto_price_monitor_enabled()
            interval_min = db.get_price_monitor_interval_min()

            logger.debug("PRICE MONITOR → SCHEDULER HEARTBEAT enabled=%s interval=%s min", enabled, interval_min)

            if enabled:
                last_check_str = db.get_last_price_check_time()
                should_run = False
                if not last_check_str:
                    should_run = True
                else:
                    try:
                        last_dt = datetime.fromisoformat(last_check_str.replace("Z", "+00:00"))
                        elapsed_min = (datetime.now(timezone.utc) - last_dt).total_seconds() / 60.0
                        if elapsed_min >= interval_min:
                            should_run = True
                    except Exception:
                        should_run = True

                if should_run:
                    logger.debug(
                        "PRICE MONITOR → AUTOMATIC CHECK START interval_min=%s last_check=%s",
                        interval_min,
                        last_check_str,
                    )
                    admin_chat_id = (ADMIN_USER_IDS[0] if ADMIN_USER_IDS else None) or db.get_destination_channel_id()
                    try:
                        await run_price_check(application, admin_chat_id)
                    except Exception:
                        logger.exception("PRICE MONITOR → SCHEDULER RUN FAILED")
            await asyncio.sleep(60)
    except asyncio.CancelledError:
        logger.info("PRICE MONITOR → SCHEDULER STOPPED")
        raise


async def evaluate_product_price_check(
    db: Database,
    product: dict[str, Any],
    item: Any | None,
    bulk_history: dict[tuple[str, str], dict[str, Any]],
    min_drop: float = 1.0,
    bulk_ref_history: dict[tuple[str, str], list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """
    Core per-product price evaluation logic. Shared identically between
    automatic monitoring and single-product checks.
    """
    asin = product["asin"].upper()
    api_failed = item is None

    product_check_updates: list[tuple[float, int]] = []
    seller_state_updates: list[tuple[str, float | None, int, str]] = []
    history_records: list[dict[str, Any]] = []
    notifications: list[dict[str, Any]] = []
    seller_evaluations: dict[str, dict[str, Any]] = {}

    counts = {
        "baseline_created": 0,
        "unchanged": 0,
        "price_drops": 0,
        "price_increases": 0,
        "restocks": 0,
        "out_of_stock_new": 0,
        "out_of_stock_resale": 0,
        "missing_merchant_new": 0,
        "missing_merchant_resale": 0,
        "unknown_new": 0,
        "unknown_resale": 0,
        "ignored_small_changes": 0,
        "api_failures": 0,
    }

    if api_failed:
        counts["api_failures"] += 1
        counts["unknown_new"] += 1
        counts["unknown_resale"] += 1
        logger.debug("PRICE MONITOR → SKIP REASON: ASIN=%s reason=api_batch_failed", asin)
        return {
            "asin": asin,
            "api_failed": True,
            "product_check_updates": [],
            "seller_state_updates": [],
            "history_records": [],
            "notifications": [],
            "seller_evaluations": {},
            "counts": counts,
        }

    product_stype = product.get("seller_type") or "NEW_AMAZON"
    recorded_check_price: float | None = None

    seller_configs = [
        ("NEW_AMAZON", NEW_AMAZON_SELLER_ID),
        ("AMAZON_RESALE", AMAZON_RESALE_SELLER_ID),
    ]

    for seller_type, seller_id in seller_configs:
        status, price_text, price_val, list_text, list_val, seller_name, seller_cond = extract_seller_offer(
            item, seller_type
        )

        prefix = "new" if seller_type == "NEW_AMAZON" else "resale"
        prev_availability = product.get(f"{prefix}_availability") or "AVAILABLE"
        prev_last_valid = product.get(f"{prefix}_last_valid_price")

        latest_history = bulk_history.get((asin, seller_type))
        if prev_last_valid is None and latest_history:
            prev_last_valid = float(latest_history["final_price"])

        raw_cnt = len(getattr(item, "raw_listings", []) or []) if item else 0
        avail_m_ids = get_raw_listing_merchant_ids(item)
        if seller_type == "AMAZON_RESALE":
            log_resale_offer_evidence(
                asin=asin,
                source="LIVE_API",
                offer_found=(status == "AVAILABLE"),
                price=price_text,
                availability=status,
                raw_listing_count=raw_cnt,
                available_merchant_ids=avail_m_ids,
                module="price_monitoring",
            )
        else:
            log_new_offer_evidence(
                asin=asin,
                source="LIVE_API",
                offer_found=(status == "AVAILABLE"),
                price=price_text,
                availability=status,
                raw_listing_count=raw_cnt,
                available_merchant_ids=avail_m_ids,
                module="price_monitoring",
            )

        logger.debug(
            "PRICE MONITOR → ASIN=%s SELLER=%s AVAILABILITY=%s PREV_AVAILABILITY=%s PREV_LAST_VALID=%s",
            asin,
            seller_type,
            status,
            prev_availability,
            prev_last_valid,
        )

        seller_eval = {
            "status": status,
            "price_text": price_text,
            "price_val": price_val,
            "curr_final": price_val if price_val else 0.0,
            "prev_last_valid": prev_last_valid,
            "prev_availability": prev_availability,
            "seller_name": seller_name,
            "change_type": None,
            "is_baseline": False,
            "is_restock": False,
        }
        seller_evaluations[seller_type] = seller_eval

        if status == "UNKNOWN":
            if seller_type == "NEW_AMAZON":
                counts["unknown_new"] += 1
            else:
                counts["unknown_resale"] += 1
            logger.debug(
                "PRICE MONITOR → SKIP REASON: ASIN=%s seller_type=%s reason=unknown_api_response",
                asin,
                seller_type,
            )
            continue

        if status == "MISSING_MERCHANT":
            if seller_type == "NEW_AMAZON":
                counts["missing_merchant_new"] += 1
            else:
                counts["missing_merchant_resale"] += 1
            logger.debug(
                "PRICE MONITOR → SKIP REASON: ASIN=%s seller_type=%s reason=missing_merchant_id prev_availability=%s",
                asin,
                seller_type,
                prev_availability,
            )
            if prev_availability != "OUT_OF_STOCK":
                seller_state_updates.append(("OUT_OF_STOCK", prev_last_valid, product["id"], seller_type))
                history_records.append(
                    {
                        "asin": asin,
                        "price": None,
                        "price_value": None,
                        "final_price": prev_last_valid if prev_last_valid else 0.0,
                        "tracked_product_id": product["id"],
                        "availability": "OUT_OF_STOCK",
                        "change_type": "out_of_stock",
                        "seller_type": seller_type,
                        "seller_id": seller_id,
                    }
                )
            continue

        if status == "OUT_OF_STOCK":
            if seller_type == "NEW_AMAZON":
                counts["out_of_stock_new"] += 1
            else:
                counts["out_of_stock_resale"] += 1
            logger.debug(
                "PRICE MONITOR → SKIP REASON: ASIN=%s seller_type=%s reason=out_of_stock_offer_unavailable prev_availability=%s",
                asin,
                seller_type,
                prev_availability,
            )
            if prev_availability != "OUT_OF_STOCK":
                stored_ref = product.get("new_reference_price") if seller_type == "NEW_AMAZON" else product.get("resale_reference_price")
                seller_state_updates.append(("OUT_OF_STOCK", prev_last_valid, stored_ref, product["id"], seller_type))
                history_records.append(
                    {
                        "asin": asin,
                        "price": None,
                        "price_value": None,
                        "final_price": prev_last_valid if prev_last_valid else 0.0,
                        "tracked_product_id": product["id"],
                        "availability": "OUT_OF_STOCK",
                        "change_type": "out_of_stock",
                        "seller_type": seller_type,
                        "seller_id": seller_id,
                    }
                )
            continue

        curr_final = price_val if price_val else 0.0
        if seller_type == product_stype:
            recorded_check_price = curr_final

        # Calculate robust reference price for this (asin, seller_type)
        if bulk_ref_history is not None:
            ph_recs = bulk_ref_history.get((asin, seller_type), [])
        else:
            ph_recs = db.get_price_history_records(asin, seller_type=seller_type, limit=100)
        curr_rec = {"final_price": curr_final, "availability": "AVAILABLE"}
        calc_ref = compute_reference_price(ph_recs + [curr_rec])
        stored_ref = product.get("new_reference_price") if seller_type == "NEW_AMAZON" else product.get("resale_reference_price")

        if stored_ref is not None and stored_ref > 0:
            if calc_ref is not None and calc_ref > 0:
                ref_price = max(stored_ref, calc_ref)
            else:
                ref_price = stored_ref
        else:
            ref_price = calc_ref if calc_ref is not None else curr_final

        ref_discount_pct = ((ref_price - curr_final) / ref_price * 100.0) if (ref_price and ref_price > 0) else 0.0

        if not latest_history:
            seller_eval["is_baseline"] = True
            seller_eval["change_type"] = "initial"
            history_records.append(
                {
                    "asin": asin,
                    "price": price_text,
                    "price_value": curr_final,
                    "final_price": curr_final,
                    "tracked_product_id": product["id"],
                    "list_price": list_text,
                    "list_price_value": list_val,
                    "coupon": product.get("coupon"),
                    "seller_name": seller_name,
                    "availability": "AVAILABLE",
                    "change_type": "initial",
                    "price_source": "creators_api",
                    "seller_type": seller_type,
                    "seller_id": seller_id,
                }
            )
            seller_state_updates.append(("AVAILABLE", curr_final, ref_price, product["id"], seller_type))
            counts["baseline_created"] += 1

            logger.debug(
                "REFERENCE PRICE: asin=%s seller_type=%s reference_price=%.2f current_price=%.2f last_valid_price=None reference_discount_percent=%.2f",
                asin,
                seller_type,
                ref_price,
                curr_final,
                ref_discount_pct,
            )

            if seller_type == "AMAZON_RESALE":
                stats = db.get_price_history_stats(asin, seller_type=seller_type, current_override_price=curr_final)
                currency = product.get("published_currency") or "EGP"
                msg_text = format_resale_restock_message(
                    title=product["title"],
                    current_price=curr_final,
                    previous_price=0.0,
                    reference_price=ref_price,
                    currency=currency,
                    stats=stats,
                    product_url=f"https://{AMAZON_DOMAIN}/dp/{asin}?m={AMAZON_RESALE_SELLER_ID}",
                )
                notifications.append(
                    {
                        "published_id": product["id"],
                        "asin": asin,
                        "message_text": msg_text,
                    }
                )
                logger.info(
                    "RESALE OFFER DETECTED asin=%s merchant_id=%s current_price=%.2f previous_price=None previous_availability=%s alert_decision=ALERT_QUEUED alert_reason=INITIAL_RESALE_OFFER_AVAILABLE",
                    asin,
                    AMAZON_RESALE_SELLER_ID,
                    curr_final,
                    prev_availability,
                )
            else:
                logger.debug(
                    "PRICE MONITOR → INITIAL BASELINE RECORD SAVED asin=%s seller_type=%s price=%.2f (no alert)",
                    asin,
                    seller_type,
                    curr_final,
                )
            continue

        is_restock = prev_availability == "OUT_OF_STOCK"
        effective_prev = prev_last_valid if (prev_last_valid and prev_last_valid > 0) else float(latest_history["final_price"])
        price_diff = curr_final - effective_prev
        has_price_change = abs(price_diff) >= 0.01

        logger.debug(
            "REFERENCE PRICE: asin=%s seller_type=%s reference_price=%.2f current_price=%.2f last_valid_price=%.2f reference_discount_percent=%.2f",
            asin,
            seller_type,
            ref_price,
            curr_final,
            effective_prev,
            ref_discount_pct,
        )

        if is_restock:
            seller_eval["is_restock"] = True
            seller_eval["change_type"] = "restock"
            counts["restocks"] += 1
            seller_state_updates.append(("AVAILABLE", curr_final, ref_price, product["id"], seller_type))
            restock_reply_markup = None
            prod_for_alert = None
            history_records.append(
                {
                    "asin": asin,
                    "price": price_text,
                    "price_value": curr_final,
                    "final_price": curr_final,
                    "tracked_product_id": product["id"],
                    "list_price": list_text,
                    "list_price_value": list_val,
                    "coupon": product.get("coupon"),
                    "seller_name": seller_name,
                    "availability": "AVAILABLE",
                    "price_change_amount": price_diff,
                    "change_type": "restock",
                    "seller_type": seller_type,
                    "seller_id": seller_id,
                }
            )

            orig_val: float | None = None
            orig_txt: str | None = None
            orig_curr: str | None = None
            if product.get("published_price_value") is not None:
                try:
                    pv = float(product["published_price_value"])
                    if pv > 0:
                        orig_val = pv
                except (ValueError, TypeError):
                    pass
            if orig_val is None and hasattr(db, "get_original_publishing_price"):
                orig_val, orig_txt, orig_curr = db.get_original_publishing_price(
                    published_id=product.get("id"), asin=asin
                )

            base_pub_price = orig_val if (orig_val is not None and orig_val > 0) else effective_prev
            if base_pub_price and base_pub_price > 0:
                restock_increase_pct = ((curr_final - base_pub_price) / base_pub_price) * 100.0
                if restock_increase_pct > _RESTOCK_MAX_INCREASE_PCT:
                    logger.info(
                        "PRICE MONITOR → SKIP RESTOCK ALERT asin=%s seller_type=%s current=%.2f published=%.2f increase_pct=%.1f%% max_pct=%.1f%%",
                        asin,
                        seller_type,
                        curr_final,
                        base_pub_price,
                        restock_increase_pct,
                        _RESTOCK_MAX_INCREASE_PCT,
                    )
                    continue

            stats = db.get_price_history_stats(asin, seller_type=seller_type, current_override_price=curr_final)
            currency = product.get("published_currency") or "EGP"
            deal_threshold_pct = db.get_smart_restock_deal_pct()

            # Priority 1: Price Drop + Restock (curr_final < effective_prev)
            if curr_final < effective_prev:
                reason = "price_drop_and_restock"
                prod_for_alert = dict(product)
                if seller_type == "AMAZON_RESALE":
                    prod_for_alert["resale_last_valid_price"] = curr_final
                    prod_for_alert["seller_type"] = "AMAZON_RESALE"
                else:
                    prod_for_alert["new_last_valid_price"] = curr_final
                    prod_for_alert["seller_type"] = "NEW_AMAZON"
                prod_for_alert["current_price_value"] = curr_final

                if orig_val is None and hasattr(db, "get_original_publishing_price"):
                    orig_val, orig_txt, orig_curr = db.get_original_publishing_price(
                        published_id=product.get("id"), asin=asin
                    )
                prod_for_alert["original_published_price_value"] = orig_val
                prod_for_alert["original_published_price"] = orig_txt
                if orig_curr:
                    currency = orig_curr
                    prod_for_alert["published_currency"] = orig_curr

                msg_text = format_pm_product_message(prod_for_alert, stats, currency, db=db)
                restock_reply_markup = _build_pm_keyboard(product["id"], prod_for_alert)
            # Priority 2: Smart Restock Deal (ref_discount_pct >= deal_threshold_pct)
            elif ref_discount_pct >= deal_threshold_pct and ref_price and ref_price > curr_final:
                reason = "smart_restock_deal"
                if seller_type == "NEW_AMAZON":
                    msg_text = format_smart_restock_message(
                        title=product["title"],
                        current_price=curr_final,
                        reference_price=ref_price,
                        previous_price=effective_prev,
                        currency=currency,
                        product_url=f"https://{AMAZON_DOMAIN}/dp/{asin}?m={NEW_AMAZON_SELLER_ID}",
                    )
                else:
                    msg_text = format_resale_smart_restock_message(
                        title=product["title"],
                        current_price=curr_final,
                        reference_price=ref_price,
                        previous_price=effective_prev,
                        currency=currency,
                        product_url=f"https://{AMAZON_DOMAIN}/dp/{asin}?m={AMAZON_RESALE_SELLER_ID}",
                    )
            # Priority 3: Normal Restock
            else:
                reason = "normal_restock"
                if seller_type == "NEW_AMAZON":
                    msg_text = format_restock_message(
                        title=product["title"],
                        current_price=curr_final,
                        previous_price=effective_prev,
                        reference_price=ref_price,
                        currency=currency,
                        stats=stats,
                        product_url=f"https://{AMAZON_DOMAIN}/dp/{asin}?m={NEW_AMAZON_SELLER_ID}",
                    )
                else:
                    msg_text = format_resale_restock_message(
                        title=product["title"],
                        current_price=curr_final,
                        previous_price=effective_prev,
                        reference_price=ref_price,
                        currency=currency,
                        stats=stats,
                        product_url=f"https://{AMAZON_DOMAIN}/dp/{asin}?m={AMAZON_RESALE_SELLER_ID}",
                    )

            logger.debug(
                "SMART RESTOCK DECISION: asin=%s seller_type=%s current=%.2f reference=%.2f last_valid=%.2f qualifies=%s reason=%s",
                asin,
                seller_type,
                curr_final,
                ref_price or 0.0,
                effective_prev,
                reason in ("price_drop_and_restock", "smart_restock_deal"),
                reason,
            )

            notifications.append(
                {
                    "published_id": product["id"],
                    "asin": asin,
                    "message_text": msg_text,
                    "reply_markup": restock_reply_markup if restock_reply_markup is not None else _build_pm_keyboard(product["id"], product),
                    "product": prod_for_alert if prod_for_alert is not None else product,
                }
            )
            continue

        if not has_price_change:
            counts["unchanged"] += 1
            seller_eval["change_type"] = "unchanged"
            if seller_type == "AMAZON_RESALE":
                logger.debug(
                    "RESALE OFFER DETECTED asin=%s merchant_id=%s current_price=%.2f previous_price=%.2f previous_availability=%s alert_decision=SKIP_ALERT alert_reason=PRICE_UNCHANGED",
                    asin,
                    AMAZON_RESALE_SELLER_ID,
                    curr_final,
                    effective_prev,
                    prev_availability,
                )
            else:
                logger.debug(
                    "PRICE MONITOR → SKIP REASON: ASIN=%s seller_type=%s reason=price_unchanged price=%.2f",
                    asin,
                    seller_type,
                    curr_final,
                )
            seller_state_updates.append(("AVAILABLE", curr_final, ref_price, product["id"], seller_type))
            continue

        change_amount = price_diff
        change_percent = (change_amount / effective_prev * 100.0) if effective_prev > 0 else 0.0
        change_type = "price_drop" if curr_final < effective_prev else "price_increase"
        seller_eval["change_type"] = change_type

        if change_type == "price_increase":
            counts["price_increases"] += 1
            if seller_type == "AMAZON_RESALE":
                logger.debug(
                    "RESALE OFFER DETECTED asin=%s merchant_id=%s current_price=%.2f previous_price=%.2f previous_availability=%s alert_decision=SKIP_ALERT alert_reason=PRICE_INCREASE",
                    asin,
                    AMAZON_RESALE_SELLER_ID,
                    curr_final,
                    effective_prev,
                    prev_availability,
                )
            else:
                logger.debug(
                    "PRICE MONITOR → SKIP REASON: ASIN=%s seller_type=%s reason=price_increase previous=%.2f current=%.2f",
                    asin,
                    seller_type,
                    effective_prev,
                    curr_final,
                )

        history_records.append(
            {
                "asin": asin,
                "price": price_text,
                "price_value": curr_final,
                "final_price": curr_final,
                "tracked_product_id": product["id"],
                "list_price": list_text,
                "list_price_value": list_val,
                "coupon": product.get("coupon"),
                "seller_name": seller_name,
                "availability": "AVAILABLE",
                "price_change_amount": change_amount,
                "price_change_percent": change_percent,
                "change_type": change_type,
                "seller_type": seller_type,
                "seller_id": seller_id,
            }
        )
        seller_state_updates.append(("AVAILABLE", curr_final, ref_price, product["id"], seller_type))

        logger.debug(
            "PRICE MONITOR → HISTORY RECORD SAVED asin=%s seller_type=%s previous=%.2f current=%.2f change=%.2f percent=%.1f%% type=%s",
            asin,
            seller_type,
            effective_prev,
            curr_final,
            change_amount,
            change_percent,
            change_type,
        )

        if curr_final < effective_prev:
            counts["price_drops"] += 1
            savings = effective_prev - curr_final
            if savings < min_drop:
                counts["ignored_small_changes"] += 1
                if seller_type == "AMAZON_RESALE":
                    logger.debug(
                        "RESALE OFFER DETECTED asin=%s merchant_id=%s current_price=%.2f previous_price=%.2f previous_availability=%s alert_decision=SKIP_ALERT alert_reason=BELOW_MIN_DROP",
                        asin,
                        AMAZON_RESALE_SELLER_ID,
                        curr_final,
                        effective_prev,
                        prev_availability,
                    )
                else:
                    logger.debug(
                        "PRICE MONITOR → SKIP REASON: ASIN=%s seller_type=%s reason=below_min_drop savings=%.2f min_drop=%s",
                        asin,
                        seller_type,
                        savings,
                        min_drop,
                    )
                continue

            stats = db.get_price_history_stats(asin, seller_type=seller_type, current_override_price=curr_final)
            currency = product.get("published_currency") or "EGP"

            prod_for_alert = dict(product)
            if seller_type == "AMAZON_RESALE":
                prod_for_alert["resale_last_valid_price"] = curr_final
                prod_for_alert["seller_type"] = "AMAZON_RESALE"
            else:
                prod_for_alert["new_last_valid_price"] = curr_final
                prod_for_alert["seller_type"] = "NEW_AMAZON"
            prod_for_alert["current_price_value"] = curr_final

            orig_val, orig_txt, orig_curr = db.get_original_publishing_price(
                published_id=product.get("id"), asin=asin
            )
            prod_for_alert["original_published_price_value"] = orig_val
            prod_for_alert["original_published_price"] = orig_txt
            if orig_curr:
                currency = orig_curr
                prod_for_alert["published_currency"] = orig_curr

            msg_text = format_pm_product_message(prod_for_alert, stats, currency, db=db)
            alert_reply_markup = _build_pm_keyboard(product["id"], prod_for_alert)

            if seller_type == "AMAZON_RESALE":
                logger.info(
                    "RESALE OFFER DETECTED asin=%s merchant_id=%s current_price=%.2f previous_price=%.2f previous_availability=%s alert_decision=ALERT_QUEUED alert_reason=PRICE_DROP",
                    asin,
                    AMAZON_RESALE_SELLER_ID,
                    curr_final,
                    effective_prev,
                    prev_availability,
                )

            notifications.append(
                {
                    "published_id": product["id"],
                    "asin": asin,
                    "message_text": msg_text,
                    "reply_markup": alert_reply_markup,
                    "product": prod_for_alert,
                }
            )

    product_check_updates.append((recorded_check_price, product["id"]))

    return {
        "asin": asin,
        "api_failed": False,
        "product_check_updates": product_check_updates,
        "seller_state_updates": seller_state_updates,
        "history_records": history_records,
        "notifications": notifications,
        "seller_evaluations": seller_evaluations,
        "counts": counts,
    }


def _format_single_product_result_card(
    asin: str,
    title: str,
    existing_product: bool,
    new_eval: dict[str, Any],
    resale_eval: dict[str, Any],
    new_stats: dict[str, Any] | None,
    resale_stats: dict[str, Any] | None,
    api_failed: bool = False,
) -> str:
    lines = [
        "🔎 <b>Price Check Result</b>\n",
        f"📦 <b>{html_escape(title)}</b>",
        f"ASIN: <code>{asin}</code>\n",
    ]

    if api_failed:
        lines.append("⚠️ <b>Creators API Status: UNKNOWN</b>\n<i>State preserved without mutating database.</i>\n")

    # NEW Amazon Section
    new_status = new_eval.get("status", "UNKNOWN")
    new_price = new_eval.get("curr_final", 0.0)
    new_seller = new_eval.get("seller_name") or "Amazon.eg"
    if new_status == "AVAILABLE" and new_price > 0:
        lines.append("🆕 <b>Amazon:</b>")
        lines.append(f"💰 <b>{new_price:,.2f} EGP</b>")
        lines.append(f"🏪 {html_escape(new_seller)}")
        lines.append("🟢 Available\n")
    elif new_status == "OUT_OF_STOCK":
        lines.append("🆕 <b>Amazon:</b> 🔴 Out of Stock\n")
    elif new_status == "MISSING_MERCHANT":
        lines.append("🆕 <b>Amazon:</b> ⚠️ Merchant Unavailable\n")
    else:
        lines.append("🆕 <b>Amazon:</b> ⚠️ Status Unknown\n")

    # Resale Section
    resale_status = resale_eval.get("status", "UNKNOWN")
    resale_price = resale_eval.get("curr_final", 0.0)
    if resale_status == "AVAILABLE" and resale_price > 0:
        lines.append("♻️ <b>Amazon Resale:</b>")
        lines.append(f"💰 <b>{resale_price:,.2f} EGP</b>")
        lines.append("🏪 Amazon Resale")
        lines.append("🟢 Available\n")
    elif resale_status == "OUT_OF_STOCK":
        lines.append("♻️ <b>Amazon Resale:</b> 🔴 Out of Stock\n")
    elif resale_status == "MISSING_MERCHANT":
        lines.append("♻️ <b>Amazon Resale:</b> ⚠️ Merchant Unavailable\n")
    else:
        lines.append("♻️ <b>Amazon Resale:</b> ⚠️ Status Unknown\n")

    # History Section
    hist_lines = []
    if new_stats and new_stats.get("lowest"):
        hist_lines.append(
            f"• NEW Lowest: <b>{new_stats['lowest']:,.2f} EGP</b> | Avg: <b>{new_stats.get('average', 0.0):,.2f} EGP</b>"
        )
    if resale_stats and resale_stats.get("lowest"):
        hist_lines.append(
            f"• Resale Lowest: <b>{resale_stats['lowest']:,.2f} EGP</b> | Avg: <b>{resale_stats.get('average', 0.0):,.2f} EGP</b>"
        )

    if hist_lines:
        lines.append("📊 <b>History:</b>")
        lines.extend(hist_lines)
        lines.append("")

    if not existing_product:
        lines.append("✅ <b>Added to Price Monitoring</b>")
    else:
        lines.append("✅ <b>Product already tracked</b>")
        lines.append("🔄 Existing history preserved")
        lines.append("✅ Monitoring state updated")

    return "\n".join(lines)


async def run_single_product_price_check(
    db: Database,
    input_text: str,
    browser: Any | None = None,
) -> dict[str, Any]:
    """
    Check a single product given an ASIN or Amazon URL.
    Idempotent find-or-create radar product flow with valid price enforcement.
    Uses the unified product fetch pipeline (including Playwright fallback) when Creators API
    returns partial/missing offers.
    """
    asin = await resolve_asin_from_input(input_text)
    if not asin or not is_valid_asin(asin):
        return {
            "success": False,
            "error": "invalid_asin",
            "message": "❌ Invalid Amazon ASIN",
        }

    asin = asin.upper()

    client = get_creators_client()
    if not client or not creators_api_configured():
        return {
            "success": False,
            "error": "api_not_configured",
            "message": "❌ Creators API is not configured.",
        }

    expanded_profile = [
        "offersV2.listings.price",
        "offersV2.listings.dealDetails",
        "offersV2.listings.merchantInfo",
        "offersV2.listings.condition",
    ]

    resolved_input = await resolve_product_input(input_text, AMAZON_DOMAIN)
    stype = resolved_input.seller_type if resolved_input else "NEW_AMAZON"
    curl = resolved_input.clean_url if resolved_input else build_clean_url(asin, AMAZON_DOMAIN)
    target_merchant_id = NEW_AMAZON_SELLER_ID if stype == "NEW_AMAZON" else AMAZON_RESALE_SELLER_ID

    logger.debug("PRICE MONITOR → SINGLE CHECK FETCH START asin=%s", asin)

    valid_offer_found = False
    valid_price_val: float | None = None
    valid_price_txt: str | None = None
    list_txt: str | None = None
    list_val: float | None = None
    seller_name: str | None = None
    title: str | None = None

    fetch_source = "CreatorsAPI"
    api_price: str | None = None
    api_availability: str | None = None
    fallback_triggered = False
    rejection_reason: str = "Price unavailable or untrustworthy"

    # Attempt 1: Creators API direct call (bypass cache for live price check)
    fetched_items = await client.get_items(
        [asin], expanded_profile, db=db, profile="price_drop", bypass_cache=True
    )
    item = fetched_items.get(asin)

    if item and getattr(item, "title", None) and item.title != "Not found":
        title = str(item.title)
        status, price_text, price_val, l_txt, l_val, s_name, _ = extract_seller_offer(item, stype)
        api_price = price_text
        api_availability = status
        if status == "AVAILABLE" and price_val and price_val > 0 and _valid_price(price_text):
            valid_offer_found = True
            valid_price_val = price_val
            valid_price_txt = price_text
            list_txt = l_txt
            list_val = l_val
            seller_name = s_name
            rejection_reason = "Valid Creators API offer found"
        else:
            # Check alt seller type
            alt_stype = "AMAZON_RESALE" if stype == "NEW_AMAZON" else "NEW_AMAZON"
            alt_status, alt_price_text, alt_price_val, alt_l_txt, alt_l_val, alt_s_name, _ = extract_seller_offer(item, alt_stype)
            if alt_status == "AVAILABLE" and alt_price_val and alt_price_val > 0 and _valid_price(alt_price_text):
                valid_offer_found = True
                valid_price_val = alt_price_val
                valid_price_txt = alt_price_text
                list_txt = alt_l_txt
                list_val = alt_l_val
                seller_name = alt_s_name
                stype = alt_stype
                target_merchant_id = NEW_AMAZON_SELLER_ID if stype == "NEW_AMAZON" else AMAZON_RESALE_SELLER_ID
                rejection_reason = f"Valid Creators API offer found ({stype})"

    # Attempt 2: Unified authoritative fallback (fetch_product) if Creators API direct offer is unavailable/missing
    if not valid_offer_found:
        fallback_triggered = True
        try:
            coupon_enabled = db.get_coupon_detection_enabled() if db else False
            prod_res = await fetch_product(
                db,
                browser,
                asin,
                curl,
                f"single_check_{asin}",
                coupon_enabled=coupon_enabled,
                seller_type=stype,
            )
            if (
                prod_res
                and prod_res.get("seller_offer_available") is True
                and prod_res.get("price")
                and prod_res.get("price") != "Not found"
                and _valid_price(prod_res.get("price"))
            ):
                val = parse_price_number(prod_res["price"])
                if val and val > 0:
                    valid_offer_found = True
                    valid_price_txt = prod_res["price"]
                    valid_price_val = val
                    list_txt = prod_res.get("list_price")
                    list_val = parse_price_number(list_txt) if list_txt else None
                    seller_name = prod_res.get("seller_name")
                    if prod_res.get("title") and prod_res.get("title") != "Not found":
                        title = str(prod_res["title"])
                    fetch_source = prod_res.get("data_source", "fetch_product")
                    rejection_reason = f"Valid offer resolved via authoritative fallback ({fetch_source})"
        except Exception as exc:
            logger.debug("Unified fetch_product fallback failed asin=%s error=%s", asin, exc)

    # Log diagnostic evidence required for monitoring price resolution
    logger.info(
        "PM RESOLUTION:\n"
        "  asin=%s\n"
        "  seller_type=%s\n"
        "  merchant_id=%s\n"
        "  source=%s\n"
        "  api_price=%s\n"
        "  api_availability=%s\n"
        "  fallback=%s\n"
        "  resolved_price=%s\n"
        "  validation=%s\n"
        "  reason=%s",
        asin,
        stype,
        target_merchant_id,
        fetch_source,
        api_price,
        api_availability,
        "TRIGGERED" if fallback_triggered else "N/A",
        valid_price_txt,
        "PASS" if valid_offer_found else "FAIL",
        rejection_reason,
    )

    if not valid_offer_found:
        logger.warning("ASIN SEARCH ABORTED — Product price unavailable or untrustworthy asin=%s", asin)
        return {
            "success": False,
            "error": "price_unavailable",
            "message": "❌ المنتج غير متوفر حالياً أو لا يمكن الحصول على سعر موثوق له.",
        }

    title = title or (str(item.title) if (item and getattr(item, "title", None) and item.title != "Not found") else f"Amazon Product ({asin})")

    # Ensure item dict exists for downstream evaluation if resolved via fallback
    if not isinstance(item, dict) or stype not in item:
        item_dict = {
            stype: {
                "merchant_id": target_merchant_id,
                "price": valid_price_val,
                "availability": "IN_STOCK",
                "merchant_name": seller_name or ("Amazon.eg" if stype == "NEW_AMAZON" else "Amazon Resale"),
            },
            "title": title,
        }
        item = item_dict

    # Idempotent Find-or-Create Radar Product (Atomic DB transaction)
    product, is_new = db.find_or_create_radar_product(
        asin=asin,
        title=title,
        price_text=valid_price_txt,
        price_value=valid_price_val,
        clean_url=curl,
        seller_type=stype,
    )
    existing_product = not is_new

    # Record price history if initial or changed
    db.record_price_history_if_changed(
        asin=asin,
        seller_type=stype,
        price_text=valid_price_txt,
        price_value=valid_price_val,
        tracked_product_id=product["id"],
        availability="AVAILABLE",
        list_text=list_txt,
        list_val=list_val,
        seller_name=seller_name,
    )

    bulk_history = db.get_bulk_latest_price_history([asin])
    eval_res = await evaluate_product_price_check(db, product, item, bulk_history, min_drop=1.0)

    # Commit DB updates from evaluation
    if eval_res["product_check_updates"] or eval_res["seller_state_updates"] or eval_res["history_records"]:
        db.execute_bulk_monitoring_db_updates(
            eval_res["product_check_updates"],
            eval_res["seller_state_updates"],
            eval_res["history_records"],
        )

    # Log required diagnostic steps
    seller_evals = eval_res.get("seller_evaluations", {})
    for seller_t, sid in [("NEW_AMAZON", NEW_AMAZON_SELLER_ID), ("AMAZON_RESALE", AMAZON_RESALE_SELLER_ID)]:
        seval = seller_evals.get(seller_t, {})
        status = seval.get("status", "UNKNOWN")
        curr_price = seval.get("curr_final")
        logger.debug(
            "PRICE MONITOR → SINGLE CHECK %s merchant_id=%s price=%s availability=%s",
            seller_t,
            sid,
            curr_price,
            status,
        )
        if seval.get("is_baseline"):
            logger.debug("PRICE MONITOR → SINGLE CHECK BASELINE CREATED seller_type=%s", seller_t)

    logger.debug("PRICE MONITOR → SINGLE CHECK COMPLETE asin=%s added_to_monitoring=True", asin)

    new_eval = seller_evals.get("NEW_AMAZON", {})
    resale_eval = seller_evals.get("AMAZON_RESALE", {})

    new_stats = db.get_price_history_stats(asin, seller_type="NEW_AMAZON")
    resale_stats = db.get_price_history_stats(asin, seller_type="AMAZON_RESALE")

    card_text = _format_single_product_result_card(
        asin=asin,
        title=product["title"],
        existing_product=existing_product,
        new_eval=new_eval,
        resale_eval=resale_eval,
        new_stats=new_stats,
        resale_stats=resale_stats,
        api_failed=eval_res["api_failed"],
    )

    return {
        "success": True,
        "asin": asin,
        "existing_product": existing_product,
        "message": card_text,
        "eval_res": eval_res,
    }


async def run_price_check(application: Any, admin_chat_id: int | str | None = None) -> None:
    """Check published products for NEW & RESALE sellers using a quota-aware rotating scheduler."""
    if _price_check_lock.locked():
        logger.info("PRICE MONITOR → SKIPPED (check already in progress)")
        return

    async with _price_check_lock:
        await _run_price_check_impl(application, admin_chat_id)


async def _run_price_check_impl(application: Any, admin_chat_id: int | str | None = None) -> None:
    db: Database = application.bot_data["db"]
    bot: Bot = application.bot
    min_drop = db.get_min_price_drop()

    t_total_start = time.monotonic()

    today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    usable_budget = max(
        0,
        CREATORS_API_TPD_LIMIT - int(CREATORS_API_TPD_LIMIT * CREATORS_API_TPD_RESERVE),
    )
    today_used = db.get_today_api_requests_count(today_utc)
    remaining_budget = max(0, usable_budget - today_used)

    if remaining_budget == 0:
        logger.warning(
            "PRICE MONITOR → DAILY API BUDGET EXHAUSTED date=%s used=%d limit=%d",
            today_utc,
            today_used,
            usable_budget,
        )
        db.set_last_price_check_time()
        return

    interval_min = db.get_price_monitor_interval_min()
    ticks_per_day = (24.0 * 60.0) / max(1.0, float(interval_min))
    target_batches_per_tick = max(1, int(usable_budget / ticks_per_day))
    batches_to_run = min(target_batches_per_tick, remaining_budget)
    asin_limit = batches_to_run * 10

    # Stage 1: Fetch active tracked products (prioritized by oldest last_checked_at)
    t_stage1_start = time.monotonic()
    products = db.list_unique_published_products(limit=asin_limit)
    t_stage1_end = time.monotonic()
    t_fetch_products = t_stage1_end - t_stage1_start

    total = len(products)
    logger.info("PRICE MONITOR → CYCLE START total_products=%s min_drop=%s", total, min_drop)

    if not products:
        db.set_last_price_check_time()
        logger.info("PRICE MONITOR → CYCLE END total_products=0 last_check updated")
        return

    client = get_creators_client()
    if not client or not creators_api_configured():
        await _safe_send_message(
            bot,
            admin_chat_id,
            "📉 <b>Price Check</b>\n\nCreators API is not configured.",
            parse_mode="HTML",
        )
        return

    # Stage 2: Validate ASINs and Build ASIN batches
    t_stage2_start = time.monotonic()
    asin_to_product: dict[str, dict[str, Any]] = {}
    invalid_asins: list[tuple[str, dict[str, Any]]] = []

    for p in products:
        raw_asin = p.get("asin") or ""
        clean_asin = raw_asin.strip().upper()
        if is_valid_asin(clean_asin):
            asin_to_product[clean_asin] = p
        else:
            invalid_asins.append((raw_asin, p))
            logger.debug("PRICE MONITOR → INVALID ASIN SKIPPED asin=%s reason=invalid_asin_format", raw_asin)

    valid_asins = list(asin_to_product.keys())
    t_stage2_end = time.monotonic()
    t_build_batches = t_stage2_end - t_stage2_start

    expanded_profile = [
        "offersV2.listings.price",
        "offersV2.listings.dealDetails",
        "offersV2.listings.merchantInfo",
        "offersV2.listings.condition",
    ]

    # Stage 3: Creators API batch requests (Concurrent via AdaptiveSemaphore)
    t_stage3_start = time.monotonic()

    batches = [valid_asins[i : i + 10] for i in range(0, len(valid_asins), 10)]
    total_batches = len(batches)
    batch_durations: list[float] = []

    successful_batches = 0
    failed_batches = 0
    count_429 = 0
    consecutive_429 = 0
    retry_count = 0
    success_after_retry = 0
    permanently_failed = 0
    unique_asins_failed = 0

    max_attempts = 3
    fetched_items: dict[str, Any] = {}
    _fetched_items_lock = asyncio.Lock()
    _metrics_lock = asyncio.Lock()

    # In-memory budget counter — avoids per-batch DB query
    budget_used = today_used
    _budget_lock = asyncio.Lock()

    # Pipeline HTTP requests above TPS so response latency overlaps with rate-limiter spacing.
    # CreatorsRateLimiter remains authoritative for outbound TPS spacing.
    # Keep monitoring concurrency aligned with the account TPS limit so multiple
    # batches do not compete simultaneously against a 1 TPS ceiling.
    max_conc = 1 if CREATORS_API_TPS_LIMIT <= 1.0 else max(1, min(4, int(CREATORS_API_TPS_LIMIT)))
    initial_conc = 1 if max_conc == 1 else min(max_conc, 2)
    batch_semaphore = AdaptiveSemaphore(initial=initial_conc, min_limit=1, max_limit=max_conc, recovery_threshold=3)

    logger.info(
        "PRICE MONITOR → TICK date=%s budget_remaining=%d batches_selected=%d total_asins=%d concurrency=%d",
        today_utc,
        remaining_budget,
        total_batches,
        len(valid_asins),
        batch_semaphore.concurrency,
    )

    async def _process_batch(batch_index: int, batch_asins: list[str]) -> None:
        nonlocal successful_batches, failed_batches, count_429, consecutive_429
        nonlocal retry_count, success_after_retry, permanently_failed, unique_asins_failed
        nonlocal budget_used

        # Check budget before acquiring semaphore
        async with _budget_lock:
            if budget_used >= usable_budget:
                logger.warning(
                    "PRICE MONITOR → DAILY API BUDGET EXHAUSTED date=%s used=%d limit=%d",
                    today_utc,
                    budget_used,
                    usable_budget,
                )
                return

        async with batch_semaphore:
            # Re-check budget after acquiring semaphore (may have changed)
            async with _budget_lock:
                if budget_used >= usable_budget:
                    return
                budget_used += 1  # Reserve a slot

            logger.debug(
                "PRICE MONITOR → BATCH START batch=%s/%s size=%s concurrency=%s",
                batch_index + 1,
                total_batches,
                len(batch_asins),
                batch_semaphore.concurrency,
            )

            tb0 = time.monotonic()
            batch_items: dict[str, Any] | None = None
            batch_skipped_due_to_429 = False

            for attempt in range(1, max_attempts + 1):
                try:
                    items = await client.get_items(
                        batch_asins,
                        expanded_profile,
                        db=db,
                        profile="price_drop",
                        bypass_cache=True,
                    )
                    tb1 = time.monotonic()
                    elapsed = tb1 - tb0

                    async with _metrics_lock:
                        batch_durations.append(elapsed)
                        successful_batches += 1
                        consecutive_429 = 0
                        if attempt > 1:
                            success_after_retry += 1

                    if hasattr(client, "record_monitoring_success"):
                        res = client.record_monitoring_success()
                        if inspect.isawaitable(res):
                            await res

                    await batch_semaphore.record_success()

                    if attempt > 1:
                        logger.debug(
                            "PRICE MONITOR → BATCH SUCCESS AFTER RETRY batch=%s/%s attempt=%s duration=%.3fs",
                            batch_index + 1,
                            total_batches,
                            attempt,
                            elapsed,
                        )
                    else:
                        logger.debug(
                            "PRICE MONITOR → API BATCH END batch=%s/%s elapsed=%.3fs",
                            batch_index + 1,
                            total_batches,
                            elapsed,
                        )
                    batch_items = items or {}
                    break

                except CreatorsAPIError as exc:
                    if exc.status_code == 429:
                        async with _metrics_lock:
                            count_429 += 1
                        retry_after = getattr(exc, "retry_after", None)
                        limiter = getattr(client, "rate_limiter", None) or getattr(client, "_monitoring_limiter", None)
                        rem = 0.0
                        if limiter and hasattr(limiter, "get_cooldown_remaining"):
                            try:
                                val = limiter.get_cooldown_remaining()
                                if isinstance(val, (int, float)) and not isinstance(val, bool):
                                    rem = float(val)
                            except Exception:
                                pass
                        jitter = random.uniform(0.05, 0.25)
                        cooldown_sec = (rem + jitter) if rem > 0 else ((retry_after + jitter) if (retry_after is not None and retry_after > 0) else (2.0 + jitter))

                        if attempt < max_attempts:
                            async with _metrics_lock:
                                retry_count += 1
                            await batch_semaphore.record_429()
                            logger.warning(
                                "PRICE MONITOR → API RATE LIMITED batch=%s/%s retry=%s cooldown=%.1fs",
                                batch_index + 1,
                                total_batches,
                                attempt,
                                cooldown_sec,
                            )
                            await asyncio.sleep(cooldown_sec)
                            continue
                        else:
                            tb1 = time.monotonic()
                            elapsed = tb1 - tb0
                            async with _metrics_lock:
                                batch_durations.append(elapsed)
                                failed_batches += 1
                            batch_skipped_due_to_429 = True

                            logger.warning(
                                "PRICE MONITOR → BATCH SKIPPED batch=%s/%s reason=HTTP_429",
                                batch_index + 1,
                                total_batches,
                            )
                            break
                    else:
                        tb1 = time.monotonic()
                        elapsed = tb1 - tb0
                        async with _metrics_lock:
                            batch_durations.append(elapsed)
                            failed_batches += 1
                            permanently_failed += 1
                            unique_asins_failed += len(batch_asins)

                        logger.error(
                            "PRICE MONITOR → BATCH FAILED batch=%s/%s exc=%s permanently_failed=True",
                            batch_index + 1,
                            total_batches,
                            exc,
                        )
                        break
                except Exception as exc:
                    tb1 = time.monotonic()
                    elapsed = tb1 - tb0
                    async with _metrics_lock:
                        batch_durations.append(elapsed)
                        failed_batches += 1
                        permanently_failed += 1
                        unique_asins_failed += len(batch_asins)

                    logger.error(
                        "PRICE MONITOR → BATCH UNEXPECTED ERROR batch=%s/%s exc=%s permanently_failed=True",
                        batch_index + 1,
                        total_batches,
                        exc,
                    )
                    break

            if batch_items is not None:
                async with _fetched_items_lock:
                    fetched_items.update(batch_items)

            if batch_skipped_due_to_429:
                async with _metrics_lock:
                    consecutive_429 += 1
                # Reduce semaphore concurrency on 429
                new_limit = await batch_semaphore.record_429()
                # _fetch_items_batch already recorded 429 backoff on _monitoring_limiter;
                # only record here if no cooldown is currently active.
                limiter = getattr(client, "_monitoring_limiter", None)
                rem = 0.0
                if limiter and hasattr(limiter, "get_cooldown_remaining"):
                    try:
                        rem = float(limiter.get_cooldown_remaining() or 0.0)
                    except Exception:
                        rem = 0.0
                if rem > 0:
                    global_cooldown_sec = rem
                elif limiter and hasattr(limiter, "record_429_backoff"):
                    res = limiter.record_429_backoff(retry_after)
                    if inspect.isawaitable(res):
                        global_cooldown_sec = await res
                    else:
                        global_cooldown_sec = res if isinstance(res, (int, float)) else 30.0
                else:
                    global_cooldown_sec = 30.0

                logger.warning(
                    "PRICE MONITOR → RATE LIMIT BACKOFF consecutive_429=%s cooldown=%.0fs concurrency_reduced_to=%s",
                    consecutive_429,
                    global_cooldown_sec,
                    new_limit,
                )

    # Launch all batches concurrently (gated by AdaptiveSemaphore)
    batch_tasks = [
        _process_batch(idx, batch_asins)
        for idx, batch_asins in enumerate(batches)
    ]
    await asyncio.gather(*batch_tasks, return_exceptions=True)

    t_stage3_end = time.monotonic()
    t_api_requests = t_stage3_end - t_stage3_start

    cooldown_rem = (
        client.get_monitoring_cooldown_remaining()
        if hasattr(client, "get_monitoring_cooldown_remaining")
        else 0.0
    )

    logger.debug(
        "PRICE MONITOR → CYCLE METRICS:\n"
        "total_batches=%s\n"
        "successful_batches=%s\n"
        "failed_batches=%s\n"
        "429_count=%s\n"
        "retry_count=%s\n"
        "success_after_retry=%s\n"
        "permanently_failed=%s\n"
        "unique_asins_failed=%s\n"
        "cooldown_remaining=%.2fs\n"
        "final_concurrency=%s",
        total_batches,
        successful_batches,
        failed_batches,
        count_429,
        retry_count,
        success_after_retry,
        permanently_failed,
        unique_asins_failed,
        cooldown_rem,
        batch_semaphore.concurrency,
    )

    # Stage 5: Bulk Latest History Read + Bulk Reference History Pre-fetch
    t_stage5_start = time.monotonic()
    bulk_history = db.get_bulk_latest_price_history(valid_asins)
    # Pre-fetch all price history records for reference price calculation
    bulk_ref_history: dict[tuple[str, str], list[dict[str, Any]]] = {}
    if hasattr(db, "get_bulk_price_history_for_reference"):
        bulk_ref_history = db.get_bulk_price_history_for_reference(valid_asins, limit_per_pair=100)
    t_stage5_end = time.monotonic()
    t_db_reads = t_stage5_end - t_stage5_start
    db_read_count = 2 if bulk_ref_history else 1

    # Memory structures to collect DB updates for single transaction commit
    product_check_updates: list[tuple[float, int]] = []
    seller_state_updates: list[tuple[str, float | None, int, str]] = []
    history_records: list[dict[str, Any]] = []

    notifications: list[dict[str, Any]] = []
    ignored_small_changes = 0
    unchanged_count = 0
    baseline_created_count = 0
    price_drops_count = 0
    price_increases_count = 0
    restocks_count = 0
    out_of_stock_new = 0
    out_of_stock_resale = 0
    unknown_new = 0
    unknown_resale = 0
    missing_merchant_new = 0
    missing_merchant_resale = 0
    api_failures = 0

    t_db_writes = 0.0

    disabled_asins: set[str] = set()
    has_bulk_disabled = hasattr(db, "get_disabled_asins_bulk")
    if has_bulk_disabled:
        disabled_asins = db.get_disabled_asins_bulk(valid_asins)

    skipped_disabled_products_count = 0
    for asin, product in asin_to_product.items():
        logger.debug("PRICE MONITOR → ASIN=%s", asin)

        is_disabled = (
            asin in disabled_asins
            if has_bulk_disabled
            else (hasattr(db, "is_published_product_disabled") and db.is_published_product_disabled(asin))
        )
        if is_disabled:
            skipped_disabled_products_count += 1
            continue

        item = fetched_items.get(asin)
        eval_res = await evaluate_product_price_check(
            db, product, item, bulk_history, min_drop,
            bulk_ref_history=bulk_ref_history,
        )

        product_check_updates.extend(eval_res["product_check_updates"])
        seller_state_updates.extend(eval_res["seller_state_updates"])
        history_records.extend(eval_res["history_records"])
        notifications.extend(eval_res["notifications"])

        c = eval_res["counts"]
        baseline_created_count += c["baseline_created"]
        unchanged_count += c["unchanged"]
        price_drops_count += c["price_drops"]
        price_increases_count += c["price_increases"]
        restocks_count += c["restocks"]
        out_of_stock_new += c["out_of_stock_new"]
        out_of_stock_resale += c["out_of_stock_resale"]
        missing_merchant_new += c["missing_merchant_new"]
        missing_merchant_resale += c["missing_merchant_resale"]
        unknown_new += c["unknown_new"]
        unknown_resale += c["unknown_resale"]
        ignored_small_changes += c["ignored_small_changes"]
        api_failures += c["api_failures"]

    for _, p in invalid_asins:
        if p.get("id"):
            product_check_updates.append((None, p["id"]))

    # Stage 6: Atomic Bulk Database Updates
    t_stage6_start = time.monotonic()
    if product_check_updates or seller_state_updates or history_records:
        db.execute_bulk_monitoring_db_updates(
            product_check_updates, seller_state_updates, history_records
        )
    t_stage6_end = time.monotonic()
    t_db_writes = t_stage6_end - t_stage6_start
    db_write_count = len(product_check_updates) + len(seller_state_updates) + len(history_records)

    total_evaluated = len(asin_to_product) + len(invalid_asins)
    total_seller_checks = (total_evaluated - skipped_disabled_products_count) * 2
    invalid_asins_new = len(invalid_asins)
    invalid_asins_resale = len(invalid_asins)

    sum_seller_outcomes = (
        baseline_created_count
        + unchanged_count
        + price_drops_count
        + price_increases_count
        + restocks_count
        + out_of_stock_new
        + out_of_stock_resale
        + missing_merchant_new
        + missing_merchant_resale
        + unknown_new
        + unknown_resale
        + invalid_asins_new
        + invalid_asins_resale
    )

    if sum_seller_outcomes != total_seller_checks:
        logger.error(
            "PRICE MONITOR → RECONCILIATION ERROR: sum_outcomes=%s != expected=%s",
            sum_seller_outcomes,
            total_seller_checks,
        )

    t_stage10_start = time.monotonic()
    if notifications:
        for notif in notifications:
            reply_markup = notif.get("reply_markup")
            if not reply_markup:
                prod_row = notif.get("product") or db.get_published_product(notif["published_id"])
                reply_markup = _build_pm_keyboard(notif["published_id"], prod_row or {})
            sent = await _safe_send_message(
                bot,
                admin_chat_id,
                text=notif["message_text"],
                reply_markup=reply_markup,
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
            if sent:
                logger.info("PRICE MONITOR → NOTIFICATION SENT asin=%s", notif["asin"])

    t_stage10_end = time.monotonic()
    t_telegram_notifs = t_stage10_end - t_stage10_start

    t_total_end = time.monotonic()
    t_total = t_total_end - t_total_start

    avg_api = (sum(batch_durations) / len(batch_durations)) if batch_durations else 0.0
    slowest_api = max(batch_durations) if batch_durations else 0.0

    logger.debug(
        "PRICE MONITOR → PROFILING SUMMARY:\n"
        "• Stage 1 — Fetch active products: %.3fs\n"
        "• Stage 2 — Build ASIN batches: %.3fs\n"
        "• Stage 3 — Creators API batch requests: %.3fs\n"
        "  - Total ASINs: %s\n"
        "  - Total Batches: %s\n"
        "  - Batch Size: 10\n"
        "  - Total API Requests: %s\n"
        "  - Average Request Duration: %.3fs\n"
        "  - Slowest Request Duration: %.3fs\n"
        "  - Concurrency: %s\n"
        "• Stage 5 — Database reads: %.3fs (%s queries)\n"
        "• Stage 6 — Database writes: %.3fs (%s writes)\n"
        "• Stage 10 — Telegram notifications: %.3fs\n"
        "• Total cycle time: %.3fs",
        t_fetch_products,
        t_build_batches,
        t_api_requests,
        total,
        total_batches,
        len(batch_durations),
        avg_api,
        slowest_api,
        batch_semaphore.concurrency,
        t_db_reads,
        db_read_count,
        t_db_writes,
        db_write_count,
        t_telegram_notifs,
        t_total,
    )

    db.set_last_price_check_time()
    logger.info("PRICE MONITOR → CYCLE END duration=%.3fs last_check updated", t_total)
    logger.debug("PRICE MONITOR → EVENT LOOP TEST END")


async def republish_published_product(application: Any, published_id: int) -> str:
    """Re-fetch product data and publish again, preserving requested seller_type strictly."""
    db: Database = application.bot_data["db"]
    browser = application.bot_data.get("browser")
    destination_id = application.bot_data.get("destination_channel_id")
    if not destination_id:
        raise RuntimeError("Destination channel not configured")

    row = db.get_published_product(published_id)
    if not row:
        raise RuntimeError("Published product not found")

    asin = row["asin"]
    stored_seller_type = row.get("seller_type")
    stored_clean_url = row.get("clean_url") or build_clean_url(
        asin,
        AMAZON_DOMAIN,
        merchant_id=AMAZON_RESALE_SELLER_ID if stored_seller_type == "AMAZON_RESALE" else None,
    )

    extracted_m_id = extract_merchant_id(stored_clean_url)
    if stored_seller_type == "AMAZON_RESALE" and extracted_m_id and extracted_m_id != AMAZON_RESALE_SELLER_ID:
        logger.error(
            "SELLER IDENTITY MISMATCH:\n"
            "  published_id=%s\n"
            "  asin=%s\n"
            "  seller_type=%s\n"
            "  resolved_merchant_id=%s\n"
            "  expected_merchant_id=A2N2MP47XAP1MK",
            published_id,
            asin,
            stored_seller_type,
            extracted_m_id,
        )
        return f"❌ Seller identity mismatch for published product {published_id}"

    if stored_seller_type == "AMAZON_RESALE" and "m=A2N2MP47XAP1MK" not in stored_clean_url:
        stored_clean_url = build_clean_url(
            asin,
            AMAZON_DOMAIN,
            merchant_id=AMAZON_RESALE_SELLER_ID,
        )

    if not stored_seller_type or stored_seller_type not in ("AMAZON_RESALE", "NEW_AMAZON"):
        logger.error(
            "REPUBLISH INVALID SELLER TYPE:\n"
            "  published_id=%s\n"
            "  asin=%s\n"
            "  stored_seller_type=%s",
            published_id,
            asin,
            stored_seller_type,
        )
        return f"❌ Invalid or missing seller_type ('{stored_seller_type}') for published product {published_id}"

    stored_merchant_id = row.get("merchant_id")
    if stored_seller_type == "AMAZON_RESALE" and stored_merchant_id and stored_merchant_id != "A2N2MP47XAP1MK":
        logger.error(
            "SELLER IDENTITY MISMATCH:\n"
            "  published_id=%s\n"
            "  asin=%s\n"
            "  seller_type=%s\n"
            "  resolved_merchant_id=%s\n"
            "  expected_merchant_id=A2N2MP47XAP1MK",
            published_id,
            asin,
            stored_seller_type,
            stored_merchant_id,
        )
        return f"❌ Seller identity mismatch for published product {published_id}"

    stored_merchant_id = stored_merchant_id or (
        AMAZON_RESALE_SELLER_ID if stored_seller_type == "AMAZON_RESALE" else NEW_AMAZON_SELLER_ID
    )

    if stored_seller_type == "AMAZON_RESALE" or "m=A2N2MP47XAP1MK" in (stored_clean_url or ""):
        requested_seller_type = "AMAZON_RESALE"
        requested_merchant_id = AMAZON_RESALE_SELLER_ID
    else:
        requested_seller_type = "NEW_AMAZON"
        requested_merchant_id = NEW_AMAZON_SELLER_ID

    logger.info(
        "REPUBLISH INPUT CONTRACT:\n"
        "  published_id=%s\n"
        "  asin=%s\n"
        "  stored_seller_type=%s\n"
        "  stored_merchant_id=%s\n"
        "  stored_clean_url=%s\n"
        "  requested_seller_type=%s\n"
        "  requested_merchant_id=%s",
        published_id,
        asin,
        stored_seller_type,
        stored_merchant_id,
        stored_clean_url,
        requested_seller_type,
        requested_merchant_id,
    )

    resolved = await resolve_product_input(stored_clean_url, AMAZON_DOMAIN)

    if stored_seller_type == "AMAZON_RESALE":
        seller_type = "AMAZON_RESALE"
        merchant_id = AMAZON_RESALE_SELLER_ID
        clean_url = build_clean_url(asin, AMAZON_DOMAIN, merchant_id=AMAZON_RESALE_SELLER_ID)
    else:
        seller_type = resolved.seller_type if resolved else requested_seller_type
        merchant_id = (resolved.merchant_id if resolved else requested_merchant_id) or NEW_AMAZON_SELLER_ID
        clean_url = (resolved.clean_url if resolved else stored_clean_url) or build_clean_url(asin, AMAZON_DOMAIN)

    logger.info(
        "REPUBLISH SELLER RESOLUTION:\n"
        "  stored_seller_type=%s\n"
        "  resolved_seller_type=%s\n"
        "  resolved_merchant_id=%s",
        stored_seller_type,
        seller_type,
        merchant_id,
    )

    expected_merchant_id = (
        AMAZON_RESALE_SELLER_ID if seller_type == "AMAZON_RESALE" else NEW_AMAZON_SELLER_ID
    )

    logger.info(
        "REPUBLISH SELLER IDENTITY:\n"
        "  published_id=%s\n"
        "  asin=%s\n"
        "  stored_seller_type=%s\n"
        "  resolved_seller_type=%s\n"
        "  resolved_merchant_id=%s\n"
        "  expected_merchant_id=%s",
        published_id,
        asin,
        stored_seller_type,
        seller_type,
        merchant_id,
        expected_merchant_id,
    )

    logger.info(
        "REPUBLISH SELLER CONTRACT:\n"
        "  published_id=%s\n"
        "  asin=%s\n"
        "  stored_seller_type=%s\n"
        "  stored_merchant_id=%s\n"
        "  callback_seller_type=%s\n"
        "  callback_merchant_id=%s\n"
        "  resolved_seller_type=%s\n"
        "  resolved_merchant_id=%s\n"
        "  expected_merchant_id=%s\n"
        "  clean_url=%s",
        published_id,
        asin,
        stored_seller_type,
        merchant_id,
        stored_seller_type,
        merchant_id,
        seller_type,
        merchant_id,
        expected_merchant_id,
        clean_url,
    )

    if seller_type == "AMAZON_RESALE":
        logger.info("RESALE REPUBLISH START published_id=%s asin=%s merchant_id=%s", published_id, asin, merchant_id)

    scrape_key = f"republish_{published_id}_{asin}"
    coupon_enabled = db.get_coupon_detection_enabled()
    temp_files: list[str] = []

    try:
        # REUSE UNIFIED PRODUCT FETCH PIPELINE FOR BOTH RESALE AND NEW (SAME AS MANUAL POST!)
        product = await fetch_product(
            db,
            browser,
            asin,
            clean_url,
            scrape_key,
            coupon_enabled=coupon_enabled,
            seller_type=seller_type,
        )

        stored_image = row.get("image_path")
        if not product.get("screenshot") and stored_image:
            product["screenshot"] = stored_image

        if not product or product.get("seller_offer_available") is False or product.get("price") == "Not found":
            logger.warning(
                "%s OFFER MISSING asin=%s action=ABORT_REPUBLISH",
                "RESALE" if seller_type == "AMAZON_RESALE" else "NEW",
                asin.upper(),
            )
            return f"❌ {'Amazon Resale' if seller_type == 'AMAZON_RESALE' else 'NEW Amazon offer'} is currently unavailable"

        display_url = resolve_display_url(product, clean_url)
        short_url = await shorten_amazon_url(display_url, db)
        if short_url:
            display_url = short_url

        if not isinstance(product.get("title"), str):
            product["title"] = str(product.get("title")) if product.get("title") is not None and not inspect.isawaitable(product.get("title")) else f"Amazon Product ({asin})"
        if not isinstance(product.get("price"), str):
            product["price"] = str(product.get("price")) if product.get("price") is not None and not inspect.isawaitable(product.get("price")) else "Not found"
        if product.get("list_price") is not None and not isinstance(product.get("list_price"), str):
            product["list_price"] = str(product.get("list_price")) if not inspect.isawaitable(product.get("list_price")) else None
        if not isinstance(product.get("seller_condition"), str):
            product["seller_condition"] = str(product.get("seller_condition")) if product.get("seller_condition") is not None and not inspect.isawaitable(product.get("seller_condition")) else "Used"

        seller_condition = product["seller_condition"]
        price_text = product["price"]
        list_price_text = product.get("list_price")

        if seller_type == "AMAZON_RESALE":
            logger.info(
                "RESALE OFFER FOUND\n"
                "  merchant_id=%s\n"
                "  price=%s\n"
                "  condition=%s\n"
                "  availability=AVAILABLE",
                AMAZON_RESALE_SELLER_ID,
                price_text,
                seller_condition,
            )
            logger.info("RESALE FETCH SUCCESS\n  source=CREATORS_API")
            logger.info("RESALE PUBLISH URL display_url=%s", display_url)

        if product.get("screenshot") and os.path.exists(product["screenshot"]):
            temp_files.append(product["screenshot"])

        # Caption Construction
        if seller_type == "AMAZON_RESALE":
            caption = build_resale_caption(
                title=product["title"],
                price=price_text,
                resale_url=display_url,
                seller_condition=seller_condition,
            )
        else:
            coupon = product.get("coupon") if coupon_enabled else None
            coupon_kwargs = coupon_apply_kwargs_from_product(product) if coupon_enabled else {}
            if product["title"] == "Not found":
                caption = build_caption(
                    product["title"],
                    product["price"],
                    display_url,
                    coupon=coupon,
                    coupon_kwargs=coupon_kwargs,
                )
            else:
                caption = await build_product_caption(
                    db,
                    product["title"],
                    product["price"],
                    display_url,
                    coupon=coupon,
                    product=product,
                )

        # Apply AI rewrite if single product (skip for composite multi-product posts)
        asin_list = [a.strip() for a in asin.split(",") if a.strip()]
        is_composite = len(asin_list) > 1
        apply_ai_rewrite = not is_composite
        reason = "single validated product" if not is_composite else f"{len(asin_list)} validated products"

        logger.debug(
            "REPUBLISH → AI REWRITE DECISION\n"
            "  published_id=%s\n"
            "  asin=%s\n"
            "  seller_type=%s\n"
            "  product_count=%s\n"
            "  should_rewrite=%s\n"
            "  reason=%s",
            published_id,
            asin,
            seller_type,
            len(asin_list),
            apply_ai_rewrite,
            reason,
        )

        if apply_ai_rewrite:
            logger.debug("REPUBLISH → CALLING AI REWRITE FUNCTION")
            caption = rewrite_caption(
                caption,
                db,
                log_prefix="REPUBLISH",
                seller_type=seller_type,
                seller_condition=product.get("seller_condition"),
            )

        upload_image = to_jpeg_for_telegram(product["screenshot"])
        if upload_image != product["screenshot"]:
            temp_files.append(upload_image)

        prod_title = product.get("title")
        if not isinstance(prod_title, str):
            prod_title = str(prod_title) if prod_title is not None and not inspect.isawaitable(prod_title) else f"Amazon Product ({asin})"

        products = [{"title": prod_title, "url": display_url}]
        fixed_buttons = db.list_fixed_buttons(enabled_only=True)
        inline_keyboard = build_inline_keyboard(
            products,
            fixed_buttons,
            db.get_product_buttons_enabled(),
            fixed_buttons_position=db.get_fixed_buttons_position(),
            product_button_layout=db.get_product_button_layout(),
            product_button_template=db.get_product_button_template(),
            max_product_buttons=db.get_max_product_buttons(),
        )

        destinations = db.get_enabled_destinations()
        if not destinations:
            return "❌ No enabled destinations configured"

        result = await publish_to_destinations(
            application.bot,
            destinations,
            upload_image,
            caption,
            reply_markup=inline_keyboard if inline_keyboard.inline_keyboard else None,
            products=products,
            parse_mode="HTML",
        )
        result.log_summary()

        if result.successful == 0:
            return "❌ Failed to publish to any destination"

        p_val = product.get("price")
        p_str = p_val if isinstance(p_val, str) else "Not found"
        lp_val = product.get("list_price")
        lp_str = lp_val if isinstance(lp_val, str) else None

        price_fields = extract_published_price_fields(
            p_str,
            lp_str,
        )
        numeric_price = price_fields["published_price_value"]

        for publish_result in result.results:
            if publish_result.success:
                db.update_published_product_after_republish(
                    published_id,
                    title=product["title"],
                    source_channel_id=row["source_channel_id"],
                    destination_message_id=publish_result.message_id,
                    destination_id=publish_result.destination_id,
                    published_price=price_fields["published_price"],
                    published_price_value=price_fields["published_price_value"],
                    published_list_price=price_fields["published_list_price"],
                    published_list_price_value=price_fields["published_list_price_value"],
                    published_currency=price_fields["published_currency"],
                    seller_type=seller_type,
                    image_path=product.get("screenshot"),
                )
                db.update_published_product_price_check(published_id, numeric_price)

                if seller_type == "AMAZON_RESALE":
                    logger.info("RESALE PUBLISH SUCCESS published_id=%s asin=%s message_id=%s", published_id, asin, publish_result.message_id)
                else:
                    logger.info("PRICE REPUBLISH success published_id=%s asin=%s message_id=%s", published_id, asin, publish_result.message_id)

        return f"✅ Republished ASIN <code>{asin}</code> to {result.successful}/{result.total} destination(s)"
    finally:
        cleanup_files(temp_files)


async def handle_republish_drop(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    user = update.effective_user
    if not is_admin(user.id if user else None):
        await query.answer("Unauthorized", show_alert=True)
        return

    published_id = int((query.data or "").replace(CB_REPUBLISH, ""))
    db = _db(context)
    product = db.get_published_product(published_id)

    if not product:
        await query.answer("Product not found", show_alert=True)
        return

    currency = product.get("published_currency") or "EGP"
    published_price = product.get("published_price") or format_currency_amount(
        product.get("published_price_value") or 0, currency
    )
    current_price = format_currency_amount(
        product.get("last_price_check") or 0, currency
    )
    published_value = float(product.get("published_price_value") or 0)
    current_value = float(product.get("last_price_check") or 0)
    savings = published_value - current_value

    await query.edit_message_text(
        f"📢 <b>Confirm Republishing</b>\n\n"
        f"Product:\n{html_escape(short_title(product['title']))}\n\n"
        f"Published Price:\n{html_escape(published_price)}\n\n"
        f"Current Price:\n{html_escape(current_price)}\n\n"
        f"Savings:\n{html_escape(format_savings(savings, currency))}\n\n"
        f"Do you want to republish this product?",
        reply_markup=_build_republish_confirm_keyboard(published_id),
        parse_mode="HTML",
    )


async def handle_republish_confirm(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    user = update.effective_user
    if not is_admin(user.id if user else None):
        await query.answer("Unauthorized", show_alert=True)
        return

    published_id = int((query.data or "").replace(CB_REPUBLISH_CONFIRM, ""))
    await query.answer("Republishing…")

    try:
        status = await republish_published_product(context.application, published_id)
        await query.edit_message_text(status, parse_mode="HTML")
    except Exception:
        logger.exception("Republish failed published_id=%s", published_id)
        await query.edit_message_text(
            f"❌ Republish failed for id <code>{published_id}</code>",
            parse_mode="HTML",
        )


async def handle_republish_cancel(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    query = update.callback_query
    await query.edit_message_text("❌ Republish cancelled.")


async def handle_price_history_list(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Show list of tracked products to inspect price history."""
    query = update.callback_query
    user = update.effective_user
    if not is_admin(user.id if user else None):
        await query.answer("Unauthorized", show_alert=True)
        return

    db = _db(context)
    products = db.list_unique_published_products()

    if not products:
        await query.edit_message_text(
            "📊 <b>Price History</b>\n\nNo tracked products found.",
            parse_mode="HTML",
        )
        return

    rows: list[list[InlineKeyboardButton]] = []
    for p in products[:15]:
        title_short = short_title(p["title"], 30)
        rows.append(
            [
                InlineKeyboardButton(
                    f"📦 {title_short}",
                    callback_data=f"{CB_PRICE_HISTORY_VIEW}{p['asin']}",
                )
            ]
        )

    rows.append([InlineKeyboardButton("🔙 Back to Dashboard", callback_data="adm:price_monitor")])

    await query.edit_message_text(
        "📊 <b>Select Product for Price History:</b>\n\n"
        "Choose a product below to inspect its historical price record and chart.",
        reply_markup=InlineKeyboardMarkup(rows),
        parse_mode="HTML",
    )


async def handle_price_history_view(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """View detailed price history text and stats for an ASIN."""
    query = update.callback_query
    user = update.effective_user
    if not is_admin(user.id if user else None):
        await query.answer("Unauthorized", show_alert=True)
        return

    asin = (query.data or "").replace(CB_PRICE_HISTORY_VIEW, "").strip().upper()
    db = _db(context)
    product = db.get_published_product_by_asin(asin)
    stats = db.get_price_history_stats(asin, seller_type="NEW_AMAZON")

    if not stats.get("has_data"):
        await query.edit_message_text(
            f"📊 <b>Price History — {asin}</b>\n\nNo price history recorded yet.",
            parse_mode="HTML",
        )
        return

    records = db.get_price_history_records(asin, seller_type="NEW_AMAZON", limit=10)
    ref_new = product.get("new_reference_price") if product else None
    ref_resale = product.get("resale_reference_price") if product else None

    curr_new = stats.get("current_price") or 0.0
    ref_disc_new = ((ref_new - curr_new) / ref_new * 100.0) if (ref_new and ref_new > 0 and curr_new > 0) else 0.0

    lines = [
        f"📊 <b>Price History — {asin}</b>\n",
        f"💰 <b>Current Price (NEW):</b> {format_currency_amount(curr_new)}",
        f"📊 <b>Reference Price (NEW):</b> {format_currency_amount(ref_new) if ref_new else 'N/A'}",
        f"🔥 <b>Reference Discount (NEW):</b> {ref_disc_new:.1f}%",
        f"📉 <b>Last Valid Price (NEW):</b> {format_currency_amount(product.get('new_last_valid_price') or curr_new) if product else 'N/A'}",
        f"🏆 <b>Lowest Price:</b> {format_currency_amount(stats['lowest_price'])}",
        f"📈 <b>Highest Price:</b> {format_currency_amount(stats['highest_price'])}",
        f"📊 <b>Average Price:</b> {format_currency_amount(stats['average_price'])}\n",
    ]

    if ref_resale:
        curr_resale = product.get("resale_last_valid_price") or 0.0
        ref_disc_resale = ((ref_resale - curr_resale) / ref_resale * 100.0) if (ref_resale > 0 and curr_resale > 0) else 0.0
        lines.extend([
            "<b>Amazon Resale:</b>",
            f"💰 <b>Last Valid Price (Resale):</b> {format_currency_amount(curr_resale)}",
            f"📊 <b>Reference Price (Resale):</b> {format_currency_amount(ref_resale)}",
            f"🔥 <b>Reference Discount (Resale):</b> {ref_disc_resale:.1f}%\n",
        ])

    lines.append("<b>Recent Timeline (NEW Amazon):</b>")

    for r in records:
        raw_dt = r.get("recorded_at") or ""
        date_str = raw_dt[:10] if raw_dt else "N/A"
        price_str = format_currency_amount(r["final_price"])
        chg_type = r.get("change_type") or "record"
        lines.append(f"• {date_str} — {price_str} ({chg_type})")

    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("📈 View Price Chart", callback_data=f"{CB_PRICE_CHART_VIEW}{asin}"),
                InlineKeyboardButton("🔙 Back to List", callback_data=CB_PRICE_HISTORY_LIST),
            ]
        ]
    )

    await query.edit_message_text(
        "\n".join(lines),
        reply_markup=keyboard,
        parse_mode="HTML",
    )


async def handle_price_chart_view(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Generate and send matplotlib price chart image for an ASIN/published_id with strict seller isolation."""
    query = update.callback_query
    user = update.effective_user
    if not is_admin(user.id if user else None):
        await query.answer("Unauthorized", show_alert=True)
        return

    raw_payload = (query.data or "").replace(CB_PRICE_CHART_VIEW, "").strip()
    await query.answer("Generating price chart…")
    db = _db(context)

    published_id: int | None = None
    asin: str = ""
    seller_type: str = "NEW_AMAZON"
    p_row: dict[str, Any] | None = None

    if raw_payload.isdigit():
        published_id = int(raw_payload)
        p_row = db.get_published_product(published_id)
        if p_row:
            asin = p_row["asin"].upper()
            seller_type = p_row.get("seller_type") or "NEW_AMAZON"
        else:
            await query.message.reply_text(
                f"❌ Published product {published_id} not found",
                parse_mode="HTML",
            )
            return
    elif ":" in raw_payload:
        parts = raw_payload.split(":", 1)
        asin = parts[0].strip().upper()
        seller_type = parts[1].strip()
        p_row = db.get_published_product_by_asin(asin)
        if p_row:
            published_id = p_row.get("id")
    else:
        asin = raw_payload.strip().upper()
        p_row = db.get_published_product_by_asin(asin)
        if p_row:
            published_id = p_row.get("id")
            seller_type = p_row.get("seller_type") or "NEW_AMAZON"

    if seller_type not in ("AMAZON_RESALE", "NEW_AMAZON"):
        seller_type = "NEW_AMAZON"

    merchant_id = AMAZON_RESALE_SELLER_ID if seller_type == "AMAZON_RESALE" else NEW_AMAZON_SELLER_ID

    logger.info(
        "PRICE CHART START\n"
        "  published_id=%s\n"
        "  asin=%s\n"
        "  seller_type=%s\n"
        "  merchant_id=%s",
        published_id,
        asin,
        seller_type,
        merchant_id,
    )

    records = db.get_price_history_records(asin, seller_type=seller_type, limit=100)

    valid_prices = []
    for r in records:
        try:
            p = float(r.get("final_price") or 0.0)
            if p > 0:
                valid_prices.append(p)
        except (ValueError, TypeError):
            pass

    sorted_recs = sorted(records, key=lambda r: r.get("recorded_at") or "")
    first_ts = sorted_recs[0].get("recorded_at") if sorted_recs else None
    last_ts = sorted_recs[-1].get("recorded_at") if sorted_recs else None
    min_p = min(valid_prices) if valid_prices else None
    max_p = max(valid_prices) if valid_prices else None

    logger.debug(
        "PRICE CHART DATA\n"
        "  history_count=%s\n"
        "  first_timestamp=%s\n"
        "  last_timestamp=%s\n"
        "  min_price=%s\n"
        "  max_price=%s",
        len(records),
        first_ts,
        last_ts,
        min_p,
        max_p,
    )

    if not records or len(records) == 0:
        await query.message.reply_text(
            f"ℹ️ No price history available for {seller_type} on ASIN <code>{asin}</code>.",
            parse_mode="HTML",
        )
        return

    if len(records) < 2 or not valid_prices:
        await query.message.reply_text(
            f"ℹ️ Not enough history data to generate chart for ASIN <code>{asin}</code> (at least 2 price checks required).",
            parse_mode="HTML",
        )
        return

    product_title = (p_row.get("title") if p_row else None) or asin
    orig_pub_val = None
    if hasattr(db, "get_original_publishing_price"):
        res = db.get_original_publishing_price(published_id=published_id, asin=asin)
        if isinstance(res, (tuple, list)) and len(res) >= 1:
            orig_pub_val = res[0]
    if orig_pub_val is None and p_row and p_row.get("original_published_price_value"):
        try:
            orig_pub_val = float(p_row["original_published_price_value"])
        except (ValueError, TypeError):
            pass

    try:
        chart_path = generate_price_chart_image(asin, product_title, records, original_publishing_price=orig_pub_val)
        if not chart_path or not os.path.exists(chart_path):
            raise RuntimeError("Chart image generation returned empty path")
    except Exception as exc:
        logger.error(
            "PRICE CHART ERROR\n"
            "  asin=%s\n"
            "  seller_type=%s\n"
            "  error_type=%s\n"
            "  error=%s",
            asin,
            seller_type,
            type(exc).__name__,
            exc,
            exc_info=True,
        )
        await query.message.reply_text(
            f"❌ Failed to generate price chart: {exc}",
            parse_mode="HTML",
        )
        return

    try:
        with open(chart_path, "rb") as photo:
            await query.message.reply_photo(
                photo=photo,
                caption=f"📈 <b>Price History Chart — {asin} ({seller_type})</b>",
                parse_mode="HTML",
            )
    finally:
        cleanup_files([chart_path])


def build_price_monitoring_handlers() -> list:
    return [
        CallbackQueryHandler(
            handle_republish_drop,
            pattern=r"^republish_drop:\d+$",
        ),
        CallbackQueryHandler(
            handle_republish_confirm,
            pattern=r"^republish_confirm:\d+$",
        ),
        CallbackQueryHandler(
            handle_republish_cancel,
            pattern="^republish_cancel$",
        ),
        CallbackQueryHandler(
            handle_price_history_list,
            pattern=r"^ph_list$",
        ),
        CallbackQueryHandler(
            handle_price_history_view,
            pattern=r"^ph_view:.+$",
        ),
        CallbackQueryHandler(
            handle_price_chart_view,
            pattern=r"^ph_chart:.+$",
        ),
        # Interactive product-monitoring message handlers
        CallbackQueryHandler(
            handle_pm_publish,
            pattern=r"^pm_publish:\d+$",
        ),
        CallbackQueryHandler(
            handle_pm_history,
            pattern=r"^pm_history:\d+$",
        ),
        CallbackQueryHandler(
            handle_pm_refresh,
            pattern=r"^pm_refresh:\d+$",
        ),
        CallbackQueryHandler(
            handle_pm_back,
            pattern=r"^pm_back:\d+$",
        ),
    ]


# ---------------------------------------------------------------------------
# Interactive product-monitoring message — single-message admin dashboard
# ---------------------------------------------------------------------------


def _get_current_price_value(product: dict[str, Any]) -> float:
    """Extract the current price for the product's seller type.

    Uses the seller-type-specific last valid price, falling back to
    ``last_price_check`` if unavailable.
    """
    if product.get("current_price_value") is not None:
        try:
            return float(product["current_price_value"])
        except (ValueError, TypeError):
            pass
    seller_type = product.get("seller_type") or "NEW_AMAZON"
    if seller_type == "AMAZON_RESALE":
        val = product.get("resale_last_valid_price") or product.get("last_price_check")
    else:
        val = product.get("new_last_valid_price") or product.get("last_price_check")
    if val is not None:
        try:
            return float(val)
        except (ValueError, TypeError):
            pass
    if product.get("current_price") is not None:
        try:
            return float(product["current_price"])
        except (ValueError, TypeError):
            pass
    return 0.0


def _format_pm_availability(product: dict[str, Any]) -> str:
    """Format availability text from a published_products row."""
    seller_type = product.get("seller_type") or "NEW_AMAZON"
    if seller_type == "AMAZON_RESALE":
        avail = product.get("resale_availability")
        qty = product.get("resale_quantity") or product.get("quantity")
    else:
        avail = product.get("new_availability")
        qty = product.get("new_quantity") or product.get("quantity")

    if not avail or str(avail).upper() in ("UNKNOWN", "NONE", ""):
        return "📦 التوفر غير معروف"

    avail_upper = str(avail).upper()
    if avail_upper in ("OUT_OF_STOCK", "MISSING_MERCHANT", "UNAVAILABLE"):
        return "❌ غير متوفر حاليًا"

    if qty is not None:
        try:
            qty_int = int(qty)
            if qty_int == 1:
                return "⚠️ متبقي قطعة واحدة"
            if qty_int > 1:
                return "📦 متوفر — أكتر من قطعة"
        except (ValueError, TypeError):
            pass

    if avail_upper == "AVAILABLE":
        return "📦 متوفر — أكتر من قطعة"

    return "📦 التوفر غير معروف"


def format_pm_product_message(
    product: dict[str, Any],
    stats: dict[str, Any],
    currency: str = "EGP",
    db: Database | None = None,
) -> str:
    """Format the main interactive product-monitoring message text."""
    title = short_title(product.get("title") or "Unknown", 80)
    asin = product.get("asin") or "?"

    # Authoritative publishing price: original price at time of first publish
    published_value: float | None = None
    if product.get("original_published_price_value") is not None and float(product["original_published_price_value"]) > 0:
        published_value = float(product["original_published_price_value"])

    if (published_value is None or published_value <= 0) and db is not None:
        orig_val, orig_txt, orig_curr = db.get_original_publishing_price(
            published_id=product.get("id"), asin=asin
        )
        if orig_val is not None and orig_val > 0:
            published_value = orig_val
            if orig_curr:
                currency = orig_curr

    # Current price — latest successfully fetched price for seller type
    current_value = _get_current_price_value(product)
    prev_price = stats.get("previous_price") if stats else None
    avail_text = _format_pm_availability(product)

    seller_type = product.get("seller_type") or "NEW_AMAZON"
    seller_condition = product.get("seller_condition")

    return format_detailed_price_drop_message(
        title=title,
        current_price=current_value,
        previous_price=prev_price,
        currency=currency,
        stats=stats,
        original_publishing_price=published_value,
        asin=asin,
        availability=avail_text,
        seller_type=seller_type,
        seller_condition=seller_condition,
    )


def format_pm_history_message(
    product: dict[str, Any],
    records: list[dict[str, Any]],
    stats: dict[str, Any],
    currency: str = "EGP",
) -> str:
    """Format the price-history view for the interactive monitoring message."""
    asin = product.get("asin") or "?"
    title = short_title(product.get("title") or "Unknown", 60)

    lines: list[str] = [f"📊 <b>سجل الأسعار — {html_escape(title)}</b>\n"]

    if not records or not stats.get("has_data"):
        lines.append("لا يوجد سجل أسعار مسجل حتى الآن.")
        return "\n".join(lines)

    lowest_price = stats.get("lowest_price") or 0.0

    for r in records:
        raw_dt = r.get("recorded_at") or ""
        try:
            dt = datetime.fromisoformat(raw_dt.replace("Z", "+00:00"))
            date_str = dt.strftime("%d/%m/%Y")
        except Exception:
            date_str = raw_dt[:10] if raw_dt else "غير متوفر"

        final_price = float(r.get("final_price") or 0)
        if final_price <= 0:
            continue

        price_str = format_currency_amount(final_price, currency)
        trophy = " 🏆" if (lowest_price > 0 and abs(final_price - lowest_price) < 0.01) else ""
        lines.append(f"• {date_str} — {price_str}{trophy}")

    lines.append("\n━━━━━━━━━━━━━━\n")

    if lowest_price > 0:
        lines.append(f"📉 <b>أقل سعر مسجل:</b> {format_currency_amount(lowest_price, currency)}")
        lowest_at = stats.get("lowest_recorded_at")
        if lowest_at:
            try:
                dt = datetime.fromisoformat(lowest_at.replace("Z", "+00:00"))
                lines.append(f"📅 <b>تاريخ أقل سعر:</b> {dt.strftime('%d/%m/%Y')}")
            except Exception:
                lines.append(f"📅 <b>تاريخ أقل سعر:</b> {lowest_at[:10]}")

    current_value = _get_current_price_value(product)

    if current_value > 0:
        lines.append(f"💰 <b>السعر الحالي:</b> {format_currency_amount(current_value, currency)}")

    return "\n".join(lines)


def _build_pm_history_keyboard(published_id: int) -> InlineKeyboardMarkup:
    """Build the back button for the price-history view."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "🔙 رجوع للمنتج",
                    callback_data=f"{CB_PM_BACK}{published_id}",
                ),
            ]
        ]
    )


def _build_pm_publish_result_keyboard(
    published_id: int, success: bool
) -> InlineKeyboardMarkup:
    """Build buttons shown after a publish attempt."""
    rows: list[list[InlineKeyboardButton]] = []
    if not success:
        rows.append(
            [
                InlineKeyboardButton(
                    "🔄 إعادة المحاولة",
                    callback_data=f"{CB_PM_PUBLISH}{published_id}",
                ),
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                "🔙 رجوع للمنتج",
                callback_data=f"{CB_PM_BACK}{published_id}",
            ),
        ]
    )
    return InlineKeyboardMarkup(rows)


def _get_pm_product_data(
    db: Database, published_id: int
) -> tuple[dict[str, Any] | None, dict[str, Any], str]:
    """Fetch product row, stats, and currency for a pm_ callback."""
    product = db.get_published_product(published_id)
    if not product:
        return None, {"has_data": False}, "EGP"

    asin = product.get("asin") or ""
    seller_type = product.get("seller_type") or "NEW_AMAZON"
    currency = product.get("published_currency") or "EGP"

    if hasattr(db, "get_original_publishing_price"):
        orig_val, orig_txt, orig_curr = db.get_original_publishing_price(
            published_id=published_id, asin=asin
        )
        if orig_val is not None and orig_val > 0:
            product["original_published_price_value"] = orig_val
            if orig_txt:
                product["original_published_price"] = orig_txt
        else:
            product["original_published_price_value"] = None
            product["original_published_price"] = None
        if orig_curr:
            currency = orig_curr
            product["published_currency"] = orig_curr

    stats = db.get_price_history_stats(asin, seller_type=seller_type)
    return product, stats, currency


async def send_product_monitoring_message(
    bot: Bot,
    chat_id: int | str,
    published_id: int,
    db: Database,
) -> bool:
    """Send a new interactive product-monitoring message to the admin chat.

    This is the public entry point — call from notifications or admin commands.
    Returns True if the message was sent successfully.
    """
    product, stats, currency = _get_pm_product_data(db, published_id)
    if not product:
        return False

    text = format_pm_product_message(product, stats, currency, db=db)
    keyboard = _build_pm_keyboard(published_id, product)

    try:
        await bot.send_message(
            chat_id=chat_id,
            text=text,
            reply_markup=keyboard,
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
        return True
    except Exception as exc:
        logger.warning(
            "PM MESSAGE SEND FAILED chat_id=%s published_id=%s error=%s",
            chat_id,
            published_id,
            exc,
        )
        return False


async def handle_pm_publish(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Handle the Publish Now button in the interactive monitoring message."""
    query = update.callback_query
    user = update.effective_user
    if not is_admin(user.id if user else None):
        await query.answer("Unauthorized", show_alert=True)
        return

    published_id = int((query.data or "").replace(CB_PM_PUBLISH, ""))
    # IMMEDIATELY acknowledge the callback — do NOT wait for the publish op
    await query.answer("جاري النشر…")

    lock = _get_pm_publish_lock(published_id)

    # Non-blocking acquire: reject immediately if another publish is running
    if lock.locked():
        try:
            await query.edit_message_text(
                "⏳ عملية النشر قيد التنفيذ بالفعل…",
                parse_mode="HTML",
            )
        except Exception:
            pass
        return

    # Acquire BEFORE any await so no other coroutine can sneak in
    await lock.acquire()
    try:
        try:
            await query.edit_message_text(
                "⏳ جاري النشر…",
                parse_mode="HTML",
            )
        except Exception:
            pass

        try:
            status = await republish_published_product(context.application, published_id)
            success = status.startswith("✅")
            result_text = f"✅ تم النشر بنجاح\n\n{status}" if success else f"❌ فشل النشر\n\n{status}"
            try:
                await query.edit_message_text(
                    result_text,
                    reply_markup=_build_pm_publish_result_keyboard(published_id, success),
                    parse_mode="HTML",
                )
            except Exception:
                pass
        except Exception:
            logger.exception("PM PUBLISH FAILED published_id=%s", published_id)
            try:
                await query.edit_message_text(
                    "❌ فشل النشر — حدث خطأ غير متوقع.",
                    reply_markup=_build_pm_publish_result_keyboard(published_id, False),
                    parse_mode="HTML",
                )
            except Exception:
                pass
    finally:
        lock.release()


async def handle_pm_history(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Show price history with chart image, Arabic caption, and back button."""
    query = update.callback_query
    user = update.effective_user
    if not is_admin(user.id if user else None):
        await query.answer("غير مصرح لك", show_alert=True)
        return

    published_id = int((query.data or "").replace(CB_PM_HISTORY, ""))
    await query.answer("جاري تحميل الرسم البياني وسجل الأسعار…")

    db = _db(context)
    product, stats, currency = _get_pm_product_data(db, published_id)
    if not product:
        if query.message and getattr(query.message, "photo", None):
            await query.message.reply_text("❌ لم يتم العثور على المنتج.", parse_mode="HTML")
        else:
            await query.edit_message_text(
                "❌ لم يتم العثور على المنتج.",
                parse_mode="HTML",
            )
        return

    asin = product.get("asin") or ""
    seller_type = product.get("seller_type") or "NEW_AMAZON"
    records = db.get_price_history_records(asin, seller_type=seller_type, limit=100)

    caption_text = format_pm_history_message(product, records, stats, currency)
    keyboard = _build_pm_history_keyboard(published_id)

    valid_prices = []
    for r in (records or []):
        try:
            p = float(r.get("final_price") or 0.0)
            if p > 0:
                valid_prices.append(p)
        except (ValueError, TypeError):
            pass

    chart_path = None
    if records and len(records) >= 2 and valid_prices:
        product_title = product.get("title") or asin
        orig_pub_val = None
        if hasattr(db, "get_original_publishing_price"):
            res = db.get_original_publishing_price(published_id=published_id, asin=asin)
            if isinstance(res, (tuple, list)) and len(res) >= 1:
                orig_pub_val = res[0]
        if orig_pub_val is None and product.get("original_published_price_value"):
            try:
                orig_pub_val = float(product["original_published_price_value"])
            except (ValueError, TypeError):
                pass

        try:
            chart_path = generate_price_chart_image(
                asin,
                product_title,
                records,
                original_publishing_price=orig_pub_val,
            )
        except Exception as exc:
            logger.error("PM HISTORY CHART ERROR asin=%s exc=%s", asin, exc, exc_info=True)

    if chart_path and os.path.exists(chart_path):
        try:
            with open(chart_path, "rb") as photo:
                await query.message.reply_photo(
                    photo=photo,
                    caption=caption_text,
                    reply_markup=keyboard,
                    parse_mode="HTML",
                )
        finally:
            cleanup_files([chart_path])
    else:
        has_photo = bool(query.message and isinstance(getattr(query.message, "photo", None), (list, tuple)) and query.message.photo)
        if has_photo:
            await query.message.reply_text(
                caption_text,
                reply_markup=keyboard,
                parse_mode="HTML",
            )
        else:
            await query.edit_message_text(
                caption_text,
                reply_markup=keyboard,
                parse_mode="HTML",
            )


async def handle_pm_refresh(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Refresh product data and update the message."""
    query = update.callback_query
    user = update.effective_user
    if not is_admin(user.id if user else None):
        await query.answer("غير مصرح لك", show_alert=True)
        return

    published_id = int((query.data or "").replace(CB_PM_REFRESH, ""))
    await query.answer("جاري التحديث…")

    db = _db(context)
    product = db.get_published_product(published_id)
    if not product:
        await query.edit_message_text(
            "❌ لم يتم العثور على المنتج.",
            parse_mode="HTML",
        )
        return

    asin = product.get("asin") or ""
    browser = context.bot_data.get("browser") if context and hasattr(context, "bot_data") else None

    # Run a single product price check to get fresh data from the API
    try:
        result = await run_single_product_price_check(db, asin, browser=browser)
        if not result.get("success"):
            logger.warning(
                "PM REFRESH FAILED asin=%s error=%s",
                asin,
                result.get("message"),
            )
    except Exception:
        logger.exception("PM REFRESH ERROR asin=%s", asin)

    # Re-fetch product data after the check (it may have updated DB)
    product, stats, currency = _get_pm_product_data(db, published_id)
    if not product:
        await query.edit_message_text(
            "❌ لم يتم العثور على المنتج بعد التحديث.",
            parse_mode="HTML",
        )
        return

    text = format_pm_product_message(product, stats, currency, db=db)
    keyboard = _build_pm_keyboard(published_id, product)

    has_photo = bool(query.message and isinstance(getattr(query.message, "photo", None), (list, tuple)) and query.message.photo)
    if has_photo:
        await query.message.reply_text(text, reply_markup=keyboard, parse_mode="HTML")
        try:
            await query.message.delete()
        except Exception:
            pass
    else:
        await query.edit_message_text(
            text,
            reply_markup=keyboard,
            parse_mode="HTML",
        )


async def handle_pm_back(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Restore the product-monitoring view."""
    query = update.callback_query
    user = update.effective_user
    if not is_admin(user.id if user else None):
        await query.answer("غير مصرح لك", show_alert=True)
        return

    published_id = int((query.data or "").replace(CB_PM_BACK, ""))
    await query.answer()

    db = _db(context)
    product, stats, currency = _get_pm_product_data(db, published_id)

    has_photo = bool(query.message and isinstance(getattr(query.message, "photo", None), (list, tuple)) and query.message.photo)

    if not product:
        if has_photo:
            await query.message.reply_text("❌ لم يتم العثور على المنتج.", parse_mode="HTML")
            try:
                await query.message.delete()
            except Exception:
                pass
        else:
            await query.edit_message_text(
                "❌ لم يتم العثور على المنتج.",
                parse_mode="HTML",
            )
        return

    text = format_pm_product_message(product, stats, currency, db=db)
    keyboard = _build_pm_keyboard(published_id, product)

    if has_photo:
        await query.message.reply_text(text, reply_markup=keyboard, parse_mode="HTML")
        try:
            await query.message.delete()
        except Exception:
            pass
    else:
        await query.edit_message_text(
            text,
            reply_markup=keyboard,
            parse_mode="HTML",
        )

