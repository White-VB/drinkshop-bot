import os, io, re, csv, logging, asyncio
from html import escape as esc
from telegram import (Update, InlineKeyboardButton, InlineKeyboardMarkup, BotCommand,
                      BotCommandScopeChat, BotCommandScopeDefault)
from telegram.ext import Application, CommandHandler, CallbackQueryHandler, MessageHandler, ContextTypes, filters
from database import (init_db, list_products, list_all_products, get_product, search_products, low_stock,
                      create_order, set_stock, add_stock, set_price, set_photo,
                      confirm_order, reject_order, cancel_order, pending_orders, pending_count, recent_orders,
                      unsettled_orders, mark_settled, sales_orders, export_orders,
                      upsert_user, all_user_ids, user_stats)
from products import PRODUCTS

logging.basicConfig(level=logging.INFO)
log=logging.getLogger("drinkshop")
BOT_TOKEN=os.environ["BOT_TOKEN"]
ADMIN_ID=int(os.environ.get("ADMIN_ID","0"))
CATEGORIES={"sparkling":"🥂 SPUMANT","wine":"🍷 VIN","drinks":"🥤 BĂUTURI"}
SUBCATS={
 "sparkling":{"Brut":"Brut","Demisec":"Demisec","Dulce":"Dulce"},
 "wine":{"Alb":"Alb","Roșu":"Roșu"}
}
WELCOME=("Bun venit la DRINKSHOP! 🍷\n\n"
         "🏆 Aici găsești cele mai mici prețuri din Moldova și îți oferim garanția celui mai mic preț!\n\n"
         "Alege o categorie:")
STATUS_RO={"nou":"⏳ nouă","confirmat":"✅ confirmată","respins":"❌ respinsă","anulat":"🚫 anulată"}

def is_admin(uid): return bool(ADMIN_ID) and uid==ADMIN_ID

def fmt(x):
    if x is None: return "0"
    return f"{float(x):.2f}".rstrip("0").rstrip(".")

def fmt_date(dt):
    try:
        from zoneinfo import ZoneInfo
        dt=dt.astimezone(ZoneInfo("Europe/Chisinau"))
    except Exception: pass
    return dt.strftime("%d.%m.%Y %H:%M")

def stock_label(qty):
    if qty <= 5: return "Stoc puțin"
    if qty <= 18: return "Stoc mediu"
    return "Stoc bun"

def menu_btn(): return InlineKeyboardButton("🏠 Meniu Principal",callback_data="home")

def main_menu():
    return InlineKeyboardMarkup([
      [InlineKeyboardButton("🥂 SPUMANT",callback_data="cat:sparkling")],
      [InlineKeyboardButton("🍷 VIN",callback_data="cat:wine")],
      [InlineKeyboardButton("🥤 BĂUTURI",callback_data="cat:drinks")],
      [InlineKeyboardButton("🛒 Coșul meu",callback_data="cart"),
       InlineKeyboardButton("📦 Plasează comanda",callback_data="checkout")]
    ])

async def render(q,context,text,kb=None,parse_mode=None):
    """Editează mesajul curent; dacă e un mesaj cu poză (nu se poate edita ca text), îl înlocuiește cu unul nou."""
    msg=q.message
    if getattr(msg,"photo",None):
        try: await msg.delete()
        except Exception: pass
        await context.bot.send_message(q.from_user.id,text,reply_markup=kb,parse_mode=parse_mode)
    else:
        await q.edit_message_text(text,reply_markup=kb,parse_mode=parse_mode)

# ---------------- CLIENȚI ----------------
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.setdefault("cart",{})
    context.user_data["awaiting_order_details"]=False
    try: await upsert_user(update.effective_user.id,update.effective_user.username)
    except Exception: log.exception("upsert_user")
    await update.message.reply_text(WELCOME,reply_markup=main_menu())

