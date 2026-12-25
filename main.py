import os
import logging
import unicodedata
from decimal import Decimal
from html import escape
from pathlib import Path

from telegram import (
    Update, InlineKeyboardButton, InlineKeyboardMarkup, BotCommand, BotCommandScopeChat,
)
from telegram.error import BadRequest
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler, MessageHandler,
    ContextTypes, filters,
)

from database import (
    init_db, list_products, list_all_products, get_product, create_order,
    set_stock, set_price, add_product, set_photo, update_product_field,
    delete_product, upsert_user, unread_support_messages, save_support_message,
    mark_support_replied, pending_orders, search_products, confirm_order,
    reject_order, cancel_order, sales_orders, recent_orders, get_order, user_stats,
)
from products import PRODUCTS

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("drinkshop")
BOT_TOKEN = os.environ["BOT_TOKEN"]

CATEGORIES = {
    "sparkling": "🥂 SPUMANT",
    "wine": "🍷 VIN",
    "spirits": "🥃 TĂRII",
    "drinks": "🥤 BĂUTURI",
}
SUBCATS = {
    "sparkling": {"Brut": "Brut", "Demisec": "Demisec", "Dulce": "Dulce"},
    "wine": {"Alb": "Alb", "Roșu": "Roșu", "Rosé": "Rosé"},
}


def configured_admin_ids() -> set[int]:
    """Citește ID-urile administratorilor din Railway, acceptând unul sau mai multe ID-uri."""
    raw_values = [os.environ.get("ADMIN_ID", ""), os.environ.get("ADMIN_IDS", "")]
    result = set()
    for raw in raw_values:
        for part in raw.replace(";", ",").split(","):
            part = part.strip()
            if not part:
                continue
            try:
                value = int(part)
                if value > 0:
                    result.add(value)
            except ValueError:
                log.warning("Valoare ignorată în ADMIN_ID/ADMIN_IDS: %r", part)
    return result


def is_admin(update: Update) -> bool:
    """Verifică ID-ul numeric Telegram."""
    user = update.effective_user
    return bool(user and user.id in configured_admin_ids())


async def notify_admins(context: ContextTypes.DEFAULT_TYPE, text: str, reply_markup=None):
    """Trimite notificarea către toți administratorii configurați, fără să blocheze fluxul."""
    for admin_id in sorted(configured_admin_ids()):
        try:
            await context.bot.send_message(admin_id, text, reply_markup=reply_markup)
        except Exception:
            log.exception("Nu am putut trimite notificarea către admin_id=%s", admin_id)


def normalize_category(value: str):
    """Acceptă codurile interne și denumirile uzuale în română."""
    raw = (value or "").strip().lower()
    normalized = "".join(
        ch for ch in unicodedata.normalize("NFD", raw)
        if unicodedata.category(ch) != "Mn"
    )
    aliases = {
        "sparkling": "sparkling", "spumant": "sparkling", "🥂 spumant": "sparkling",
        "wine": "wine", "vin": "wine", "🍷 vin": "wine",
        "spirits": "spirits", "tarii": "spirits", "🥃 tarii": "spirits",
        "drinks": "drinks", "bauturi": "drinks", "🥤 bauturi": "drinks",
    }
    return aliases.get(normalized)


def normalize_subcategory(category: str, value: str):
    """Aduce subcategoria la forma exactă din meniu (ex.: «rosu» -> «Roșu»)."""
    def plain(text):
        return "".join(ch for ch in unicodedata.normalize("NFD", text.strip().lower())
                       if unicodedata.category(ch) != "Mn")
    if not value or value.strip() == "-":
        return None
    for sub in SUBCATS.get(category, {}):
        if plain(sub) == plain(value):
            return sub
    if category in SUBCATS:
        raise ValueError
    return value.strip()


def stock_label(qty: int) -> str:
    if qty <= 0:
        return "Epuizat"
    if qty <= 5:
        return "Stoc puțin"
    if qty <= 18:
        return "Stoc mediu"
    return "Stoc bun"


def clear_user_flows(context: ContextTypes.DEFAULT_TYPE, keep_cart: bool = True):
    for key in (
        "awaiting_order_details",
        "awaiting_support_message",
        "pending_order_details",
        "delete_product_id",
        "add_product_step",
        "new_product",
        "edit_product_step",
        "edit_product_id",
        "edit_product_field",
        "photo_product_id",
        "awaiting_qty",
    ):
        context.user_data.pop(key, None)
    if not keep_cart:
        context.user_data["cart"] = {}


def main_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🥂 SPUMANT", callback_data="cat:sparkling")],
        [InlineKeyboardButton("🍷 VIN", callback_data="cat:wine")],
        [InlineKeyboardButton("🥃 TĂRII", callback_data="cat:spirits")],
        [InlineKeyboardButton("🥤 BĂUTURI", callback_data="cat:drinks")],
        [
            InlineKeyboardButton("🛒 Coșul meu", callback_data="cart"),
            InlineKeyboardButton("📦 Plasează comanda", callback_data="checkout"),
        ],
        [InlineKeyboardButton("💬 Contactează administratorul", callback_data="contact")],
    ])


def back_button(target: str) -> InlineKeyboardButton:
    return InlineKeyboardButton("⬅️ Înapoi", callback_data=target)


def list_target(cat: str, sub: str) -> str:
    """Lista din care face parte un produs."""
    if sub in SUBCATS.get(cat, {}):
        return f"sub:{cat}:{sub}"
    return f"cat:{cat}"


def order_keyboard(order_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Decontează", callback_data=f"adm_ok:{order_id}"),
        InlineKeyboardButton("❌ Anulează", callback_data=f"adm_no:{order_id}"),
    ]])


