import json
import html
import os
import re
import time
import hmac
import hashlib
import base64
import urllib.parse

import boto3

# Shared with trades — must match trades' IDENTITY_SECRET env var so we can
# verify the handoff token trades mints. Set in the Lambda console.
IDENTITY_SECRET = os.environ.get("IDENTITY_SECRET", "")

# SES: same sender pattern as the other functions.
SES_SENDER = "agent@agent.graciagroup.com"
SES_REPLY_TO = "cgracia@rainmakersecurities.com"
BID_NOTIFY_TO = "cgracia@rainmakersecurities.com"


def _q(event, key):
    """Read a query-string param from a Lambda Function URL (payload v2)."""
    return (event.get("queryStringParameters") or {}).get(key)


def _lookup_pricing(company_id):
    """Read directory_companies.json (small) and return the pricing entry for
    this company_id, or {} on any miss. Never raises."""
    if not company_id:
        return {}
    try:
        s3 = boto3.client("s3")
        obj = s3.get_object(Bucket="full-pipeline-cache", Key="directory_companies.json")
        data = json.loads(obj["Body"].read().decode("utf-8"))
        return (data.get("pricing") or {}).get(str(company_id)) or {}
    except Exception:
        return {}


# RMS Restricted companies: list built daily by daily-brief from the Pipeline company field.
_RESTRICTED_CACHE = {"ts": 0.0, "ids": set(), "names": set()}


def _is_restricted(company_id, company_name):
    """True when this company is RMS Restricted. An unreadable list keeps the last one."""
    c = _RESTRICTED_CACHE
    if time.time() - c["ts"] > 600:
        c["ts"] = time.time()
        try:
            obj = boto3.client("s3").get_object(Bucket="full-pipeline-cache", Key="restricted-issuers.json")
            rows = json.loads(obj["Body"].read().decode("utf-8")).get("companies") or []
            c["ids"] = {str(r.get("id")) for r in rows}
            c["names"] = {str(r.get("name") or "").strip().lower() for r in rows if r.get("name")}
        except Exception as e:
            print(f"restricted: list not read ({type(e).__name__})")
    return (str(company_id or "").strip() in c["ids"]
            or str(company_name or "").strip().lower() in c["names"])


def _restricted_page(name):
    who = html.escape(name) if name else "This company"
    return {
        "statusCode": 200,
        "headers": {"Content-Type": "text/html; charset=utf-8", "X-Robots-Tag": "noindex, nofollow"},
        "body": ('<!doctype html><html lang="en"><head><meta charset="utf-8">'
                 '<meta name="viewport" content="width=device-width, initial-scale=1">'
                 "<title>Restricted | Gracia Group</title>"
                 '<link rel="stylesheet" href="https://s3.us-east-1.amazonaws.com/main.css/master.css"></head>'
                 '<body><div style="max-width:560px;margin:60px auto;padding:24px;text-align:center">'
                 f"<h1>{who} is restricted.</h1>"
                 "<p>Rainmaker Securities does not trade this company, so bids and offers can&rsquo;t be accepted.</p>"
                 '<p><a href="https://trades.graciagroup.com/">View live indications</a></p>'
                 "</div></body></html>"),
    }


def _lookup_holders(company_name):
    """Read holder_counts.json and return the holder count for this company name
    (case-insensitive), or None on any miss. Never raises."""
    if not company_name:
        return None
    try:
        s3 = boto3.client("s3")
        obj = s3.get_object(Bucket="full-pipeline-cache", Key="holder_counts.json")
        data = json.loads(obj["Body"].read().decode("utf-8"))
        counts = data.get("counts") or {}
        target = company_name.strip().lower()
        for name, n in counts.items():
            if name.strip().lower() == target:
                return n
        return None
    except Exception:
        return None


def _lookup_buy_interest(company_name):
    """Read interest_people.json and return the number of buy-interest people
    for this company name (case-insensitive), or None on any miss. Never raises."""
    if not company_name:
        return None
    try:
        s3 = boto3.client("s3")
        obj = s3.get_object(Bucket="full-pipeline-cache", Key="interest_people.json")
        data = json.loads(obj["Body"].read().decode("utf-8"))
        buy = data.get("buy") or {}
        target = company_name.strip().lower()
        for name, ids in buy.items():
            if name.strip().lower() == target and isinstance(ids, list):
                return len(ids)
        return None
    except Exception:
        return None


