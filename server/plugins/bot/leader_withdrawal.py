"""Leader Card manual withdrawal workflow.

Separate from crypto withdrawals. A user selects an enabled card, submits a
withdrawal request, and the request is reviewed in LOG_GROUP_ID. Approval
finalizes the reserved earned balance and notifies the leader's private log
channel. Actual payment is manual and tracked with /leaderpaid.
"""
from __future__ import annotations

import secrets
from datetime import datetime, timezone, timedelta
from html import escape

from pyrogram import filters
from pyrogram.types import CallbackQuery, InlineKeyboardMarkup, Message
from server import bot, LOGGER
from server.utils.bot_utils import Btn as InlineKeyboardButton, is_admin as _is_admin
from server.utils.database import get_balance, get_reserve_balance
from server.utils.database.userdb import reserve_balance_atomic, finalize_reserved_balance, release_reserved_balance
from server.core.mongo import collection
import config

_log = LOGGER(__name__)
leaders = collection("leader_cards")
assignments = collection("leader_card_users")
requests = collection("leader_card_withdrawals")

IST = timezone(timedelta(hours=5, minutes=30))
MIN_CARD_WITHDRAWAL = 0.01


def _now():
    return datetime.now(timezone.utc)


def _money(value):
    return f"${float(value or 0):.2f}"


def _safe(value):
    return escape(str(value or "—"))


async def _get_leader(card: str):
    return await leaders.find_one({"card_name": card.strip().upper(), "active": True})


async def _get_assignment(uid: int):
    return await assignments.find_one({"user_id": int(uid)})


async def _sold_breakdown(uid: int):
    # Count approved/paid account sales only; do not include pending/rejected rows.
    pipeline = [
        {"$match": {"user_id": int(uid), "payment_status": "paid", "sell_type": {"$ne": "session"}}},
        {"$group": {"_id": {"$ifNull": ["$country_code", "UNKNOWN"]}, "count": {"$sum": 1}}},
        {"$sort": {"count": -1}},
    ]
    rows = await collection("users_sell_stock").aggregate(pipeline).to_list(length=500)
    return {str(x.get("_id") or "UNKNOWN"): int(x.get("count") or 0) for x in rows}


def _country_text(counts):
    if not counts:
        return "—"
    return "\n".join(f"+{_safe(code)} => {count}" for code, count in sorted(counts.items(), key=lambda x: (-x[1], x[0])))


def _request_text(doc, title="⚡ New withdrawal received ⚡"):
    created = doc.get("created_at") or _now()
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    when = created.astimezone(IST).strftime("%I:%M:%S %p - %d/%m/%Y")
    counts = doc.get("country_counts") or {}
    return (
        f"{title}\n\n"
        f"👤 Name: {_safe(doc.get('first_name'))}\n"
        f"🆔 User ID: `{doc.get('user_id')}`\n"
        f"🍼 Username: @{_safe(doc.get('username')) if doc.get('username') else '—'}\n"
        f"💳 Card info: `{_safe(doc.get('card_name'))}`\n"
        f"🪪 Withdrawal ID: `{_safe(doc.get('withdrawal_id'))}`\n"
        f"🛍️ Total sold Accounts: `{int(doc.get('total_sold') or 0)}`\n"
        f"💰 Withdraw Amount: `{_money(doc.get('amount'))}`\n\n"
        f"🛍️ Sold Countries:\n{_country_text(counts)}\n\n"
        f"🧭 Withdrawal Time: `{when}`\n"
        f"📌 Status: `{_safe(doc.get('status', 'pending')).upper()}`"
    )


def _admin_markup(wid, status="pending"):
    if status != "pending":
        return None
    return InlineKeyboardMarkup([[ 
        InlineKeyboardButton("✅ Approve", callback_data=f"ldrwd_approve_{wid}"),
        InlineKeyboardButton("❌ Reject", callback_data=f"ldrwd_reject_{wid}"),
    ]])