async def show_product(q,context,pid):
    p=await get_product(pid)
    if not p: await render(q,context,"Produs indisponibil.",InlineKeyboardMarkup([[menu_btn()]])); return
    _,name,desc,price,qty,photo,award,cat,sub=p
    award_txt=f"🏅 {esc(award)}\n\n" if award else ""
    caption=f"<b>{esc(name)}</b>\n\n{award_txt}{esc(desc)}\n\n<b>{fmt(price)} Lei</b>\n{stock_label(qty)}"
    back=f"sub:{cat}:{sub}" if sub else f"cat:{cat}"
    kb=InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ Adaugă în coș",callback_data=f"add:{pid}"),InlineKeyboardButton("🛒 Coș",callback_data="cart")],
        [InlineKeyboardButton("⬅️ Înapoi la listă",callback_data=back)],
        [menu_btn()]])
    if photo:
        try:
            if len(caption)<=1000:
                await context.bot.send_photo(q.from_user.id,photo=photo,caption=caption,parse_mode="HTML",reply_markup=kb)
            else:  # descriere lungă: poza separat, textul cu butoane dedesubt
                await context.bot.send_photo(q.from_user.id,photo=photo,caption=f"<b>{esc(name)}</b>",parse_mode="HTML")
                await context.bot.send_message(q.from_user.id,caption,parse_mode="HTML",reply_markup=kb)
            try: await q.message.delete()
            except Exception: pass
            return
        except Exception:
            log.warning("Poza nu a putut fi trimisă pentru produsul %s",pid)
    await render(q,context,caption,kb,"HTML")

async def show_products(q,context,cat,sub):
    products=await list_products(cat,sub)
    back=InlineKeyboardButton("⬅️ Înapoi",callback_data=f"cat:{cat}") if sub else None
    if not products:
        rows=[[back]] if back else []
        await render(q,context,"Nu sunt produse disponibile în această secțiune.",InlineKeyboardMarkup(rows+[[menu_btn()]])); return
    kb=[]
    for p in products:
        pid,name,desc,price,qty,photo,award,c,s=p
        mark="🏅 " if award else ""
        kb.append([InlineKeyboardButton(f"{mark}{name} — {fmt(price)} Lei · {stock_label(qty)}",callback_data=f"prod:{pid}")])
    nav=[]
    if back: nav.append(back)
    nav.append(InlineKeyboardButton("🛒 Coș",callback_data="cart"))
    kb.append(nav); kb.append([menu_btn()])
    await render(q,context,"Alege produsul:",InlineKeyboardMarkup(kb))

async def show_cart(q,context):
    cart=context.user_data.get("cart",{})
    if not cart:
        await render(q,context,"🛒 Coșul este gol.",InlineKeyboardMarkup([[InlineKeyboardButton("🥂 SPUMANT",callback_data="cat:sparkling"),
            InlineKeyboardButton("🍷 VIN",callback_data="cat:wine")],[InlineKeyboardButton("🥤 BĂUTURI",callback_data="cat:drinks")],[menu_btn()]])); return
    lines=[]; total=0
    for pid,n in cart.items():
        p=await get_product(pid)
        if p:
            subtotal=p[3]*n; total+=subtotal; lines.append(f"• {esc(p[1])} × {n} = {fmt(subtotal)} Lei")
    await render(q,context,"🛒 COȘUL TĂU\n\n"+"\n".join(lines)+f"\n\n<b>Total: {fmt(total)} Lei</b>",
      InlineKeyboardMarkup([[InlineKeyboardButton("📦 Plasează comanda",callback_data="checkout")],
      [InlineKeyboardButton("🗑 Golește coșul",callback_data="clear")],[menu_btn()]]),"HTML")

