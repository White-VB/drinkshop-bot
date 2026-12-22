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
    add_product, set_photo, update_product_field, delete_product, upsert_user, unread_support_messages,
    save_support_message, mark_support_replied, pending_orders,
)
from products import PRODUCTS

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("drinkshop")
BOT_TOKEN = os.environ["BOT_TOKEN"]


def configured_admin_ids():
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


def primary_admin_id():
    """Primul ID configurat, folosit pentru notificările către administrator."""
    ids = configured_admin_ids()
    return min(ids) if ids else 0


# Compatibilitate cu restul codului pentru trimiterea notificărilor.
ADMIN_ID = primary_admin_id()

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


def normalize_category(value: str):
    """Acceptă codurile interne și denumirile uzuale în română."""
    import unicodedata
    raw = (value or "").strip().lower()
    normalized = "".join(ch for ch in unicodedata.normalize("NFD", raw) if unicodedata.category(ch) != "Mn")
    aliases = {
        "sparkling": "sparkling", "spumant": "sparkling", "🥂 spumant": "sparkling",
        "wine": "wine", "vin": "wine", "🍷 vin": "wine",
        "spirits": "spirits", "tarii": "spirits", "🥃 tarii": "spirits",
        "drinks": "drinks", "bauturi": "drinks", "🥤 bauturi": "drinks",
    }
    return aliases.get(normalized)


def is_admin(update: Update) -> bool:
    """Verifică ID-ul numeric Telegram, nu username-ul sau ID-ul conversației."""
    user = update.effective_user
    return bool(user and user.id in configured_admin_ids())