@bot.on_callback_query(filters.regex(r"^wit_leader_card$"))
async def leader_card_withdraw_start(client, cq: CallbackQuery):
    """Start the flow without showing or remembering any leader-card list."""
    uid = cq.from_user.id
    try:
        if not getattr(config, "LOG_GROUP_ID", None):
            await cq.answer("Admin log group is not configured.", show_alert=True)
            return
        bal = await get_reserve_balance(uid)
        if bal < MIN_CARD_WITHDRAWAL:
            await cq.answer(f"Insufficient withdrawable balance: {_money(bal)}", show_alert=True)
            return

        from server.plugins.bot._shared_state import wallet_state
        wallet_state[uid] = {
            "step": "leader_card_amount",
            "data": {
                "chat_id": cq.message.chat.id,
                "msg_id": cq.message.id,
            },
        }
        await cq.message.edit_text(
            "💳 **LEADER CARD WITHDRAWAL**\n\n"
            f"Withdrawable balance: `{_money(bal)}`\n"
            f"Minimum: `{_money(MIN_CARD_WITHDRAWAL)}`\n\n"
            "Enter the withdrawal amount in USD.\n"
            "Send /cancel to stop."
        )
        await cq.answer()
    except Exception as exc:
        _log.exception("Leader withdrawal start failed: %s", exc)
        await cq.answer("Could not start withdrawal. Try again.", show_alert=True)


@bot.on_message(filters.command("card") & filters.private)
async def card_cmd(client, message: Message):
    """Show the user's current card mapping without forcing a selection."""
    assignment = await _get_assignment(message.from_user.id)
    current = assignment.get("card_name") if assignment else None
    if current:
        leader = await _get_leader(current)
        if leader:
            await message.reply_text(f"💳 Your saved Leader Card: `{current}`")
            return
    await message.reply_text(
        "💳 No saved Leader Card.\n"
        "To withdraw, open Wallet → Leader Card Withdrawal, enter the amount, "
        "then type your leader's card name."
    )


@bot.on_message(filters.command("cancel") & filters.private, group=1)
async def leader_cancel_cmd(client, message: Message):
    from server.plugins.bot._shared_state import wallet_state
    st = wallet_state.get(message.from_user.id)
    if st and str(st.get("step", "")).startswith("leader_card_"):
        wallet_state.pop(message.from_user.id, None)
        await message.reply_text("Leader Card withdrawal cancelled. Your balance was not changed.")


@bot.on_message(filters.private & filters.text, group=-1)
async def leader_withdrawal_text_flow(client, message: Message):
    """
    Runs before wallet.py's general text state machine, so leader-card
    messages are not swallowed by the existing wallet handler.
    """
    uid = message.from_user.id
    from server.plugins.bot._shared_state import wallet_state
    state = wallet_state.get(uid)
    if not state or not str(state.get("step", "")).startswith("leader_card_"):
        await message.continue_propagation()
        return

    step = state.get("step")
    text = (message.text or "").strip()

    if step == "leader_card_amount":
        try:
            amount = round(float(text.replace(",", ".")), 4)
            if amount < MIN_CARD_WITHDRAWAL or amount <= 0:
                raise ValueError
        except ValueError:
            await message.reply_text(
                f"Enter a valid amount. Minimum is {_money(MIN_CARD_WITHDRAWAL)}. "
                "Example: `2.50` or send /cancel."
            )
            return

        balance = await get_reserve_balance(uid)
        if amount > balance:
            await message.reply_text(
                f"Insufficient withdrawable balance. Available: `{_money(balance)}`"
            )
            return

        state["data"]["amount"] = amount
        state["step"] = "leader_card_name"
        await message.reply_text(
            f"Amount: `{_money(amount)}`\n\n"
            "Now enter your **Leader Card name** (example: `FARABI`).\n"
            "Send /cancel to stop."
        )
        return

    if step != "leader_card_name":
        await message.continue_propagation()
        return

    card = text.upper()
    if not re_card(card):
        await message.reply_text(
            "Invalid Leader Card name. Enter the exact card name, for example `FARABI`."
        )
        return

    # Look up only the typed card. Disabled/removed cards get a normal retry
    # prompt rather than the stale-assignment popup seen in the screenshot.
    leader = await _get_leader(card)
    if not leader:
        await message.reply_text(
            f"Leader Card `{_safe(card)}` is not active or does not exist.\n"
            "Check the name and enter an active Leader Card, or send /cancel."
        )
        return

    amount = float(state["data"]["amount"])
    balance = await get_reserve_balance(uid)
    if amount > balance:
        await message.reply_text(
            f"Your withdrawable balance changed. Available: `{_money(balance)}`. "
            "Please send the amount again by restarting the withdrawal."
        )
        wallet_state.pop(uid, None)
        return

    if not await reserve_balance_atomic(uid, amount):
        wallet_state.pop(uid, None)
        await message.reply_text(
            "Balance changed or is insufficient. Please start the withdrawal again."
        )
        return

    wid = "LDR-" + secrets.token_hex(5).upper()
    try:
        counts = await _sold_breakdown(uid)
        user = message.from_user
        doc = {
            "withdrawal_id": wid,
            "user_id": uid,
            "first_name": user.first_name or "User",
            "username": user.username,
            "card_name": card,
            "leader_user_id": int(leader["leader_user_id"]),
            "leader_channel_id": leader.get("channel_id"),
            "amount": amount,
            "total_sold": sum(counts.values()),
            "country_counts": counts,
            "status": "pending",
            "created_at": _now(),
            "updated_at": _now(),
            "admin_message_id": None,
            "admin_chat_id": int(config.LOG_GROUP_ID),
            "paid_amount": 0.0,
        }
        await requests.insert_one(doc)
        sent = await client.send_message(
            config.LOG_GROUP_ID,
            _request_text(doc),
            reply_markup=_admin_markup(wid),
        )
        await requests.update_one(
            {"withdrawal_id": wid}, {"$set": {"admin_message_id": sent.id}}
        )
        wallet_state.pop(uid, None)
        await message.reply_text(
            "✅ Leader Card withdrawal submitted.\n\n"
            f"Withdrawal ID: `{wid}`\n"
            f"Card: `{card}`\n"
            f"Amount: `{_money(amount)}`\n"
            "Status: `Pending admin approval`\n\n"
            "Your balance is reserved until admin review."
        )
    except Exception as exc:
        _log.exception("Could not create leader withdrawal: %s", exc)
        await release_reserved_balance(uid, amount)
        await requests.update_one(
            {"withdrawal_id": wid},
            {"$set": {"status": "failed", "updated_at": _now()}},
            upsert=False,
        )
        wallet_state.pop(uid, None)
        await message.reply_text(
            "Could not submit withdrawal. Reserved balance has been returned. Please try again."
        )

