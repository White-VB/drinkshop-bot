import os
import logging
from decimal import Decimal

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler, MessageHandler,
    ContextTypes, filters,
)

from database import (
    init_db, list_products, get_product, create_order, set_stock, set_price,
    add_product, set_photo, upsert_user, unread_support_messages,
    save_support_message, mark_support_replied, pending_orders,
)
from products import PRODUCTS

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("drinkshop")
BOT_TOKEN = os.environ["BOT_TOKEN"]
ADMIN_ID = int(os.environ.get("ADMIN_ID", "0"))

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


def is_admin(update: Update) -> bool:
    return bool(ADMIN_ID and update.effective_user and update.effective_user.id == ADMIN_ID)


def stock_label(qty):
    if qty <= 5:
        return "Stoc puțin"
    if qty <= 18:
        return "Stoc mediu"
    return "Stoc bun"


def main_menu():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🥂 SPUMANT", callback_data="cat:sparkling")],
        [InlineKeyboardButton("🍷 VIN", callback_data="cat:wine")],
        [InlineKeyboardButton("🥃 TĂRII", callback_data="cat:spirits")],
        [InlineKeyboardButton("🥤 BĂUTURI", callback_data="cat:drinks")],
        [InlineKeyboardButton("🛒 Coșul meu", callback_data="cart"),
         InlineKeyboardButton("📦 Plasează comanda", callback_data="checkout")],
        [InlineKeyboardButton("💬 Contactează administratorul", callback_data="contact")],
    ])


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.setdefault("cart", {})
    await upsert_user(update.effective_user.id, update.effective_user.username or "")
    await update.message.reply_text(
        "Bun venit la DRINKSHOP! 🍷🥂\n\n"
        "Ne bucurăm că ești aici! Alege categoria dorită și descoperă produsele disponibile.\n\n"
        "Ai o întrebare sau ai nevoie de ajutor? Ne poți scrie oricând prin butonul «Contactează administratorul» din meniu.\n\n"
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
            kb = [[InlineKeyboardButton(label, callback_data=f"sub:{cat}:{sub}")]
                  for sub, label in SUBCATS[cat].items()]
            kb.append([InlineKeyboardButton("⬅️ Meniu", callback_data="home")])
            await q.edit_message_text(CATEGORIES[cat], reply_markup=InlineKeyboardMarkup(kb))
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
            await q.edit_message_text("Produs indisponibil.", reply_markup=main_menu())
            return
        _, name, desc, price, qty, photo, award, cat, sub = p
        caption = f"<b>{name}</b>\n\n{(str(award) + chr(10) + chr(10)) if award else ''}{desc}\n\n<b>{price} Lei</b>\n{stock_label(qty)}"
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("➕ Adaugă în coș", callback_data=f"add:{pid}")],
            [InlineKeyboardButton("⬅️ Înapoi la meniu", callback_data="home")],
        ])
        if photo:
            try:
                await q.message.reply_photo(photo=photo, caption=caption, parse_mode="HTML", reply_markup=kb)
                await q.delete_message()
            except Exception:
                await q.edit_message_text(caption, parse_mode="HTML", reply_markup=kb)
        else:
            await q.edit_message_text(caption, parse_mode="HTML", reply_markup=kb)
        return

    if data.startswith("add:"):
        pid = int(data.split(":", 1)[1])
        p = await get_product(pid)
        if p and p[4] > 0:
            cart = context.user_data.setdefault("cart", {})
            if cart.get(pid, 0) < p[4]:
                cart[pid] = cart.get(pid, 0) + 1
                await q.answer("Adăugat în coș!", show_alert=True)
            else:
                await q.answer("Ai adăugat deja toată cantitatea disponibilă.", show_alert=True)
        else:
            await q.answer("Produs momentan indisponibil.", show_alert=True)
        return

    if data == "home":
        await q.edit_message_text("Alege o categorie:", reply_markup=main_menu())
    elif data == "cart":
        await show_cart(q, context)
    elif data == "checkout":
        cart = context.user_data.get("cart", {})
        if not cart:
            await q.edit_message_text("Coșul este gol.", reply_markup=main_menu())
            return
        context.user_data["awaiting_order_details"] = True
        await q.edit_message_text(
            "Trimite într-un singur mesaj:\nNume și prenume\nTelefon\nAdresa/localitatea de livrare\n\n"
            "Vom confirma comanda înainte de procesare."
        )
    elif data == "contact":
        context.user_data["awaiting_support_message"] = True
        await q.message.reply_text("Scrie mesajul tău într-un singur mesaj. Îl vom transmite administratorului.")