def _resolve_company_by_name(name):
    """Anonymous entry: given a company NAME, find its directory entry.
    Returns (company_id, display_name, pricing_entry) or ("", name, {}).
    Case-insensitive match against the pricing map's stored names. Never raises."""
    if not name:
        return "", "", {}
    try:
        s3 = boto3.client("s3")
        obj = s3.get_object(Bucket="full-pipeline-cache", Key="directory_companies.json")
        data = json.loads(obj["Body"].read().decode("utf-8"))
        pricing = data.get("pricing") or {}
        target = name.strip().lower()
        for cid, entry in pricing.items():
            if (entry.get("name") or "").strip().lower() == target:
                return str(cid), entry.get("name") or name, entry
        return "", name, {}
    except Exception:
        return "", name, {}


# Valuation shorthand -> multiplier. Copied from deal-update-form's parse_valuation.
_VAL_SUFFIX = {
    "": 1, "k": 1e3, "thousand": 1e3,
    "m": 1e6, "mm": 1e6, "mn": 1e6, "mil": 1e6, "million": 1e6,
    "b": 1e9, "bn": 1e9, "bil": 1e9, "billion": 1e9,
    "t": 1e12, "tn": 1e12, "trillion": 1e12,
}


def parse_valuation(raw):
    """Flexible valuation input ("1B", "$1.5B", "750m", "$150,000,000") -> dollars, or None.
    A bare number under 1,000 means billions ("43" -> $43B); 1,000,000+ means dollars;
    1,000-999,999 is ambiguous and unreadable.
    Anything under $1M is treated as unparseable (a company valuation, not a price)."""
    if raw in (None, ""):
        return None
    s = str(raw).strip().lower().replace("$", "").replace(",", "").replace(" ", "")
    m = re.fullmatch(r"(\d+(?:\.\d*)?|\.\d+)([a-z]*)", s)
    if not m or m.group(2) not in _VAL_SUFFIX:
        return None
    num = float(m.group(1))
    if m.group(2) == "":
        if num < 1000:
            num *= 1e9
        elif num < 1_000_000:
            return None
    val = num * _VAL_SUFFIX[m.group(2)]
    return round(val, 2) if val >= 1_000_000 else None


def fmt_valuation(val):
    """Dollars -> "$1B" / "$750M" / "$1.25B". Empty string when missing."""
    if val in (None, ""):
        return ""
    try:
        f = float(str(val).replace(",", ""))
    except (ValueError, TypeError):
        return str(val)
    for div, suf in ((1e12, "T"), (1e9, "B"), (1e6, "M"), (1e3, "K")):
        if abs(f) >= div:
            n = f"{round(f / div, 2):.2f}".rstrip("0").rstrip(".")
            return f"${n}{suf}"
    return f"${f:,.0f}"


def _valid_email(s):
    """Very light email sanity check."""
    s = (s or "").strip()
    return "@" in s and "." in s.split("@")[-1] and len(s) >= 6


def _method(event):
    """HTTP method from a Function URL (payload v2) event."""
    return (((event.get("requestContext") or {}).get("http") or {}).get("method")
            or event.get("httpMethod") or "GET").upper()


def _verify_handoff_token(token):
    """Reverse of trades' _make_handoff_token:
      base64url(email|exp|sig), sig = HMAC-SHA256(IDENTITY_SECRET, "email|exp").
    Returns the verified email if the signature is valid AND not expired, else None.
    Never raises."""
    if not IDENTITY_SECRET or not token:
        return None
    try:
        decoded = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)).decode()
        email, exp, sig = decoded.rsplit("|", 2)
        expected = hmac.new(IDENTITY_SECRET.encode(), f"{email}|{exp}".encode(),
                            hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, sig):
            return None
        if int(exp) < int(time.time()):
            return None
        return email
    except Exception:
        return None


def _json_response(status, obj):
    return {
        "statusCode": status,
        "headers": {"Content-Type": "application/json", "X-Robots-Tag": "noindex, nofollow"},
        "body": json.dumps(obj),
    }