async def buttons(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q=update.callback_query
    data=q.data
    if data.startswith("add:"):
        pid=int(data.split(":")[1]); p=await get_product(pid)
        if p and p[4]>0:
            cart=context.user_data.setdefault("cart",{}); cart[pid]=cart.get(pid,0)+1
            await q.answer(f"✅ Adăugat în coș ({cart[pid]} buc)")
        else: await q.answer("Produs momentan indisponibil.",show_alert=True)
        return
    await q.answer()
    if data=="home" or data.startswith("age:"):
        context.user_data["awaiting_order_details"]=False
        await render(q,context,"🏠 Meniu principal\nAlege o categorie:",main_menu()); return
    if data.startswith("cat:"):
        cat=data.split(":")[1]
        if cat in SUBCATS:
            kb=[[InlineKeyboardButton(s,callback_data=f"sub:{cat}:{s}")] for s in SUBCATS[cat]]
            kb.append([menu_btn()])
            await render(q,context,CATEGORIES[cat],InlineKeyboardMarkup(kb)); return
        await show_products(q,context,cat,None); return
    if data.startswith("sub:"):
        _,cat,sub=data.split(":",2)
        await show_products(q,context,cat,sub); return
    if data.startswith("prod:"):
        await show_product(q,context,int(data.split(":")[1])); return
    if data=="cart":
        await show_cart(q,context); return
    if data=="clear":
        context.user_data["cart"]={}
        await render(q,context,"Coșul a fost golit.",InlineKeyboardMarkup([[menu_btn()]])); return
    if data=="checkout":
        cart=context.user_data.get("cart",{})
        if not cart:
            await render(q,context,"Coșul este gol.",InlineKeyboardMarkup([[menu_btn()]])); return
        context.user_data["awaiting_order_details"]=True
        await render(q,context,
          "📦 Trimite într-un singur mesaj:\nNume și prenume\nTelefon\nAdresa/localitatea de livrare\n\n"
          "Plata se face cash la primire. Livrarea băuturilor alcoolice se face doar persoanelor de peste 18 ani.",
          InlineKeyboardMarkup([[InlineKeyboardButton("🛒 Înapoi la coș",callback_data="cart")],[menu_btn()]])); return

async def text_message(update: Update,context: ContextTypes.DEFAULT_TYPE):
    if context.user_data.get("awaiting_order_details"):
        details=update.message.text
        cart=context.user_data.get("cart",{})
        lines=[]; items=[]; total=0
        for pid,n in cart.items():
            p=await get_product(pid)
            if p:
                lines.append(f"{p[1]} x {n}"); total+=p[3]*n
                items.append({"id":pid,"name":p[1],"qty":n,"price":float(p[3])})
        if not lines:
            await update.message.reply_text("Coșul este gol.",reply_markup=InlineKeyboardMarkup([[menu_btn()]])); return
        try: await upsert_user(update.effective_user.id,update.effective_user.username)
        except Exception: log.exception("upsert_user")
        order_id=await create_order(update.effective_user.id,update.effective_user.username or "",details,lines,total,items)
        if ADMIN_ID:
            await context.bot.send_message(ADMIN_ID,
              f"🆕 COMANDĂ #{order_id}\n\n"+"\n".join(lines)+f"\n\nTotal: {fmt(total)} Lei (cash la primire)\n\nDate client:\n{details}",
              reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("✅ Confirmă",callback_data=f"oc:{order_id}"),
                                                  InlineKeyboardButton("❌ Respinge",callback_data=f"or:{order_id}")]]))
        context.user_data["cart"]={}
        context.user_data["awaiting_order_details"]=False
        await update.message.reply_text(
          f"✅ Mulțumim! Comanda #{order_id} a fost transmisă.\nTotal: {fmt(total)} Lei (cash la primire). Te contactăm pentru confirmare.",
          reply_markup=InlineKeyboardMarkup([[menu_btn()]]))
        return
    await update.message.reply_text("Alege din meniu 👇",reply_markup=main_menu())

# ---------------- ADMIN ----------------
ADMIN_COMMANDS=[
 ("comenzi","Comenzi în așteptare"),("stoc","Lista completă a stocului"),("putin","Produse cu stoc puțin"),
 ("decont","Decont vânzări confirmate"),("vanzari","Statistici vânzări"),("adauga","Adaugă stoc: /adauga ID N"),
 ("stock","Setează stoc: /stock ID N"),("price","Setează preț: /price ID PREȚ"),("cauta","Caută produs"),
 ("foto","Setează poza unui produs"),("anunt","Trimite anunț clienților"),("anuleaza","Anulează o comandă"),
 ("clienti","Statistici clienți"),("export","Export comenzi (CSV)"),("admin","Ajutor admin"),("start","Meniu client")]