async def send_or_edit_text(query, text: str, reply_markup=None, parse_mode=None):
    """Editează mesajul curent dacă e text; dacă e poză, trimite un mesaj nou și șterge-o."""
    if query.message and query.message.photo:
        await query.message.reply_text(text, reply_markup=reply_markup, parse_mode=parse_mode)
        try:
            await query.delete_message()
        except Exception:
            pass
    else:
        try:
            await query.edit_message_text(text, reply_markup=reply_markup, parse_mode=parse_mode)
        except BadRequest as e:
            if "not modified" not in str(e).lower():
                raise


WELCOME_IMAGE = Path(__file__).with_name("welcome.png")


async def send_home(message, context, text: str):
    """Trimite pagina de start cu imagine; dacă imaginea lipsește, doar text."""
    photo = context.bot_data.get("welcome_file_id")
    try:
        sent = await message.reply_photo(
            photo=photo or WELCOME_IMAGE.read_bytes(), caption=text, reply_markup=main_menu())
        context.bot_data["welcome_file_id"] = sent.photo[-1].file_id
    except Exception:
        log.warning("Nu am putut trimite imaginea de start.", exc_info=True)
        await message.reply_text(text, reply_markup=main_menu())


async def id_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    if not user:
        await update.effective_message.reply_text("Nu am putut identifica utilizatorul Telegram.")
        return
    match = user.id in configured_admin_ids()
    status = "✅ Acest cont este recunoscut ca administrator." if match else "⚠️ Acest cont NU este încă recunoscut ca administrator."
    await update.effective_message.reply_text(
        f"ID-ul tău Telegram este: {user.id}\n\n{status}\n"
        "Dacă nu ești recunoscut, setează exact acest număr în Railway → Variables → ADMIN_ID, apoi fă redeploy."
    )


async def deny_non_admin(update: Update):
    user = update.effective_user
    uid = user.id if user else "necunoscut"
    log.warning("Comandă admin respinsă: telegram_user_id=%s", uid)
    if update.effective_message:
        await update.effective_message.reply_text(
            f"⛔ Comandă disponibilă doar administratorului.\n"
            f"ID-ul contului tău Telegram: {uid}\n"
            "Trimite /id pentru verificare și compară numărul cu ADMIN_ID din Railway."
        )


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    clear_user_flows(context, keep_cart=True)
    context.user_data.setdefault("cart", {})
    user = update.effective_user
    if user:
        await upsert_user(user.id, user.username or "")
    await send_home(
        update.message, context,
        "Bun venit la DRINKSHOP! 🍷🥂\n\n"
        "Ne bucurăm că ești aici! Alege categoria dorită și descoperă produsele disponibile.\n\n"
        "Ai o întrebare sau ai nevoie de ajutor? Ne poți scrie oricând prin butonul «Contactează administratorul».\n\n"
        "Alege o categorie:",
    )