def _send_bid_email(email, company_id, company_name, gross, min_size, max_size,
                    structure, source="logged-in", submitter_name="", side="buy",
                    deal_id="", deal_px="", valuation=None):
    """Email the bid or offer to Chad. No Pipeline write yet — this is the safe first step."""
    ses = boto3.client("ses", region_name="us-east-1")
    struct_txt = structure[0] if structure else "(none)"
    _word = "offer" if side == "sell" else "bid"
    if gross is not None:
        subject = f"New web {_word}: {company_name} @ ${gross}/sh"
    else:
        subject = f"New web {_word}: {company_name} @ {fmt_valuation(valuation)} valuation"
    if source == "anonymous":
        who = f"Anonymous lead: {submitter_name} <{email}>"
    else:
        who = f"Logged-in user: {email}"
    body = (
        f"A firm {'sell offer' if side == 'sell' else 'buy bid'} was submitted through the web-bid page.\n\n"
        f"Company:      {company_name} (id {company_id})\n"
        f"Bidder:       {who}\n"
        + (f"Gross price:  ${gross}/share\n" if gross is not None else "")
        + (f"Valuation:    {fmt_valuation(valuation)}\n" if valuation is not None else "")
        + f"Min size:     ${min_size}\n"
        f"Max size:     ${max_size}\n"
        f"Structure:    {struct_txt}\n"
        + (f"In response:  deal {deal_id}"
           + (f" @ ${deal_px}/share" if deal_px else "") + "\n"
           if deal_id else "")
        + "\n"
        f"(No Pipeline deal was created — this is the email-only step.)\n"
    )
    ses.send_email(
        Source=SES_SENDER,
        Destination={"ToAddresses": [BID_NOTIFY_TO]},
        ReplyToAddresses=[SES_REPLY_TO],
        Message={
            "Subject": {"Data": subject},
            "Body": {"Text": {"Data": body}},
        },
    )


def _handle_post(event):
    """Process a submitted bid. Requires a valid handoff token (sso)."""
    _side = (_q(event, "side") or "").strip().lower()
    _side = "sell" if _side == "sell" else "buy"
    raw = event.get("body") or "{}"
    if event.get("isBase64Encoded"):
        try:
            raw = base64.b64decode(raw).decode("utf-8")
        except Exception:
            return _json_response(400, {"ok": False, "error": "Bad request."})
    try:
        data = json.loads(raw)
    except Exception:
        return _json_response(400, {"ok": False, "error": "Bad request."})

    # Identity: either a valid handoff token (logged-in trades user) OR a
    # submitted first name + email (anonymous lead arriving from an email link).
    email = _verify_handoff_token(data.get("sso") or "")
    submitter_name = ""
    source = "logged-in"
    if not email:
        submitter_name = str(data.get("submitter_name") or "").strip()
        submitter_email = str(data.get("submitter_email") or "").strip()
        if not submitter_name:
            return _json_response(400, {"ok": False, "error": "Please enter your first name."})
        if not _valid_email(submitter_email):
            return _json_response(400, {"ok": False, "error": "Please enter a valid email."})
        email = submitter_email
        source = "anonymous"

    _gross_raw = data.get("gross")
    try:
        gross = float(_gross_raw) if _gross_raw not in (None, "") else None
        min_size = float(data.get("min_size"))
        max_size = float(data.get("max_size"))
    except (TypeError, ValueError):
        return _json_response(400, {"ok": False, "error": "Invalid numbers."})

    structure = data.get("structure") or []
    if isinstance(structure, str):
        structure = [structure]
    allowed = {"Direct", "Fund", "Forward"}
    structure = [s for s in structure if s in allowed]

    company_id = str(data.get("company_id") or "")
    company_name = str(data.get("company_name") or "")

    if gross is not None and not (gross > 0):
        gross = None
    _val_raw = str(data.get("valuation") or "").strip()
    valuation = parse_valuation(_val_raw)
    if gross is None and _val_raw and valuation is None:
        return _json_response(400, {"ok": False, "error": "Couldn't read that valuation. Try 43B or 750M."})
    if gross is None and valuation is None:
        return _json_response(400, {"ok": False, "error": "Enter either a price per share or a valuation."})
    if not (min_size > 0):
        return _json_response(400, {"ok": False, "error": "Min size must be greater than 0."})
    if not (max_size > 0):
        return _json_response(400, {"ok": False, "error": "Max size must be greater than 0."})
    if min_size > max_size:
        return _json_response(400, {"ok": False, "error": "Min size must be <= max size."})
    if not structure:
        return _json_response(400, {"ok": False, "error": "Select a structure."})
    if len(structure) > 1:
        return _json_response(400, {"ok": False, "error": "Select only one structure."})
    if not company_id:
        return _json_response(400, {"ok": False, "error": "Missing company."})
    if _is_restricted(company_id, company_name):
        return _json_response(400, {"ok": False, "error": "This company is restricted. Rainmaker Securities does not trade it."})

    _resp_deal_id = (_q(event, "deal_id") or "").strip()
    _resp_px = (_q(event, "px") or "").strip()
    try:
        _send_bid_email(email, company_id, company_name, gross, min_size, max_size,
                        structure, source=source, submitter_name=submitter_name, side=_side,
                        deal_id=_resp_deal_id, deal_px=_resp_px, valuation=valuation)
    except Exception as e:
        return _json_response(500, {"ok": False, "error": "Could not send. Try again."})

    return _json_response(200, {"ok": True})


