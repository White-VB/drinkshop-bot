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