async def buttons(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    data = q.data

    if data.startswith(("adm_ok:", "adm_no:")):
        if not is_admin(update):
            await q.answer("Doar administratorul.", show_alert=True)
            return
        await q.answer()
        action, oid = data.split(":", 1)
        do = settle_order if action == "adm_ok" else void_order
        await q.message.reply_text(await do(context, int(oid)))
        return

    # Orice apăsare de buton închide așteptarea unui text de la client.
    for key in ("awaiting_order_details", "awaiting_support_message", "awaiting_qty"):
        context.user_data.pop(key, None)

    # «add:» răspunde singur (un buton poate primi un singur răspuns).
    if not data.startswith("add:"):
        await q.answer()

    # Reținem ultimul ecran, pentru «Înapoi» din coș.
    if data == "home" or data.startswith(("cat:", "sub:", "prod:")):
        context.user_data["last_view"] = data

    if data.startswith("cat:"):
        cat = data.split(":", 1)[1]
        if cat in SUBCATS:
            kb = [
                [InlineKeyboardButton(label, callback_data=f"sub:{cat}:{sub}")]
                for sub, label in SUBCATS[cat].items()
            ]
            kb.append([back_button("home")])
            await send_or_edit_text(q, CATEGORIES[cat], reply_markup=InlineKeyboardMarkup(kb))
        else:
            await show_products(q, cat, None)
        return

    if data.startswith("sub:"):
        _, cat, sub = data.split(":", 2)
        await show_products(q, cat, sub)
        return

    if data.startswith("prod:"):
        pid = int(data.split(":", 1)[1])
        p = await get_product(pid)
        if not p:
            await send_or_edit_text(q, "Produs indisponibil.", reply_markup=main_menu())
            return
        _, name, desc, price, qty, photo, award, cat, sub = p
        award_line = f"{award}\n\n" if award else ""
        caption = (f"<b>{escape(name)}</b>\n\n{escape(award_line)}{escape(desc)}"
                   f"\n\n<b>{price} Lei</b>\n{stock_label(qty)}")
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("➕ Adaugă în coș", callback_data=f"add:{pid}"),
             InlineKeyboardButton("✏️ Scrie cantitatea", callback_data=f"qty:{pid}")],
            [back_button(list_target(cat, sub)),
             InlineKeyboardButton("🛒 Coșul meu", callback_data="cart")],
        ])
        if photo:
            try:
                await q.message.reply_photo(photo=photo, caption=caption, parse_mode="HTML", reply_markup=kb)
                await q.delete_message()
                return
            except Exception:
                log.warning("Nu am putut trimite fotografia pentru produsul #%s, folosesc text.", pid)
        await send_or_edit_text(q, caption, parse_mode="HTML", reply_markup=kb)
        return

    if data.startswith("add:"):
        pid = int(data.split(":", 1)[1])
        p = await get_product(pid)
        if p and p[4] > 0:
            cart = context.user_data.setdefault("cart", {})
            current = cart.get(pid, 0)
            if current < p[4]:
                cart[pid] = current + 1
                await q.answer("Adăugat în coș!", show_alert=True)
            else:
                await q.answer("Ai adăugat deja toată cantitatea disponibilă.", show_alert=True)
        else:
            await q.answer("Produs momentan indisponibil.", show_alert=True)
        return

    if data.startswith("qty:"):
        pid = int(data.split(":", 1)[1])
        p = await get_product(pid)
        if not p or p[4] <= 0:
            await q.message.reply_text("Produs momentan indisponibil.")
            return
        context.user_data["awaiting_qty"] = pid
        await q.message.reply_text(
            f"✏️ Câte bucăți de «{p[1]}» dorești?\nScrie un număr (0 = scoate din coș).",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Renunță", callback_data="qty_cancel")]]),
        )
        return

    if data == "qty_cancel":
        await q.edit_message_text("Cantitatea a rămas neschimbată.")
        return

    if data.startswith("cart_inc:"):
        pid = int(data.split(":", 1)[1])
        p = await get_product(pid)
        cart = context.user_data.setdefault("cart", {})
        if p and cart.get(pid, 0) < p[4]:
            cart[pid] = cart.get(pid, 0) + 1
        await show_cart(q, context)
        return

    if data.startswith("cart_dec:"):
        pid = int(data.split(":", 1)[1])
        cart = context.user_data.setdefault("cart", {})
        if cart.get(pid, 0) > 1:
            cart[pid] -= 1
        else:
            cart.pop(pid, None)
        await show_cart(q, context)
        return

    if data == "cart_clear":
        context.user_data["cart"] = {}
        await show_cart(q, context)
        return

    if data == "home":
        await send_home(q.message, context, "Alege o categorie:")
        try:
            await q.delete_message()
        except Exception:
            pass
        return

    if data == "cart":
        await show_cart(q, context)
        return

    if data == "checkout":
        cart = context.user_data.get("cart", {})
        if not cart:
            await send_or_edit_text(q, "Coșul este gol.", reply_markup=main_menu())
            return
        context.user_data["awaiting_order_details"] = True
        await send_or_edit_text(
            q,
            "Trimite într-un singur mesaj:\n"
            "• Nume și prenume\n"
            "• Telefon\n"
            "• Adresa / localitatea de livrare\n\n"
            "Îți vom arăta sumarul pentru confirmare înainte de procesare.",
            reply_markup=InlineKeyboardMarkup([[back_button("cart")]]),
        )
        return

    if data == "confirm_order":
        details = context.user_data.get("pending_order_details")
        cart = context.user_data.get("cart", {})
        user = update.effective_user
        if not details or not cart:
            await send_or_edit_text(q, "Nu există o comandă pregătită pentru confirmare.", reply_markup=main_menu())
            return

        lines, items, total = [], [], Decimal("0")
        for pid, qty in list(cart.items()):
            p = await get_product(pid)
            if not p or p[4] <= 0:
                continue
            actual_qty = min(qty, p[4])
            lines.append(f"{p[1]} x {actual_qty}")
            items.append({"id": pid, "name": p[1], "qty": actual_qty})
            total += p[3] * actual_qty

        if not lines:
            context.user_data.pop("pending_order_details", None)
            await send_or_edit_text(q, "Produsele din coș nu mai sunt disponibile.", reply_markup=main_menu())
            return

        try:
            order_id = await create_order(user.id, user.username or "", details, lines, total, items)
            await notify_admins(
                context,
                f"🆕 COMANDĂ #{order_id}\n\n" + "\n".join(lines) +
                f"\n\nTotal: {total} Lei\n\nDate client:\n{details}\n\nID client: {user.id}"
                f"\n\n/decont {order_id} sau /anuleaza {order_id}",
                reply_markup=order_keyboard(order_id),
            )
        except Exception:
            log.exception("Eroare la salvarea/transmiterea comenzii")
            await send_or_edit_text(
                q,
                "A apărut o eroare la salvarea comenzii. Coșul a fost păstrat; încearcă din nou.",
                reply_markup=main_menu(),
            )
            return

        context.user_data["cart"] = {}
        context.user_data.pop("pending_order_details", None)
        await send_or_edit_text(
            q,
            f"✅ Mulțumim! Comanda #{order_id} a fost înregistrată. Administratorul te va contacta pentru confirmare.",
            reply_markup=main_menu(),
        )
        return

    if data == "cancel_order":
        context.user_data.pop("pending_order_details", None)
        await send_or_edit_text(q, "Comanda a fost anulată. Coșul a rămas intact.", reply_markup=main_menu())
        return

    if data == "contact":
        context.user_data["awaiting_support_message"] = True
        await q.message.reply_text(
            "Scrie mesajul tău într-un singur mesaj. Îl vom transmite administratorului.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❌ Renunță", callback_data="contact_cancel")]]),
        )
        return

    if data == "contact_cancel":
        await q.edit_message_text("Am renunțat la mesaj.")


async def show_products(q, cat, sub):
    products = await list_products(cat, sub)
    back = f"cat:{cat}" if sub else "home"
    if not products:
        await send_or_edit_text(q, "Nu sunt produse disponibile în această secțiune.",
                                reply_markup=InlineKeyboardMarkup([[back_button(back)]]))
        return
    kb = []
    for p in products:
        pid, name, desc, price, qty, photo, award, c, s = p
        kb.append([InlineKeyboardButton(f"{name} — {price} Lei · {stock_label(qty)}", callback_data=f"prod:{pid}")])
    kb.append([
        back_button(back),
        InlineKeyboardButton("🛒 Coș", callback_data="cart"),
    ])
    await send_or_edit_text(q, "Alege produsul:", reply_markup=InlineKeyboardMarkup(kb))