def _render_page(event):
    company_id = _q(event, "bid") or ""
    company_name = _q(event, "name") or ""
    sso = _q(event, "sso") or ""
    company_param = _q(event, "company") or ""
    side = "sell" if (_q(event, "side") or "").strip().lower() == "sell" else "buy"
    is_sell = (side == "sell")
    word = "offer" if is_sell else "bid"
    Word = "Offer" if is_sell else "Bid"
    _deal_id = (_q(event, "deal_id") or "").strip()
    try:
        _deal_px = float((_q(event, "px") or "").replace(",", "").replace("$", ""))
        if not (_deal_px > 0):
            _deal_px = None
    except (ValueError, TypeError):
        _deal_px = None

    # Identity: a VALID handoff token means logged-in; otherwise anonymous.
    _verified_email = _verify_handoff_token(sso)
    is_anonymous = _verified_email is None

    # A numeric name= or company= means someone passed a company_id — treat it as one.
    if not company_id and company_name.strip().isdigit():
        company_id = company_name.strip()
        company_name = ""
    if not company_id and company_param.strip().isdigit():
        company_id = company_param.strip()
        company_param = ""

    # Anonymous entry via ?company=Name (no id): resolve name -> directory entry
    # so we still get pricing + the correct display name.
    if company_param and not company_id:
        rid, rname, _ = _resolve_company_by_name(company_param)
        company_id = rid or company_id
        company_name = rname or company_param
    elif company_name and not company_id:
        rid, rname, _ = _resolve_company_by_name(company_name)
        company_id = rid or company_id
        company_name = rname or company_name

    # ID without a name (numeric entry above, or a bare ?bid=ID link):
    # recover the display name from the directory pricing map.
    if company_id and not company_name:
        company_name = ((_lookup_pricing(company_id) or {}).get("name") or "").strip()

    if _is_restricted(company_id, company_name):
        return _restricted_page(company_name)

    safe_name = html.escape(company_name) if company_name else "this company"
    safe_id = html.escape(company_id)
    safe_sso = html.escape(sso)

    # Market-price nudge (from directory_companies.json). Rounded, vague label,
    # shown only when a market reference exists.
    _pricing = _lookup_pricing(company_id)
    _market = _pricing.get("market")
    if _deal_px:
        _market_html = (
            f'<div style="flex:0 0 auto;font-size:12px;color:var(--text-secondary);'
            f'line-height:1.35;padding-top:2px;">'
            f'<span style="color:var(--ink);font-weight:600;">'
            f'Live {"bid" if is_sell else "offer"} at ${_deal_px:,.2f}/share</span><br>'
            f'{"Asks above the bid may be ignored." if is_sell else "Bids below the ask may be ignored."}</div>'
        )
    elif _market:
        _market_html = (
            f'<div style="flex:0 0 auto;font-size:12px;color:var(--text-secondary);'
            f'line-height:1.35;padding-top:2px;">'
            f'<span style="color:var(--ink);font-weight:600;">Market ~${round(float(_market)):,}/share</span><br>'
            f'{"Asks well above market may be ignored." if is_sell else "Below-market bids may be ignored."}</div>'
        )
    else:
        _market_html = ""

    # Last-round data for the live implied-valuation readout (JS computes on input).
    # lr_val is in BILLIONS (0.9 = $900M).
    _lr_pps = _pricing.get("lr_pps")
    _lr_val = _pricing.get("lr_val")
    _val_pps_js = float(_lr_pps) if isinstance(_lr_pps, (int, float)) else 0
    _val_lrv_js = float(_lr_val) if isinstance(_lr_val, (int, float)) else 0

    # Anonymous contact fields (side by side) — shown only when no valid logged-in token.
    if is_anonymous:
        _contact_html = (
            '<div class="row" style="margin-top:18px;">'
            '<div><div class="fieldlabel">Your first name</div>'
            '<input id="submitter_name" type="text" placeholder="First name"></div>'
            '<div><div class="fieldlabel">Your email</div>'
            '<input id="submitter_email" type="email" placeholder="you@example.com"></div>'
            '</div>'
        )
    else:
        _contact_html = ""

    # Holder count (from holder_counts.json, keyed by company name). Buy side only —
    # a seller cares about demand, not how many other holders exist.
    if _deal_id:
        _px_txt = f" at ${_deal_px:,.2f}/share" if _deal_px else ""
        _holder_line = (
            f"You're responding to a live {'bid' if is_sell else 'offer'} on {safe_name}"
            f"{_px_txt}. Submit your firm {word} below."
        )
    elif is_sell:
        _buyers = _lookup_buy_interest(company_name)
        if _buyers and _buyers > 0:
            _holder_line = (
                f"<strong>{_buyers:,} buyers</strong> in our network are actively "
                f"looking at {safe_name}. Send us your firm ask and we'll show it to them."
            )
        else:
            _holder_line = (
                f"We don't currently have a live bid on {safe_name}. Send us your firm ask "
                f"and we'll circulate it to buyers in our network."
            )
    else:
        _holders = _lookup_holders(company_name)
        if _holders and _holders > 0:
            _holder_line = (
                f"We don't currently have an active seller for {safe_name}, but "
                f"<strong>{_holders:,} holders</strong> in our system have shares. "
                f"Send your firm bid and we'll let you know if any of them accept it."
            )
        else:
            _holder_line = (
                f"We don't currently have an active seller for {safe_name}, but we're in touch "
                f"with holders. Send your firm bid and we'll let you know if any of them accept it."
            )

    is_anon_js = "true" if is_anonymous else "false"

    page = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<title>Place {'an Offer' if is_sell else 'a Bid'} — {safe_name}</title>
