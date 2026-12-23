import logging
from datetime import datetime
from enum import StrEnum, auto
from typing import Optional

import regex
from bs4 import BeautifulSoup, Tag
from imap_tools.message import MailMessage

from simplefin_archiver import Transaction


class TxType(StrEnum):
    INCOMING = auto()
    OUTGOING = auto()


def get_value_after_label(soup, label_text, tag_name="h2") -> str:
    label: Tag = soup.find(tag_name, string=regex.compile(rf"\s*{label_text}\s*"))
    if not label:
        raise ValueError(f"Label '{label_text}' not found in email.")

    value_tag = label.find_next_sibling()
    if not value_tag:
        raise ValueError(f"No element found after label '{label_text}'.")

    return value_tag.text.strip()


def clean_tx_id(text: str) -> str:
    # Venmo IDs were all digits; newer ones also contain letters
    if not regex.fullmatch(r"[0-9A-Za-z]+", text):
        raise ValueError(f"Not a Venmo transaction ID: {text!r}")
    return text


def get_payment_id(soup) -> str:
    try:
        return clean_tx_id(get_value_after_label(soup, "Transaction ID", "h3"))
    except ValueError:
        # settlement payouts have the ID in plain text, without headings
        match = regex.search(r"Transaction ID\s+([0-9A-Za-z]+)", soup.get_text(" "))
        if not match:
            raise
        return match.group(1)


def parse_payment_tx(email: MailMessage) -> Optional[Transaction]:
    # long subjects contain line breaks
    subject: str = " ".join(email.subject.split())
    # -- PARSE PAYEE --
    if " paid you" in subject:
        logging.info("Email identified as an incoming transaction.")
        tx_type: TxType = TxType.INCOMING
    elif subject.startswith("You paid "):
        logging.info("Email identified as an outgoing transaction.")
        tx_type: TxType = TxType.OUTGOING
    else:
        logging.info(f"Email is not a payment: {subject}")
        return None
    # regex pattern to match the payee
    if tx_type == TxType.INCOMING:
        payee_regex = r"^(.*?) paid you"
    elif tx_type == TxType.OUTGOING:
        payee_regex = r"^You paid (.+?) \p{Sc}"
    search_result: regex.Match = regex.search(payee_regex, subject)
    # if no matches, can't proceed
    if not search_result or len(search_result.groups()) != 1:
        raise Exception(f"Can't parse payee from subject: {subject} (no regex match)")
    tx_payee: str = search_result.groups()[0]

    # -- PARSE AMOUNT --
    # take out commas from numbers like '1,000.00'
    clean_subj: str = subject.replace(",", "")
    # regex pattern to match the amount
    search_result: regex.Match = regex.search(r"\$(\d{1,5}\.\d\d)", clean_subj)
    # if no matches, can't proceed
    if not search_result or len(search_result.groups()) != 1:
        raise Exception(f"Can't parse tx amount from subject: {subject} (no regex match)")
    # extract the amount from the regex string match
    try:
        tx_amount: float = float(search_result.groups()[0])
        # make incoming tx's + and outgoing ones -
        if tx_type == TxType.INCOMING:
            tx_amount = abs(tx_amount)
        elif tx_type == TxType.OUTGOING:
            tx_amount = -abs(tx_amount)
        # round to cents. Also scubs floating point errors.
        tx_amount = round(tx_amount, 2)
    except ValueError as ex:
        raise Exception(f"Could not parse transation amount from subject: {subject} ({ex})")

    # init soup cursor
    soup = BeautifulSoup(email.html, "html.parser")

    # -- PARSE DESCRIPTION --
    p_texts: list[str] = [t.text for t in soup.find_all("p")]
    try:
        i_after: int = p_texts.index("See transaction")
    except ValueError:
        raise Exception("Could not parse tx description: <p>See transaction</p> not found.")
    if i_after == 0:
        raise Exception("Could not parse tx description: 'See transaction' is the first paragraph.")
    tx_desc: str = p_texts[i_after - 1]

    # -- PARSE PAYMENT METHOD --
    pymt_method: Optional[str] = None
    if tx_type == TxType.OUTGOING:
        try:
            pymt_method = get_value_after_label(soup, "Payment Method", "h3")
        except Exception as ex:
            logging.error(f'Could not parse payment method for "{subject}": {ex}')

    # -- PARSE TRANSACTION ID --
    tx_id: str = get_payment_id(soup)

    tx = Transaction(
        id=tx_id,
        account_id=None,
        posted=datetime.combine(email.date, datetime.min.time()),
        amount=tx_amount,
        description=tx_desc,
        raw_json="Processed thru prefect",
        payee=tx_payee,
        memo=pymt_method,
    )
    logging.info(f"Payment transaction parsed: {tx}")
    return tx


def parse_transfer_tx(email: MailMessage) -> Optional[Transaction]:
    # unhappy path
    if "transfer has been initiated" not in email.subject:
        logging.info(f"Email is not a transfer: {email.subject}")
        return None
    # init soup cursor
    soup = BeautifulSoup(email.html, "html.parser")

    # -- PARSE TRANSFER AMOUNT --
    tx_amt_text: str = get_value_after_label(soup, "Transfer Amount", "h2")
    try:
        tx_amount = float(tx_amt_text.replace("$", "").replace(",", "")) * -1
    except ValueError:
        raise Exception(f"Could not parse transfer amount from {tx_amt_text}")

    # -- PARSE TRANSFER ID --
    tx_id_text: str = get_value_after_label(soup, "Transfer transaction ID", "h2")
    tx_id: str = clean_tx_id(tx_id_text)

    # -- PARSE TRANSFER DESTINATION --
    tx_dest: str = get_value_after_label(soup, "Destination", "h2")

    tx = Transaction(
        id=tx_id,
        account_id=None,
        posted=datetime.combine(email.date, datetime.min.time()),
        amount=tx_amount,
        description=f"Transfer to {tx_dest}",
        raw_json="Processed thru prefect",
        payee=tx_dest,
        memo=tx_dest,
    )
    logging.info(f"Transfer transaction parsed: {tx}")
    return tx


def email_to_tx(email: MailMessage) -> Optional[Transaction]:
    logging.info(f"-- Processing venmo email: {email.subject}. --")
    payment_tx = parse_payment_tx(email)
    if payment_tx:
        return payment_tx
    transfer_tx = parse_transfer_tx(email)
    if transfer_tx:
        return transfer_tx

    logging.info("Email not processed.")
    return None