async def _review_request(client, cq: CallbackQuery, wid: str, approve: bool):
    if not await _is_admin(cq.from_user.id):
        await cq.answer("Not authorized", show_alert=True)
        return
    doc = await requests.find_one({"withdrawal_id": wid})
    if not doc:
        await cq.answer("Withdrawal not found", show_alert=True)
        return
    if doc.get("status") != "pending":
        await cq.answer(f"Already {doc.get('status')}", show_alert=True)
        return
    new_status = "approved" if approve else "rejected"
    changed = await requests.update_one({"withdrawal_id": wid, "status": "pending"}, {"$set": {"status": new_status, "reviewed_by": cq.from_user.id, "reviewed_at": _now(), "updated_at": _now()}})
    if not changed.modified_count:
        await cq.answer("This request was already reviewed.", show_alert=True)
        return
    if approve:
        finalized = await finalize_reserved_balance(int(doc["user_id"]), float(doc["amount"]))
        if not finalized:
            await requests.update_one({"withdrawal_id": wid, "status": "approved"}, {"$set": {"status": "review_error", "updated_at": _now()}})
            await cq.message.edit_reply_markup(None)
            await cq.message.reply_text(f"⚠️ Could not finalize reserved balance for `{wid}`. Please investigate before paying.")
            await cq.answer("Balance finalization failed", show_alert=True)
            return
        channel = doc.get("leader_channel_id")
        if channel:
            try:
                await client.send_message(int(channel), _request_text({**doc, "status": "approved"}, "✅ Leader Card withdrawal approved"))
            except Exception as exc:
                _log.error("Leader channel notify failed for %s: %s", wid, exc)
                await cq.message.reply_text(f"⚠️ Approved, but leader channel notification failed for `{wid}`. Check bot channel permissions.")
    else:
        await release_reserved_balance(int(doc["user_id"]), float(doc["amount"]))
        try:
            await client.send_message(int(doc["user_id"]), f"❌ Your Leader Card withdrawal `{wid}` was rejected. Amount {_money(doc['amount'])} has been returned to your withdrawable balance.")
        except Exception:
            pass
    updated = await requests.find_one({"withdrawal_id": wid})
    try:
        await cq.message.edit_text(_request_text(updated, "⚡ Leader Card withdrawal reviewed ⚡"))
    except Exception:
        pass
    try:
        await client.send_message(int(doc["user_id"]), f"{'✅ Approved' if approve else '❌ Rejected'}: Leader Card withdrawal `{wid}` for {_money(doc['amount'])}.")
    except Exception:
        pass
    await cq.answer("Approved" if approve else "Rejected")


@bot.on_callback_query(filters.regex(r"^ldrwd_approve_LDR-[A-F0-9]+$"))
async def leader_approve_cb(client, cq: CallbackQuery):
    await _review_request(client, cq, cq.data[len("ldrwd_approve_"):], True)