async def show_products(q, cat, sub):
    products = await list_products(cat, sub)
    if not products:
        await q.edit_message_text("Nu sunt produse disponibile în această secțiune.", reply_markup=main_menu())
        return
    kb = []
    for p in products:
        pid, name, desc, price, qty, photo, award, c, s = p
        kb.append([InlineKeyboardButton(f"{name} — {price} Lei · {stock_label(qty)}", callback_data=f"prod:{pid}")])
    kb.append([InlineKeyboardButton("⬅️ Meniu", callback_data="home"),
               InlineKeyboardButton("🛒 Coș", callback_data="cart")])
    await q.edit_message_text("Alege produsul:", reply_markup=InlineKeyboardMarkup(kb))


async def show_cart(q, context):
    cart = context.user_data.get("cart", {})
    if not cart:
        await q.edit_message_text("Coșul este gol.", reply_markup=main_menu())
        return
    lines, total = [], Decimal("0")
    for pid, n in cart.items():
        p = await get_product(pid)
        if p:
            subtotal = p[3] * n
            total += subtotal
            lines.append(f"• {p[1]} × {n} = {subtotal} Lei")
    await q.edit_message_text(
        "🛒 COȘUL TĂU\n\n" + "\n".join(lines) + f"\n\n<b>Total: {total} Lei</b>",
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("📦 Plasează comanda", callback_data="checkout")],
            [InlineKeyboardButton("⬅️ Meniu", callback_data="home")],
        ]),
    )


async def text_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    user = update.effective_user

    # Dialog de adăugare produs pornit de administrator prin /add.
    if is_admin(update) and context.user_data.get("add_product_step"):
        step = context.user_data["add_product_step"]
        value = (msg.text or "").strip()
        draft = context.user_data.setdefault("new_product", {})
        fields = {
            "name": ("name", "Trimite descrierea produsului."),
            "description": ("description", "Trimite prețul în lei (număr)."),
            "price": ("price", "Trimite cantitatea în stoc (număr întreg)."),
            "quantity": ("quantity", "Alege categoria: sparkling, wine, spirits sau drinks."),
            "category": ("category", "Trimite subcategoria sau scrie - dacă nu are."),
            "subcategory": ("subcategory", "Trimite premiul/distincția sau scrie - dacă nu are."),
        }
        try:
            if step == "price":
                draft["price"] = Decimal(value.replace(",", "."))
                context.user_data["add_product_step"] = "quantity"
            elif step == "quantity":
                draft["quantity"] = int(value)
                if draft["quantity"] < 0:
                    raise ValueError
                context.user_data["add_product_step"] = "category"
            elif step == "category":
                if value not in CATEGORIES:
                    await msg.reply_text("Categorie invalidă. Folosește: sparkling, wine, spirits sau drinks.")
                    return
                draft["category"] = value
                context.user_data["add_product_step"] = "subcategory"
            elif step == "subcategory":
                draft["subcategory"] = None if value == "-" else value
                context.user_data["add_product_step"] = "award"
            elif step == "award":
                draft["award"] = None if value == "-" else value
                product = await add_product(
                    draft["name"], draft["description"], draft["price"], draft["quantity"],
                    draft["category"], draft.get("subcategory"), None, draft.get("award")
                )
                context.user_data.pop("add_product_step", None)
                context.user_data.pop("new_product", None)
                await msg.reply_text(f"Produs adăugat cu succes! ID: {product[0]} — {product[1]}\nPoți adăuga fotografia cu /foto {product[0]}.")
                return
            elif step == "name":
                draft["name"] = value
                context.user_data["add_product_step"] = "description"
            elif step == "description":
                draft["description"] = value
                context.user_data["add_product_step"] = "price"
            await msg.reply_text(fields.get(context.user_data["add_product_step"], (None, "Continuă."))[1])
        except (ValueError, ArithmeticError):
            await msg.reply_text("Valoare invalidă. Te rog încearcă din nou.")
        except Exception:
            log.exception("Nu am putut adăuga produsul")
            await msg.reply_text("A apărut o eroare la salvarea produsului. Verifică logurile Railway.")
        return

    if context.user_data.get("awaiting_support_message"):
        text = (msg.text or "").strip()
        if not text:
            await msg.reply_text("Trimite, te rog, un mesaj text.")
            return
        mid = await save_support_message(user.id, user.username or "", text)
        context.user_data["awaiting_support_message"] = False
        if ADMIN_ID:
            await context.bot.send_message(
                ADMIN_ID,
                f"💬 MESAJ NOU #{mid}\nDe la: {user.full_name} (@{user.username or 'fără username'})\nID: {user.id}\n\n{text}\n\nRăspunde cu /raspunde {mid} mesajul tău",
            )
        await msg.reply_text("Mesajul tău a fost transmis administratorului. Îți va răspunde cât mai curând.")
        return

    if context.user_data.get("awaiting_order_details"):
        details = (msg.text or "").strip()
        cart = context.user_data.get("cart", {})
        lines, items, total = [], [], Decimal("0")
        for pid, n in cart.items():
            p = await get_product(pid)
            if p:
                lines.append(f"{p[1]} x {n}")
                items.append({"id": pid, "name": p[1], "qty": n})
                total += p[3] * n
        if not lines:
            await msg.reply_text("Coșul este gol. Revino la catalog cu /start.")
            context.user_data["awaiting_order_details"] = False
            return
        try:
            order_id = await create_order(user.id, user.username or "", details, lines, total, items)
            if ADMIN_ID:
                await context.bot.send_message(
                    ADMIN_ID,
                    f"🆕 COMANDĂ #{order_id}\n\n" + "\n".join(lines) +
                    f"\n\nTotal: {total} Lei\n\nDate client:\n{details}\n\nID client: {user.id}",
                )
        except Exception:
            log.exception("Eroare la salvarea/transmiterea comenzii")
            await msg.reply_text("A apărut o eroare la transmiterea comenzii. Coșul a fost păstrat; încearcă din nou sau contactează administratorul.")
            return
        context.user_data["cart"] = {}
        context.user_data["awaiting_order_details"] = False
        await msg.reply_text(f"Mulțumim! Comanda #{order_id} a fost înregistrată. Administratorul te va contacta pentru confirmare.")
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
        await update.message.reply_text("Comandă disponibilă doar administratorului.")
        return
    await update.message.reply_text(
        "Administrare DRINKSHOP:\n"
        "/add — adaugă produs nou, pas cu pas\n"
        "/foto ID — actualizează fotografia produsului\n"
        "/stock ID CANTITATE — setează stocul (ex.: /stock 1 25)\n"
        "/price ID PREȚ — setează prețul (ex.: /price 1 71)\n"
        "/comenzi — comenzi noi\n"
        "/mesaje — mesaje necitite de la clienți\n"
        "/raspunde ID MESAJ — răspunde clientului\n"
        "/stoc — lista produselor și ID-urile lor\n"
    )


