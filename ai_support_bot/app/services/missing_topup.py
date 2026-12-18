import re


_MISSING = r'(?:так и |до сих пор )?не (?:приш|поступ|зачис|появ|отраз|дош)\w*'
_TOPUP = re.compile(
    rf'\b(?:деньги|средства|пополнение|платеж)(?: на баланс\w*)? {_MISSING}'
    rf'|\b{_MISSING} (?:пополнение|средства|на баланс\w*)\b'
    rf'|\bна баланс\w* (?:ничего |деньги |средства )?{_MISSING}'
    r'|\b(?:пополнил[аи]?|пополнял[аи]?|пополнения)\b[^.!?]{0,55}'
    rf'(?:\b(?:баланс|он) (?:так и )?не (?:изменил|увеличил|обновил)\w*|\bденег нет|\bничего {_MISSING})'
)


def missing_topup(question: str) -> bool:
    text = ' '.join(question.casefold().replace('ё', 'е').split())
    zero_after_topup = (
        re.search(r'\bпополни(?:л[аи]?|ли)\s+баланс\b', text)
        and re.search(r'\b(?:списал\w*|ушли|сняли)\b', text)
        and re.search(r'\b(?:баланс|кабинете|аккаунте)\b[^.!?\d]{0,40}\b(?:0|ноль)\b(?![.,]\d)', text)
    )
    return bool(_TOPUP.search(text) or zero_after_topup)


_RECEIPT = r'\b(?:чек[аиу]?|выписк[аиу]|квитанци[яию])\b'
_UNAVAILABLE = r'(?:нет|не могу|не смогу|не получается|не сохранил\w*|не осталось|не выдали|не пришел)\b'


def receipt_unavailable(text: str, previous: str) -> bool:
    text = text.replace('ё', 'е')
    if re.search(rf'{_RECEIPT}[^.!?]{{0,30}}\b{_UNAVAILABLE}|\b{_UNAVAILABLE}[^.!?]{{0,35}}{_RECEIPT}', text):
        return True
    return bool(re.search(_RECEIPT, previous, re.IGNORECASE) and re.fullmatch(
        r'(?:не могу|не получается|не смогу) (?:его |ее )?(?:отправить|прикрепить|прислать|скинуть)', text,
    ))