@bot.on_callback_query(filters.regex(r"^ldrwd_reject_LDR-[A-F0-9]+$"))
async def leader_reject_cb(client, cq: CallbackQuery):
    await _review_request(client, cq, cq.data[len("ldrwd_reject_"):], False)


@bot.on_message(filters.command("addleader") & filters.private)
async def addleader_cmd(client, message: Message):
    if not await _is_admin(message.from_user.id): return
    args = message.command[1:]
    if len(args) != 2 or not args[1].isdigit():
        await message.reply_text("Usage: `/addleader CARD_NAME LEADER_TELEGRAM_ID`\nExample: `/addleader FARABI 123456789`")
        return
    card, leader_id = args[0].strip().upper(), int(args[1])
    if not re_card(card):
        await message.reply_text("Card name may contain only letters, numbers, `_` and `-` (max 32).")
        return
    await leaders.update_one({"card_name": card}, {"$set": {"card_name": card, "leader_user_id": leader_id, "active": True, "updated_at": _now()}, "$setOnInsert": {"created_at": _now(), "channel_id": None}}, upsert=True)
    await message.reply_text(f"✅ Leader Card `{card}` added for leader `{leader_id}`.")


def re_card(value):
    import re
    return bool(re.fullmatch(r"[A-Za-z0-9_-]{1,32}", value))


@bot.on_message(filters.command("rmleader") & filters.private)
async def rmleader_cmd(client, message: Message):
    if not await _is_admin(message.from_user.id): return
    args = message.command[1:]
    if len(args) != 1:
        await message.reply_text("Usage: `/rmleader CARD_NAME`")
        return
    result = await leaders.update_one({"card_name": args[0].upper(), "active": True}, {"$set": {"active": False, "updated_at": _now()}})
    await message.reply_text("✅ Leader disabled." if result.modified_count else "Leader not found or already disabled.")


@bot.on_message(filters.command("leaderlist") & filters.private)
async def leaderlist_cmd(client, message: Message):
    if not await _is_admin(message.from_user.id): return
    docs = await leaders.find({}).sort("card_name", 1).to_list(length=500)
    if not docs:
        await message.reply_text("No leaders added."); return
    lines = [f"`{d['card_name']}` | ID: `{d['leader_user_id']}` | {'🟢 Active' if d.get('active') else '🔴 Disabled'} | Channel: `{d.get('channel_id') or 'Not set'}`" for d in docs]
    await message.reply_text("**LEADER CARDS**\n\n" + "\n".join(lines))


@bot.on_message(filters.command("leader") & filters.private)
async def leader_cmd(client, message: Message):
    doc = await leaders.find_one({"leader_user_id": message.from_user.id, "active": True})
    if not doc:
        await message.reply_text("You are not registered as an active leader."); return
    await message.reply_text(f"💳 **LEADER PANEL**\n\nCard: `{doc['card_name']}`\nLog channel: `{doc.get('channel_id') or 'Not configured'}`\n\nUse `/addchannel -1001234567890` to set your private log channel.\nUse `/testchannel` to send a sample withdrawal message.")


@bot.on_message(filters.command("addchannel") & filters.private)
async def addchannel_cmd(client, message: Message):
    doc = await leaders.find_one({"leader_user_id": message.from_user.id, "active": True})
    if not doc:
        await message.reply_text("You are not registered as an active leader."); return
    args = message.command[1:]
    if len(args) != 1:
        await message.reply_text("Usage: `/addchannel -1001234567890`"); return
    try: channel_id = int(args[0])
    except ValueError:
        await message.reply_text("Invalid channel ID."); return
    try:
        chat = await client.get_chat(channel_id)
        member = await client.get_chat_member(channel_id, client.me.id)
        if getattr(member.status, "value", str(member.status)) not in ("administrator", "owner"):
            raise RuntimeError("Bot is not an admin in this channel")
        await client.send_message(channel_id, f"✅ Leader log channel connected for `{doc['card_name']}`.")
    except Exception as exc:
        await message.reply_text(f"Could not connect channel. Add bot as channel admin with post permission.\n`{type(exc).__name__}: {exc}`")
        return
    await leaders.update_one({"_id": doc["_id"]}, {"$set": {"channel_id": channel_id, "channel_title": getattr(chat, 'title', ''), "updated_at": _now()}})
    await message.reply_text(f"✅ Channel connected: `{chat.title or channel_id}`")