<link rel="stylesheet" href="https://s3.us-east-1.amazonaws.com/main.css/master.css">
<style>
  /* Only local layout not covered by master.css — colors/fonts/inputs/buttons
     all inherit from master.css design tokens. */
  * {{ box-sizing: border-box; }}
  body {{ padding: 24px; }}
  .card {{ max-width: 560px; margin: 24px auto; padding: 32px; }}
  .card h1 {{ font-size: 22px; margin: 0 0 4px; }}
  .sub {{ color: var(--text-secondary); margin: 0 0 24px; font-size: 14px; }}
  .hint {{ font-weight: 400; color: var(--text-muted); font-size: 12px; }}
  .fieldlabel {{ display: block; font-weight: 600; color: var(--text-secondary); margin: 18px 0 6px; font-size: 13px; }}
  .row {{ display: flex; gap: 12px; }}
  .row > div {{ flex: 1; }}
  .struct {{ display: flex; gap: 16px; margin-top: 6px; }}
  .pv {{ display: grid; grid-template-columns: 45% 1fr 45%; column-gap: 8px;
         grid-template-areas: "pl . vl" "pi or vi" "pr . vr"; }}
  .pv-pl {{ grid-area: pl; }} .pv-pi {{ grid-area: pi; }} .pv-pr {{ grid-area: pr; }}
  .pv-vl {{ grid-area: vl; }} .pv-vi {{ grid-area: vi; }} .pv-vr {{ grid-area: vr; }}
  .pv input {{ width: 100%; }}
  .pv-or {{ grid-area: or; align-self: center; text-align: center; font-weight: 700; font-size: 16px; color: var(--ink); }}
  @media (max-width: 519px) {{
    .pv {{ grid-template-columns: 1fr; grid-template-areas: "pl" "pi" "pr" "or" "vl" "vi" "vr"; }}
    .pv-or {{ margin-top: 14px; }}
  }}
  #submitBtn {{ width: 100%; margin-top: 28px; padding: 14px; font-size: 15px; font-weight: 600; }}
  .overlay {{
    display: none; position: fixed; inset: 0; background: rgba(20,24,29,0.5);
    align-items: center; justify-content: center;
  }}
  .overlay.show {{ display: flex; }}
  .modal {{ background: var(--surface); border-radius: var(--radius-lg); max-width: 400px; padding: 32px; text-align: center; box-shadow: var(--shadow); }}
  .modal h2 {{ margin: 0 0 8px; font-size: 18px; color: var(--ink); }}
  .modal p {{ color: var(--text-secondary); margin: 0; }}
