import os
import logging
import unicodedata
from decimal import Decimal

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler, MessageHandler,
    ContextTypes, filters,
)

from database import (
    init_db, list_products, list_all_products, get_product, create_order,
    set_stock, set_price, add_product, set_photo, update_product_field,
    delete_product, upsert_user, unread_support_messages, save_support_message,
    mark_support_replied, pending_orders,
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
    "wine": {"Alb": "Alb", "Roșu": "Roșu"},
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


async def notify_admins(context: ContextTypes.DEFAULT_TYPE, text: str):
    """Trimite notificarea către toți administratorii configurați, fără să blocheze fluxul."""
    for admin_id in sorted(configured_admin_ids()):
        try:
            await context.bot.send_message(admin_id, text)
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


async def send_or_edit_text(query, text: str, reply_markup=None, parse_mode=None):
    """Editează mesajul curent dacă e text; dacă e poză, trimite un mesaj nou și șterge-o."""
    if query.message and query.message.photo:
        await query.message.reply_text(text, reply_markup=reply_markup, parse_mode=parse_mode)
        try:
            await query.delete_message()
        except Exception:
            pass
    else:
        await query.edit_message_text(text, reply_markup=reply_markup, parse_mode=parse_mode)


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
    await update.message.reply_text(
        "Bun venit la DRINKSHOP! 🍷🥂\n\n"
        "Ne bucurăm că ești aici! Alege categoria dorită și descoperă produsele disponibile.\n\n"
        "Ai o întrebare sau ai nevoie de ajutor? Ne poți scrie oricând prin butonul «Contactează administratorul».\n\n"
        "Alege o categorie:",
        reply_markup=main_menu(),
    )


async def buttons(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    data = q.data

    if data.startswith("cat:"):
        cat = data.split(":", 1)[1]
        if cat in SUBCATS:
            kb = [
                [InlineKeyboardButton(label, callback_data=f"sub:{cat}:{sub}")]
                for sub, label in SUBCATS[cat].items()
            ]
            kb.append([InlineKeyboardButton("⬅️ Meniu", callback_data="home")])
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
        caption = f"<b>{name}</b>\n\n{award_line}{desc}\n\n<b>{price} Lei</b>\n{stock_label(qty)}"
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("➕ Adaugă în coș", callback_data=f"add:{pid}")],
            [InlineKeyboardButton("🛒 Coșul meu", callback_data="cart"),
             InlineKeyboardButton("⬅️ Înapoi la meniu", callback_data="home")],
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
        await send_or_edit_text(q, "Alege o categorie:", reply_markup=main_menu())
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
                f"\n\nTotal: {total} Lei\n\nDate client:\n{details}\n\nID client: {user.id}",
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
        await q.message.reply_text("Scrie mesajul tău într-un singur mesaj. Îl vom transmite administratorului.")


async def show_products(q, cat, sub):
    products = await list_products(cat, sub)
    if not products:
        await send_or_edit_text(q, "Nu sunt produse disponibile în această secțiune.", reply_markup=main_menu())
        return
    kb = []
    for p in products:
        pid, name, desc, price, qty, photo, award, c, s = p
        kb.append([InlineKeyboardButton(f"{name} — {price} Lei · {stock_label(qty)}", callback_data=f"prod:{pid}")])
    kb.append([
        InlineKeyboardButton("⬅️ Meniu", callback_data="home"),
        InlineKeyboardButton("🛒 Coș", callback_data="cart"),
    ])
    await send_or_edit_text(q, "Alege produsul:", reply_markup=InlineKeyboardMarkup(kb))


async def show_cart(q, context):
    cart = context.user_data.get("cart", {})
    if not cart:
        await send_or_edit_text(q, "Coșul este gol.", reply_markup=main_menu())
        return

    lines, kb, total = [], [], Decimal("0")
    for pid, qty in list(cart.items()):
        p = await get_product(pid)
        if not p:
            cart.pop(pid, None)
            continue
        subtotal = p[3] * qty
        total += subtotal
        lines.append(f"• {p[1]} × {qty} = {subtotal} Lei")
        kb.append([
            InlineKeyboardButton(f"➖ {p[1][:18]}", callback_data=f"cart_dec:{pid}"),
            InlineKeyboardButton(f"➕", callback_data=f"cart_inc:{pid}"),
        ])

    if not lines:
        await send_or_edit_text(q, "Coșul este gol.", reply_markup=main_menu())
        return

    kb.append([
        InlineKeyboardButton("📦 Plasează comanda", callback_data="checkout"),
        InlineKeyboardButton("🗑 Golește", callback_data="cart_clear"),
    ])
    kb.append([InlineKeyboardButton("⬅️ Meniu", callback_data="home")])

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
                await msg.reply_text("6/7: Trimite subcategoria (ex.: Brut, Demisec, Dulce, Alb, Roșu) sau -.")
            elif step == "subcategory":
                draft["subcategory"] = None if value == "-" else value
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
                elif field in ("subcategory", "award"):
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
        "Administrare DRINKSHOP:\n"
        "/id — ID-ul contului Telegram\n"
        "/add — adaugă produs nou\n"
        "/edit ID — modifică un câmp\n"
        "/delete ID — șterge produsul\n"
        "/foto ID — actualizează fotografia\n"
        "/stock ID CANTITATE — setează stocul\n"
        "/price ID PREȚ — setează prețul\n"
        "/comenzi — comenzi noi\n"
        "/mesaje — mesaje necitite\n"
        "/raspunde ID MESAJ — răspunde clientului\n"
        "/stoc — lista produselor\n"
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


async def stock_list_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await deny_non_admin(update)
        return
    products = await list_all_products()
    if not products:
        await update.message.reply_text("Nu există produse în baza de date.")
        return
    lines = [
        f"#{p[0]} — {p[1]} | {p[3]} Lei | {p[4]} buc. ({stock_label(p[4])}) | {p[8] or p[7]}"
        for p in products
    ]
    chunk = "📋 STOCUL PRODUSELOR\n\n"
    for line in lines:
        if len(chunk) + len(line) + 2 > 3800:
            await update.message.reply_text(chunk.rstrip())
            chunk = "📋 STOCUL PRODUSELOR (continuare)\n\n"
        chunk += line + "\n"
    if chunk.strip():
        await update.message.reply_text(chunk.rstrip())


async def orders_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await deny_non_admin(update)
        return
    orders = await pending_orders()
    if not orders:
        await update.message.reply_text("Nu există comenzi noi în așteptare.")
        return
    for oid, items, total, details in orders:
        await update.message.reply_text(f"🆕 COMANDĂ #{oid}\n{items}\nTotal: {total} Lei\nDate client:\n{details}")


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


async def post_init(app):
    await init_db(PRODUCTS)


def main():
    app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()
    for cmd, handler in [
        ("start", start), ("id", id_cmd), ("admin", admin),
        ("add", add_cmd), ("edit", edit_cmd), ("delete", delete_cmd),
        ("foto", photo_cmd), ("stock", stock_cmd), ("price", price_cmd),
        ("stoc", stock_list_cmd), ("comenzi", orders_cmd),
        ("mesaje", messages_cmd), ("raspunde", reply_cmd),
    ]:
        app.add_handler(CommandHandler(cmd, handler))
    app.add_handler(CallbackQueryHandler(buttons))
    app.add_handler(MessageHandler(filters.PHOTO, photo_message))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_message))
    app.run_polling()


if __name__ == "__main__":
    main()