async def show_cart(q, context):
    cart = context.user_data.get("cart", {})
    back = context.user_data.get("last_view", "home")
    empty_kb = InlineKeyboardMarkup([[back_button(back)]])
    if not cart:
        await send_or_edit_text(q, "Coșul este gol.", reply_markup=empty_kb)
        return

    lines, kb, total = [], [], Decimal("0")
    for pid, qty in list(cart.items()):
        p = await get_product(pid)
        if not p:
            cart.pop(pid, None)
            continue
        subtotal = p[3] * qty
        total += subtotal
        lines.append(f"• {escape(p[1])} × {qty} = {subtotal} Lei")
        kb.append([InlineKeyboardButton(p[1], callback_data=f"qty:{pid}")])
        kb.append([
            InlineKeyboardButton("➖", callback_data=f"cart_dec:{pid}"),
            InlineKeyboardButton(f"✏️ {qty} buc.", callback_data=f"qty:{pid}"),
            InlineKeyboardButton("➕", callback_data=f"cart_inc:{pid}"),
        ])

    if not lines:
        await send_or_edit_text(q, "Coșul este gol.", reply_markup=empty_kb)
        return

    kb.append([
        InlineKeyboardButton("📦 Plasează comanda", callback_data="checkout"),
        InlineKeyboardButton("🗑 Golește", callback_data="cart_clear"),
    ])
    kb.append([back_button(back)])

    await send_or_edit_text(
        q,
        "🛒 COȘUL TĂU\n\n" + "\n".join(lines) + f"\n\n<b>Total: {total} Lei</b>",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(kb),
    )


async def text_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    user = update.effective_user

    if is_admin(update) and context.user_data.get("delete_product_id"):
        pid = context.user_data["delete_product_id"]
        answer = (msg.text or "").strip()
        if answer.lower() in ("anuleaza", "anulează", "nu"):
            context.user_data.pop("delete_product_id", None)
            await msg.reply_text("Ștergerea a fost anulată.")
            return
        if answer in (f"ȘTERGE {pid}", f"STERGE {pid}"):
            result = await delete_product(pid)
            context.user_data.pop("delete_product_id", None)
            await msg.reply_text(f"✅ Produsul #{pid} a fost șters." if result else "Produsul nu mai există.")
            return
        await msg.reply_text(f"Pentru confirmare scrie exact: ȘTERGE {pid} sau ANULEAZĂ.")
        return

    if is_admin(update) and context.user_data.get("add_product_step"):
        step = context.user_data["add_product_step"]
        value = (msg.text or "").strip()
        draft = context.user_data.setdefault("new_product", {})
        try:
            if step == "name":
                if not value:
                    raise ValueError
                draft["name"] = value
                context.user_data["add_product_step"] = "description"
                await msg.reply_text("2/7: Trimite descrierea produsului.")
            elif step == "description":
                if not value:
                    raise ValueError
                draft["description"] = value
                context.user_data["add_product_step"] = "price"
                await msg.reply_text("3/7: Trimite prețul în lei (ex.: 75 sau 75.50).")
            elif step == "price":
                price = Decimal(value.replace(",", "."))
                if price <= 0:
                    raise ValueError
                draft["price"] = price
                context.user_data["add_product_step"] = "quantity"
                await msg.reply_text("4/7: Trimite cantitatea în stoc (număr întreg, inclusiv 0).")
            elif step == "quantity":
                qty = int(value)
                if qty < 0:
                    raise ValueError
                draft["quantity"] = qty
                context.user_data["add_product_step"] = "category"
                await msg.reply_text("5/7: Categoria: Spumant, Vin, Tării sau Băuturi (sau sparkling/wine/spirits/drinks).")
            elif step == "category":
                category = normalize_category(value)
                if not category:
                    await msg.reply_text("Categorie invalidă. Scrie: Spumant, Vin, Tării sau Băuturi.")
                    return
                draft["category"] = category
                context.user_data["add_product_step"] = "subcategory"
                await msg.reply_text("6/7: Trimite subcategoria (ex.: Brut, Demisec, Dulce, Alb, Roșu, Rosé) sau -.")
            elif step == "subcategory":
                try:
                    draft["subcategory"] = normalize_subcategory(draft["category"], value)
                except ValueError:
                    options = ", ".join(SUBCATS[draft["category"]])
                    await msg.reply_text(f"Subcategorie invalidă. Scrie: {options} sau -.")
                    return
                context.user_data["add_product_step"] = "award"
                await msg.reply_text("7/7: Trimite premiul/distincția sau -.")
            elif step == "award":
                draft["award"] = None if value == "-" else value
                product = await add_product(
                    draft["name"], draft["description"], draft["price"], draft["quantity"],
                    draft["category"], draft.get("subcategory"), None, draft.get("award"),
                )
                context.user_data.pop("add_product_step", None)
                context.user_data.pop("new_product", None)
                await msg.reply_text(
                    f"✅ Produs adăugat! ID: {product[0]} — {product[1]}\nPoți adăuga fotografia cu /foto {product[0]}."
                )
            else:
                context.user_data.pop("add_product_step", None)
                context.user_data.pop("new_product", None)
                await msg.reply_text("Dialog resetat. Pornește din nou cu /add.")
        except (ValueError, ArithmeticError):
            await msg.reply_text("Valoare invalidă. Încearcă din nou.")
        except Exception:
            log.exception("Nu am putut adăuga produsul")
            await msg.reply_text("Eroare la salvarea produsului. Verifică logurile Railway.")
        return

    if is_admin(update) and context.user_data.get("edit_product_step"):
        step = context.user_data["edit_product_step"]
        value = (msg.text or "").strip()
        pid = context.user_data.get("edit_product_id")
        fields = {
            "1": "name", "2": "description", "3": "price", "4": "quantity",
            "5": "category", "6": "subcategory", "7": "award",
            "denumire": "name", "nume": "name", "descriere": "description",
            "pret": "price", "preț": "price", "cantitate": "quantity", "stoc": "quantity",
            "categorie": "category", "subcategorie": "subcategory", "premiu": "award",
        }
        if step == "field":
            field = fields.get(value.lower())
            if not field:
                await msg.reply_text("Alegere invalidă. Trimite un număr de la 1 la 7.")
                return
            context.user_data["edit_product_field"] = field
            context.user_data["edit_product_step"] = "value"
            prompts = {
                "name": "Trimite denumirea nouă:",
                "description": "Trimite descrierea nouă:",
                "price": "Trimite prețul nou (număr pozitiv):",
                "quantity": "Trimite stocul nou (număr întreg >= 0):",
                "category": "Trimite categoria: Spumant, Vin, Tării sau Băuturi:",
                "subcategory": "Trimite subcategoria nouă sau -:",
                "award": "Trimite premiul nou sau -:",
            }
            await msg.reply_text(prompts[field])
            return
        if step == "value":
            field = context.user_data.get("edit_product_field")
            try:
                if field == "price":
                    val = Decimal(value.replace(",", "."))
                    if val <= 0:
                        raise ValueError
                elif field == "quantity":
                    val = int(value)
                    if val < 0:
                        raise ValueError
                elif field == "category":
                    val = normalize_category(value)
                    if not val:
                        raise ValueError
                elif field == "subcategory":
                    product = await get_product(pid)
                    if not product:
                        raise ValueError
                    val = normalize_subcategory(product[7], value)
                elif field == "award":
                    val = None if value == "-" else value
                else:
                    if not value:
                        raise ValueError
                    val = value
                result = await update_product_field(pid, field, val)
                context.user_data.pop("edit_product_step", None)
                context.user_data.pop("edit_product_id", None)
                context.user_data.pop("edit_product_field", None)
                if result:
                    await msg.reply_text(f"✅ Produsul #{pid} a fost actualizat.\n{result[0]}: {result[1]}")
                else:
                    await msg.reply_text("Produsul nu mai există. Verifică /stoc.")
            except (ValueError, ArithmeticError):
                await msg.reply_text("Valoare invalidă. Încearcă din nou.")
            except Exception:
                log.exception("Eroare la editarea produsului")
                await msg.reply_text("Nu am putut modifica produsul. Verifică logurile.")
            return

    if context.user_data.get("awaiting_qty"):
        pid = context.user_data["awaiting_qty"]
        value = (msg.text or "").strip()
        if not (value.isascii() and value.isdigit()):
            await msg.reply_text("Scrie doar un număr întreg, de exemplu 6.")
            return
        qty = int(value)
        p = await get_product(pid)
        cart = context.user_data.setdefault("cart", {})
        if not p or p[4] <= 0:
            context.user_data.pop("awaiting_qty", None)
            await msg.reply_text("Produs momentan indisponibil.")
            return
        if qty > p[4]:
            await msg.reply_text("Nu avem atâtea în stoc. Scrie un număr mai mic.")
            return
        context.user_data.pop("awaiting_qty", None)
        if qty == 0:
            cart.pop(pid, None)
            done = f"🗑 «{p[1]}» a fost scos din coș."
        else:
            cart[pid] = qty
            done = f"✅ În coș: {p[1]} × {qty}"
        await msg.reply_text(done, reply_markup=InlineKeyboardMarkup([[
            back_button(list_target(p[7], p[8])),
            InlineKeyboardButton("🛒 Coșul meu", callback_data="cart"),
        ]]))
        return

    if context.user_data.get("awaiting_support_message"):
        text = (msg.text or "").strip()
        if not text:
            await msg.reply_text("Trimite, te rog, un mesaj text.")
            return
        mid = await save_support_message(user.id, user.username or "", text)
        context.user_data["awaiting_support_message"] = False
        await notify_admins(
            context,
            f"💬 MESAJ NOU #{mid}\nDe la: {user.full_name} (@{user.username or 'fără username'})\n"
            f"ID: {user.id}\n\n{text}\n\nRăspunde cu /raspunde {mid} mesajul tău",
        )
        await msg.reply_text("Mesajul tău a fost transmis administratorului. Îți va răspunde cât mai curând.")
        return

    if context.user_data.get("awaiting_order_details"):
        details = (msg.text or "").strip()
        cart = context.user_data.get("cart", {})
        lines, total = [], Decimal("0")
        for pid, qty in cart.items():
            p = await get_product(pid)
            if p and p[4] > 0:
                actual_qty = min(qty, p[4])
                subtotal = p[3] * actual_qty
                total += subtotal
                lines.append(f"• {p[1]} × {actual_qty} = {subtotal} Lei")
        if not lines:
            await msg.reply_text("Coșul este gol sau produsele nu mai sunt în stoc. Folosește /start.")
            context.user_data["awaiting_order_details"] = False
            return

        context.user_data["awaiting_order_details"] = False
        context.user_data["pending_order_details"] = details
        await msg.reply_text(
            "📋 Confirmă comanda:\n\n"
            + "\n".join(lines)
            + f"\n\nTotal: {total} Lei\n\nDate livrare:\n{details}",
            reply_markup=InlineKeyboardMarkup([
                [
                    InlineKeyboardButton("✅ Confirmă comanda", callback_data="confirm_order"),
                    InlineKeyboardButton("❌ Anulează", callback_data="cancel_order"),
                ]
            ]),
        )
        return

    await msg.reply_text("Folosește /start pentru meniul magazinului.")