async def admin(update: Update,context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.message.reply_text("Comandă disponibilă doar administratorului."); return
    await update.message.reply_text(
      "🛠 COMENZI ADMIN\n\n"
      "📦 Comenzi\n/comenzi — comenzi noi, cu butoane Confirmă/Respinge (/comenzi toate = ultimele 15)\n"
      "/anuleaza ID — anulează o comandă confirmată și readu produsele în stoc\n\n"
      "📊 Rapoarte\n/decont — ce ai de încasat și predat (apoi „Marchează ca decontat”)\n"
      "/vanzari — vânzări azi (/vanzari 7 = ultimele 7 zile)\n/clienti — câți clienți ai\n/export — toate comenzile în fișier CSV (Excel)\n\n"
      "🍾 Produse\n/stoc — stoc complet cu ID-uri\n/putin — ce trebuie recomandat\n/cauta nume — găsește ID-ul unui produs\n"
      "/adauga ID N — adaugă N sticle la stoc (ex. marfă nouă)\n/stock ID N — setează stocul exact\n/price ID PREȚ — schimbă prețul\n"
      "/foto ID LINK — poza din link; sau trimite o poză cu descrierea „/foto ID”\n\n"
      "📣 /anunt text — trimite o ofertă tuturor clienților")

async def stoc_cmd(update: Update,context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id): return
    rows=await list_all_products()
    out=["📦 STOC ACTUAL\n✅ ok · ⚠️ ≤5 buc · ❌ epuizat · 📷 are poză\n"]; cur=None; bottles=0
    for pid,name,desc,price,qty,photo,award,cat,sub in rows:
        if cat!=cur:
            out.append(f"\n{CATEGORIES.get(cat,cat)}"); cur=cat
        flag="❌" if qty<=0 else "⚠️" if qty<=5 else "✅"
        cam="📷" if photo else "▫️"
        out.append(f"{flag}{cam} #{pid} {name} — {qty} buc · {fmt(price)} Lei"); bottles+=max(qty,0)
    out.append(f"\nTotal: {bottles} sticle")
    await send_long(update,out)

async def send_long(update,lines):
    chunk=""
    for line in lines:
        if len(chunk)+len(line)+1>3800:
            await update.message.reply_text(chunk); chunk=""
        chunk+=line+"\n"
    if chunk: await update.message.reply_text(chunk)

async def putin_cmd(update: Update,context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id): return
    rows=await low_stock(5)
    if not rows: await update.message.reply_text("✅ Nu ai produse cu stoc sub 5 buc."); return
    out=["⚠️ STOC PUȚIN (de reaprovizionat)\n"]
    for pid,name,desc,price,qty,photo,award,cat,sub in rows:
        out.append(f"{'❌ epuizat' if qty<=0 else f'⚠️ {qty} buc'} — #{pid} {name}")
    out.append("\nAdaugă marfă nouă cu /adauga ID N")
    await send_long(update,out)

async def cauta_cmd(update: Update,context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id): return
    text=" ".join(context.args).strip()
    if not text: await update.message.reply_text("Format: /cauta nume (ex. /cauta moscato)"); return
    rows=await search_products(text)
    if not rows: await update.message.reply_text("Nu am găsit niciun produs."); return
    await send_long(update,[f"#{p[0]} {p[1]} — {p[4]} buc · {fmt(p[3])} Lei" for p in rows])

async def adauga_cmd(update: Update,context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id): return
    try:
        pid,n=int(context.args[0]),int(context.args[1])
        r=await add_stock(pid,n)
        await update.message.reply_text(f"✅ {r[0]}: stoc acum {r[1]} buc." if r else "ID inexistent.")
    except Exception: await update.message.reply_text("Format: /adauga ID CANTITATE (ex. /adauga 5 24)")

async def stock_cmd(update: Update,context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id) or len(context.args)!=2: return
    try:
        await set_stock(int(context.args[0]),int(context.args[1]))
        await update.message.reply_text("Stoc actualizat.")
    except Exception: await update.message.reply_text("Format: /stock ID CANTITATE")

async def price_cmd(update: Update,context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id) or len(context.args)!=2: return
    try:
        await set_price(int(context.args[0]),float(context.args[1].replace(",",".")))
        await update.message.reply_text("Preț actualizat.")
    except Exception: await update.message.reply_text("Format: /price ID PREȚ")

async def foto_cmd(update: Update,context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id): return
    usage=("Format:\n/foto ID LINK — folosește o poză de pe internet (link direct către imagine)\n"
           "/foto ID sterge — scoate poza\nSau trimite poza ca fotografie cu descrierea: /foto ID")
    try:
        pid=int(context.args[0]); p=await get_product(pid)
        if not p: await update.message.reply_text("ID inexistent."); return
        if len(context.args)==2 and context.args[1].lower().startswith("http"):
            await set_photo(pid,context.args[1]); await update.message.reply_text(f"✅ Poză setată pentru {p[1]}.")
        elif len(context.args)==2 and context.args[1].lower() in ("sterge","șterge"):
            await set_photo(pid,None); await update.message.reply_text(f"Poza a fost ștearsă pentru {p[1]}.")
        else: await update.message.reply_text(usage)
    except Exception: await update.message.reply_text(usage)

async def foto_photo(update: Update,context: ContextTypes.DEFAULT_TYPE):
    msg=update.message
    if not is_admin(update.effective_user.id): return
    m=re.match(r"^/?foto\s+(\d+)",msg.caption or "",re.I)
    pid=int(m.group(1)); p=await get_product(pid)
    if not p: await msg.reply_text("ID inexistent."); return
    await set_photo(pid,msg.photo[-1].file_id)
    await msg.reply_text(f"✅ Poza a fost setată pentru {p[1]}.")

def order_card(oid,items_text,total,details):
    return f"🆕 COMANDĂ #{oid}\n\n{items_text}\n\nTotal: {fmt(total)} Lei (cash)\n\nDate client:\n{details}"

async def comenzi_cmd(update: Update,context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id): return
    if context.args and context.args[0].lower()=="toate":
        rows=await recent_orders(15)
        if not rows: await update.message.reply_text("Nu există comenzi."); return
        await send_long(update,["📋 ULTIMELE COMENZI\n"]+[
          f"#{r[0]} · {STATUS_RO.get(r[1],r[1])}{' · decontată' if r[5] else ''} · {fmt(r[2])} Lei · {('@'+r[3]) if r[3] else '-'} · {fmt_date(r[4])}" for r in rows])
        return
    rows=await pending_orders()
    if not rows: await update.message.reply_text("✅ Nu ai comenzi în așteptare."); return
    for oid,items_text,total,details in rows:
        await update.message.reply_text(order_card(oid,items_text,total,details),
          reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("✅ Confirmă",callback_data=f"oc:{oid}"),
                                              InlineKeyboardButton("❌ Respinge",callback_data=f"or:{oid}")]]))