async def add_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return
    context.user_data["new_product"] = {}
    context.user_data["add_product_step"] = "name"
    await update.message.reply_text("Adăugare produs nou.\n1/7: Trimite numele exact al produsului.")


async def photo_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update) or len(context.args) != 1:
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
        await update.message.reply_text("⛔ Comandă disponibilă doar administratorului. Verifică ADMIN_ID în Railway.")
        log.warning("/stock respins: user_id=%s ADMIN_ID=%s", update.effective_user.id if update.effective_user else None, ADMIN_ID)
        return
    if len(context.args) != 2:
        await update.message.reply_text("Format: /stock ID CANTITATE\nExemplu: /stock 1 25")
        return
    try:
        pid, qty = int(context.args[0]), int(context.args[1])
        if pid <= 0 or qty < 0:
            raise ValueError
        result = await set_stock(pid, qty)
        if not result:
            await update.message.reply_text(f"❌ Nu există produs cu ID {pid}. Verifică ID-ul cu /stoc.")
            return
        name, saved_qty = result
        emoji = "🔴" if saved_qty == 0 else "🟠" if saved_qty <= 5 else "🟡" if saved_qty <= 18 else "🟢"
        await update.message.reply_text(f"✅ Stoc actualizat!\n\n📦 {name}\n{emoji} Stoc nou: {saved_qty} buc.")
    except (ValueError, TypeError):
        await update.message.reply_text("❌ Date invalide. Exemplu: /stock 1 25")
    except Exception:
        log.exception("Eroare la actualizarea stocului")
        await update.message.reply_text("❌ Nu am putut actualiza stocul. Verifică Railway Logs.")