async def photo_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update) or "photo_product_id" not in context.user_data:
        return
    pid = context.user_data.pop("photo_product_id")
    p = await get_product(pid)
    if not p:
        await update.message.reply_text("Nu există produs cu acest ID.")
        return
    file_id = update.message.photo[-1].file_id
    await set_photo(pid, file_id)
    await update.message.reply_text(f"Fotografia produsului «{p[1]}» (ID {pid}) a fost actualizată.")


async def admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await deny_non_admin(update)
        return
    await update.message.reply_text(
        "⚙️ ADMINISTRARE DRINKSHOP\n\n"
        "🧾 COMENZI\n"
        "/comenzi — comenzi noi\n"
        "/comanda ID — detaliile unei comenzi\n"
        "/decont ID — scade din stoc cantitățile comenzii\n"
        "/anuleaza ID — anulează comanda (dacă era decontată, revine în stoc)\n"
        "/vanzari — vânzări decontate (/vanzari azi, /vanzari 7)\n"
        "/istoric — ultimele 15 comenzi\n\n"
        "📦 PRODUSE\n"
        "/stoc — lista produselor\n"
        "/cauta TEXT — caută un produs\n"
        "/stock ID CANTITATE — setează stocul\n"
        "/price ID PREȚ — setează prețul\n"
        "/add — produs nou\n"
        "/edit ID — modifică un câmp\n"
        "/delete ID — șterge produsul\n"
        "/foto ID — schimbă fotografia\n\n"
        "👥 CLIENȚI\n"
        "/mesaje — mesaje necitite\n"
        "/raspunde ID MESAJ — răspunde clientului\n"
        "/statistici — număr de clienți\n"
        "/id — ID-ul contului Telegram"
    )