async def anuleaza_cmd(update: Update,context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id): return
    try: oid=int(context.args[0])
    except Exception: await update.message.reply_text("Format: /anuleaza ID_COMANDĂ"); return
    res,o=await cancel_order(oid)
    if res=="ok":
        await update.message.reply_text(f"🚫 Comanda #{oid} anulată. Produsele au fost readuse în stoc.")
    elif res=="missing": await update.message.reply_text("Comandă inexistentă.")
    elif res=="settled": await update.message.reply_text("Comanda este deja decontată, nu mai poate fi anulată.")
    else: await update.message.reply_text("Doar comenzile confirmate pot fi anulate (pentru cele noi folosește butonul Respinge).")

def aggregate(orders):
    agg={}; total=0.0
    for oid,items,tot,when in orders:
        total+=float(tot or 0)
        for it in items:
            a=agg.setdefault(it["name"],[0,0.0]); a[0]+=it["qty"]; a[1]+=it["qty"]*it["price"]
    return agg,total

async def decont_cmd(update: Update,context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id): return
    orders=await unsettled_orders()
    pend=await pending_count()
    pend_txt=f"\n⏳ Comenzi încă neconfirmate: {pend}" if pend else ""
    if not orders:
        await update.message.reply_text("Nu există comenzi confirmate nedecontate."+pend_txt); return
    agg,total=aggregate(orders)
    lines=[f"• {n} × {a[0]} = {fmt(a[1])} Lei" for n,a in sorted(agg.items())]
    first,last=orders[0][3],orders[-1][3]
    text=(f"📊 DECONT\nComenzi confirmate: {len(orders)}\nDe la {fmt_date(first)} până la {fmt_date(last)}\n\n"
          +"\n".join(lines)+f"\n\n💰 TOTAL DE ÎNCASAT (cash): {fmt(total)} Lei"+pend_txt)
    cutoff=int(last.timestamp())+1
    await update.message.reply_text(text,reply_markup=InlineKeyboardMarkup(
      [[InlineKeyboardButton("✔️ Marchează ca decontat",callback_data=f"settle:{cutoff}")]]))

