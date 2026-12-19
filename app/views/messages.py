"""VIEW layer for Telegram. Names and units are added here, after any model text."""
EMERGENCY = {
    "en": "If this is an emergency, call 995.",
    "zh": "如遇紧急情况，请拨打 995。",
    "ms": "Jika ini kecemasan, hubungi 995.",
    "ta": "இது அவசரநிலை என்றால், 995 ஐ அழைக்கவும்.",
}
T = {
    "en": {"hi": "Hello {name},", "ok": "I'm OK", "help": "I need help",
           "body": "It will be dangerously hot near your home from about {time}. Drink water, rest, and go to {place} before then.",
           "noplace": "It will be dangerously hot near your home from about {time}. Drink water and rest in the shade or the coolest room.",
           "walk": "{place}: about {min} min walk ({m} m).", "bus": "{place} is about {min} min on foot. Please take a bus; the map shows how.",
           "opens": "It opens at {opens}.", "reply": "Please tap a button so we know you are safe.",
           "reminder": "Reminder: we have not heard from you. Are you OK?",
           "ack_ok": "Thank you. Stay cool and drink water.", "ack_help": "We are finding someone to check on you now."},
    "zh": {"hi": "{name}，您好！", "ok": "我没事", "help": "我需要帮助",
           "body": "您家附近从 {time} 左右开始会非常炎热。请多喝水、多休息，并在此之前前往 {place}。",
           "noplace": "您家附近从 {time} 左右开始会非常炎热。请多喝水，在阴凉处或最凉快的房间休息。",
           "walk": "{place}：步行约 {min} 分钟（{m} 米）。", "bus": "步行到 {place} 约需 {min} 分钟，建议乘巴士，请看地图。",
           "opens": "开放时间：{opens}。", "reply": "请按一个按钮，让我们知道您平安。",
           "reminder": "提醒：我们还没有收到您的回复。您还好吗？",
           "ack_ok": "谢谢您。请保持凉爽，多喝水。", "ack_help": "我们正在找人去看望您。"},
    "ms": {"hi": "Salam {name},", "ok": "Saya OK", "help": "Saya perlu bantuan",
           "body": "Cuaca dekat rumah anda akan menjadi sangat panas dari kira-kira {time}. Minum air, berehat, dan pergi ke {place} sebelum itu.",
           "noplace": "Cuaca dekat rumah anda akan menjadi sangat panas dari kira-kira {time}. Minum air dan berehat di tempat teduh atau bilik paling sejuk.",
           "walk": "{place}: kira-kira {min} minit berjalan kaki ({m} m).", "bus": "{place} kira-kira {min} minit berjalan kaki. Sila naik bas; lihat peta.",
           "opens": "Dibuka pada {opens}.", "reply": "Sila tekan satu butang supaya kami tahu anda selamat.",
           "reminder": "Peringatan: kami belum menerima jawapan anda. Adakah anda OK?",
           "ack_ok": "Terima kasih. Kekal sejuk dan minum air.", "ack_help": "Kami sedang mencari seseorang untuk menjenguk anda."},
    "ta": {"hi": "வணக்கம் {name},", "ok": "நான் நலம்", "help": "எனக்கு உதவி தேவை",
           "body": "சுமார் {time} முதல் உங்கள் வீட்டின் அருகே மிகவும் வெப்பமாக இருக்கும். தண்ணீர் குடியுங்கள், ஓய்வெடுங்கள், அதற்கு முன் {place} செல்லுங்கள்.",
           "noplace": "சுமார் {time} முதல் உங்கள் வீட்டின் அருகே மிகவும் வெப்பமாக இருக்கும். தண்ணீர் குடித்து, நிழலில் அல்லது குளிர்ந்த அறையில் ஓய்வெடுங்கள்.",
           "walk": "{place}: நடந்து சுமார் {min} நிமிடங்கள் ({m} மீ).", "bus": "{place} நடந்து சுமார் {min} நிமிடங்கள். பேருந்தில் செல்லுங்கள்; வரைபடத்தைப் பார்க்கவும்.",
           "opens": "திறக்கும் நேரம்: {opens}.", "reply": "நீங்கள் பாதுகாப்பாக இருப்பதை அறிய ஒரு பொத்தானை அழுத்தவும்.",
           "reminder": "நினைவூட்டல்: உங்களிடமிருந்து பதில் வரவில்லை. நலமாக இருக்கிறீர்களா?",
           "ack_ok": "நன்றி. குளிர்ச்சியாக இருங்கள், தண்ணீர் குடியுங்கள்.", "ack_help": "உங்களைப் பார்க்க ஒருவரை அனுப்ப ஏற்பாடு செய்கிறோம்."},
}


def finish(text: str, lang: str = "en", drill: bool = False) -> str:
    """Every outgoing message passes through here, so every one carries the 995 line."""
    return ("[DRILL] " if drill else "") + text + "\n\n" + EMERGENCY[lang]


def body(lang, time, place=None) -> str:
    return T[lang]["body" if place else "noplace"].format(time=time, place=place)


def alert(name, lang, body_text, route, drill=False) -> str:
    t = T[lang]
    lines = [t["hi"].format(name=name), body_text]
    if route:
        key = "walk" if "travelmode=walking" in route.link else "bus"
        lines.append(t[key].format(place=route.place, min=route.minutes, m=route.metres))
        if route.opens_at:
            lines.append(t["opens"].format(opens=route.opens_at))
        if route.steps and lang == "en":
            lines.append(route.steps)
        lines.append(route.link)
    return finish("\n".join(lines + [t["reply"]]), lang, drill)


def simple(key, lang, drill=False) -> str:
    return finish(T[lang][key], lang, drill)


def reply_buttons(lang, alert_id):
    return [(T[lang]["ok"], f"ok:{alert_id}"), (T[lang]["help"], f"help:{alert_id}")]


def offer(task, address) -> str:  # no name or unit until a volunteer accepts
    why = "asked for help" if task.reason == "need_help" else "have not replied to a heat alert"
    return finish(f"Can you check on a resident at {address}? They {why}.", drill=task.drill)


def accepted(task, resident, address) -> str:
    return finish(f"Thank you. Please check on {resident.name}, {address}, {resident.unit}.", drill=task.drill)


def officer(task, resident, address) -> str:
    return finish(f"Task {task.id}: no volunteer has accepted. Please phone or visit "
                  f"{resident.name}, {address}, {resident.unit} ({task.reason}).", drill=task.drill)


def caregiver(event, name, drill=False) -> str:
    return finish({
        "copy": "{n} has been sent a heat alert for today.",
        "undelivered": "We could not deliver a heat alert to {n}. Please contact them now.",
        "no_reply": "{n} has not replied to a heat alert for 30 minutes. Please contact them.",
        "help": "{n} asked for help. We are looking for a volunteer nearby.",
        "no_volunteer": "No volunteer is available yet to check on {n}. The CC duty officer has been alerted.",
    }[event].format(n=name), drill=drill)