async def add_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await deny_non_admin(update)
        return
    clear_user_flows(context, keep_cart=True)
    context.user_data["new_product"] = {}
    context.user_data["add_product_step"] = "name"
    await update.message.reply_text("Adăugare produs nou.\n1/7: Trimite numele exact al produsului.")


async def edit_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await deny_non_admin(update)
        return
    if len(context.args) != 1:
        await update.message.reply_text("Format: /edit ID")
        return
    try:
        pid = int(context.args[0])
        product = await get_product(pid)
        if pid <= 0 or not product:
            await update.message.reply_text("Nu există produs cu acest ID. Verifică /stoc.")
            return
        clear_user_flows(context, keep_cart=True)
        context.user_data["edit_product_id"] = pid
        context.user_data["edit_product_step"] = "field"
        await update.message.reply_text(
            f"✏️ Editare produs #{pid}: {product[1]}\n\n"
            "1 — Denumire\n2 — Descriere\n3 — Preț\n4 — Cantitate\n5 — Categorie\n6 — Subcategorie\n7 — Premiu/distincție"
        )
    except ValueError:
        await update.message.reply_text("Format: /edit ID")


async def delete_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await deny_non_admin(update)
        return
    if len(context.args) != 1:
        await update.message.reply_text("Format: /delete ID")
        return
    try:
        pid = int(context.args[0])
        product = await get_product(pid)
        if pid <= 0 or not product:
            await update.message.reply_text("Nu există produs cu acest ID. Verifică /stoc.")
            return
        clear_user_flows(context, keep_cart=True)
        context.user_data["delete_product_id"] = pid
        await update.message.reply_text(
            f"⚠️ Confirmi ștergerea produsului #{pid} — {product[1]}?\n"
            f"Scrie exact: ȘTERGE {pid} sau ANULEAZĂ."
        )
    except ValueError:
        await update.message.reply_text("Format: /delete ID")


async def photo_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await deny_non_admin(update)
        return
    if len(context.args) != 1:
        await update.message.reply_text("Format: /foto ID")
        return
    try:
        pid = int(context.args[0])
        p = await get_product(pid)
        if not p:
            await update.message.reply_text("Nu există produs cu acest ID.")
            return
        context.user_data["photo_product_id"] = pid
        await update.message.reply_text(f"Trimite acum fotografia pentru «{p[1]}» (ID {pid}).")
    except ValueError:
        await update.message.reply_text("Format: /foto ID")


async def stock_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await deny_non_admin(update)
        return
    if not context.args:
        await stock_list_cmd(update, context)
        return
    if len(context.args) != 2:
        await update.message.reply_text("Format: /stock ID CANTITATE")
        return
    try:
        pid, qty = int(context.args[0]), int(context.args[1])
        if pid <= 0 or qty < 0:
            raise ValueError
        result = await set_stock(pid, qty)
        if not result:
            await update.message.reply_text(f"❌ Nu există produs cu ID {pid}.")
            return
        name, saved_qty = result
        await update.message.reply_text(f"✅ Stoc actualizat!\n\n📦 {name}\nStoc nou: {saved_qty} buc.")
    except (ValueError, TypeError):
        await update.message.reply_text("❌ Date invalide. Exemplu: /stock 1 25")


async def price_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await deny_non_admin(update)
        return
    if len(context.args) != 2:
        await update.message.reply_text("Format: /price ID PREȚ")
        return
    try:
        pid = int(context.args[0])
        price = Decimal(context.args[1].replace(",", "."))
        if pid <= 0 or price <= 0:
            raise ValueError
        result = await set_price(pid, price)
        if not result:
            await update.message.reply_text(f"❌ Nu există produs cu ID {pid}.")
            return
        name, saved_price = result
        await update.message.reply_text(f"✅ Preț actualizat!\n\n🍷 {name}\nPreț nou: {saved_price} Lei")
    except (ValueError, TypeError):
        await update.message.reply_text("❌ Date invalide. Exemplu: /price 1 71")


def missing_info(p) -> list[str]:
    _, name, desc, price, qty, photo, award, cat, sub = p
    missing = []
    if not photo:
        missing.append("poza")
    if not (desc or "").strip():
        missing.append("descrierea")
    if not price or price <= 0:
        missing.append("prețul")
    if cat in SUBCATS and sub not in SUBCATS[cat]:
        missing.append("subcategoria corectă")
    return missing


def product_block(p) -> str:
    pid, name, desc, price, qty, photo, award, cat, sub = p
    dot = "🔴" if qty <= 0 else "🟠" if qty <= 5 else "🟡" if qty <= 18 else "🟢"
    info = [f"💰 {price} Lei", f"📦 {qty} buc.", "📷 are poză" if photo else "🚫 fără poză"]
    if award:
        info.append("🏅 premiat")
    text = f"{dot} <b>#{pid}</b> {escape(name)}\n      " + " · ".join(info)
    missing = missing_info(p)
    if missing:
        text += "\n      ⚠️ Lipsește: " + ", ".join(missing)
    return text


async def reply_blocks(message, blocks):
    """Trimite blocuri de text în cât mai puține mesaje (limita Telegram: 4096)."""
    chunk = ""
    for block in blocks:
        if chunk and len(chunk) + len(block) + 2 > 3800:
            await message.reply_text(chunk, parse_mode="HTML")
            chunk = ""
        chunk += ("\n\n" if chunk else "") + block
    if chunk:
        await message.reply_text(chunk, parse_mode="HTML")