async def vanzari_cmd(update: Update,context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id): return
    days=0
    if context.args:
        try: days=max(0,int(context.args[0]))
        except Exception: pass
    orders=await sales_orders(days)
    title="azi" if days==0 else f"ultimele {days} zile"
    if not orders: await update.message.reply_text(f"📈 Nicio vânzare confirmată ({title})."); return
    agg,total=aggregate(orders)
    top=sorted(agg.items(),key=lambda x:-x[1][0])[:10]
    sticle=sum(a[0] for a in agg.values())
    text=(f"📈 VÂNZĂRI — {title}\nComenzi confirmate: {len(orders)}\nSticle vândute: {sticle}\n"
          f"Încasări: {fmt(total)} Lei\nComandă medie: {fmt(total/len(orders))} Lei\n\n🏆 Top produse:\n"
          +"\n".join(f"{i}. {n} × {a[0]} = {fmt(a[1])} Lei" for i,(n,a) in enumerate(top,1)))
    await update.message.reply_text(text)

async def clienti_cmd(update: Update,context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id): return
    total,buyers,repeat=await user_stats()
    await update.message.reply_text(f"👥 CLIENȚI\nAu deschis botul: {total}\nAu cumpărat (comenzi confirmate): {buyers}\nAu cumpărat de mai multe ori: {repeat}")

async def export_cmd(update: Update,context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id): return
    rows=await export_orders()
    if not rows: await update.message.reply_text("Nu există comenzi de exportat."); return
    buf=io.StringIO(); w=csv.writer(buf,delimiter=";")
    w.writerow(["ID","Data comenzii","Status","Decontată","Client","Date client","Produse","Total (Lei)","Data confirmării"])
    for oid,created,status,settled,user,details,items,total,conf in rows:
        w.writerow([oid,fmt_date(created) if created else "",status,"da" if settled else "nu",user or "",
                    (details or "").replace("\n"," | "),(items or "").replace("\n"," | "),fmt(total),fmt_date(conf) if conf else ""])
    data=io.BytesIO(("\ufeff"+buf.getvalue()).encode("utf-8")); data.name="comenzi.csv"
    await update.message.reply_document(document=data,filename="comenzi.csv",caption=f"{len(rows)} comenzi")

async def anunt_cmd(update: Update,context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id): return
    text=update.message.text.partition(" ")[2].strip()
    if not text: await update.message.reply_text("Format: /anunt textul ofertei (ex. /anunt Weekend: -10% la spumante!)"); return
    ids=await all_user_ids()
    context.bot_data["announce"]=text
    await update.message.reply_text(f"📣 PREVIZUALIZARE:\n\n{text}\n\nÎl trimit la {len(ids)} clienți?",
      reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("📤 Trimite",callback_data="bc:send"),
                                          InlineKeyboardButton("✖️ Anulează",callback_data="bc:cancel")]]))