</style>
</head>
<body>
  <div class="card">
    <h1>{'Offer to Sell' if is_sell else 'Bid for'} {safe_name}</h1>
    <p class="sub">{_holder_line}</p>

    <div class="pv">
      <div class="fieldlabel pv-pl">Gross price per share <span class="hint">(USD)</span></div>
      <input id="gross" class="pv-pi" type="number" step="0.01" min="0" placeholder="e.g. 45.00">
      <div class="pv-pr">
        <div id="impliedVal" style="font-size:12px;color:var(--text-secondary);margin-top:6px;display:none;"></div>
        <div style="margin-top:6px;">{_market_html}</div>
      </div>
      <div class="pv-or">OR</div>
      <div class="fieldlabel pv-vl">Valuation <span class="hint">(USD)</span></div>
      <input id="valuation" class="pv-vi" type="text" autocomplete="off" placeholder="e.g. 43B or 750M">
      <div class="pv-vr">
        <div id="valReadout" style="margin-top:6px;display:none;"></div>
        <div class="hint" style="margin-top:4px;">Don't know the price? Enter the valuation.</div>
      </div>
    </div>

    <div class="row">
      <div>
        <div class="fieldlabel">Min size <span class="hint">($)</span></div>
        <input id="min_size" type="text" inputmode="numeric" autocomplete="off" placeholder="e.g. 250,000">
      </div>
      <div>
        <div class="fieldlabel">Max size <span class="hint">($)</span></div>
        <input id="max_size" type="text" inputmode="numeric" autocomplete="off" placeholder="e.g. 1,000,000">
      </div>
    </div>

    <div class="fieldlabel">Structure</div>
    <div class="struct">
      <label class="checkbox-label"><input type="radio" name="structure" class="struct-box" value="Direct"> Direct</label>
      <label class="checkbox-label"><input type="radio" name="structure" class="struct-box" value="Fund"> Fund / SPV</label>
      <label class="checkbox-label"><input type="radio" name="structure" class="struct-box" value="Forward"> Forward</label>
    </div>

    {_contact_html}

    <p id="err" style="color:var(--neg);font-size:13px;margin:16px 0 0;display:none;"></p>
    <button id="submitBtn" class="bid-button" onclick="submitBid()">Submit firm {word}</button>
  </div>

  <div class="overlay" id="overlay">
    <div class="modal">
      <h2>{Word} received</h2>
      <p>Thanks — we'll be in touch.</p>
    </div>
  </div>

  <script>
    var COMPANY_ID = "{safe_id}";
    var COMPANY_NAME = "{safe_name}";
    var SSO = "{safe_sso}";
    var LR_PPS = {_val_pps_js};
    var LR_VAL = {_val_lrv_js};
    var IS_ANONYMOUS = {is_anon_js};

    function showErr(msg) {{
      var e = document.getElementById('err');
      e.textContent = msg;
      e.style.display = 'block';
    }}

    function fmtVal(billions) {{
      if (billions >= 1) {{
        return '$' + billions.toFixed(1) + 'B';
      }}
      return '$' + Math.round(billions * 1000).toLocaleString() + 'M';
    }}

    function updateImplied() {{
      var el = document.getElementById('impliedVal');
      var price = parseFloat(document.getElementById('gross').value);
      if (LR_PPS > 0 && LR_VAL > 0 && price > 0) {{
        var implied = LR_VAL * (price / LR_PPS);
        el.innerHTML = '≈ <strong>' + fmtVal(implied) + '</strong> implied valuation · based on last public round, estimate only';
        el.style.display = 'block';
      }} else {{
        el.style.display = 'none';
      }}
    }}

    document.getElementById('gross').addEventListener('input', updateImplied);

    // Mirrors parse_valuation (bare <1,000 = billions; bare 1,000-999,999 unreadable),
    // without the $1M floor (so small values can be flagged).
    var VAL_UNREADABLE = "Couldn't read that valuation. Try 43B or 750M.";
    var VAL_SMALL = 'That looks too small for a company valuation. Try 1B or 750M.';
    var VAL_SUF = {{'': 1, k: 1e3, thousand: 1e3, m: 1e6, mm: 1e6, mn: 1e6, mil: 1e6, million: 1e6,
                   b: 1e9, bn: 1e9, bil: 1e9, billion: 1e9, t: 1e12, tn: 1e12, trillion: 1e12}};
    function parseValuation(raw) {{
      var s = String(raw || '').toLowerCase().replace(/[$,\\s]/g, '');
      var m = s.match(/^(\\d+(?:\\.\\d*)?|\\.\\d+)([a-z]*)$/);
      if (!m || !Object.prototype.hasOwnProperty.call(VAL_SUF, m[2])) {{ return null; }}
      var num = parseFloat(m[1]);
      if (m[2] === '') {{
        if (num < 1000) {{ num *= 1e9; }}
        else if (num < 1000000) {{ return null; }}
      }}
      var n = num * VAL_SUF[m[2]];
      return n > 0 ? n : null;
    }}
    // Mirrors fmt_valuation: $1B / $750M / $1.25B
    function fmtValuation(f) {{
      var u = [[1e12, 'T'], [1e9, 'B'], [1e6, 'M'], [1e3, 'K']];
      for (var i = 0; i < u.length; i++) {{
        if (f >= u[i][0]) {{ return '$' + (Math.round(f / u[i][0] * 100) / 100) + u[i][1]; }}
      }}
      return '$' + f.toLocaleString('en-US', {{maximumFractionDigits: 2}});
    }}
    function updateValReadout() {{
      var el = document.getElementById('valReadout');
      var raw = (document.getElementById('valuation').value || '').trim();
      if (!raw) {{ el.style.display = 'none'; return; }}
      var v = parseValuation(raw);
      if (v === null || v < 1e6) {{
        el.innerHTML = '<div style="font-size:12px;color:var(--neg);">' + (v === null ? VAL_UNREADABLE : VAL_SMALL) + '</div>';
        el.style.display = 'block';
        return;
      }}
      var txt = '<div style="font-size:20px;font-weight:700;color:var(--ink);">' + fmtValuation(v) + '</div>';
      if (LR_PPS > 0 && LR_VAL > 0) {{
        var pps = LR_PPS * (v / (LR_VAL * 1e9));
        txt += '<div style="font-size:12px;color:var(--text-secondary);margin-top:2px;">≈ <strong>$' + pps.toFixed(2) + '/share</strong> implied · based on last public round, estimate only</div>';
      }}
      el.innerHTML = txt;
      el.style.display = 'block';
    }}
    document.getElementById('valuation').addEventListener('input', updateValReadout);

    function sizeDigits(el) {{
      return (el.value || '').replace(/[^0-9]/g, '');
    }}
    function sizeWords(n) {{
      if (!(n > 0)) {{ return ''; }}
      if (n >= 1000000) {{
        var m = n / 1000000;
        return '$' + (m % 1 === 0 ? m.toFixed(0) : m.toFixed(2).replace(/0+$/, '').replace(/\\.$/, '')) + 'M';
      }}
      if (n >= 1000) {{ return '$' + Math.round(n / 1000) + 'K'; }}
      return '$' + n;
    }}
    ['min_size', 'max_size'].forEach(function (id) {{
      var el = document.getElementById(id);
      if (!el) {{ return; }}
      var hint = document.createElement('div');
      hint.style.cssText = 'font-size:12px;color:var(--text-secondary);margin-top:4px;min-height:16px;';
      el.parentNode.appendChild(hint);
      el.addEventListener('input', function () {{
        var d = sizeDigits(el);
        el.value = d ? Number(d).toLocaleString('en-US') : '';
        hint.textContent = sizeWords(Number(d));
      }});
    }});

    function submitBid() {{
      var gross = parseFloat(document.getElementById('gross').value);
      var minSize = parseFloat((document.getElementById('min_size').value || '').replace(/,/g, ''));
      var maxSize = parseFloat((document.getElementById('max_size').value || '').replace(/,/g, ''));
      var structure = Array.prototype.slice.call(document.querySelectorAll('.struct-box:checked')).map(function(b) {{ return b.value; }});

      var valRaw = (document.getElementById('valuation').value || '').trim();
      var valNum = valRaw ? parseValuation(valRaw) : null;
      if (!(gross > 0)) {{ gross = null; }}
      if (gross === null && !valRaw) {{ showErr('Enter either a price per share or a valuation.'); return; }}
      if (valRaw && valNum === null) {{ showErr(VAL_UNREADABLE); return; }}
      if (valRaw && valNum < 1e6) {{ showErr(VAL_SMALL); return; }}
      if (!(minSize > 0)) {{ showErr('Enter a minimum size greater than 0.'); return; }}
      if (!(maxSize > 0)) {{ showErr('Enter a maximum size greater than 0.'); return; }}
      if (minSize > maxSize) {{ showErr('Minimum size must be less than or equal to maximum size.'); return; }}
      if (structure.length === 0) {{ showErr('Select a structure.'); return; }}

      var subName = "", subEmail = "";
      if (IS_ANONYMOUS) {{
        var nEl = document.getElementById('submitter_name');
        var eEl = document.getElementById('submitter_email');
        subName = nEl ? nEl.value.trim() : "";
        subEmail = eEl ? eEl.value.trim() : "";
        if (!subName) {{ showErr('Enter your first name.'); return; }}
        if (subEmail.indexOf('@') === -1) {{ showErr('Enter a valid email.'); return; }}
      }}

      document.getElementById('err').style.display = 'none';
      var btn = document.getElementById('submitBtn');
      btn.disabled = true;
      btn.textContent = 'Submitting…';

      fetch(window.location.pathname + window.location.search, {{
        method: 'POST',
        headers: {{ 'Content-Type': 'application/json' }},
        body: JSON.stringify({{
          company_id: COMPANY_ID,
          company_name: COMPANY_NAME,
          gross: gross,
          valuation: valRaw,
          min_size: minSize,
          max_size: maxSize,
          structure: structure,
          sso: SSO,
          submitter_name: subName,
          submitter_email: subEmail
        }})
      }})
      .then(function(r) {{ return r.json().then(function(j) {{ return {{ status: r.status, body: j }}; }}); }})
      .then(function(res) {{
        if (res.status === 200 && res.body.ok) {{
          document.getElementById('overlay').classList.add('show');
          setTimeout(function() {{ window.location.href = 'https://trades.graciagroup.com'; }}, 2500);
        }} else {{
          btn.disabled = false;
          btn.textContent = 'Submit firm {word}';
          showErr(res.body.error || 'Something went wrong. Try again.');
        }}
      }})
      .catch(function() {{
        btn.disabled = false;
        btn.textContent = 'Submit firm {word}';
        showErr('Network error. Try again.');
      }});
    }}
  </script>
</body>
</html>"""

    return {
        "statusCode": 200,
        "headers": {"Content-Type": "text/html", "X-Robots-Tag": "noindex, nofollow"},
        "body": page,
    }


def lambda_handler(event, context):
    if _method(event) == "POST":
        return _handle_post(event)
    return _render_page(event)