async def stock_list_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await deny_non_admin(update)
        return
    products = await list_all_products()
    if not products:
        await update.message.reply_text("Nu există produse în baza de date.")
        return
    blocks = ["📋 <b>STOCUL PRODUSELOR</b>\n🟢 19+ · 🟡 6–18 · 🟠 1–5 · 🔴 epuizat"]
    last_cat, last_group = None, None
    for p in products:
        cat, sub = p[7], p[8]
        header = ""
        if cat != last_cat:
            header += f"━━━━ <b>{CATEGORIES.get(cat, escape(cat))}</b> ━━━━\n"
        if (cat, sub) != last_group and sub:
            header += f"🔹 <i>{escape(sub)}</i>\n"
        last_cat, last_group = cat, (cat, sub)
        blocks.append(header + product_block(p))
    blocks.append(
        f"📊 <b>Total:</b> {len(products)} produse, {sum(p[4] for p in products)} buc.\n"
        f"🔴 Epuizate: {sum(p[4] <= 0 for p in products)}\n"
        f"🟠 Stoc puțin: {sum(0 < p[4] <= 5 for p in products)}\n"
        f"🚫 Fără poză: {sum(not p[5] for p in products)}\n"
        f"⚠️ Cu date lipsă: {sum(bool(missing_info(p)) for p in products)}"
    )
    await reply_blocks(update.message, blocks)


async def search_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await deny_non_admin(update)
        return
    text = " ".join(context.args).strip()
    if not text:
        await update.message.reply_text("Format: /cauta TEXT (ex.: /cauta muscat)")
        return
    products = await search_products(text)
    if not products:
        await update.message.reply_text("🔍 Nu am găsit niciun produs.")
        return
    await reply_blocks(update.message, [
        product_block(p) + f"\n      {CATEGORIES.get(p[7], escape(p[7]))} {escape(p[8] or '')}"
        for p in products
    ])


async def order_id_arg(update, context, usage):
    if len(context.args) == 1:
        raw = context.args[0].lstrip("#")
        if raw.isascii() and raw.isdigit() and 0 < int(raw) < 10**12:
            return int(raw)
    await update.message.reply_text(f"Format: {usage}")
    return None


async def tell_client(context, user_id, text):
    try:
        await context.bot.send_message(user_id, text)
    except Exception:
        log.warning("Nu am putut anunța clientul %s", user_id)


async def settle_order(context, oid: int) -> str:
    result, order, problems = await confirm_order(oid)
    if result == "missing":
        return f"❌ Comanda #{oid} nu există."
    if result == "already":
        return f"ℹ️ Comanda #{oid} are deja statutul «{order['status']}»."
    if result == "nostock":
        return f"⚠️ Comanda #{oid} NU a fost decontată, stoc insuficient:\n" + "\n".join(problems)
    await tell_client(context, order["user_id"], f"✅ Comanda #{oid} a fost confirmată. Mulțumim!")
    return f"✅ Comanda #{oid} decontată, cantitățile au fost scoase din stoc.\nTotal: {order['total']} Lei"


async def void_order(context, oid: int) -> str:
    order = await get_order(oid)
    if not order:
        return f"❌ Comanda #{oid} nu există."
    if order["status"] == "nou":
        user_id = await reject_order(oid)
        if user_id is None:
            return "Statutul s-a schimbat între timp. Încearcă din nou."
        note = "Stocul nu fusese scăzut."
    elif order["status"] == "confirmat":
        result, row = await cancel_order(oid)
        if result != "ok":
            return f"⚠️ Comanda #{oid} nu poate fi anulată."
        user_id = row["user_id"]
        note = "Produsele au revenit în stoc."
    else:
        return f"ℹ️ Comanda #{oid} are deja statutul «{order['status']}»."
    await tell_client(context, user_id, f"❌ Comanda #{oid} a fost anulată.")
    return f"❌ Comanda #{oid} anulată. {note}"


async def settle_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await deny_non_admin(update)
        return
    oid = await order_id_arg(update, context, "/decont ID")
    if oid:
        await update.message.reply_text(await settle_order(context, oid))


async def cancel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await deny_non_admin(update)
        return
    if not context.args:
        clear_user_flows(context, keep_cart=True)
        await update.message.reply_text(
            "Dialogul curent a fost închis.\nPentru o comandă scrie: /anuleaza ID")
        return
    oid = await order_id_arg(update, context, "/anuleaza ID")
    if oid:
        await update.message.reply_text(await void_order(context, oid))


STATUS = {"nou": "🆕 nouă", "confirmat": "✅ decontată", "respins": "🚫 respinsă", "anulat": "❌ anulată"}


async def order_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await deny_non_admin(update)
        return
    oid = await order_id_arg(update, context, "/comanda ID")
    if not oid:
        return
    o = await get_order(oid)
    if not o:
        await update.message.reply_text(f"❌ Comanda #{oid} nu există.")
        return
    await update.message.reply_text(
        f"🧾 COMANDA #{oid} — {STATUS.get(o['status'], o['status'])}\n\n{o['items']}\n\n"
        f"💰 Total: {o['total']} Lei\n👤 @{o['username'] or 'fără username'} (ID {o['user_id']})\n{o['details']}",
        reply_markup=order_keyboard(oid) if o["status"] == "nou" else None,
    )


async def history_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await deny_non_admin(update)
        return
    orders = await recent_orders()
    if not orders:
        await update.message.reply_text("Încă nu există comenzi.")
        return
    lines = [
        f"#{oid} · {STATUS.get(status, status)} · {total} Lei · @{username or '-'}"
        for oid, status, total, username, created, settled in orders
    ]
    await update.message.reply_text("🗂 ULTIMELE COMENZI\n\n" + "\n".join(lines) + "\n\nDetalii: /comanda ID")