async def admin_buttons(update: Update,context: ContextTypes.DEFAULT_TYPE):
    q=update.callback_query
    if not is_admin(q.from_user.id):
        await q.answer("Doar administratorul.",show_alert=True); return
    await q.answer()
    action,arg=q.data.split(":",1)
    if action=="oc":
        res,o,warns=await confirm_order(int(arg))
        if res=="missing": await q.edit_message_reply_markup(None); return
        if res=="already":
            await q.edit_message_reply_markup(None); await q.message.reply_text(f"Comanda #{arg} a fost deja procesată."); return
        txt=q.message.text+"\n\n✅ CONFIRMATĂ — stocul a fost actualizat."
        if warns: txt+="\n⚠️ Stoc insuficient:\n"+"\n".join(warns)
        await q.edit_message_text(txt)
        try:
            await context.bot.send_message(o["user_id"],f"✅ Comanda #{arg} a fost confirmată! Total de plată cash la primire: {fmt(o['total'])} Lei. Te contactăm pentru livrare.",
              reply_markup=InlineKeyboardMarkup([[menu_btn()]]))
        except Exception: log.warning("Nu am putut notifica clientul pentru comanda %s",arg)
    elif action=="or":
        uid=await reject_order(int(arg))
        await q.edit_message_text(q.message.text+("\n\n❌ RESPINSĂ." if uid else "\n\n(Comanda fusese deja procesată.)"))
        if uid:
            try: await context.bot.send_message(uid,f"Din păcate comanda #{arg} nu a putut fi onorată. Poți plasa o comandă nouă oricând.",
                   reply_markup=InlineKeyboardMarkup([[menu_btn()]]))
            except Exception: log.warning("Nu am putut notifica clientul pentru comanda %s",arg)
    elif action=="settle":
        n=await mark_settled(int(arg))
        await q.edit_message_text(q.message.text+f"\n\n✔️ Decontat ({n} comenzi).")
    elif action=="bc":
        text=context.bot_data.pop("announce",None)
        if arg=="cancel" or not text:
            await q.edit_message_text("Anunț anulat." if arg=="cancel" else "Anunțul a expirat. Trimite din nou /anunt."); return
        await q.edit_message_text("📤 Se trimite...")
        ok=fail=0
        kb=InlineKeyboardMarkup([[InlineKeyboardButton("🛍 Deschide magazinul",callback_data="home")]])
        for uid in await all_user_ids():
            try: await context.bot.send_message(uid,text,reply_markup=kb); ok+=1
            except Exception: fail+=1
            await asyncio.sleep(0.05)
        await q.edit_message_text(f"📣 Anunț trimis: {ok} clienți (nereușite: {fail}).")

async def post_init(app):
    await init_db(PRODUCTS)
    try:
        await app.bot.set_my_commands([BotCommand("start","🏠 Meniu principal")],scope=BotCommandScopeDefault())
        if ADMIN_ID:
            await app.bot.set_my_commands([BotCommand(c,d) for c,d in ADMIN_COMMANDS],scope=BotCommandScopeChat(ADMIN_ID))
    except Exception: log.exception("set_my_commands")

def main():
    app=Application.builder().token(BOT_TOKEN).post_init(post_init).build()
    for name,fn in [("start",start),("admin",admin),("stoc",stoc_cmd),("putin",putin_cmd),("cauta",cauta_cmd),
                    ("adauga",adauga_cmd),("stock",stock_cmd),("price",price_cmd),("foto",foto_cmd),
                    ("comenzi",comenzi_cmd),("anuleaza",anuleaza_cmd),("decont",decont_cmd),("vanzari",vanzari_cmd),
                    ("clienti",clienti_cmd),("export",export_cmd),("anunt",anunt_cmd)]:
        app.add_handler(CommandHandler(name,fn))
    app.add_handler(MessageHandler(filters.PHOTO & filters.CaptionRegex(r"(?i)^/?foto\s+\d+"),foto_photo))
    app.add_handler(CallbackQueryHandler(admin_buttons,pattern=r"^(oc|or|settle|bc):"))
    app.add_handler(CallbackQueryHandler(buttons))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND,text_message))
    app.run_polling()

if __name__=="__main__": main()