async def price_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await update.message.reply_text("⛔ Comandă disponibilă doar administratorului. Verifică ADMIN_ID în Railway.")
        log.warning("/price respins: user_id=%s ADMIN_ID=%s", update.effective_user.id if update.effective_user else None, ADMIN_ID)
        return
    if len(context.args) != 2:
        await update.message.reply_text("Format: /price ID PREȚ\nExemplu: /price 1 71")
        return
    try:
        pid = int(context.args[0])
        price = Decimal(context.args[1].replace(",", "."))
        if pid <= 0 or price <= 0:
            raise ValueError
        result = await set_price(pid, price)
        if not result:
            await update.message.reply_text(f"❌ Nu există produs cu ID {pid}. Verifică ID-ul cu /stoc.")
            return
        name, saved_price = result
        await update.message.reply_text(f"✅ Preț actualizat!\n\n🍷 {name}\n💰 Preț nou: {saved_price} Lei")
    except (ValueError, TypeError):
        await update.message.reply_text("❌ Date invalide. Exemplu: /price 1 71")
    except Exception:
        log.exception("Eroare la actualizarea prețului")
        await update.message.reply_text("❌ Nu am putut actualiza prețul. Verifică Railway Logs.")


async def stock_list_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await update.message.reply_text("⛔ Comandă disponibilă doar administratorului. Verifică ADMIN_ID în Railway.")
        return
    from database import list_all_products
    products = await list_all_products()
    if not products:
        await update.message.reply_text("Nu există produse în baza de date.")
        return
    category_icons = {"sparkling": "🥂", "wine": "🍷", "spirits": "🥃", "drinks": "🥤"}
    lines = []
    for p in products:
        pid, name, desc, price, qty, photo, award, cat, sub = p
        stock_icon = "🔴" if qty == 0 else "🟠" if qty <= 5 else "🟡" if qty <= 18 else "🟢"
        cat_icon = category_icons.get(cat, "📦")
        status = "EPUIZAT" if qty == 0 else "STOC MIC" if qty <= 5 else "STOC MEDIU" if qty <= 18 else "STOC BUN"
        lines.append(f"{cat_icon} #{pid} — {name}\n    💰 {price} Lei | {stock_icon} {qty} buc. ({status})\n    📂 {sub or cat}")
    # Trimite în loturi pentru a nu depăși limita Telegram de caractere per mesaj.
    header = "📋 STOCUL PRODUSELOR\n\n"
    chunk = header
    for line in lines:
        addition = line + "\n\n"
        if len(chunk) + len(addition) > 3800:
            await update.message.reply_text(chunk.rstrip())
            chunk = "📋 STOCUL PRODUSELOR (continuare)\n\n"
        chunk += addition
    if chunk.strip():
        await update.message.reply_text(chunk.rstrip())


async def orders_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        return
    orders = await pending_orders()
    if not orders:
        await update.message.reply_text("Nu există comenzi noi în așteptare.")
        return
    for oid, items, total, details in orders:
        await update.message.reply_text(f"🆕 COMANDĂ #{oid}\n{items}\nTotal: {total} Lei\nDate client:\n{details}")


async def messages_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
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
    if not is_admin(update) or len(context.args) < 2:
        await update.message.reply_text("Format: /raspunde ID MESAJ")
        return
    try:
        mid = int(context.args[0])
        body = " ".join(context.args[1:])
        messages = await unread_support_messages(1000)
        target = next((m for m in messages if m[0] == mid), None)
        if not target:
            await update.message.reply_text("Mesajul nu există sau a fost deja soluționat. Verifică /mesaje.")
            return
        await context.bot.send_message(target[1], f"💬 Răspuns de la DRINKSHOP:\n\n{body}")
        await mark_support_replied(mid)
        await update.message.reply_text("Răspunsul a fost trimis clientului.")
    except Exception:
        log.exception("Eroare la răspunsul către client")
        await update.message.reply_text("Nu am putut trimite răspunsul. Verifică ID-ul și încearcă din nou.")


async def post_init(app):
    await init_db(PRODUCTS)


def main():
    app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("admin", admin))
    app.add_handler(CommandHandler("add", add_cmd))
    app.add_handler(CommandHandler("foto", photo_cmd))
    app.add_handler(CommandHandler("stock", stock_cmd))
    app.add_handler(CommandHandler("price", price_cmd))
    app.add_handler(CommandHandler("stoc", stock_list_cmd))
    app.add_handler(CommandHandler("comenzi", orders_cmd))
    app.add_handler(CommandHandler("mesaje", messages_cmd))
    app.add_handler(CommandHandler("raspunde", reply_cmd))
    app.add_handler(CallbackQueryHandler(buttons))
    app.add_handler(MessageHandler(filters.PHOTO, photo_message))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_message))
    app.run_polling()


if __name__ == "__main__":
    main()
