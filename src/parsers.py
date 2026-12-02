"""Structured XML parsers for SEC Form 4, Form 144, Schedule 13D, and Schedule 13G."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field


def _local_name(tag: str) -> str:
    return tag.split("}", 1)[-1] if "}" in tag else tag


def _find_text(root: ET.Element, *names: str, default: str = "") -> str:
    wanted = set(names)
    for elem in root.iter():
        if _local_name(elem.tag) in wanted:
            txt = (elem.text or "").strip()
            if txt:
                return txt
    return default


def _find_direct_text(parent: ET.Element | None, *names: str, default: str = "") -> str:
    if parent is None:
        return default
    wanted = set(names)
    for child in parent:
        if _local_name(child.tag) in wanted:
            # Handle <tag><value>X</value></tag> and <tag>X</tag>
            for sub in child:
                if _local_name(sub.tag) == "value":
                    txt = (sub.text or "").strip()
                    if txt:
                        return txt
            txt = (child.text or "").strip()
            if txt:
                return txt
    return default


def _to_float(val: str) -> float:
    if not val:
        return 0.0
    cleaned = val.replace(",", "").replace("%", "").replace("$", "").strip()
    try:
        return float(cleaned)
    except ValueError:
        return 0.0


def _to_bool(val: str) -> bool:
    return val.strip().lower() in ("1", "true", "y", "yes")


@dataclass
class Form4Transaction:
    accession: str
    filing_date: str
    issuer_cik: str
    issuer_name: str
    ticker: str
    owner_cik: str
    owner_name: str
    owner_role: str
    is_10b5_1: bool
    transaction_date: str
    transaction_code: str  # P, S, A, M, F, G, etc.
    is_derivative: bool
    shares: float
    price: float
    value_usd: float
    acquired_disposed: str  # A or D
    shares_after: float
    pct_of_position: float
    footnotes: list[str] = field(default_factory=list)
    sec_url: str = ""
    line_number: int = 0


@dataclass
class Schedule13Filing:
    accession: str
    previous_accession: str
    filing_date: str
    form_type: str  # SCHEDULE 13D, SCHEDULE 13D/A, SCHEDULE 13G, SCHEDULE 13G/A
    issuer_cik: str
    issuer_name: str
    ticker: str
    cusip: str
    filer_cik: str
    reporting_persons: list[str]
    shares_owned: float
    percent_of_class: float
    purpose_text: str
    sec_url: str = ""
    trigger_date: str = ""


@dataclass
class Form144Filing:
    accession: str
    filing_date: str
    issuer_cik: str
    issuer_name: str
    ticker: str
    seller_name: str
    relationships: list[str]
    shares: float
    market_value_usd: float
    approx_sale_date: str
    plan_adoption_date: str = ""
    is_10b5_1: bool = False
    sec_url: str = ""


def _build_role_label(rel_elem: ET.Element | None) -> str:
    if rel_elem is None:
        return "Insider"
    parts: list[str] = []
    if _to_bool(_find_direct_text(rel_elem, "isTenPercentOwner")):
        parts.append("10%大股东")
    officer_title = _find_direct_text(rel_elem, "officerTitle")
    if _to_bool(_find_direct_text(rel_elem, "isOfficer")):
        parts.append(officer_title or "高管")
    if _to_bool(_find_direct_text(rel_elem, "isDirector")):
        parts.append("董事")
    if not parts and _to_bool(_find_direct_text(rel_elem, "isOther")):
        other = _find_direct_text(rel_elem, "otherText")
        parts.append(other or "其他关联方")
    return " / ".join(parts) if parts else "内部人"


def parse_form4_xml(
    xml_text: str,
    accession: str,
    filing_date: str,
    sec_url: str = "",
) -> list[Form4Transaction]:
    """Parse SEC Form 4 <ownershipDocument> XML into structured transactions."""
    root = ET.fromstring(xml_text)

    issuer_el = next((e for e in root.iter() if _local_name(e.tag) == "issuer"), None)
    issuer_cik = _find_direct_text(issuer_el, "issuerCik").zfill(10)
    issuer_name = _find_direct_text(issuer_el, "issuerName")
    ticker = _find_direct_text(issuer_el, "issuerTradingSymbol").upper()

    owner_el = next((e for e in root.iter() if _local_name(e.tag) == "reportingOwner"), None)
    owner_children = list(owner_el) if owner_el is not None else []
    owner_id_el = next((e for e in owner_children if _local_name(e.tag) == "reportingOwnerId"), None)
    owner_rel_el = next((e for e in owner_children if _local_name(e.tag) == "reportingOwnerRelationship"), None)
    owner_cik = _find_direct_text(owner_id_el, "rptOwnerCik").zfill(10)
    owner_name = _find_direct_text(owner_id_el, "rptOwnerName")
    owner_role = _build_role_label(owner_rel_el)

    is_10b5_1 = _to_bool(_find_direct_text(root, "aff10b5One"))
    footnotes = [
        (fn.text or "").strip()
        for fn in root.iter()
        if _local_name(fn.tag) == "footnote" and (fn.text or "").strip()
    ]
    if not is_10b5_1 and any("10b5-1" in fn.lower() for fn in footnotes):
        # Footnotes can clarify 10b5-1 even on older schemas
        is_10b5_1 = True

    txs: list[Form4Transaction] = []
    for elem in root.iter():
        lname = _local_name(elem.tag)
        if lname not in ("nonDerivativeTransaction", "derivativeTransaction"):
            continue
        is_deriv = lname == "derivativeTransaction"
        tx_date = _find_direct_text(elem, "transactionDate")
        coding_el = next((c for c in elem if _local_name(c.tag) == "transactionCoding"), None)
        tx_code = _find_direct_text(coding_el, "transactionCode").upper()

        amounts_el = next((c for c in elem if _local_name(c.tag) == "transactionAmounts"), None)
        shares = _to_float(_find_direct_text(amounts_el, "transactionShares"))
        price = _to_float(_find_direct_text(amounts_el, "transactionPricePerShare"))
        acq_disp = _find_direct_text(amounts_el, "transactionAcquiredDisposedCode").upper()

        post_el = next((c for c in elem if _local_name(c.tag) == "postTransactionAmounts"), None)
        shares_after = _to_float(_find_direct_text(post_el, "sharesOwnedFollowingTransaction"))

        if acq_disp == "D":
            shares_before = shares_after + shares
        elif acq_disp == "A":
            shares_before = max(0.0, shares_after - shares)
        else:
            shares_before = shares_after

        pct_of_pos = (shares / shares_before * 100.0) if shares_before > 0 else 0.0
        txs.append(
            Form4Transaction(
                accession=accession,
                filing_date=filing_date,
                issuer_cik=issuer_cik,
                issuer_name=issuer_name,
                ticker=ticker,
                owner_cik=owner_cik,
                owner_name=owner_name,
                owner_role=owner_role,
                is_10b5_1=is_10b5_1,
                transaction_date=tx_date,
                transaction_code=tx_code,
                is_derivative=is_deriv,
                shares=shares,
                price=price,
                value_usd=shares * price,
                acquired_disposed=acq_disp,
                shares_after=shares_after,
                pct_of_position=pct_of_pos,
                line_number=len(txs) + 1,
                footnotes=footnotes[:3],
                sec_url=sec_url,
            )
        )
    return txs


def parse_schedule_13_xml(
    xml_text: str,
    accession: str,
    filing_date: str,
    fallback_ticker: str = "",
    sec_url: str = "",
) -> Schedule13Filing | None:
    """Parse structured SEC Schedule 13D / 13G XML (mandatory since Dec 2024)."""
    root = ET.fromstring(xml_text)

    sub_type = _find_text(root, "submissionType").upper()
    if not sub_type:
        return None
    prev_acc = _find_text(root, "previousAccessionNumber")

    filer_el = next((e for e in root.iter() if _local_name(e.tag) == "filer"), None)
    filer_cik = _find_text(filer_el, "cik").zfill(10) if filer_el is not None else ""

    issuer_el = next((e for e in root.iter() if _local_name(e.tag) == "issuerInfo"), None)
    issuer_cik = _find_text(issuer_el, "issuerCik", "issuerCIK").zfill(10) if issuer_el is not None else ""
    issuer_name = _find_text(issuer_el, "issuerName") if issuer_el is not None else ""
    cusip = _find_text(issuer_el, "issuerCusipNumber") if issuer_el is not None else ""

    names: list[str] = []
    max_shares = 0.0
    max_pct = 0.0

    # Schedule 13D uses reportingPersonInfo; Schedule 13G uses coverPageHeaderReportingPersonDetails
    for elem in root.iter():
        lname = _local_name(elem.tag)
        if lname in ("reportingPersonInfo", "coverPageHeaderReportingPersonDetails"):
            r_name = _find_direct_text(elem, "reportingPersonName")
            if r_name and r_name not in names:
                names.append(r_name)
            sh = _to_float(
                _find_direct_text(
                    elem,
                    "aggregateAmountOwned",
                    "reportingPersonBeneficiallyOwnedAggregateNumberOfShares",
                )
            )
            pct = _to_float(_find_direct_text(elem, "percentOfClass", "classPercent"))
            if sh > max_shares:
                max_shares = sh
            if pct > max_pct:
                max_pct = pct

    if not names:
        fallback_name = _find_text(root, "reportingPersonName", "filingPersonName")
        if fallback_name:
            names.append(fallback_name)
    if max_shares == 0.0:
        max_shares = _to_float(_find_text(root, "amountBeneficiallyOwned"))
    if max_pct == 0.0:
        max_pct = _to_float(_find_text(root, "classPercent", "percentOfClass"))

    purpose_text = _find_text(root, "transactionPurpose")
    if not purpose_text and "13D" in sub_type:
        item4_el = next((e for e in root.iter() if _local_name(e.tag) == "item4"), None)
        if item4_el is not None:
            purpose_text = " ".join(" ".join(item4_el.itertext()).split())[:600]

    return Schedule13Filing(
        accession=accession,
        previous_accession=prev_acc,
        filing_date=filing_date,
        form_type=sub_type,
        issuer_cik=issuer_cik,
        issuer_name=issuer_name,
        ticker=fallback_ticker.upper(),
        cusip=cusip,
        filer_cik=filer_cik,
        reporting_persons=names,
        shares_owned=max_shares,
        percent_of_class=max_pct,
        purpose_text=purpose_text[:600],
        trigger_date=_normalize_mdy_date(_find_text(root, "dateOfEvent", "eventDateRequiresFilingThisStatement")),
        sec_url=sec_url,
    )


def _normalize_mdy_date(val: str) -> str:
    txt = val.strip()
    m = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", txt)
    if m:
        return f"{m.group(3)}-{int(m.group(1)):02d}-{int(m.group(2)):02d}"
    return txt


def parse_form144_xml(
    xml_text: str,
    accession: str,
    filing_date: str,
    fallback_ticker: str = "",
    sec_url: str = "",
) -> Form144Filing | None:
    """Parse SEC Form 144 <edgarSubmission> XML (notice of proposed sale of securities)."""
    root = ET.fromstring(xml_text)

    issuer_el = next((e for e in root.iter() if _local_name(e.tag) == "issuerInfo"), None)
    issuer_cik = _find_text(issuer_el, "issuerCik", "issuerCIK").zfill(10) if issuer_el is not None else ""
    issuer_name = _find_text(issuer_el, "issuerName") if issuer_el is not None else ""
    seller_name = _find_text(root, "nameOfPersonForWhoseAccountTheSecuritiesAreToBeSold")
    if not seller_name:
        return None

    relationships: list[str] = []
    for elem in root.iter():
        if _local_name(elem.tag) == "relationshipToIssuer":
            txt = (elem.text or "").strip()
            if txt and txt not in relationships:
                relationships.append(txt)

    shares = 0.0
    market_value = 0.0
    approx_dates: list[str] = []
    for elem in root.iter():
        if _local_name(elem.tag) == "securitiesInformation":
            shares += _to_float(_find_direct_text(elem, "noOfUnitsSold"))
            market_value += _to_float(_find_direct_text(elem, "aggregateMarketValue"))
            dt = _normalize_mdy_date(_find_direct_text(elem, "approxSaleDate"))
            if dt:
                approx_dates.append(dt)

    if shares == 0.0:
        shares = _to_float(_find_text(root, "noOfUnitsSold"))
    if market_value == 0.0:
        market_value = _to_float(_find_text(root, "aggregateMarketValue"))
    approx_sale_date = "、".join(sorted(set(approx_dates))) or _normalize_mdy_date(_find_text(root, "approxSaleDate"))

    plan_dates = [
        _normalize_mdy_date((elem.text or "").strip())
        for elem in root.iter()
        if _local_name(elem.tag) == "planAdoptionDate" and (elem.text or "").strip()
    ]
    plan_adoption_date = plan_dates[0] if plan_dates else ""
    remarks = _find_text(root, "remarks").lower()
    is_10b5_1 = bool(plan_adoption_date) or ("10b5-1" in remarks)

    return Form144Filing(
        accession=accession,
        filing_date=filing_date,
        issuer_cik=issuer_cik,
        issuer_name=issuer_name,
        ticker=fallback_ticker.upper(),
        seller_name=seller_name,
        relationships=relationships,
        shares=shares,
        market_value_usd=market_value,
        approx_sale_date=approx_sale_date,
        plan_adoption_date=plan_adoption_date,
        is_10b5_1=is_10b5_1,
        sec_url=sec_url,
    )