async def id_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Afișează ID-ul Telegram real pentru configurarea sigură a administratorului."""
    user = update.effective_user
    if not user:
        await update.effective_message.reply_text("Nu am putut identifica utilizatorul Telegram.")
        return
    match = user.id in configured_admin_ids()
    status = "✅ Acest cont este recunoscut ca administrator." if match else "⚠️ Acest cont NU este încă recunoscut ca administrator."
    await update.effective_message.reply_text(
        f"ID-ul tău Telegram este: {user.id}\n\n{status}\n"
        "Dacă nu ești recunoscut, setează exact acest număr în Railway → Variables → ADMIN_ID, apoi repornește/redeploy botul."
    )


async def deny_non_admin(update: Update):
    """Mesaj unic de diagnostic pentru orice comandă rezervată administratorului."""
    user = update.effective_user
    uid = user.id if user else "necunoscut"
    log.warning("Comandă admin respinsă: telegram_user_id=%s", uid)
    message = update.effective_message
    if message:
        await message.reply_text(
            f"⛔ Comandă disponibilă doar administratorului.\n"
            f"ID-ul contului tău Telegram: {uid}\n"
            "Trimite /id pentru verificare și compară numărul cu ADMIN_ID din Railway."
        )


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

    if is_admin(update) and context.user_data.get("delete_product_id"):
        pid = context.user_data["delete_product_id"]
        answer = (msg.text or "").strip()
        if answer.lower() in ("anuleaza", "anulează", "nu"):
            context.user_data.pop("delete_product_id", None)
            await msg.reply_text("Ștergerea a fost anulată.")
            return
        if answer == f"ȘTERGE {pid}" or answer == f"STERGE {pid}":
            result = await delete_product(pid)
            context.user_data.pop("delete_product_id", None)
            await msg.reply_text(f"✅ Produsul #{pid} a fost șters." if result else "Produsul nu mai există.")
            return
        await msg.reply_text(f"Pentru confirmare scrie exact: ȘTERGE {pid} sau ANULEAZĂ pentru anulare.")
        return

    # Dialog de adăugare produs pornit de administrator prin /add.
    if is_admin(update) and context.user_data.get("add_product_step"):
        step = context.user_data["add_product_step"]
        value = (msg.text or "").strip()
        draft = context.user_data.setdefault("new_product", {})
        try:
            if step == "name":
                if not value: raise ValueError
                draft["name"] = value
                context.user_data["add_product_step"] = "description"
                await msg.reply_text("2/7: Trimite descrierea produsului.")
            elif step == "description":
                if not value: raise ValueError
                draft["description"] = value
                context.user_data["add_product_step"] = "price"
                await msg.reply_text("3/7: Trimite prețul în lei (ex.: 75 sau 75.50).")
            elif step == "price":
                price = Decimal(value.replace(",", "."))
                if price <= 0: raise ValueError
                draft["price"] = price
                context.user_data["add_product_step"] = "quantity"
                await msg.reply_text("4/7: Trimite cantitatea în stoc (număr întreg, inclusiv 0).")
            elif step == "quantity":
                qty = int(value)
                if qty < 0: raise ValueError
                draft["quantity"] = qty
                context.user_data["add_product_step"] = "category"
                await msg.reply_text("5/7: Alege categoria: sparkling (Spumant), wine (Vin), spirits (Tării) sau drinks (Băuturi). Poți scrie și denumirea în română.")
            elif step == "category":
                category = normalize_category(value)
                if not category:
                    await msg.reply_text("Categorie invalidă. Scrie: Spumant, Vin, Tării sau Băuturi (ori sparkling, wine, spirits, drinks).")
                    return
                draft["category"] = category
                context.user_data["add_product_step"] = "subcategory"
                await msg.reply_text("6/7: Trimite subcategoria (ex.: Brut, Demisec, Dulce, Alb, Roșu) sau scrie - dacă nu are.")
            elif step == "subcategory":
                draft["subcategory"] = None if value == "-" else value
                context.user_data["add_product_step"] = "award"
                await msg.reply_text("7/7: Trimite premiul/distincția produsului sau scrie - dacă nu are.")
            elif step == "award":
                draft["award"] = None if value == "-" else value
                product = await add_product(
                    draft["name"], draft["description"], draft["price"], draft["quantity"],
                    draft["category"], draft.get("subcategory"), None, draft.get("award")
                )
                context.user_data.pop("add_product_step", None)
                context.user_data.pop("new_product", None)
                await msg.reply_text(f"✅ Produs adăugat cu succes! ID: {product[0]} — {product[1]}\nPoți adăuga fotografia cu /foto {product[0]}.")
            else:
                context.user_data.pop("add_product_step", None)
                context.user_data.pop("new_product", None)
                await msg.reply_text("Procesul de adăugare a fost resetat. Pornește din nou cu /add.")
        except (ValueError, ArithmeticError):
            await msg.reply_text("Valoare invalidă. Te rog încearcă din nou, respectând formatul indicat.")
        except Exception:
            log.exception("Nu am putut adăuga produsul")
            await msg.reply_text("A apărut o eroare la salvarea produsului. Verifică logurile Railway.")
        return

    # Dialog de editare: /edit ID, apoi alegerea câmpului și valoarea nouă.
    if is_admin(update) and context.user_data.get("edit_product_step"):
        step = context.user_data["edit_product_step"]
        value = (msg.text or "").strip()
        pid = context.user_data.get("edit_product_id")
        fields = {"1": "name", "2": "description", "3": "price", "4": "quantity", "5": "category", "6": "subcategory", "7": "award",
                  "denumire": "name", "nume": "name", "descriere": "description", "pret": "price", "preț": "price", "cantitate": "quantity", "stoc": "quantity", "categorie": "category", "subcategorie": "subcategory", "premiu": "award"}
        if step == "field":
            field = fields.get(value.lower())
            if not field:
                await msg.reply_text("Alegere invalidă. Trimite un număr de la 1 la 7.")
                return
            context.user_data["edit_product_field"] = field
            context.user_data["edit_product_step"] = "value"
            prompts = {"name": "Trimite denumirea nouă:", "description": "Trimite descrierea nouă:", "price": "Trimite prețul nou (număr pozitiv):", "quantity": "Trimite stocul nou (număr întreg, minimum 0):", "category": "Trimite categoria: Spumant, Vin, Tării sau Băuturi (sau codul în engleză):", "subcategory": "Trimite subcategoria nouă sau - pentru a o goli:", "award": "Trimite premiul nou sau - pentru a-l goli:"}
            await msg.reply_text(prompts[field])
            return
        if step == "value":
            field = context.user_data.get("edit_product_field")
            try:
                if field == "price":
                    value_to_save = Decimal(value.replace(",", "."))
                    if value_to_save <= 0: raise ValueError
                elif field == "quantity":
                    value_to_save = int(value)
                    if value_to_save < 0: raise ValueError
                elif field == "category":
                    value_to_save = normalize_category(value)
                    if not value_to_save: raise ValueError
                elif field in ("subcategory", "award"):
                    value_to_save = None if value == "-" else value
                else:
                    if not value: raise ValueError
                    value_to_save = value
                result = await update_product_field(pid, field, value_to_save)
                context.user_data.pop("edit_product_step", None)
                context.user_data.pop("edit_product_id", None)
                context.user_data.pop("edit_product_field", None)
                if result:
                    await msg.reply_text(f"✅ Produsul #{pid} a fost actualizat.\n{result[0]}: {result[1]}")
                else:
                    await msg.reply_text("Produsul nu mai există. Verifică ID-ul cu /stoc.")
            except (ValueError, ArithmeticError):
                await msg.reply_text("Valoare invalidă. Încearcă din nou conform indicației.")
            except Exception:
                log.exception("Eroare la editarea produsului")
                await msg.reply_text("Nu am putut modifica produsul. Verifică Railway Logs.")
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
        await deny_non_admin(update)
        return
    await update.message.reply_text(
        "Administrare DRINKSHOP:\n"
        "/id — afișează ID-ul contului Telegram\n"
        "/add — adaugă produs nou, pas cu pas\n"
        "/edit ID — modifică un câmp al produsului\n"
        "/delete ID — șterge produsul (cu confirmare)\n"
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
        await deny_non_admin(update)
        return
    context.user_data.pop("edit_product_step", None)
    context.user_data.pop("delete_product_id", None)
    context.user_data["new_product"] = {}
    context.user_data["add_product_step"] = "name"
    await update.message.reply_text("Adăugare produs nou.\n1/7: Trimite numele exact al produsului.")


async def edit_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await deny_non_admin(update)
        return
    if len(context.args) != 1:
        await update.message.reply_text("Format: /edit ID\nExemplu: /edit 12")
        return
    try:
        pid = int(context.args[0])
        product = await get_product(pid)
        if pid <= 0 or not product:
            await update.message.reply_text("Nu există produs cu acest ID. Verifică /stoc.")
            return
        context.user_data.pop("add_product_step", None)
        context.user_data.pop("new_product", None)
        context.user_data.pop("delete_product_id", None)
        context.user_data["edit_product_id"] = pid
        context.user_data["edit_product_step"] = "field"
        await update.message.reply_text(
            f"✏️ Editare produs #{pid}: {product[1]}\n\nAlege ce dorești să modifici, trimite numărul:\n"
            "1 — Denumire\n2 — Descriere\n3 — Preț\n4 — Cantitate\n5 — Categorie\n6 — Subcategorie\n7 — Premiu/distincție"
        )
    except ValueError:
        await update.message.reply_text("Format: /edit ID")


async def delete_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update):
        await deny_non_admin(update)
        return
    if len(context.args) != 1:
        await update.message.reply_text("Format: /delete ID\nExemplu: /delete 12")
        return
    try:
        pid = int(context.args[0])
        product = await get_product(pid)
        if pid <= 0 or not product:
            await update.message.reply_text("Nu există produs cu acest ID. Verifică /stoc.")
            return
        context.user_data.pop("add_product_step", None)
        context.user_data.pop("new_product", None)
        context.user_data.pop("edit_product_step", None)
        context.user_data.pop("edit_product_id", None)
        context.user_data.pop("edit_product_field", None)
        context.user_data["delete_product_id"] = pid
        await update.message.reply_text(f"⚠️ Confirmi ștergerea produsului #{pid} — {product[1]}?\nPentru confirmare scrie exact: ȘTERGE {pid}\nPentru anulare scrie: ANULEAZĂ")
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
        await deny_non_admin(update)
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
        await deny_non_admin(update)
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
    app.add_handler(CommandHandler("id", id_cmd))
    app.add_handler(CommandHandler("admin", admin))
    app.add_handler(CommandHandler("add", add_cmd))
    app.add_handler(CommandHandler("edit", edit_cmd))
    app.add_handler(CommandHandler("delete", delete_cmd))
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
