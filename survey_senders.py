#!/usr/bin/env python3
"""
One-off, read-only survey of invoice/receipt-like emails.

Runs a set of broad Gmail searches (Portuguese + English keywords), fetches
only message METADATA (From, Subject, Date, attachment filenames - never
bodies), and groups the hits by sender so you can decide which senders deserve
a filter + parser.

Reuses gmail_fetcher's OAuth setup: CLIENT_ID / CLIENT_SECRET from .env (or the
environment) and token.json (gmail.readonly scope). Python stdlib only.

    python3 survey_senders.py                 # last 18 months
    python3 survey_senders.py --months 36 --max-per-query 1000

Writes survey/senders.csv and survey/senders.md. Prints nothing sensitive
beyond sender addresses and subject lines.
"""
import argparse
import base64
import collections
import csv
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from email.utils import parseaddr

API = "https://gmail.googleapis.com/gmail/v1/users/me"
TOKEN_URL = "https://oauth2.googleapis.com/token"

# name -> Gmail query fragment. Broad on purpose; overlap is fine.
QUERIES = {
    "fatura": 'fatura OR factura OR "fatura-recibo" OR "fatura recibo" OR faturação',
    "recibo": 'recibo OR "talão" OR "comprovativo"',
    "invoice": "invoice OR receipt OR \"order confirmation\" OR \"your order\"",
    "pagamento": '"pagamento" OR "débito direto" OR "debito direto" OR "referência multibanco" OR "referencia mb" OR "MB WAY"',
    "encomenda": 'encomenda OR "nota de encomenda" OR "confirmação de compra"',
    "subscription": 'subscription OR subscrição OR assinatura OR renewal OR renovação',
    "statement": 'extrato OR "statement" OR "aviso de lançamento" OR "movimentos"',
    "pdf_attachment": "has:attachment filename:pdf",
}

# Hints for a first-pass category guess from the sender domain / subject.
CATEGORY_HINTS = [
    ("groceries", r"continente|pingo|lidl|auchan|aldi|minipreco|mercadona|intermarche|el ?corte"),
    ("fuel/car", r"repsol|galp|bp\.|prio|cepsa|via ?verde|brisa|ascendi|portagens|oficina|seguro auto"),
    ("utilities", r"edp|endesa|goldenergy|iberdrola|galp ?power|epal|aguas|água|gas|luz|energia|smas"),
    ("telecom", r"meo|nos\.|vodafone|nowo|digi|altice"),
    ("insurance", r"fidelidade|ageas|allianz|tranquilidade|generali|ok ?teleseguros|zurich|multicare|medis"),
    ("health", r"cuf|luz ?saude|lusiadas|farmacia|wells|trofa|hospital|clinica"),
    ("subscriptions", r"netflix|spotify|apple|google|disney|hbo|max\.com|youtube|amazon ?prime|icloud|github|openai|anthropic|microsoft"),
    ("shopping", r"amazon|worten|fnac|ikea|leroy|decathlon|zara|aliexpress|temu|shein|kuantokusta|pcdiga|radio ?popular"),
    ("food/delivery", r"uber ?eats|glovo|bolt ?food|too ?good|restaurante"),
    ("transport", r"uber|bolt|cp\.pt|comboios|tap|ryanair|easyjet|carris|metro|navegante|flixbus"),
    ("finance/bank", r"millennium|bcp|cgd|caixa|santander|novobanco|novo ?banco|activobank|moey|revolut|wise|paypal|bankinter|ctt|unicre"),
    ("government/tax", r"portaldasfinancas|at\.gov|autoridade tributaria|seg-social|seguranca social|e-fatura"),
    ("education/kids", r"escola|colegio|creche|ATL|universidade"),
]


def load_env(path=".env"):
    if not os.path.exists(path):
        return
    for line in open(path):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def access_token(token_file):
    tok = json.load(open(token_file))
    refresh = tok.get("refresh_token")
    if not refresh:
        sys.exit(f"{token_file} has no refresh_token; re-run auth_helper.py")
    data = urllib.parse.urlencode({
        "client_id": os.environ["CLIENT_ID"],
        "client_secret": os.environ["CLIENT_SECRET"],
        "refresh_token": refresh,
        "grant_type": "refresh_token",
    }).encode()
    with urllib.request.urlopen(urllib.request.Request(TOKEN_URL, data=data)) as r:
        return json.load(r)["access_token"]


def get(token, path, params=None):
    url = f"{API}/{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params, doseq=True)
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 503) and attempt < 4:
                time.sleep(2 ** attempt)
                continue
            raise


def list_ids(token, query, limit):
    ids, page = [], None
    while len(ids) < limit:
        params = {"q": query, "maxResults": min(500, limit - len(ids))}
        if page:
            params["pageToken"] = page
        res = get(token, "messages", params)
        ids += [m["id"] for m in res.get("messages", [])]
        page = res.get("nextPageToken")
        if not page:
            break
    return ids