async def sales_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await deny_non_admin(update)
        return
    days, title = None, "toate"
    if context.args:
        arg = context.args[0].lower()
        if arg in ("azi", "0"):
            days, title = 0, "azi"
        elif arg.isascii() and arg.isdigit() and int(arg) <= 3650:
            days, title = int(arg), f"ultimele {int(arg)} zile"
        else:
            await update.message.reply_text("Format: /vanzari, /vanzari azi sau /vanzari 7")
            return
    orders = await sales_orders(days)
    if not orders:
        await update.message.reply_text(f"Nu există vânzări decontate ({title}).")
        return
    sold = {}
    total = Decimal("0")
    for _, items, order_total, _ in orders:
        total += order_total or 0
        for it in items:
            sold[it["name"]] = sold.get(it["name"], 0) + it["qty"]
    blocks = [f"💵 <b>VÂNZĂRI — {title}</b>\n🧾 Comenzi: {len(orders)}\n"
              f"📦 Bucăți: {sum(sold.values())}\n💰 Total: <b>{total} Lei</b>"]
    blocks += [f"• {escape(name)} — {qty} buc."
               for name, qty in sorted(sold.items(), key=lambda x: -x[1])]
    await reply_blocks(update.message, blocks)


async def stats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await deny_non_admin(update)
        return
    total, buyers, repeat = await user_stats()
    await update.message.reply_text(
        f"👥 Utilizatori: {total}\n🛍 Au cumpărat: {buyers}\n🔁 Au cumpărat de mai multe ori: {repeat}")


class _MenuQuery:
    """Permite deschiderea coșului dintr-o comandă, nu doar dintr-un buton."""
    def __init__(self, message):
        self.message = None
        self._message = message

    async def edit_message_text(self, text, **kwargs):
        await self._message.reply_text(text, **kwargs)


async def cart_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    clear_user_flows(context, keep_cart=True)
    await show_cart(_MenuQuery(update.message), context)


async def orders_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await deny_non_admin(update)
        return
    orders = await pending_orders()
    if not orders:
        await update.message.reply_text("Nu există comenzi noi în așteptare.")
        return
    for oid, items, total, details in orders:
        await update.message.reply_text(
            f"🆕 COMANDĂ #{oid}\n{items}\nTotal: {total} Lei\nDate client:\n{details}",
            reply_markup=order_keyboard(oid))


async def messages_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await deny_non_admin(update)
        return
    messages = await unread_support_messages()
    if not messages:
        await update.message.reply_text("Nu ai mesaje necitite.")
        return
    for mid, uid, username, body, created in messages:
        await update.message.reply_text(
            f"💬 Mesaj #{mid}\nDe la: @{username or 'fără username'} (ID {uid})\n{created}\n\n{body}\n\n/raspunde {mid} mesajul tău"
        )


async def reply_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await deny_non_admin(update)
        return
    if len(context.args) < 2:
        await update.message.reply_text("Format: /raspunde ID MESAJ")
        return
    try:
        mid = int(context.args[0])
        body = " ".join(context.args[1:])
        messages = await unread_support_messages(1000)
        target = next((m for m in messages if m[0] == mid), None)
        if not target:
            await update.message.reply_text("Mesajul nu există sau a fost deja soluționat.")
            return
        await context.bot.send_message(target[1], f"💬 Răspuns de la DRINKSHOP:\n\n{body}")
        await mark_support_replied(mid)
        await update.message.reply_text("Răspunsul a fost trimis clientului.")
    except Exception:
        log.exception("Eroare la răspunsul către client")
        await update.message.reply_text("Nu am putut trimite răspunsul.")


CLIENT_COMMANDS = [
    ("start", "Meniul magazinului"),
    ("cos", "Coșul meu"),
]
ADMIN_COMMANDS = CLIENT_COMMANDS + [
    ("comenzi", "Comenzi noi"),
    ("decont", "ID - scade comanda din stoc"),
    ("anuleaza", "ID - anulează comanda"),
    ("comanda", "ID - detalii comandă"),
    ("vanzari", "Vânzări decontate"),
    ("istoric", "Ultimele comenzi"),
    ("stoc", "Lista produselor"),
    ("cauta", "TEXT - caută produs"),
    ("add", "Produs nou"),
    ("edit", "ID - modifică produs"),
    ("foto", "ID - schimbă poza"),
    ("mesaje", "Mesaje necitite"),
    ("statistici", "Număr de clienți"),
    ("admin", "Toate comenzile de administrare"),
]


async def post_init(app):
    await init_db(PRODUCTS)
    # Actualizează meniul «/» din Telegram (înlocuiește comenzile vechi).
    try:
        await app.bot.set_my_commands([BotCommand(c, d) for c, d in CLIENT_COMMANDS])
    except Exception:
        log.warning("Nu am putut seta meniul de comenzi.")
    for admin_id in configured_admin_ids():
        try:
            await app.bot.set_my_commands(
                [BotCommand(c, d) for c, d in ADMIN_COMMANDS],
                scope=BotCommandScopeChat(admin_id))
        except Exception:
            log.warning("Nu am putut seta meniul pentru admin_id=%s", admin_id)


def main():
    app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()
    for cmd, handler in [
        ("start", start), ("id", id_cmd), ("admin", admin),
        ("add", add_cmd), ("edit", edit_cmd), ("delete", delete_cmd),
        ("foto", photo_cmd), ("stock", stock_cmd), ("price", price_cmd),
        ("stoc", stock_list_cmd), ("comenzi", orders_cmd),
        ("mesaje", messages_cmd), ("raspunde", reply_cmd),
        ("decont", settle_cmd), ("anuleaza", cancel_cmd), ("comanda", order_cmd),
        ("vanzari", sales_cmd), ("istoric", history_cmd), ("cauta", search_cmd),
        ("statistici", stats_cmd), ("cos", cart_cmd),
    ]:
        app.add_handler(CommandHandler(cmd, handler))
    app.add_handler(CallbackQueryHandler(buttons))
    app.add_handler(MessageHandler(filters.PHOTO, photo_message))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_message))
    app.run_polling()


if __name__ == "__main__":
    main()