@bot.on_message(filters.command("testchannel") & filters.private)
async def testchannel_cmd(client, message: Message):
    """Send a clearly labelled sample withdrawal log to the leader's channel."""
    doc = await leaders.find_one(
        {"leader_user_id": message.from_user.id, "active": True}
    )
    if not doc:
        await message.reply_text("You are not registered as an active leader.")
        return
    channel_id = doc.get("channel_id")
    if not channel_id:
        await message.reply_text(
            "No log channel is connected. First use `/addchannel CHANNEL_ID`."
        )
        return

    sample = {
        "withdrawal_id": "LDR-TEST000001",
        "user_id": message.from_user.id,
        "first_name": "Sample User",
        "username": "sample_user",
        "card_name": doc["card_name"],
        "amount": 1.25,
        "total_sold": 5,
        "country_counts": {"20": 2, "44": 2, "92": 1},
        "created_at": _now(),
        "status": "TEST ONLY",
    }
    try:
        await client.send_message(
            int(channel_id),
            _request_text(sample, "🧪 TEST WITHDRAWAL LOG — NOT A REAL PAYMENT"),
        )
        await message.reply_text(
            "✅ Test message sent to your leader log channel. "
            "This was only a sample; no withdrawal or payment was created."
        )
    except Exception as exc:
        _log.exception("Leader test channel send failed: %s", exc)
        await message.reply_text(
            "Could not send the test message. Check that the bot is an admin "
            "with permission to post in the channel."
        )


@bot.on_message(filters.command("todayleaderwithdrawl") & filters.private)
async def todayleaderwithdrawl_cmd(client, message: Message):
    if not await _is_admin(message.from_user.id): return
    start_local = datetime.now(IST).replace(hour=0, minute=0, second=0, microsecond=0)
    start_utc = start_local.astimezone(timezone.utc)
    docs = await requests.find({"created_at": {"$gte": start_utc}}).sort("created_at", -1).to_list(length=1000)
    if not docs:
        await message.reply_text("No Leader Card withdrawals today."); return
    lines = ["**TODAY LEADER WITHDRAWALS**"]
    total = approved = paid = 0.0
    for d in docs:
        amt = float(d.get("amount") or 0); total += amt
        if d.get("status") in ("approved", "paid"): approved += amt
        paid += float(d.get("paid_amount") or 0)
        lines.append(f"`{d['withdrawal_id']}` | `{d['card_name']}` | {_money(amt)} | `{d['status']}` | Paid: {_money(d.get('paid_amount'))}")
    lines.append(f"\nRequests: `{len(docs)}` | Approved: `{_money(approved)}` | Paid: `{_money(paid)}` | Requested: `{_money(total)}`")
    await message.reply_text("\n".join(lines))


@bot.on_message(filters.command("leaderpaid") & filters.private)
async def leaderpaid_cmd(client, message: Message):
    if not await _is_admin(message.from_user.id): return
    args = message.command[1:]
    if len(args) != 2:
        await message.reply_text("Usage: `/leaderpaid LDR-XXXXXXXXXX AMOUNT`\nExample: `/leaderpaid LDR-ABC1234567 3.00`"); return
    try: paid = round(float(args[1]), 4)
    except ValueError:
        await message.reply_text("Invalid payment amount."); return
    if paid <= 0:
        await message.reply_text("Payment amount must be positive."); return
    doc = await requests.find_one({"withdrawal_id": args[0].upper(), "status": {"$in": ["approved", "paid"]}})
    if not doc:
        await message.reply_text("Approved withdrawal not found."); return
    new_paid = round(float(doc.get("paid_amount") or 0) + paid, 4)
    if new_paid > float(doc["amount"]) + 0.0001:
        await message.reply_text(f"Payment exceeds withdrawal amount. Remaining: {_money(float(doc['amount']) - float(doc.get('paid_amount') or 0))}"); return
    status = "paid" if new_paid + 0.0001 >= float(doc["amount"]) else "approved"
    await requests.update_one({"withdrawal_id": doc["withdrawal_id"], "paid_amount": doc.get("paid_amount", 0)}, {"$set": {"paid_amount": new_paid, "status": status, "last_paid_by": message.from_user.id, "last_paid_at": _now()}, "$push": {"payment_history": {"amount": paid, "admin_id": message.from_user.id, "at": _now()}}})
    await message.reply_text(f"✅ Manual payment recorded.\nWithdrawal: `{doc['withdrawal_id']}`\nPaid now: `{_money(paid)}`\nTotal paid: `{_money(new_paid)}`\nRemaining: `{_money(float(doc['amount']) - new_paid)}`\nStatus: `{status.upper()}`")