def attachment_names(payload):
    out, stack = [], [payload]
    while stack:
        p = stack.pop()
        if p.get("filename"):
            out.append(p["filename"])
        stack += p.get("parts", []) or []
    return out


def guess_category(text):
    for cat, pat in CATEGORY_HINTS:
        if re.search(pat, text, re.I):
            return cat
    return ""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--months", type=int, default=18)
    ap.add_argument("--max-per-query", type=int, default=500)
    ap.add_argument("--token-file", default=os.environ.get("TOKEN_FILE", "./token.json"))
    ap.add_argument("--out", default="survey")
    args = ap.parse_args()

    load_env()
    for k in ("CLIENT_ID", "CLIENT_SECRET"):
        if k not in os.environ:
            sys.exit(f"{k} not set (put it in .env)")
    token = access_token(args.token_file)

    window = f"newer_than:{args.months}m -in:chats -category:promotions"
    msg_queries = collections.defaultdict(set)
    for name, q in QUERIES.items():
        ids = list_ids(token, f"({q}) {window}", args.max_per_query)
        print(f"{name:15s} {len(ids):5d} messages", file=sys.stderr)
        for i in ids:
            msg_queries[i].add(name)

    print(f"{len(msg_queries)} unique messages; fetching metadata...", file=sys.stderr)
    senders = {}
    for n, (mid, qs) in enumerate(msg_queries.items(), 1):
        # format=full is needed to see attachment filenames; we only read headers and part names.
        m = get(token, f"messages/{mid}", {"format": "full", "fields": "id,internalDate,payload(headers,filename,parts(filename,parts(filename,parts(filename))))"})
        hdr = {h["name"].lower(): h["value"] for h in m["payload"].get("headers", [])}
        name, addr = parseaddr(hdr.get("from", ""))
        addr = addr.lower()
        s = senders.setdefault(addr, {
            "address": addr, "domain": addr.split("@")[-1], "name": name, "count": 0,
            "with_pdf": 0, "queries": collections.Counter(), "subjects": collections.Counter(),
            "first": None, "last": None, "attach_examples": set(),
        })
        s["count"] += 1
        s["queries"].update(qs)
        subj = re.sub(r"\d[\d\s./-]{3,}", "#", hdr.get("subject", ""))[:90]  # collapse invoice numbers/dates
        s["subjects"][subj] += 1
        files = attachment_names(m["payload"])
        if any(f.lower().endswith(".pdf") for f in files):
            s["with_pdf"] += 1
        for f in files[:2]:
            if len(s["attach_examples"]) < 3:
                s["attach_examples"].add(re.sub(r"\d{3,}", "#", f))
        ts = time.strftime("%Y-%m-%d", time.gmtime(int(m["internalDate"]) / 1000))
        s["first"] = min(filter(None, [s["first"], ts]))
        s["last"] = max(filter(None, [s["last"], ts]))
        if n % 100 == 0:
            print(f"  {n}/{len(msg_queries)}", file=sys.stderr)

    rows = sorted(senders.values(), key=lambda s: -s["count"])
    os.makedirs(args.out, exist_ok=True)
    with open(f"{args.out}/senders.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["address", "domain", "name", "count", "with_pdf", "first", "last",
                    "category_guess", "queries", "top_subjects", "attachment_examples"])
        for s in rows:
            w.writerow([s["address"], s["domain"], s["name"], s["count"], s["with_pdf"], s["first"], s["last"],
                        guess_category(f'{s["domain"]} {s["name"]}'),
                        "; ".join(q for q, _ in s["queries"].most_common()),
                        " | ".join(t for t, _ in s["subjects"].most_common(3)),
                        " | ".join(sorted(s["attach_examples"]))])

    with open(f"{args.out}/senders.md", "w") as f:
        f.write(f"# Invoice/receipt sender survey (last {args.months} months)\n\n")
        f.write(f"{len(msg_queries)} messages from {len(rows)} senders.\n\n")
        f.write("| # | Sender | Msgs | PDF | Span | Guess | Typical subject |\n|---|---|---|---|---|---|---|\n")
        for i, s in enumerate(rows[:150], 1):
            subj = s["subjects"].most_common(1)[0][0].replace("|", "/")
            f.write(f'| {i} | {s["name"] or s["domain"]} `{s["address"]}` | {s["count"]} | {s["with_pdf"]} | '
                    f'{s["first"]} → {s["last"]} | {guess_category(s["domain"] + " " + s["name"])} | {subj} |\n')
    print(f"wrote {args.out}/senders.csv and {args.out}/senders.md", file=sys.stderr)


if __name__ == "__main__":
    main()
