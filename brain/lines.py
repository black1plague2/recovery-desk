"""Fixed patient lines. The model never writes safety wording.

"hi" is Hindi in Roman letters, "hi_deva" is Devanagari. HINDI_SCRIPT=deva selects Devanagari."""

LINES = {
    "urgent": {
        "en": "This needs a nurse now. Please do not wait: if sight has suddenly dropped or the pain is severe, go to the eye hospital emergency now or call 108. A nurse from {clinic} has been alerted and will contact you.",
        "hi": "Ise turant nurse ko batana zaroori hai. Agar achanak kam dikhai dene laga hai ya aankh mein bahut tez dard hai, toh intezaar na karein. Turant aankhon ke hospital ki emergency mein jaayein ya 108 par call karein. {clinic} ki nurse ko soochna de di gayi hai. Woh aapse sampark karengi.",
        "hi_deva": "इसे तुरंत नर्स को बताना ज़रूरी है। अगर अचानक कम दिखाई देने लगा है या आँख में बहुत तेज़ दर्द है, तो इंतज़ार न करें। तुरंत आँखों के अस्पताल की इमरजेंसी में जाएँ या 108 पर कॉल करें। {clinic} की नर्स को सूचना दे दी गई है। वे आपसे संपर्क करेंगी।",
    },
    "same_day": {
        "en": "Thank you. I have shared this with the nurse. You will get a reply today before {time}. If it gets worse, such as more pain or less sight, write URGENT or call {clinic_phone}.",
        "hi": "Dhanyavaad. Maine aapki baat nurse tak pahuncha di hai. Aaj {time} se pehle aapko jawab milega. Agar taklif badhti hai, dard zyada hota hai ya kam dikhai dene lagta hai, toh URGENT likhein ya turant {clinic_phone} par call karein.",
        "hi_deva": "धन्यवाद। मैंने आपकी बात नर्स तक पहुँचा दी है। आज {time} से पहले आपको जवाब मिलेगा। अगर तकलीफ़ बढ़ती है, दर्द ज़्यादा होता है या कम दिखाई देने लगता है, तो URGENT लिखें या तुरंत {clinic_phone} पर कॉल करें।",
    },
    "not_in_sheet": {
        "en": "I can only answer questions from your aftercare sheet. I have passed this question to the nurse, who will reply today.",
        "hi": "Main sirf aapki discharge parchi se jude sawalon ke jawab de sakti hoon. Maine aapka sawal nurse ko bhej diya hai. Woh aaj aapko jawab dengi.",
        "hi_deva": "मैं सिर्फ़ आपकी डिस्चार्ज पर्ची से जुड़े सवालों के जवाब दे सकती हूँ। मैंने आपका सवाल नर्स को भेज दिया है। वे आज आपको जवाब देंगी।",
    },
    "consent": {
        "en": "Recovery Desk from {clinic} will answer questions about the aftercare sheet and pass anything about symptoms to a nurse. It does not give medical advice. Reply STOP any time to stop.",
        "hi": "{clinic} ka Recovery Desk aapki discharge parchi se jude sawalon ke jawab dega aur aankh ki kisi bhi taklif ki jaankari nurse tak pahunchayega. Yeh medical salah nahi deta hai. Sandesh band karne ke liye kabhi bhi STOP likhein.",
        "hi_deva": "{clinic} का Recovery Desk आपकी डिस्चार्ज पर्ची से जुड़े सवालों के जवाब देगा और आँख की किसी भी तकलीफ़ की जानकारी नर्स तक पहुँचाएगा। यह चिकित्सा सलाह नहीं देता है। संदेश बंद करने के लिए कभी भी STOP लिखें।",
    },
    # Language is unknown before enrol, so this line carries both languages.
    "code_not_found": {
        "en": "Please check the code on the card or call the clinic.\nKripya card par likha code dobara dekhein ya clinic ko call karein.",
    },
    "code_in_use": {
        "en": "This card is already linked to another WhatsApp number in your family. Please use that number, or call {clinic} to add this one.",
        "hi": "Yeh card aapke parivaar ke kisi aur WhatsApp number se juda hai. Kripya wahi number use karein, ya is number ko jodne ke liye {clinic} ko call karein.",
        "hi_deva": "यह कार्ड आपके परिवार के किसी और WhatsApp नंबर से जुड़ा है। कृपया वही नंबर इस्तेमाल करें, या इस नंबर को जोड़ने के लिए {clinic} को कॉल करें।",
    },
    "opted_out": {
        "en": "You will not get more messages from Recovery Desk. For any problem with the eye, call {clinic_phone}.",
        "hi": "Ab aapko Recovery Desk se aur sandesh nahi aayenge. Aankh ki kisi bhi taklif ke liye {clinic_phone} par call karein.",
        "hi_deva": "अब आपको Recovery Desk से और संदेश नहीं आएँगे। आँख की किसी भी तकलीफ़ के लिए {clinic_phone} पर कॉल करें।",
    },
}


def patient_line(key: str, lang: str = "en", *, clinic: str = "", time: str = "", clinic_phone: str = "") -> str:
    by_lang = LINES[key]
    text = by_lang.get(lang) or by_lang["en"]
    if not clinic_phone:  # no number configured: point to the clinic itself, never leave a blank
        text = (text.replace("call {clinic_phone}", "call the clinic")
                    .replace("{clinic_phone} par call karein", "clinic ko call karein")
                    .replace("{clinic_phone} पर कॉल करें", "क्लिनिक को कॉल करें"))
    return (text.replace("{clinic}", clinic)
                .replace("{time}", time)
                .replace("{clinic_phone}", clinic_phone))
